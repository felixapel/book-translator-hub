//! `bt-admin`: the versioned local administrative command of the runtime image
//! (ADR-023, admin ABI version 1). Behaviour mirrors the reference
//! `bt_admin.py` operation for operation: argv grammar, exit codes, stdout
//! bytes and filesystem effects.
//!
//! Exit codes: 0 success, 3 rejected, 2 probe target unreachable, 64 usage, 1
//! any other failure. Only `inspect-hub-keys` writes to stdout; failures never
//! echo paths, values or OS error text.
//!
//! Documented adaptations from the Python reference:
//! - The HTTP probes ignore ambient proxy environment variables (urllib would
//!   honour `http_proxy`/`https_proxy`), trust the bundled webpki roots rather
//!   than the system store, and accept only `http://` and `https://` URLs.
//! - Non-UTF-8 argv is a usage error; UID/GID values that do not fit in 32 bits
//!   (or equal `u32::MAX`) fail with exit 1 before any mutation.
//! - `probe-providers` builds the translator from the process environment
//!   with the production provider rules and vets custom endpoints before
//!   probing; any configuration or budget error is exit 1, as an exception
//!   in the reference is. `probe-hub-providers` executes `bth-hub
//!   --healthcheck-providers` beside this binary (ADR-024).
use bytes::Bytes;
use http_body_util::{BodyExt, Empty};
use hyper::{
    Request,
    header::{CONTENT_TYPE, TRANSFER_ENCODING},
};
use hyper_util::rt::TokioIo;
use rustix::{
    fs::{AtFlags, CWD, FileType, Gid, Mode, OFlags, Stat, Uid},
    io::Errno,
};
use std::{
    collections::HashSet,
    ffi::OsString,
    fs,
    io::Write,
    net::{IpAddr, SocketAddr},
    os::fd::{AsFd, AsRawFd, OwnedFd},
    os::unix::ffi::OsStrExt,
    path::{Path, PathBuf},
    sync::Arc,
    time::Duration,
};
use tokio::{
    io::{AsyncRead, AsyncWrite},
    net::TcpStream,
    time::timeout,
};
use url::{Host, Position, Url};

const READERS: [&str; 2] = ["cwa", "kavita"];
const KEY: &str = "reader_session_key";
const USAGE: u8 = 64;
const PROBE_TIMEOUT: Duration = Duration::from_secs(5);
const BODY_LIMIT: usize = 4097;
const OWNER: u32 = 101;

enum Failure {
    /// The invocation does not match ABI version 1 (exit 64).
    Usage,
    /// The request names an unsafe or unexpected value (exit 3).
    Rejected,
    /// Any other failure (exit 1).
    Failed,
}
impl From<Errno> for Failure {
    fn from(_: Errno) -> Self {
        Failure::Failed
    }
}
impl From<std::io::Error> for Failure {
    fn from(_: std::io::Error) -> Self {
        Failure::Failed
    }
}
type Outcome = Result<u8, Failure>;

pub fn run(args: &[OsString], out: &mut impl Write, err: &mut impl Write) -> u8 {
    match dispatch(args, out) {
        Ok(code) => code,
        Err(Failure::Usage) => {
            let _ = writeln!(err, "bt-admin: unsupported invocation");
            USAGE
        }
        Err(Failure::Rejected) => 3,
        Err(Failure::Failed) => {
            let _ = writeln!(err, "bt-admin: operation failed");
            1
        }
    }
}

fn integer(value: &str) -> Result<u32, Failure> {
    if value.is_empty() || !value.bytes().all(|b| b.is_ascii_digit()) {
        return Err(Failure::Usage);
    }
    // Overflow becomes the sentinel that `identity` rejects before mutation.
    Ok(value.parse::<u32>().unwrap_or(u32::MAX))
}

fn identity(uid: u32, gid: u32) -> Result<(Uid, Gid), Failure> {
    if uid == u32::MAX || gid == u32::MAX {
        return Err(Failure::Failed);
    }
    Ok((Uid::from_raw(uid), Gid::from_raw(gid)))
}

fn readers(values: &[&str]) -> Result<Vec<String>, Failure> {
    let unique: HashSet<&&str> = values.iter().collect();
    if values.is_empty()
        || unique.len() != values.len()
        || values.iter().any(|v| !READERS.contains(v))
    {
        return Err(Failure::Rejected);
    }
    Ok(values.iter().map(|v| (*v).to_owned()).collect())
}

