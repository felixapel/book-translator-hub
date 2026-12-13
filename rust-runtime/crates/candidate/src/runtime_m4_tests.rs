//! M4 ledger rows for the durable authentication keys the worker loads after
//! the configuration validated (test_auth.py::CWASessionStableTenantTests::
//! {test_invalid_configuration_writes_no_tenant_key,
//! test_unwritable_data_directory_fails_closed_without_a_tenant_key}).
//!
//! Candidate adaptation: the reference writes `cwa_tenant_key` beside
//! `DB_PATH` while building the authenticator and reports "CWA tenant key is
//! unavailable" as a configuration error; the candidate owns one private
//! data root, parses the whole configuration first (no filesystem writes) and
//! creates keys only when the worker starts, failing the worker closed.
use super::*;
use crate::config::Environment;
use std::{
    fs,
    os::unix::fs::{DirBuilderExt, MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
};

struct Root(PathBuf);
impl Root {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("bth-m4-runtime-{}", uuid::Uuid::new_v4()));
        fs::DirBuilder::new().mode(0o700).create(&path).unwrap();
        Self(path)
    }
    fn names(&self) -> Vec<String> {
        let mut names: Vec<String> = fs::read_dir(&self.0)
            .unwrap()
            .map(|e| e.unwrap().file_name().into_string().unwrap())
            .collect();
        names.sort();
        names
    }
    fn environment(&self, extra: &[(&str, &str)]) -> Environment {
        let root = self.0.to_str().unwrap();
        let mut pairs = vec![
            ("BT_RUNTIME_ENGINE", "rust-candidate"),
            ("BT_CANDIDATE_AUTH", "isolated-m4"),
            ("BT_CANDIDATE_STORAGE", "isolated-m2"),
            ("BT_CANDIDATE_PORT", "19391"),
            ("BT_CANDIDATE_DATA_ROOT", root),
        ];
        pairs.extend_from_slice(extra);
        pairs
            .into_iter()
            .map(|(k, v)| (k.to_owned(), v.to_owned()))
            .collect()
    }
}
impl Drop for Root {
    fn drop(&mut self) {
        let _ = fs::set_permissions(&self.0, fs::Permissions::from_mode(0o700));
        let _ = fs::remove_dir_all(&self.0);
    }
}

const CWA: [(&str, &str); 3] = [
    ("BT_AUTH_MODE", "cwa_session"),
    ("BT_CWA_AUTH_URL", "http://calibre-web:8083/ajax/emailstat"),
    ("BT_PUBLIC_ORIGIN", "https://books.example.test"),
];

fn mode_of(root: &Path, name: &str) -> (u64, u32, u64) {
    let meta = fs::metadata(root.join(name)).unwrap();
    (meta.len(), meta.mode() & 0o7777, meta.nlink())
}

/// test_invalid_configuration_writes_no_tenant_key: every rejected
/// configuration leaves the data root exactly as it was found, and even a
/// valid one writes nothing until the worker asks for its keys.
#[test]
fn invalid_configuration_writes_no_tenant_key() {
    let invalid: [&[(&str, &str)]; 6] = [
        &[("BT_CWA_AUTH_URL", "http://calibre-web:8083/ping")],
        &[(
            "BT_CWA_AUTH_URL",
            "http://calibre-web:8083/ajax/emailstat?x=1",
        )],
        &[("BT_CWA_AUTH_TIMEOUT_SECONDS", "0")],
        &[("BT_CWA_AUTH_COOKIE_NAMES", "bad name!")],
        &[("BT_API_TOKEN", "unsafe token")],
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test/path")],
    ];
    for overrides in invalid {
        let root = Root::new();
        let mut pairs = CWA.to_vec();
        pairs.extend_from_slice(overrides);
        assert!(
            CandidateConfig::parse(&root.environment(&pairs)).is_err(),
            "{overrides:?}"
        );
        assert!(root.names().is_empty(), "{overrides:?}: {:?}", root.names());
    }
    let root = Root::new();
    let config = CandidateConfig::parse(&root.environment(&CWA)).unwrap();
    assert!(root.names().is_empty(), "parsing is read-only");
    let keys = load_auth_keys(&config).unwrap();
    assert_eq!(root.names(), vec!["cwa_tenant_key".to_owned()]);
    assert_eq!(mode_of(&root.0, "cwa_tenant_key"), (32, 0o600, 1));
    assert!(keys.cwa_tenant.is_some() && keys.reader.is_none());
    // The same key every start.
    assert_eq!(load_auth_keys(&config).unwrap().cwa_tenant, keys.cwa_tenant);
}

