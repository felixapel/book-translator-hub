//! ADR-024 production engine (`BT_RUNTIME_ENGINE=rust`): the reference
//! environment and data layout, and the image commands the Rust entrypoint
//! calls instead of Python. Synthetic credentials and loopback only.
use bth_candidate::config::{CandidateConfig, Environment};
use serde_json::Value;
use std::{
    fs,
    io::{BufRead, BufReader, Read, Write},
    net::{Ipv4Addr, SocketAddr, TcpListener},
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    thread,
    time::{Duration, Instant},
};

const BIN: &str = env!("CARGO_BIN_EXE_bth-candidate");
const ADMIN: &str = env!("CARGO_BIN_EXE_bt-admin");
const NETWORKS: &str = include_str!("../../../../tests/parity/fixtures/reference-m5-networks.json");

struct Scratch(PathBuf);
impl Scratch {
    fn new(mode: u32) -> Self {
        let base = std::env::temp_dir().join(format!(
            "bth-production-{}-{}",
            std::process::id(),
            rand_suffix()
        ));
        fs::create_dir(&base).unwrap();
        fs::set_permissions(&base, fs::Permissions::from_mode(0o700)).unwrap();
        let data = base.join("data");
        fs::create_dir(&data).unwrap();
        fs::set_permissions(&data, fs::Permissions::from_mode(mode)).unwrap();
        Self(base)
    }
    fn data(&self) -> PathBuf {
        self.0.join("data")
    }
    fn names(&self) -> Vec<String> {
        let mut names: Vec<String> = fs::read_dir(self.data())
            .unwrap()
            .map(|e| e.unwrap().file_name().into_string().unwrap())
            .collect();
        names.sort();
        names
    }
}
impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn rand_suffix() -> String {
    let mut bytes = [0u8; 6];
    getrandom::fill(&mut bytes).unwrap();
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn free_port() -> u16 {
    TcpListener::bind((Ipv4Addr::LOCALHOST, 0))
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

fn production_env(data: &Path, port: u16) -> Environment {
    let root = data.to_str().unwrap();
    Environment::from([
        ("BT_RUNTIME_ENGINE".into(), "rust".into()),
        ("BT_API_TOKEN".into(), "synthetic-production-token".into()),
        ("DB_PATH".into(), format!("{root}/translations.db")),
        ("BT_CACHE_DIR".into(), root.into()),
        ("PORT".into(), port.to_string()),
        ("LLM_PROVIDER".into(), "local".into()),
        ("LLM_MODEL".into(), "synthetic-model".into()),
        (
            "BT_LOCAL_URL".into(),
            "http://127.0.0.1:9/v1/chat/completions".into(),
        ),
    ])
}

fn command(program: &str, env: &Environment) -> Command {
    let mut command = Command::new(program);
    command
        .env_clear()
        .envs(env)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    command
}

fn parse(env: &Environment) -> Result<CandidateConfig, String> {
    CandidateConfig::parse(env).map_err(|e| e.to_string())
}

#[test]
fn production_engine_accepts_the_reference_environment() {
    let scratch = Scratch::new(0o700);
    let mut env = production_env(&scratch.data(), 8390);
    let config = parse(&env).unwrap();
    assert!(config.production);
    assert_eq!(config.listen, SocketAddr::from((Ipv4Addr::LOCALHOST, 8390)));
    assert_eq!(config.data_root, scratch.data());
    assert!(config.m2.is_some() && config.m3.is_some());

    env.insert("BT_ROLE".into(), "api".into());
    assert_eq!(
        parse(&env).unwrap().listen,
        SocketAddr::from((Ipv4Addr::UNSPECIFIED, 8390))
    );
    for role in ["all", "hub", "proxy", ""] {
        env.insert("BT_ROLE".into(), role.into());
        assert!(parse(&env).unwrap().listen.ip().is_loopback(), "{role}");
    }
    // The reference grants the operator group 2750 and 0640 files.
    env.insert("BT_CACHE_OPERATOR_GROUP_ACCESS".into(), "TRUE".into());
    assert!(parse(&env).unwrap().operator_group);
    // Every auth mode is available, with its reference validation.
    env.insert("BT_AUTH_MODE".into(), "forwarded".into());
    env.insert("BT_IDENTITY_TRUSTED_PROXIES".into(), "127.0.0.1/32".into());
    env.insert(
        "BT_PUBLIC_ORIGIN".into(),
        "https://books.example.test".into(),
    );
    env.insert(
        "BT_ALLOWED_ORIGINS".into(),
        "https://books.example.test".into(),
    );
    parse(&env).unwrap();
}

#[test]
fn production_engine_refuses_split_or_ambiguous_layouts() {
    let scratch = Scratch::new(0o700);
    let base = production_env(&scratch.data(), 8390);
    let root = scratch.data().to_str().unwrap().to_owned();
    let cases: Vec<(&str, Option<String>)> = vec![
        ("DB_PATH", None),
        ("DB_PATH", Some("translations.db".into())),
        ("DB_PATH", Some(format!("{root}/cache.db"))),
        ("DB_PATH", Some(format!("{root}/../data/translations.db"))),
        ("BT_CACHE_DIR", None),
        ("BT_CACHE_DIR", Some(format!("{root}/other"))),
        ("BT_CANDIDATE_PORT", Some("19090".into())),
        ("BT_CANDIDATE_STORAGE", Some("isolated-m2".into())),
        ("BT_CACHE_OPERATOR_GROUP_ACCESS", Some(" true".into())),
        ("BT_CACHE_HARDEN_EXISTING_DIR", Some("yes\n".into())),
        ("BT_RUNTIME_ENGINE", Some("Rust".into())),
    ];
    for (name, value) in cases {
        let mut env = base.clone();
        match value {
            Some(v) => env.insert(name.into(), v),
            None => env.remove(name),
        };
        assert!(parse(&env).is_err(), "{name}");
    }
    // reader_session keeps its key in the same directory.
    let mut env = base.clone();
    for (name, value) in [
        ("BT_AUTH_MODE", "reader_session"),
        ("BT_READER_TYPE", "cwa"),
        ("BT_READER_AUTH_URL", "http://127.0.0.1:8083/ajax/emailstat"),
        ("BT_READER_VERSION", "4.0.6"),
        (
            "BT_READER_CONNECTOR_ID",
            "00000000-0000-4000-8000-000000000001",
        ),
        ("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8080"),
        ("BT_ALLOWED_ORIGINS", "http://127.0.0.1:8080"),
    ] {
        env.insert(name.into(), value.into());
    }
    env.insert(
        "BT_SESSION_KEY_PATH".into(),
        format!("{root}/reader_session_key"),
    );
    parse(&env).unwrap();
    env.insert(
        "BT_SESSION_KEY_PATH".into(),
        format!("{root}/keys/reader_session_key"),
    );
    assert!(parse(&env).is_err());
    env.remove("BT_SESSION_KEY_PATH");
    assert!(parse(&env).is_err(), "the reference default is /app/data");
}

#[test]
fn isolated_engine_gates_are_unchanged() {
    let scratch = Scratch::new(0o700);
    let mut env = production_env(&scratch.data(), 8390);
    env.insert("BT_RUNTIME_ENGINE".into(), "rust-candidate".into());
    assert!(parse(&env).is_err(), "isolated mode still refuses DB_PATH");
}

fn init_storage(env: &Environment) -> std::process::Output {
    command(BIN, env).arg("init-storage").output().unwrap()
}

#[test]
fn init_storage_creates_the_reference_cache_files() {
    let scratch = Scratch::new(0o700);
    let env = production_env(&scratch.data(), 8390);
    let out = init_storage(&env);
    assert!(out.status.success(), "{out:?}");
    assert!(out.stdout.is_empty());
    let db = fs::metadata(scratch.data().join("translations.db")).unwrap();
    assert_eq!(db.mode() & 0o7777, 0o600);
    assert!(!scratch.names().iter().any(|n| n.contains("marker")));

    // Operator-group roots stay 2750 and share the database 0640.
    let scratch = Scratch::new(0o2750);
    let mut env = production_env(&scratch.data(), 8390);
    env.insert("BT_CACHE_OPERATOR_GROUP_ACCESS".into(), "true".into());
    assert!(init_storage(&env).status.success());
    let db = fs::metadata(scratch.data().join("translations.db")).unwrap();
    assert_eq!(db.mode() & 0o7777, 0o640);
    let root = fs::metadata(scratch.data()).unwrap();
    assert_eq!(root.mode() & 0o7777, 0o2750);

    // BT_CACHE_HARDEN_EXISTING_DIR=true (the image default) repairs 0750.
    let scratch = Scratch::new(0o750);
    let mut env = production_env(&scratch.data(), 8390);
    assert!(!init_storage(&env).status.success(), "no harden: refused");
    assert!(scratch.names().is_empty());
    env.insert("BT_CACHE_HARDEN_EXISTING_DIR".into(), "true".into());
    assert!(init_storage(&env).status.success());
    let root = fs::metadata(scratch.data()).unwrap();
    assert_eq!(root.mode() & 0o7777, 0o700);
}

#[test]
fn init_storage_requires_the_production_engine() {
    let scratch = Scratch::new(0o700);
    let mut env = production_env(&scratch.data(), 8390);
    env.insert("BT_AUTH_MODE".into(), "bogus".into());
    let out = init_storage(&env);
    assert_eq!(out.status.code(), Some(78));
    assert!(scratch.names().is_empty(), "nothing written on bad config");
    let env = Environment::from([("BT_API_TOKEN".into(), "synthetic".into())]);
    assert_eq!(init_storage(&env).status.code(), Some(78));
}

#[test]
fn check_networks_matches_reference_ipaddress() {
    let fixture: Value = serde_json::from_str(NETWORKS).unwrap();
    let cases = fixture["cases"].as_array().unwrap();
    assert!(cases.len() >= 40);
    for case in cases {
        let value = case["value"].as_str().unwrap();
        let out = Command::new(BIN)
            .env_clear()
            .args(["check-networks", value])
            .output()
            .unwrap();
        assert!(out.stdout.is_empty() && out.stderr.is_empty());
        assert_eq!(
            out.status.code(),
            Some(case["status"].as_i64().unwrap() as i32),
            "{value:?}"
        );
    }
}

/// One-shot loopback HTTP server answering every request with `status`.
fn http_server(status: u16, body: &'static str) -> u16 {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
    let port = listener.local_addr().unwrap().port();
    thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            thread::spawn(move || {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut length = 0usize;
                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap_or(0) == 0 {
                        return;
                    }
                    if let Some(v) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                        length = v.trim().parse().unwrap_or(0);
                    }
                    if line == "\r\n" {
                        break;
                    }
                }
                let mut sink = vec![0; length];
                let _ = reader.read_exact(&mut sink);
                let _ = write!(
                    stream,
                    "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
            });
        }
    });
    port
}