fn dispatch(args: &[OsString], out: &mut impl Write) -> Outcome {
    let args: Vec<&str> = args
        .iter()
        .map(|a| a.to_str().ok_or(Failure::Usage))
        .collect::<Result<_, _>>()?;
    if args.len() < 2 || args[0] != "1" {
        return Err(Failure::Usage);
    }
    let (operation, rest) = (args[1], &args[2..]);
    match (operation, rest.len()) {
        ("prepare-data", 3) => {
            let (uid, gid) = (integer(rest[1])?, integer(rest[2])?);
            prepare_data(rest[0], uid, gid)
        }
        ("prepare-hub-data", 4..) => {
            let (uid, gid) = (integer(rest[1])?, integer(rest[2])?);
            prepare_hub_data(rest[0], uid, gid, &readers(&rest[3..])?)
        }
        ("remove-hub-keys", 2..) => remove_hub_keys(rest[0], &readers(&rest[1..])?),
        ("inspect-hub-keys", 3..) => {
            let uid = integer(rest[1])?;
            inspect_hub_keys(rest[0], uid, &readers(&rest[2..])?, out)
        }
        ("verify-hub-data", 2..) => verify_hub_data(rest[0], &readers(&rest[1..])?),
        ("remove-credential", 2) if rest[1] == KEY => remove_credential(rest[0], rest[1]),
        ("image-version", 1) => image_version(rest[0]),
        ("probe-http", 1) => Ok(probe_http(rest[0])),
        ("probe-auth", 1) => Ok(probe_auth(rest[0])),
        ("probe-reader-auth", 2) if READERS.contains(&rest[0]) => {
            Ok(probe_reader_auth(rest[0], rest[1]))
        }
        ("probe-sqlite", 1) => Ok(probe_sqlite(rest[0])),
        ("probe-providers", 0) => Ok(probe_providers_blocking()),
        ("probe-hub-providers", 0) => probe_hub_providers(),
        _ => Err(Failure::Usage),
    }
}

// ---------------------------------------------------------------- filesystem

fn lstat(path: &Path) -> Result<Stat, Failure> {
    Ok(rustix::fs::statat(CWD, path, AtFlags::SYMLINK_NOFOLLOW)?)
}

fn kind(stat: &Stat) -> FileType {
    FileType::from_raw_mode(stat.st_mode)
}

fn perm(stat: &Stat) -> u32 {
    stat.st_mode & 0o7777
}

fn chown(path: &Path, uid: Uid, gid: Gid) -> Result<(), Failure> {
    Ok(rustix::fs::chownat(
        CWD,
        path,
        Some(uid),
        Some(gid),
        AtFlags::SYMLINK_NOFOLLOW,
    )?)
}

/// `chmod` without following a final symlink. Linux has no `fchmodat` flag
/// support in rustix, so pin the inode with an `O_PATH|O_NOFOLLOW` descriptor
/// and chmod it through `/proc/self/fd` (what glibc's `lchmod` emulation did).
fn chmod(path: &Path, mode: u32) -> Result<(), Failure> {
    let pinned = rustix::fs::openat(
        CWD,
        path,
        OFlags::PATH | OFlags::NOFOLLOW | OFlags::CLOEXEC,
        Mode::empty(),
    )?;
    if kind(&rustix::fs::fstat(&pinned)?) == FileType::Symlink {
        return Err(Failure::Failed);
    }
    let proc = format!("/proc/self/fd/{}", pinned.as_raw_fd());
    Ok(rustix::fs::chmodat(
        CWD,
        proc.as_str(),
        Mode::from_raw_mode(mode),
        AtFlags::empty(),
    )?)
}

fn open_directory_raw(dir: impl AsFd, path: &str) -> Result<OwnedFd, Errno> {
    rustix::fs::openat(
        dir,
        path,
        OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
        Mode::empty(),
    )
}

fn open_directory(dir: impl AsFd, path: &str) -> Result<OwnedFd, Failure> {
    Ok(open_directory_raw(dir, path)?)
}

fn private_key(stat: &Stat, uid: u32) -> bool {
    kind(stat) == FileType::RegularFile
        && stat.st_nlink == 1
        && stat.st_uid == uid
        && perm(stat) == 0o600
        && stat.st_size == 32
}

