//! The operator credential for `/cache/cleanup` and `/health/deep`
//! (`server._get_cleanup_token`): `BT_API_TOKEN` when configured, otherwise
//! one private persisted token, created once under an exclusive file lock.
//! The value is never written to a diagnostic.
use crate::private_artifacts::create_private_file;
use std::{
    fs::{self, File, OpenOptions},
    io::{self, Read, Write},
    os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt},
    path::{Path, PathBuf},
    sync::Mutex,
};

const NAME: &str = "cleanup_token";
const LOCK: &str = "cleanup_token.lock";
/// `_CLEANUP_FILE_MODE`: owner-only unless the data root is shared with the
/// operator group (`BT_CACHE_OPERATOR_GROUP_ACCESS`, production engine only).
const MODE: u32 = 0o600;
const GROUP_MODE: u32 = 0o640;

/// The credential cannot be produced; the endpoint fails closed.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CredentialUnavailable;

pub struct CleanupCredential {
    api_token: Option<String>,
    root: Option<PathBuf>,
    mode: u32,
    cached: Mutex<Option<String>>,
}

impl CleanupCredential {
    pub fn new(api_token: Option<String>, root: Option<PathBuf>) -> Self {
        Self {
            api_token,
            root,
            mode: MODE,
            cached: Mutex::new(None),
        }
    }

    pub fn operator_group(mut self, group: bool) -> Self {
        self.mode = if group { GROUP_MODE } else { MODE };
        self
    }

    /// The active credential; `Err` fails the endpoint closed (503).
    pub fn get(&self) -> Result<String, CredentialUnavailable> {
        if let Some(token) = &self.api_token {
            return Ok(token.clone());
        }
        let mut cached = self.cached.lock().unwrap_or_else(|_| std::process::abort());
        if let Some(token) = cached.as_ref() {
            return Ok(token.clone());
        }
        let root = self.root.as_deref().ok_or(CredentialUnavailable)?;
        let (token, generated) = persist(root, self.mode).map_err(|_| {
            eprintln!("ERROR Cleanup credential persistence failed; endpoint disabled");
            CredentialUnavailable
        })?;
        if generated {
            eprintln!(
                "WARNING BT_API_TOKEN not set. Auto-generated a /cache/cleanup token and persisted it in the candidate data root (mode 0600); the value is intentionally NOT logged."
            );
        }
        *cached = Some(token.clone());
        Ok(token)
    }
}

/// `_read_cleanup_token_file`: no symlink, regular file, mode repaired,
/// at most 4096 characters, surrounding whitespace removed.
fn read_existing(path: &Path, mode: u32) -> io::Result<String> {
    let mut file = match OpenOptions::new()
        .read(true)
        .custom_flags((rustix::fs::OFlags::NOFOLLOW | rustix::fs::OFlags::NONBLOCK).bits() as i32)
        .open(path)
    {
        Ok(file) => file,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(String::new()),
        Err(e) => return Err(e),
    };
    if !file.metadata()?.is_file() {
        return Err(io::Error::other("cleanup token path is not a regular file"));
    }
    file.set_permissions(fs::Permissions::from_mode(mode))?;
    let mut bytes = Vec::new();
    (&mut file).take(4097 * 4).read_to_end(&mut bytes)?;
    let text =
        String::from_utf8(bytes).map_err(|_| io::Error::other("cleanup token is not UTF-8"))?;
    if text.chars().count() > 4096 {
        return Err(io::Error::other("cleanup token file exceeds 4096 bytes"));
    }
    Ok(crate::persistence::python_strip(&text).to_owned())
}

fn persist(root: &Path, mode: u32) -> io::Result<(String, bool)> {
    let lock = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .mode(mode)
        .custom_flags((rustix::fs::OFlags::NOFOLLOW | rustix::fs::OFlags::NONBLOCK).bits() as i32)
        .open(root.join(LOCK))?;
    let meta = lock.metadata()?;
    if !meta.is_file() || meta.uid() != rustix::process::geteuid().as_raw() {
        return Err(io::Error::other(
            "cleanup token lock path is not a regular file",
        ));
    }
    lock.set_permissions(fs::Permissions::from_mode(mode))?;
    rustix::fs::flock(&lock, rustix::fs::FlockOperation::LockExclusive)?;
    let path = root.join(NAME);
    let existing = read_existing(&path, mode)?;
    if !existing.is_empty() {
        return Ok((existing, false));
    }
    let token = crate::reader_session::token_urlsafe32();
    let mut suffix = [0u8; 8];
    getrandom::fill(&mut suffix).map_err(|_| io::Error::other("randomness unavailable"))?;
    let temp = root.join(format!(
        ".{NAME}.{}",
        suffix
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect::<String>()
    ));
    let result = (|| {
        let mut file = create_private_file(&temp, mode)?;
        file.write_all(token.as_bytes())?;
        file.sync_all()?;
        fs::rename(&temp, &path)?;
        File::open(root)?.sync_all()
    })();
    if result.is_err() {
        let _ = fs::remove_file(&temp);
    }
    result.map(|()| (token, true))
}

#[cfg(test)]
#[path = "cleanup_token_tests.rs"]
mod tests;
