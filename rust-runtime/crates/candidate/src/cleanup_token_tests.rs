//! M4 ledger rows for `tests/python/test_cleanup_token.py` (frozen reference
//! ddcaa33): the persisted operator credential behind `/cache/cleanup` and
//! `/health/deep`. HTTP-level rows (non-object and malformed bodies, the
//! 503 envelope, wrong/absent token) are in `http_m4_tests`.
//!
//! Candidate adaptations: the credential lives in the candidate data root;
//! the isolated engine keeps files 0600 only, while the production engine
//! applies the reference operator-group 0640 (`operator_group`, covered in
//! `tests/production_contract.rs`); and tests that the
//! reference drives with `server.*` monkeypatches use separate
//! `CleanupCredential` values and real child processes instead.
use super::*;
use std::{
    os::unix::fs::{DirBuilderExt, symlink},
    process::{Command, Stdio},
    sync::{Arc, Barrier},
    time::{Duration, Instant},
};

struct Root(PathBuf);
impl Root {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("bth-m4-cleanup-{}", uuid::Uuid::new_v4()));
        fs::DirBuilder::new().mode(0o700).create(&path).unwrap();
        Self(path)
    }
    fn token_path(&self) -> PathBuf {
        self.0.join(NAME)
    }
    fn credential(&self) -> CleanupCredential {
        CleanupCredential::new(None, Some(self.0.clone()))
    }
    fn mode(&self, name: &str) -> u32 {
        fs::metadata(self.0.join(name)).unwrap().mode() & 0o7777
    }
    fn names(&self) -> Vec<String> {
        let mut names: Vec<String> = fs::read_dir(&self.0)
            .unwrap()
            .map(|e| e.unwrap().file_name().into_string().unwrap())
            .collect();
        names.sort();
        names
    }
}
impl Drop for Root {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn urlsafe(token: &str) -> bool {
    // `secrets.token_urlsafe(32)`: 32 random bytes, unpadded URL-safe base64.
    token.len() == 43
        && token
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}

/// test_cleanup_token.py::CleanupTokenTests::test_concurrent_first_use_creates_one_consistent_secret.
/// Twelve callers release together: once on one shared credential (the
/// reference's threads) and once as independent credentials over one root
/// (the reference's processes, serialized only by the file lock). All get the
/// same secret, the file holds exactly it (no newline), at mode 0600, and no
/// temporary file survives.
#[test]
fn concurrent_first_use_creates_one_consistent_secret() {
    for shared in [true, false] {
        let root = Root::new();
        let workers = 12;
        let start = Arc::new(Barrier::new(workers + 1));
        let common = Arc::new(root.credential());
        let handles: Vec<_> = (0..workers)
            .map(|_| {
                let (start, common) = (start.clone(), common.clone());
                let own = root.credential();
                std::thread::spawn(move || {
                    start.wait();
                    if shared { common.get() } else { own.get() }
                })
            })
            .collect();
        start.wait();
        let results: Vec<String> = handles
            .into_iter()
            .map(|h| h.join().unwrap().unwrap())
            .collect();
        assert!(
            results.windows(2).all(|pair| pair[0] == pair[1]),
            "{shared}"
        );
        assert!(urlsafe(&results[0]), "{shared}");
        assert_eq!(fs::read_to_string(root.token_path()).unwrap(), results[0]);
        assert_eq!(root.mode(NAME), 0o600);
        assert_eq!(root.mode(LOCK), 0o600);
        assert_eq!(root.names(), vec![NAME.to_owned(), LOCK.to_owned()]);
    }
}

/// test_cleanup_token.py::CleanupTokenTests::test_existing_token_permissions_are_repaired
/// (and, for the isolated engine, the operator-group row's "0600 only"
/// adaptation: even a 0640 file is forced back to 0600). Surrounding whitespace is
/// stripped, an empty or whitespace-only file is replaced by a fresh secret.
#[test]
fn existing_token_permissions_are_repaired_and_the_value_is_stripped() {
    for (content, mode, expected) in [
        ("persisted-token", 0o644, "persisted-token"),
        ("persisted-token", 0o640, "persisted-token"),
        ("  padded-token \n\t", 0o666, "padded-token"),
        // The 4096-character limit counts characters, not bytes.
        (&"\u{e9}".repeat(4096), 0o600, &*"\u{e9}".repeat(4096)),
    ] {
        let root = Root::new();
        fs::write(root.token_path(), content).unwrap();
        fs::set_permissions(root.token_path(), fs::Permissions::from_mode(mode)).unwrap();
        assert_eq!(root.credential().get().unwrap(), expected);
        assert_eq!(root.mode(NAME), 0o600, "{mode:o}");
        assert_eq!(fs::read_to_string(root.token_path()).unwrap(), content);
    }
    for blank in ["", " \n\t "] {
        let root = Root::new();
        fs::write(root.token_path(), blank).unwrap();
        let token = root.credential().get().unwrap();
        assert!(urlsafe(&token));
        assert_eq!(fs::read_to_string(root.token_path()).unwrap(), token);
        assert_eq!(root.mode(NAME), 0o600);
    }
}

/// test_cleanup_token.py::CleanupTokenTests::test_persistence_failure_is_fail_closed_and_stable
/// (credential half) and the cases the reference reports as
/// `CleanupCredentialUnavailable`: nothing is invented in memory, nothing is
/// cached after a failure, and the endpoint recovers once the volume does.
#[test]
fn persistence_failure_is_fail_closed_and_never_cached() {
    let root = Root::new();
    let gone = root.0.join("missing-data-dir");
    let credential = CleanupCredential::new(None, Some(gone.clone()));
    assert_eq!(credential.get(), Err(CredentialUnavailable));
    assert_eq!(credential.get(), Err(CredentialUnavailable));
    assert!(credential.cached.lock().unwrap().is_none());
    // No data root at all is the same failure.
    assert_eq!(
        CleanupCredential::new(None, None).get(),
        Err(CredentialUnavailable)
    );
    // The same credential value recovers when the directory appears.
    fs::DirBuilder::new().mode(0o700).create(&gone).unwrap();
    let token = credential.get().unwrap();
    assert!(urlsafe(&token));
    assert_eq!(credential.get().unwrap(), token, "cached after success");
    // A read-only volume fails closed too (no token file is invented). Root
    // bypasses directory permissions, so CI's root job cannot simulate it.
    if rustix::process::geteuid().is_root() {
        return;
    }
    let readonly = Root::new();
    fs::set_permissions(&readonly.0, fs::Permissions::from_mode(0o500)).unwrap();
    assert_eq!(readonly.credential().get(), Err(CredentialUnavailable));
    fs::set_permissions(&readonly.0, fs::Permissions::from_mode(0o700)).unwrap();
    assert!(!readonly.token_path().exists());
}

/// test_cleanup_token.py::CleanupTokenTests::test_non_regular_token_path_fails_closed_without_blocking
/// plus the symlink, lock-path, oversized and non-UTF-8 failures of
/// `_read_cleanup_token_file` / `_persist_cleanup_token`. Every case must
/// answer within a second (a FIFO opened blocking would hang forever).
#[test]
fn non_regular_oversized_or_unreadable_token_paths_fail_closed_without_blocking() {
    fn unavailable(root: &Root) {
        let credential = root.credential();
        let (sender, receiver) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let _ = sender.send(credential.get());
        });
        let answer = receiver
            .recv_timeout(Duration::from_secs(1))
            .expect("the credential read blocked");
        assert_eq!(answer, Err(CredentialUnavailable));
    }
    let fifo = |path: &Path| {
        rustix::fs::mknodat(
            rustix::fs::CWD,
            path,
            rustix::fs::FileType::Fifo,
            rustix::fs::Mode::from_raw_mode(0o600),
            0,
        )
        .unwrap();
    };

    let root = Root::new();
    fifo(&root.token_path());
    unavailable(&root);

    let root = Root::new();
    fifo(&root.0.join(LOCK));
    unavailable(&root);

    let root = Root::new();
    fs::write(root.0.join("elsewhere"), "planted-token").unwrap();
    symlink(root.0.join("elsewhere"), root.token_path()).unwrap();
    unavailable(&root);
    assert_eq!(
        fs::read_to_string(root.0.join("elsewhere")).unwrap(),
        "planted-token"
    );

    let root = Root::new();
    fs::write(root.0.join("elsewhere"), "").unwrap();
    symlink(root.0.join("elsewhere"), root.0.join(LOCK)).unwrap();
    unavailable(&root);

    let root = Root::new();
    fs::create_dir(root.token_path()).unwrap();
    unavailable(&root);

    let root = Root::new();
    fs::write(root.token_path(), "x".repeat(4097)).unwrap();
    unavailable(&root);
    // 4096 characters is the largest accepted token.
    fs::write(root.token_path(), "x".repeat(4096)).unwrap();
    assert_eq!(root.credential().get().unwrap(), "x".repeat(4096));

    let root = Root::new();
    fs::write(root.token_path(), [0xffu8, 0xfe, b'a']).unwrap();
    unavailable(&root);
}