/// `find -xdev`-like ownership of one bind tree.
fn prepare_data(root: &str, uid: u32, gid: u32) -> Outcome {
    let root = Path::new(root);
    let root_stat = lstat(root)?;
    if kind(&root_stat) != FileType::Directory {
        return Ok(3);
    }
    let (mut directories, mut files, mut pending) = (
        vec![root.to_path_buf()],
        Vec::new(),
        vec![root.to_path_buf()],
    );
    while let Some(current) = pending.pop() {
        for entry in fs::read_dir(&current)? {
            let path = entry?.path();
            let stat = lstat(&path)?;
            match kind(&stat) {
                FileType::Directory => {
                    directories.push(path.clone());
                    // -xdev: list a mount point but never descend into it.
                    if stat.st_dev == root_stat.st_dev {
                        pending.push(path);
                    }
                }
                FileType::RegularFile => files.push(path),
                _ => return Ok(3),
            }
        }
    }
    let (uid, gid) = identity(uid, gid)?;
    for path in directories.iter().chain(&files) {
        chown(path, uid, gid)?;
    }
    for path in &directories {
        chmod(path, 0o2750)?;
    }
    for path in &files {
        chmod(path, 0o640)?;
    }
    let stat = lstat(root)?;
    if stat.st_uid != uid.as_raw() || stat.st_gid != gid.as_raw() {
        return Ok(3);
    }
    Ok(if perm(&stat) == 0o2750 { 0 } else { 3 })
}

/// Entries of `root` that are not directories named by `allowed`.
fn hub_entries(root: &Path, allowed: &[String]) -> Result<Option<Vec<String>>, Failure> {
    let mut names = Vec::new();
    for entry in fs::read_dir(root)? {
        let entry = entry?;
        let path = entry.path();
        let name = entry.file_name();
        let allowed_name = name
            .to_str()
            .filter(|n| allowed.iter().any(|a| a == n))
            .map(str::to_owned);
        let Some(name) = allowed_name else {
            return Ok(None);
        };
        if kind(&lstat(&path)?) != FileType::Directory {
            return Ok(None);
        }
        names.push(name);
    }
    Ok(Some(names))
}

fn prepare_hub_data(root: &str, uid: u32, gid: u32, readers: &[String]) -> Outcome {
    let root = Path::new(root);
    if kind(&lstat(root)?) != FileType::Directory {
        return Ok(3);
    }
    if hub_entries(root, readers)?.is_none() {
        return Ok(3);
    }
    let (mut directories, mut files, mut pending) = (
        vec![root.to_path_buf()],
        Vec::<PathBuf>::new(),
        vec![root.to_path_buf()],
    );
    while let Some(current) = pending.pop() {
        // List through a descriptor opened without following symlinks, so a
        // directory swapped for a symlink after its lstat is rejected (the
        // reference re-checks each listed directory with lstat) instead of
        // walked. os.walk ignores other listing errors; keep that behaviour.
        let directory = match rustix::fs::openat(
            CWD,
            current.as_path(),
            OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
            Mode::empty(),
        ) {
            Ok(directory) => directory,
            Err(Errno::LOOP | Errno::NOTDIR) => return Ok(3),
            Err(_) => continue,
        };
        let Ok(entries) = rustix::fs::Dir::read_from(&directory) else {
            continue;
        };
        for entry in entries.flatten() {
            let name = entry.file_name().to_bytes();
            if name == b"." || name == b".." {
                continue;
            }
            let path = current.join(std::ffi::OsStr::from_bytes(name));
            let stat = lstat(&path)?;
            match kind(&stat) {
                FileType::Directory => {
                    directories.push(path.clone());
                    pending.push(path);
                }
                FileType::RegularFile if stat.st_nlink == 1 => files.push(path),
                _ => return Ok(3),
            }
        }
    }
    let (uid, gid) = identity(uid, gid)?;
    for (index, directory) in directories.iter().enumerate() {
        chown(directory, uid, gid)?;
        chmod(directory, if index == 0 { 0o2750 } else { 0o700 })?;
    }
    for file in &files {
        chown(file, uid, gid)?;
        chmod(file, 0o600)?;
    }
    Ok(0)
}

fn key_stat(directory: &OwnedFd) -> Result<Option<Stat>, Failure> {
    match rustix::fs::statat(directory, KEY, AtFlags::SYMLINK_NOFOLLOW) {
        Ok(stat) => Ok(Some(stat)),
        Err(Errno::NOENT) => Ok(None),
        Err(_) => Err(Failure::Failed),
    }
}