fn healthcheck(env: &[(&str, String)]) -> Option<i32> {
    let mut command = Command::new(BIN);
    command.env_clear().arg("healthcheck");
    for (name, value) in env {
        command.env(name, value);
    }
    command.output().unwrap().status.code()
}

#[test]
fn healthcheck_probes_the_role_listener_for_exactly_200() {
    let ok = http_server(200, "{}").to_string();
    let error = http_server(500, "{}").to_string();
    let created = http_server(204, "").to_string();
    let closed = free_port().to_string();
    assert_eq!(healthcheck(&[("PORT", ok.clone())]), Some(0));
    assert_eq!(healthcheck(&[("PORT", error.clone())]), Some(1));
    assert_eq!(healthcheck(&[("PORT", created)]), Some(1));
    assert_eq!(healthcheck(&[("PORT", closed.clone())]), Some(1));
    assert_eq!(healthcheck(&[("PORT", "bogus".into())]), Some(1));
    // The probe reads the raw container environment: API_PORT is ignored.
    assert_eq!(
        healthcheck(&[("PORT", closed.clone()), ("API_PORT", ok.clone())]),
        Some(1)
    );
    // The proxy role probes BT_PROXY_PORT; other roles keep PORT.
    let proxy = [
        ("BT_ROLE", "proxy".to_owned()),
        ("BT_PROXY_PORT", ok.clone()),
        ("PORT", closed.clone()),
    ];
    assert_eq!(healthcheck(&proxy), Some(0));
    let all = [
        ("BT_ROLE", "all".to_owned()),
        ("BT_PROXY_PORT", ok),
        ("PORT", error),
    ];
    assert_eq!(healthcheck(&all), Some(1));
}