/// `BT_API_TOKEN` is the credential whenever it is configured: the data
/// root is never consulted or written (reference `_get_cleanup_token`; the
/// matching row is test_error_privacy.py::test_deep_health_accepts_configured_api_token_without_cleanup_file).
#[test]
fn a_configured_api_token_is_the_credential_and_touches_no_file() {
    let root = Root::new();
    let credential =
        CleanupCredential::new(Some("configured-api-token".into()), Some(root.0.clone()));
    assert_eq!(credential.get().unwrap(), "configured-api-token");
    assert!(root.names().is_empty());
}

const CHILD_ROOT: &str = "BTH_M4_CLEANUP_CHILD_ROOT";
const CHILD_START: &str = "BTH_M4_CLEANUP_CHILD_START";

/// Child half of `concurrent_processes_...`: a no-op unless launched by it.
#[test]
fn child_process_entry() {
    let (Ok(root), Ok(start)) = (std::env::var(CHILD_ROOT), std::env::var(CHILD_START)) else {
        return;
    };
    let deadline = Instant::now() + Duration::from_secs(20);
    while !Path::new(&start).exists() {
        assert!(Instant::now() < deadline, "start signal never arrived");
        std::thread::sleep(Duration::from_millis(1));
    }
    let token = CleanupCredential::new(None, Some(root.into()))
        .get()
        .expect("credential available");
    println!("CLEANUP_TOKEN={token}");
}