fn euid() -> u32 {
    rustix::process::geteuid().as_raw()
}

fn remove_hub_keys(root: &str, readers: &[String]) -> Outcome {
    let root_fd = open_directory(CWD, root)?;
    let mut held = Vec::new();
    for reader in readers {
        let reader_fd = open_directory(&root_fd, reader)?;
        let stat = key_stat(&reader_fd)?;
        if stat.as_ref().is_some_and(|s| !private_key(s, euid())) {
            return Ok(3);
        }
        held.push((reader_fd, stat.is_some()));
    }
    for (reader_fd, present) in &held {
        if *present {
            rustix::fs::unlinkat(reader_fd, KEY, AtFlags::empty())?;
            rustix::fs::fsync(reader_fd)?;
        }
    }
    rustix::fs::fsync(&root_fd)?;
    Ok(0)
}

fn inspect_hub_keys(
    root: &str,
    expected_uid: u32,
    readers: &[String],
    out: &mut impl Write,
) -> Outcome {
    let root_fd = open_directory(CWD, root)?;
    let mut present = Vec::new();
    for reader in readers {
        let reader_fd = match open_directory_raw(&root_fd, reader) {
            Ok(fd) => fd,
            Err(Errno::NOENT) => {
                present.push((reader.as_str(), false));
                continue;
            }
            Err(_) => return Err(Failure::Failed),
        };
        match key_stat(&reader_fd)? {
            None => present.push((reader.as_str(), false)),
            Some(stat) if private_key(&stat, expected_uid) => present.push((reader.as_str(), true)),
            Some(_) => return Ok(3),
        }
    }
    present.sort_unstable();
    let body: Vec<String> = present
        .iter()
        .map(|(name, flag)| format!("\"{name}\":{flag}"))
        .collect();
    writeln!(out, "{{{}}}", body.join(","))?;
    Ok(0)
}

fn verify_hub_data(root: &str, readers: &[String]) -> Outcome {
    let root = Path::new(root);
    let stat = lstat(root)?;
    if kind(&stat) != FileType::Directory || stat.st_uid != OWNER || perm(&stat) != 0o2750 {
        return Ok(3);
    }
    let Some(names) = hub_entries(root, readers)? else {
        return Ok(3);
    };
    if names.len() != readers.len() {
        return Ok(3);
    }
    for reader in readers {
        let directory = root.join(reader);
        let directory_stat = lstat(&directory)?;
        let key = lstat(&directory.join(KEY))?;
        if kind(&directory_stat) != FileType::Directory
            || directory_stat.st_uid != OWNER
            || perm(&directory_stat) != 0o700
            || !private_key(&key, OWNER)
        {
            return Ok(3);
        }
    }
    Ok(0)
}

fn remove_credential(root: &str, name: &str) -> Outcome {
    let directory = open_directory(CWD, root)?;
    let stat = rustix::fs::statat(&directory, name, AtFlags::SYMLINK_NOFOLLOW)?;
    if !private_key(&stat, euid()) {
        return Ok(3);
    }
    rustix::fs::unlinkat(&directory, name, AtFlags::empty())?;
    rustix::fs::fsync(&directory)?;
    Ok(0)
}

fn image_version(expected: &str) -> Outcome {
    let executable = std::env::current_exe()?.canonicalize()?;
    let directory = executable.parent().ok_or(Failure::Failed)?;
    let value = fs::read_to_string(directory.join("VERSION"))?;
    // Python's str.strip(): Unicode whitespace plus the ASCII separators 0x1c-0x1f.
    let value = value.trim_matches(|c: char| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c));
    Ok(if value == expected { 0 } else { 3 })
}

// --------------------------------------------------------------------- probes

fn probe_http(url: &str) -> u8 {
    match http_status(url, false) {
        Err(()) => 2,
        Ok((code, _)) => u8::from(!(100..500).contains(&code)) * 3,
    }
}

fn auth_status(code: u16) -> bool {
    code == 401 || code == 403 || (300..400).contains(&code)
}

fn probe_auth(url: &str) -> u8 {
    match http_status(url, false) {
        Err(()) => 2,
        Ok((code, _)) => u8::from(!auth_status(code)) * 3,
    }
}

