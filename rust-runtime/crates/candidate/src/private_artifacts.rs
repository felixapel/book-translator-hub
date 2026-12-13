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

#[cfg(test)]
mod tests {
    use super::*;
    use std::{os::unix::fs::DirBuilderExt, path::PathBuf};

    struct TempRoot(PathBuf);
    impl TempRoot {
        fn new(label: &str) -> Self {
            let parent = fs::canonicalize(std::env::temp_dir()).unwrap();
            let path = parent.join(format!("bth-pa-{label}-{}", uuid::Uuid::new_v4()));
            fs::DirBuilder::new().mode(0o700).create(&path).unwrap();
            fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
            Self(path)
        }
        fn path(&self) -> &Path {
            &self.0
        }
        fn dir(&self, name: &str, mode: u32) -> PathBuf {
            let path = self.0.join(name);
            fs::DirBuilder::new().mode(mode).create(&path).unwrap();
            fs::set_permissions(&path, fs::Permissions::from_mode(mode)).unwrap();
            path
        }
        fn file(&self, dir: &Path, name: &str, mode: u32, content: &[u8]) -> PathBuf {
            let path = dir.join(name);
            fs::write(&path, content).unwrap();
            fs::set_permissions(&path, fs::Permissions::from_mode(mode)).unwrap();
            path
        }
    }
    impl Drop for TempRoot {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
    fn mode_of(path: &Path) -> u32 {
        fs::metadata(path).unwrap().mode() & 0o7777
    }

    #[test]
    fn prepare_root_accepts_private_0700_and_group_2750() {
        let root = TempRoot::new("accept");
        assert_eq!(mode_of(root.path()), 0o700);
        prepare_root(root.path(), false, false).unwrap();
        let group = root.dir("group", 0o2750);
        assert_eq!(mode_of(&group), 0o2750);
        prepare_root(&group, true, false).unwrap();
    }

    #[test]
    fn prepare_root_refuses_symlinked_root() {
        let root = TempRoot::new("symlink");
        let real = root.dir("real", 0o700);
        let link = root.path().join("link");
        std::os::unix::fs::symlink(&real, &link).unwrap();
        let error = prepare_root(&link, false, false).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::PermissionDenied);
    }

    #[test]
    fn prepare_root_refuses_0755_without_harden_and_hardens_with_flag() {
        let root = TempRoot::new("harden");
        let dir = root.dir("loose", 0o755);
        let error = prepare_root(&dir, false, false).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::PermissionDenied);
        assert_eq!(mode_of(&dir), 0o755);
        prepare_root(&dir, false, true).unwrap();
        assert_eq!(mode_of(&dir), 0o700);
    }

    #[test]
    fn prepare_root_group_access_requires_exact_2750_and_never_hardens() {
        let root = TempRoot::new("group-rules");
        let private = root.dir("private", 0o700);
        assert!(prepare_root(&private, true, false).is_err());
        assert!(prepare_root(&private, true, true).is_err());
        assert_eq!(mode_of(&private), 0o700);
        let loose = root.dir("loose", 0o755);
        assert!(prepare_root(&loose, true, true).is_err());
        assert_eq!(mode_of(&loose), 0o755);
    }

    #[test]
    fn owned_file_accepts_owned_0600_and_refuses_symlinks() {
        let root = TempRoot::new("owned");
        let file = root.file(root.path(), "key", 0o600, b"secret");
        let opened = owned_file(&file, false).unwrap();
        assert!(opened.metadata().unwrap().is_file());
        let link = root.path().join("key-link");
        std::os::unix::fs::symlink(&file, &link).unwrap();
        assert!(owned_file(&link, false).is_err());
    }

    #[test]
    fn create_private_file_is_exclusive_and_never_overwrites() {
        let root = TempRoot::new("create");
        let path = root.path().join("fresh");
        let mut created = create_private_file(&path, 0o600).unwrap();
        created.write_all(b"first").unwrap();
        assert_eq!(mode_of(&path), 0o600);
        let error = create_private_file(&path, 0o600).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::AlreadyExists);
        assert_eq!(fs::read(&path).unwrap(), b"first");
        let dangling = root.path().join("dangling");
        std::os::unix::fs::symlink(root.path().join("absent"), &dangling).unwrap();
        assert!(create_private_file(&dangling, 0o600).is_err());
    }

    #[test]
    fn m2_root_refuses_nonempty_unmarked_dir() {
        let root = TempRoot::new("unmarked");
        let dir = root.dir("data", 0o700);
        root.file(&dir, "translations.db", 0o600, b"synthetic");
        assert!(validate_m2_root(&dir).is_err());
        assert!(initialize_m2_root(&dir).is_err());
    }

    #[test]
    fn m2_root_initialize_marks_empty_dir_and_accepts_marked_root() {
        let root = TempRoot::new("marked");
        let dir = root.dir("data", 0o700);
        validate_m2_root(&dir).unwrap();
        initialize_m2_root(&dir).unwrap();
        let marker = dir.join(M2_MARKER);
        assert_eq!(mode_of(&marker), 0o600);
        assert_eq!(fs::read(&marker).unwrap(), M2_MARKER_CONTENT);
        validate_m2_root(&dir).unwrap();
        initialize_m2_root(&dir).unwrap();
    }

    #[test]
    fn m2_root_refuses_stray_entries_and_permissive_files() {
        // Mode refusal (0644 in non-group mode) lives here, not in
        // `owned_file`: `owned_file` is deliberately mode-agnostic so
        // callers such as `secure_files` can open then chmod a file.
        let root = TempRoot::new("strict");
        let dir = root.dir("data", 0o700);
        initialize_m2_root(&dir).unwrap();
        let stray = root.file(&dir, "stray", 0o600, b"x");
        assert!(validate_m2_root(&dir).is_err());
        fs::remove_file(&stray).unwrap();
        validate_m2_root(&dir).unwrap();
        let marker = dir.join(M2_MARKER);
        fs::set_permissions(&marker, fs::Permissions::from_mode(0o644)).unwrap();
        assert!(validate_m2_root(&dir).is_err());
        fs::set_permissions(&marker, fs::Permissions::from_mode(0o600)).unwrap();
        let db = root.file(&dir, "translations.db", 0o644, b"synthetic");
        assert!(validate_m2_root(&dir).is_err());
        fs::set_permissions(&db, fs::Permissions::from_mode(0o600)).unwrap();
        validate_m2_root(&dir).unwrap();
        fs::write(&marker, b"bogus-content!!").unwrap();
        assert!(validate_m2_root(&dir).is_err());
    }
}