/// test_unwritable_data_directory_fails_closed_without_a_tenant_key: a data
/// root that cannot hold the key fails the worker's key load and leaves no
/// key (and, in the same position, an unsafe existing key is refused rather
/// than replaced).
#[test]
fn an_unwritable_data_root_fails_closed_without_a_tenant_key() {
    if geteuid().is_root() {
        return; // permissions do not bind root; the candidate refuses root anyway
    }
    let root = Root::new();
    let config = CandidateConfig::parse(&root.environment(&CWA)).unwrap();
    fs::set_permissions(&root.0, fs::Permissions::from_mode(0o500)).unwrap();
    assert!(load_auth_keys(&config).is_err());
    fs::set_permissions(&root.0, fs::Permissions::from_mode(0o700)).unwrap();
    assert!(root.names().is_empty());

    // A key file with loose permissions or the wrong size is never trusted.
    for (content, mode) in [
        (vec![7u8; 32], 0o644),
        (vec![7u8; 31], 0o600),
        (Vec::new(), 0o600),
    ] {
        let key = root.0.join("cwa_tenant_key");
        fs::write(&key, &content).unwrap();
        fs::set_permissions(&key, fs::Permissions::from_mode(mode)).unwrap();
        assert!(
            load_auth_keys(&config).is_err(),
            "{mode:o} {}",
            content.len()
        );
        assert_eq!(
            fs::read(&key).unwrap(),
            content,
            "an unsafe key is not replaced"
        );
        fs::remove_file(&key).unwrap();
    }
    // Nothing was invented along the way.
    assert!(root.names().is_empty());
}

/// Which keys each mode creates (documented adaptation: reader keys are
/// created after validation, not before): the other modes create none.
#[test]
fn only_the_modes_that_need_keys_create_them() {
    let reader = [
        ("BT_AUTH_MODE", "reader_session"),
        ("BT_READER_TYPE", "cwa"),
        (
            "BT_READER_AUTH_URL",
            "http://calibre-web:8083/ajax/emailstat",
        ),
        ("BT_READER_VERSION", "4.0.6"),
        (
            "BT_READER_CONNECTOR_ID",
            "01234567-89ab-4cde-8123-0123456789ab",
        ),
        ("BT_PUBLIC_ORIGIN", "https://books.example.test"),
    ];
    type KeyCase<'a> = (&'a [(&'a str, &'a str)], &'a [&'a str]);
    let cases: [KeyCase; 5] = [
        (&reader, &["reader_session_key", "tenant_key"]),
        (&CWA, &["cwa_tenant_key"]),
        (&[("BT_API_TOKEN", "synthetic-token")], &[]),
        (
            &[
                ("BT_AUTH_MODE", "disabled"),
                ("BT_ALLOW_INSECURE_AUTH", "true"),
            ],
            &[],
        ),
        (
            &[
                ("BT_AUTH_MODE", "forwarded"),
                ("BT_IDENTITY_TRUSTED_PROXIES", "127.0.0.1"),
                ("BT_PUBLIC_ORIGIN", "https://books.example.test"),
            ],
            &[],
        ),
    ];
    for (pairs, expected) in cases {
        let root = Root::new();
        let config = CandidateConfig::parse(&root.environment(pairs)).unwrap();
        load_auth_keys(&config).unwrap();
        let mut expected: Vec<String> = expected.iter().map(|n| (*n).to_owned()).collect();
        expected.sort();
        assert_eq!(root.names(), expected, "{pairs:?}");
        for name in &expected {
            assert_eq!(mode_of(&root.0, name), (32, 0o600, 1), "{name}");
        }
    }
}

/// Boot-failure crash path through the real `serve` supervisor: with the
/// listen port already bound the worker exits before READY, so `serve` must
/// exit 78, emit the `worker_exit` diag line on stderr only, and keep stdout
/// free of diag lines (and of `candidate-ready`). The `validate-config`
/// path never enters the supervisor and must stay silent on both streams.
#[test]
fn boot_failure_logs_worker_exit_to_stderr_only() {
    if geteuid().is_root() {
        return; // permissions do not bind root; the candidate refuses root anyway
    }
    let root = Root::new();
    let blocker = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let port = blocker.local_addr().unwrap().port().to_string();
    let env = root.environment(&[
        ("BT_CANDIDATE_PORT", port.as_str()),
        ("BT_API_TOKEN", "synthetic-token"),
    ]);
    let bin = candidate_bin();
    let run = |args: &[&str]| {
        std::process::Command::new(&bin)
            .args(args)
            .env_clear()
            .envs(&env)
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .output()
            .unwrap()
    };

    let output = run(&["serve"]);
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(output.status.code(), Some(78), "{stdout}\n{stderr}");
    assert!(!stdout.contains("event=worker_exit"), "{stdout}");
    assert!(!stdout.contains("event=child_exit"), "{stdout}");
    assert!(!stdout.contains("candidate-ready"), "{stdout}");
    assert!(
        stderr.contains("event=worker_exit reason=boot_failed code=78 signal=none"),
        "{stderr}"
    );

    let output = run(&["validate-config"]);
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "{stdout}\n{stderr}");
    assert!(!stdout.contains("event=worker_exit"), "{stdout}");
    assert!(!stderr.contains("event=worker_exit"), "{stderr}");
}

/// The `bth-candidate` binary built beside this test binary (`deps/..`).
fn candidate_bin() -> PathBuf {
    if let Some(path) = option_env!("CARGO_BIN_EXE_bth-candidate") {
        return PathBuf::from(path);
    }
    let bin = std::env::current_exe()
        .unwrap()
        .parent()
        .and_then(|deps| deps.parent())
        .map(|profile| profile.join("bth-candidate"))
        .expect("test binary layout");
    assert!(bin.is_file(), "candidate binary missing at {bin:?}");
    bin
}