fn probe_reader_auth(reader: &str, url: &str) -> u8 {
    match http_status(url, true) {
        Err(()) => 2,
        Ok((code, kind)) => {
            let ok = auth_status(code) || (reader == "cwa" && code == 200 && kind == "text/html");
            u8::from(!ok) * 3
        }
    }
}

/// `email.message.Message.get_content_type()`: the media type, lowercased,
/// `text/plain` when the header is missing or not `maintype/subtype`.
fn content_type(value: Option<&[u8]>) -> String {
    let Some(value) = value else {
        return "text/plain".to_owned();
    };
    let text: String = value.iter().map(|b| char::from(*b)).collect();
    let media = text.split(';').next().unwrap_or("").trim().to_lowercase();
    if media.matches('/').count() == 1 {
        media
    } else {
        "text/plain".to_owned()
    }
}

/// The Unicode process environment; the translator reads only its own names.
pub fn process_environment() -> crate::config::Environment {
    std::env::vars_os()
        .filter_map(|(name, value)| Some((name.into_string().ok()?, value.into_string().ok()?)))
        .collect()
}

/// `check_backend_health(create_work_budget())`: 0 when every configured
/// provider answers ok, 3 when one does not, 1 when the probe cannot run.
pub async fn probe_providers(env: &crate::config::Environment) -> u8 {
    let (Ok(settings), Ok(providers)) = (
        crate::provider::TranslatorSettings::parse(env),
        crate::provider::Providers::parse(env),
    ) else {
        return 1;
    };
    let translator = crate::translate::Translator::new(settings, providers);
    if translator.vet_custom_endpoints().await.is_err() {
        return 1;
    }
    match translator.backend_health().await {
        Ok(health)
            if !health.is_empty() && health.iter().all(|(_, item)| item["status"] == "ok") =>
        {
            0
        }
        Ok(_) => 3,
        Err(_) => 1,
    }
}

fn probe_providers_blocking() -> u8 {
    match tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
    {
        Ok(runtime) => runtime.block_on(probe_providers(&process_environment())),
        Err(_) => 1,
    }
}

/// `os.execv` of the hub provider check that ships beside this command.
fn probe_hub_providers() -> Outcome {
    use std::os::unix::process::CommandExt;
    let hub = std::env::current_exe()?.with_file_name("bth-hub");
    let error = std::process::Command::new(hub)
        .arg("--healthcheck-providers")
        .exec();
    drop(error);
    Err(Failure::Failed)
}

/// The status of one GET within `total`, for the image healthchecks.
pub async fn get_status(url: &str, total: Duration) -> Option<u16> {
    match timeout(total, fetch(url, false)).await {
        Ok(Ok((code, _))) => Some(code),
        _ => None,
    }
}

/// One GET without redirects, proxies or retries. Returns the status code and
/// media type. Every connection, TLS, protocol or timeout error is `Err(())`.
fn http_status(url: &str, read_body: bool) -> Result<(u16, String), ()> {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|_| ())?;
    runtime.block_on(fetch(url, read_body))
}

pub(crate) async fn fetch(url: &str, read_body: bool) -> Result<(u16, String), ()> {
    let url = Url::parse(url).map_err(|_| ())?;
    let tls = match url.scheme() {
        "http" => false,
        "https" => true,
        _ => return Err(()),
    };
    let host = url.host().ok_or(())?;
    let port = url.port_or_known_default().ok_or(())?;
    let (name, addresses) = match &host {
        Host::Ipv4(ip) => (ip.to_string(), vec![SocketAddr::new(IpAddr::V4(*ip), port)]),
        Host::Ipv6(ip) => (ip.to_string(), vec![SocketAddr::new(IpAddr::V6(*ip), port)]),
        Host::Domain(domain) => {
            let found = timeout(PROBE_TIMEOUT, tokio::net::lookup_host((*domain, port)))
                .await
                .map_err(|_| ())?
                .map_err(|_| ())?;
            (domain.to_string(), found.collect())
        }
    };
    let mut stream = None;
    for address in addresses {
        if let Ok(Ok(connected)) = timeout(PROBE_TIMEOUT, TcpStream::connect(address)).await {
            stream = Some(connected);
            break;
        }
    }
    let stream = stream.ok_or(())?;
    let authority = match url.port() {
        Some(port) => format!("{}:{port}", url.host_str().ok_or(())?),
        None => url.host_str().ok_or(())?.to_owned(),
    };
    let target = url[Position::BeforePath..Position::AfterQuery].to_owned();
    if tls {
        let server = rustls::pki_types::ServerName::try_from(name).map_err(|_| ())?;
        let config: Arc<rustls::ClientConfig> = crate::transport::tls_config();
        let stream = timeout(
            PROBE_TIMEOUT,
            tokio_rustls::TlsConnector::from(config).connect(server, stream),
        )
        .await
        .map_err(|_| ())?
        .map_err(|_| ())?;
        exchange(stream, &authority, &target, read_body).await
    } else {
        exchange(stream, &authority, &target, read_body).await
    }
}