fn provider_env(port: u16) -> Vec<(&'static str, String)> {
    vec![
        ("LLM_PROVIDER", "local".into()),
        ("LLM_MODEL", "synthetic-model".into()),
        (
            "BT_LOCAL_URL",
            format!("http://127.0.0.1:{port}/v1/chat/completions"),
        ),
    ]
}

fn probe_providers(program: &str, args: &[&str], env: &[(&str, String)]) -> Option<i32> {
    let mut command = Command::new(program);
    command.env_clear().args(args);
    for (name, value) in env {
        command.env(name, value);
    }
    let out = command.output().unwrap();
    assert!(out.stdout.is_empty(), "{out:?}");
    out.status.code()
}

#[test]
fn provider_probe_reports_backend_health() {
    let ok = http_server(
        200,
        r#"{"choices":[{"message":{"role":"assistant","content":"OK"},"finish_reason":"stop"}]}"#,
    );
    let failing = http_server(500, r#"{"error":"synthetic"}"#);
    for (program, args) in [
        (BIN, &["probe-providers"][..]),
        (ADMIN, &["1", "probe-providers"][..]),
    ] {
        assert_eq!(probe_providers(program, args, &provider_env(ok)), Some(0));
        assert_eq!(
            probe_providers(program, args, &provider_env(failing)),
            Some(3)
        );
        assert_eq!(
            probe_providers(program, args, &provider_env(free_port())),
            Some(3)
        );
        let invalid = [("LLM_PROVIDER", "bogus".to_owned())];
        assert_eq!(probe_providers(program, args, &invalid), Some(1));
    }
}

struct Served(Child);
impl Drop for Served {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn get(port: u16, path: &str, token: Option<&str>) -> Option<u16> {
    let mut stream = std::net::TcpStream::connect((Ipv4Addr::LOCALHOST, port)).ok()?;
    stream.set_read_timeout(Some(Duration::from_secs(5))).ok()?;
    let auth = token
        .map(|t| format!("X-BT-Token: {t}\r\n"))
        .unwrap_or_default();
    write!(
        stream,
        "GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n{auth}Connection: close\r\n\r\n"
    )
    .ok()?;
    let mut response = String::new();
    stream.read_to_string(&mut response).ok()?;
    response.split(' ').nth(1)?.parse().ok()
}

#[test]
fn serve_runs_on_the_reference_port_and_layout_without_a_marker() {
    let scratch = Scratch::new(0o700);
    let port = free_port();
    let mut env = production_env(&scratch.data(), port);
    env.insert("BT_ROLE".into(), "all".into());
    let child = command(BIN, &env).arg("serve").spawn().unwrap();
    let mut served = Served(child);
    let deadline = Instant::now() + Duration::from_secs(20);
    while get(port, "/ping", None) != Some(200) {
        assert!(
            Instant::now() < deadline,
            "production serve never became ready"
        );
        thread::sleep(Duration::from_millis(100));
    }
    assert_eq!(get(port, "/stats", None), Some(401));
    assert_eq!(
        get(port, "/stats", Some("synthetic-production-token")),
        Some(200)
    );
    let pid = rustix::process::Pid::from_raw(served.0.id() as i32).unwrap();
    rustix::process::kill_process(pid, rustix::process::Signal::TERM).unwrap();
    let status = served.0.wait().unwrap();
    assert!(status.success(), "{status:?}");
    for name in scratch.names() {
        assert!(
            [
                "translations.db",
                "translations.db-wal",
                "translations.db-shm"
            ]
            .contains(&name.as_str()),
            "unexpected durable entry {name}"
        );
    }
}

#[test]
fn serve_timeout_is_whole_seconds_from_the_entrypoint_only() {
    let scratch = Scratch::new(0o700);
    let env = production_env(&scratch.data(), free_port());
    for value in ["119", "", "120.5", "+130", "1000000", "abc"] {
        let out = command(BIN, &env)
            .args(["serve", "--timeout", value])
            .output()
            .unwrap();
        assert_eq!(out.status.code(), Some(78), "{value:?}");
    }
    assert!(scratch.names().is_empty());
}
