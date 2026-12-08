//! Private synthetic candidate data roots and retained key files. These are
//! local storage primitives, not an authorization or deployment interface.
use std::{
    fs::{self, File, OpenOptions},
    io::{self, Read, Write},
    os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt},
    path::Path,
};

fn invalid() -> io::Error {
    io::Error::new(
        io::ErrorKind::PermissionDenied,
        "private owned artifact required",
    )
}

/// The M2 candidate never accepts a permissive directory as storage. Explicit
/// hardening is available only for an already-owned canonical scratch root.
pub fn prepare_root(root: &Path, operator_group: bool, harden: bool) -> io::Result<()> {
    let mode = if operator_group { 0o2750 } else { 0o700 };
    if !root.is_absolute() || fs::canonicalize(root)? != root {
        return Err(invalid());
    }
    let metadata = fs::symlink_metadata(root)?;
    if !metadata.is_dir() || metadata.uid() != rustix::process::geteuid().as_raw() {
        return Err(invalid());
    }
    if metadata.mode() & 0o7777 != mode {
        if harden && !operator_group {
            fs::set_permissions(root, fs::Permissions::from_mode(mode))?;
        } else {
            return Err(invalid());
        }
    }
    Ok(())
}

pub fn owned_file(path: &Path, writable: bool) -> io::Result<File> {
    let file = OpenOptions::new()
        .read(true)
        .write(writable)
        .custom_flags((rustix::fs::OFlags::NOFOLLOW | rustix::fs::OFlags::NONBLOCK).bits() as i32)
        .open(path)?;
    let meta = file.metadata()?;
    if !meta.is_file() || meta.nlink() != 1 || meta.uid() != rustix::process::geteuid().as_raw() {
        return Err(invalid());
    }
    Ok(file)
}

/// Create a fresh private regular file without overwriting any prior state.
pub fn create_private_file(path: &Path, mode: u32) -> io::Result<File> {
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .mode(0o600)
        .custom_flags(rustix::fs::OFlags::NOFOLLOW.bits() as i32)
        .open(path)?;
    file.set_permissions(fs::Permissions::from_mode(mode))?;
    Ok(file)
}

#[derive(Clone, Copy)]
pub enum KeyKind {
    ReaderSession,
    ReaderTenant,
    CwaTenant,
}
impl KeyKind {
    pub fn filename(self) -> &'static str {
        match self {
            Self::ReaderSession => "reader_session_key",
            Self::ReaderTenant => "tenant_key",
            Self::CwaTenant => "cwa_tenant_key",
        }
    }
}

/// Only a private owned single-link 32-byte key is retained. No secret is
/// ever included in a diagnostic or serialization.
pub fn load_or_create_key(root: &Path, kind: KeyKind, group_access: bool) -> io::Result<[u8; 32]> {
    load_or_create_key_seeded(root, kind, group_access, None)
}
fn load_or_create_key_seeded(
    root: &Path,
    kind: KeyKind,
    group_access: bool,
    initial: Option<&[u8; 32]>,
) -> io::Result<[u8; 32]> {
    prepare_root(root, group_access, false)?;
    let path = root.join(kind.filename());
    let group_key = !matches!(kind, KeyKind::ReaderSession);
    let mode = if group_key && group_access {
        0o640
    } else {
        0o600
    };
    match create_private_file(&path, 0o600) {
        Ok(mut created) => {
            let result = (|| {
                let mut key = [0u8; 32];
                if let Some(initial) = initial {
                    key.copy_from_slice(initial);
                } else {
                    getrandom::fill(&mut key)
                        .map_err(|_| io::Error::other("key generation failed"))?;
                }
                created.write_all(&key)?;
                created.sync_all()?;
                created.set_permissions(fs::Permissions::from_mode(mode))?;
                created.sync_all()?;
                File::open(root)?.sync_all()?;
                Ok::<(), io::Error>(())
            })();
            if let Err(error) = result {
                // Only the exclusively-created fixture key can reach this branch.
                drop(created);
                let _ = fs::remove_file(&path);
                return Err(error);
            }
        }
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {}
        Err(e) => return Err(e),
    }
    let mut file = owned_file(&path, false)?;
    let meta = file.metadata()?;
    let actual_mode = meta.mode() & 0o7777;
    if meta.len() != 32 || (actual_mode != 0o600 && !(group_key && actual_mode == 0o640)) {
        return Err(invalid());
    }
    let mut key = [0u8; 32];
    file.read_exact(&mut key)?;
    Ok(key)
}

/// Historical reader-session installs may have only the prior session key.
/// Seed a missing tenant key from that surviving key once, exactly as v2;
/// newly created reader pairs remain independent.
pub fn load_reader_keys(root: &Path, group_access: bool) -> io::Result<([u8; 32], [u8; 32])> {
    prepare_root(root, group_access, false)?;
    let existed = match fs::symlink_metadata(root.join(KeyKind::ReaderSession.filename())) {
        Ok(_) => true,
        Err(e) if e.kind() == io::ErrorKind::NotFound => false,
        Err(e) => return Err(e),
    };
    let session = load_or_create_key(root, KeyKind::ReaderSession, group_access)?;
    let tenant = load_or_create_key_seeded(
        root,
        KeyKind::ReaderTenant,
        group_access,
        existed.then_some(&session),
    )?;
    Ok((session, tenant))
}

const M2_MARKER: &str = "candidate-m2.marker";
const M2_MARKER_CONTENT: &[u8] = b"bth-candidate-m2-synthetic-v1\n";

/// The opt-in service accepts only an empty scratch root or one it marked
/// itself. Existing managed v2 roots are not candidate storage inputs.
pub fn validate_m2_root(root: &Path) -> io::Result<()> {
    prepare_root(root, false, false)?;
    let entries = fs::read_dir(root)?.collect::<io::Result<Vec<_>>>()?;
    if entries.is_empty() {
        return Ok(());
    }
    let marker = owned_file(&root.join(M2_MARKER), false)?;
    if marker.metadata()?.mode() & 0o7777 != 0o600
        || marker.metadata()?.len() != M2_MARKER_CONTENT.len() as u64
    {
        return Err(invalid());
    }
    let mut content = Vec::new();
    marker.take(64).read_to_end(&mut content)?;
    if content != M2_MARKER_CONTENT {
        return Err(invalid());
    }
    for entry in entries {
        let name = entry.file_name();
        if !matches!(
            name.to_str(),
            Some(
                M2_MARKER
                    | "translations.db"
                    | "translations.db-wal"
                    | "translations.db-shm"
                    | "reader_session_key"
                    | "tenant_key"
                    | "cwa_tenant_key"
                    | "cleanup_token"
                    | "cleanup_token.lock"
            )
        ) {
            return Err(invalid());
        }
        let file = owned_file(&entry.path(), false)?;
        if file.metadata()?.mode() & 0o7777 != 0o600 {
            return Err(invalid());
        }
    }
    Ok(())
}

pub fn initialize_m2_root(root: &Path) -> io::Result<()> {
    validate_m2_root(root)?;
    if fs::read_dir(root)?.next().is_none() {
        let mut marker = create_private_file(&root.join(M2_MARKER), 0o600)?;
        marker.write_all(M2_MARKER_CONTENT)?;
        marker.sync_all()?;
        File::open(root)?.sync_all()?;
    }
    validate_m2_root(root)
}