async fn exchange<S>(
    stream: S,
    authority: &str,
    target: &str,
    read_body: bool,
) -> Result<(u16, String), ()>
where
    S: AsyncRead + AsyncWrite + Unpin + Send + 'static,
{
    let (mut sender, connection) = timeout(
        PROBE_TIMEOUT,
        hyper::client::conn::http1::handshake(TokioIo::new(stream)),
    )
    .await
    .map_err(|_| ())?
    .map_err(|_| ())?;
    let driver = tokio::spawn(async move {
        let _ = connection.await;
    });
    let request = Request::builder()
        .uri(target)
        .header("host", authority)
        .header("accept-encoding", "identity")
        .header("user-agent", "bt-admin/1")
        .header("connection", "close")
        .body(Empty::<Bytes>::new())
        .map_err(|_| ())?;
    let result = async {
        let response = timeout(PROBE_TIMEOUT, sender.send_request(request))
            .await
            .map_err(|_| ())?
            .map_err(|_| ())?;
        let (parts, mut body) = response.into_parts();
        let code = parts.status.as_u16();
        let kind = content_type(parts.headers.get(CONTENT_TYPE).map(|v| v.as_bytes()));
        let chunked = parts.headers.get_all(TRANSFER_ENCODING).iter().any(|v| {
            v.as_bytes()
                .windows(7)
                .any(|w| w.eq_ignore_ascii_case(b"chunked"))
        });
        // urllib only reads the body of successful responses; errors raise.
        if read_body && (200..300).contains(&code) {
            let mut read = 0;
            while read < BODY_LIMIT {
                let frame = timeout(PROBE_TIMEOUT, body.frame()).await.map_err(|_| ())?;
                match frame {
                    None => break,
                    // http.client's read(amt) returns a Content-Length body
                    // cut short by a clean close without raising. A reset or
                    // any other error raises, as do chunked framing errors.
                    Some(Err(error)) if !chunked && closed_early(&error) => break,
                    Some(Err(_)) => return Err(()),
                    Some(Ok(frame)) => read += frame.data_ref().map_or(0, Bytes::len),
                }
            }
        }
        Ok((code, kind))
    }
    .await;
    driver.abort();
    result
}

/// A Content-Length body ended by a clean close, as opposed to a reset or
/// any other transport error.
fn closed_early(error: &hyper::Error) -> bool {
    if error.is_incomplete_message() {
        return true;
    }
    let mut source = std::error::Error::source(error);
    while let Some(cause) = source {
        if let Some(io) = cause.downcast_ref::<std::io::Error>() {
            return io.kind() == std::io::ErrorKind::UnexpectedEof;
        }
        source = cause.source();
    }
    false
}

fn probe_sqlite(path: &str) -> u8 {
    use rusqlite::{Connection, OpenFlags};
    let checked = (|| -> rusqlite::Result<Option<String>> {
        let database = Connection::open_with_flags(
            format!("file:{path}?mode=ro"),
            OpenFlags::SQLITE_OPEN_URI | OpenFlags::SQLITE_OPEN_READ_ONLY,
        )?;
        database.busy_timeout(PROBE_TIMEOUT)?;
        database.execute_batch("PRAGMA query_only=ON")?;
        let mut statement = database.prepare("PRAGMA quick_check")?;
        let mut rows = statement.query([])?;
        match rows.next()? {
            Some(row) => Ok(row.get::<_, Option<String>>(0).unwrap_or(None)),
            None => Ok(None),
        }
    })();
    match checked {
        Err(_) => 2,
        Ok(Some(value)) if value == "ok" => 0,
        Ok(_) => 3,
    }
}

#[cfg(test)]
#[path = "admin_tests.rs"]
mod tests;