/// test_cleanup_token.py::CleanupTokenTests::test_concurrent_processes_share_the_same_persisted_secret
/// with real processes (this test binary re-launched as eight children that
/// start together), and test_translation.py "token hygiene: token value not
/// logged": the reference proves the latter by source grep; here the actual
/// stderr of every process is searched. Exactly the one process that created
/// the secret logs the warning, and no process logs any of the secret.
#[test]
fn concurrent_processes_share_one_secret_and_never_log_it() {
    let root = Root::new();
    // The start signal lives outside the data root, which must stay exactly
    // the credential and its lock.
    let start = std::env::temp_dir().join(format!("bth-m4-cleanup-start-{}", uuid::Uuid::new_v4()));
    let exe = std::env::current_exe().unwrap();
    let children: Vec<_> = (0..8)
        .map(|_| {
            Command::new(&exe)
                .args([
                    "cleanup_token::tests::child_process_entry",
                    "--exact",
                    "--nocapture",
                    "--test-threads=1",
                ])
                .env(CHILD_ROOT, &root.0)
                .env(CHILD_START, &start)
                .stdout(Stdio::piped())
                .stderr(Stdio::piped())
                .spawn()
                .unwrap()
        })
        .collect();
    fs::write(&start, "go").unwrap();
    let outputs: Vec<_> = children
        .into_iter()
        .map(|child| child.wait_with_output().unwrap())
        .collect();
    let _ = fs::remove_file(&start);
    let mut tokens = Vec::new();
    let mut warnings = 0;
    for output in &outputs {
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(output.status.success(), "{stdout}\n{stderr}");
        let token = stdout
            .lines()
            .find_map(|line| line.split("CLEANUP_TOKEN=").nth(1))
            .unwrap_or_else(|| panic!("no token reported:\n{stdout}\n{stderr}"))
            .trim()
            .to_owned();
        warnings += stderr
            .matches("Auto-generated a /cache/cleanup token")
            .count();
        tokens.push((token, stderr.into_owned()));
    }
    let first = tokens[0].0.clone();
    assert!(urlsafe(&first));
    for (token, stderr) in &tokens {
        assert_eq!(*token, first);
        assert!(!stderr.contains(&first), "the credential reached a log");
        assert!(
            !stderr.contains(&first[..8]),
            "a credential prefix reached a log"
        );
    }
    assert_eq!(warnings, 1, "only the creating process warns");
    assert_eq!(fs::read_to_string(root.token_path()).unwrap(), first);
    assert_eq!(root.mode(NAME), 0o600);
    assert_eq!(root.names(), vec![NAME.to_owned(), LOCK.to_owned()]);
}
