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

#[path = "support/unprivileged.rs"]
mod unprivileged;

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
        unprivileged::own(&base);
        let data = base.join("data");
        fs::create_dir(&data).unwrap();
        unprivileged::own(&data);
        // After the chown, which clears the setgid bit.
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
    let mut command = unprivileged::command(program);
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
fn init_storage_reads_only_the_cache_settings() {
    // Like `init_db()`, a non-cache error is left for `serve` to report by
    // name; a cache or layout error fails here with nothing written.
    let scratch = Scratch::new(0o700);
    let mut env = production_env(&scratch.data(), 8390);
    env.insert("BT_AUTH_MODE".into(), "bogus".into());
    env.insert("BT_RATE_LIMIT_PER_MINUTE".into(), "200000".into());
    assert!(init_storage(&env).status.success());
    let out = command(BIN, &env).arg("serve").output().unwrap();
    assert_eq!(out.status.code(), Some(78));
    assert!(String::from_utf8_lossy(&out.stderr).contains("BT_AUTH_MODE"));

    let scratch = Scratch::new(0o700);
    for (name, value) in [
        ("BT_CACHE_TTL_DAYS", "0"),
        ("BT_CACHE_OPERATOR_GROUP_ACCESS", " true"),
        ("BT_CACHE_DIR", "/elsewhere"),
    ] {
        let mut env = production_env(&scratch.data(), 8390);
        env.insert(name.into(), value.into());
        let out = init_storage(&env);
        assert_eq!(out.status.code(), Some(78), "{name}");
        assert!(
            String::from_utf8_lossy(&out.stderr).contains(if name == "BT_CACHE_DIR" {
                "one data directory"
            } else {
                name
            })
        );
    }
    assert!(
        scratch.names().is_empty(),
        "nothing written on bad cache config"
    );
    // Reference `cache.py` parses these with bare `int()` and no upper
    // bound (probed from Python 3.11.15 at ddcaa33): values past the
    // candidate's former caps initialize normally.
    for (name, value) in [
        ("BT_CACHE_TTL_DAYS", "5000"),
        ("BT_CACHE_MAX_ENTRIES", "2000000"),
        ("BT_CACHE_MAX_ENTRIES", "9223372036854775807"),
        ("BT_CACHE_HIT_FLUSH_THRESHOLD", "100001"),
    ] {
        let scratch = Scratch::new(0o700);
        let mut env = production_env(&scratch.data(), 8390);
        env.insert(name.into(), value.into());
        assert!(init_storage(&env).status.success(), "{name}={value}");
        assert!(scratch.data().join("translations.db").exists(), "{name}");
    }
    // Values Python accepts at parse but rejects in `init_db()` fail here,
    // at store open: a TTL whose cutoff precedes year 1 and a cap above
    // `i64::MAX` (SQLite OFFSET binding). Recorded from the reference
    // interpreter (`OverflowError` from `_delete_expired` / `_enforce_cap`).
    for (name, value) in [
        ("BT_CACHE_TTL_DAYS", "999999999"),
        ("BT_CACHE_TTL_DAYS", "9223372036854775807"),
        ("BT_CACHE_MAX_ENTRIES", "9223372036854775808"),
    ] {
        let scratch = Scratch::new(0o700);
        let mut env = production_env(&scratch.data(), 8390);
        env.insert(name.into(), value.into());
        let out = init_storage(&env);
        assert_eq!(out.status.code(), Some(78), "{name}={value}");
        assert!(
            String::from_utf8_lossy(&out.stderr).contains("cache database initialization failed")
        );
        assert!(scratch.names().is_empty(), "{name}={value}");
    }
    let env = Environment::from([("BT_API_TOKEN".into(), "synthetic".into())]);
    assert_eq!(init_storage(&env).status.code(), Some(78));
    let mut env = production_env(&scratch.data(), 8390);
    env.insert("BT_RUNTIME_ENGINE".into(), "rust-candidate".into());
    assert_eq!(init_storage(&env).status.code(), Some(78));
    assert!(scratch.names().is_empty());
    let mut env = production_env(&scratch.data(), 8390);
    env.insert("BT_CANDIDATE_STORAGE".into(), "isolated-m2".into());
    assert_eq!(init_storage(&env).status.code(), Some(78));
    assert!(scratch.names().is_empty());
}

#[test]
fn check_networks_matches_reference_ipaddress() {
    let fixture: Value = serde_json::from_str(NETWORKS).unwrap();
    let cases = fixture["cases"].as_array().unwrap();
    assert!(cases.len() >= 40);
    for case in cases {
        let value = case["value"].as_str().unwrap();
        let out = unprivileged::command(BIN)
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
    let mut command = unprivileged::command(BIN);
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
    let mut command = unprivileged::command(program);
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
fn entrypoint_watchdog_accepts_the_same_deadline_literals_as_the_runtime() {
    for (raw, expected) in [
        ("600.5", "631"),
        ("6e2", "630"),
        ("0600", "630"),
        ("6_00", "630"),
    ] {
        let env = Environment::from([("BT_REQUEST_DEADLINE_SECONDS".into(), raw.into())]);
        let out = command(BIN, &env).arg("worker-timeout").output().unwrap();
        assert!(out.status.success());
        assert_eq!(String::from_utf8(out.stdout).unwrap().trim(), expected);
    }
}

#[test]
fn term_drains_an_admitted_stream_and_restart_reads_its_committed_result() {
    let scratch = Scratch::new(0o700);
    let provider = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
    let port = free_port();
    let mut env = production_env(&scratch.data(), port);
    env.insert(
        "BT_LOCAL_URL".into(),
        format!(
            "http://{}/v1/chat/completions",
            provider.local_addr().unwrap()
        ),
    );
    let mut served = Served(command(BIN, &env).arg("serve").spawn().unwrap());
    wait_ready(port);
    let limit = Duration::from_secs(8);
    let api = (Ipv4Addr::LOCALHOST, port);
    let request = || {
        let mut client = std::net::TcpStream::connect(api).unwrap();
        client.set_read_timeout(Some(limit)).unwrap();
        let body = r#"{"text":"shutdown fixture"}"#;
        write!(client, "POST /translate/stream HTTP/1.1\r\nHost: localhost\r\nX-BT-Token: synthetic-production-token\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).unwrap();
        BufReader::new(client)
    };
    let mut client = request();
    provider.set_nonblocking(true).unwrap();
    let end = Instant::now() + limit;
    let mut upstream = loop {
        if let Ok((stream, _)) = provider.accept() {
            break stream;
        }
        assert!(Instant::now() < end, "provider never received work");
        thread::sleep(Duration::from_millis(10));
    };
    upstream.set_read_timeout(Some(limit)).unwrap();
    let mut reader = BufReader::new(upstream.try_clone().unwrap());
    let mut length = 0usize;
    loop {
        let mut line = String::new();
        assert_ne!(reader.read_line(&mut line).unwrap(), 0);
        if let Some(raw) = line.to_ascii_lowercase().strip_prefix("content-length:") {
            length = raw.trim().parse().unwrap();
        }
        if line == "\r\n" {
            break;
        }
    }
    reader.read_exact(&mut vec![0; length]).unwrap();
    drop(reader);
    upstream.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\ndata: {\"choices\":[{\"delta\":{\"content\":\"uno\"}}]}\n\n").unwrap();
    let mut response = String::new();
    while !response.contains("uno") {
        assert_ne!(client.read_line(&mut response).unwrap(), 0, "{response}");
    }
    let pid = rustix::process::Pid::from_raw(served.0.id() as i32).unwrap();
    rustix::process::kill_process(pid, rustix::process::Signal::TERM).unwrap();
    // Do not finish the provider response until the worker has disabled admission.
    let end = Instant::now() + limit;
    while std::net::TcpStream::connect(api).is_ok() {
        assert!(Instant::now() < end, "worker did not stop admission");
        thread::sleep(Duration::from_millis(10));
    }
    upstream
        .write_all(
            b"data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n",
        )
        .unwrap();
    drop(upstream);
    drop(provider);
    client.read_to_string(&mut response).unwrap();
    assert!(response.contains("event: done"), "{response}");
    let end = Instant::now() + limit;
    while served.0.try_wait().unwrap().is_none() {
        assert!(Instant::now() < end, "supervisor failed to close");
        thread::sleep(Duration::from_millis(10));
    }
    assert!(served.0.wait().unwrap().success());
    let db = rusqlite::Connection::open_with_flags(
        scratch.data().join("translations.db"),
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )
    .unwrap();
    assert_eq!(
        db.query_row("PRAGMA integrity_check", [], |row| row.get::<_, String>(0))
            .unwrap(),
        "ok"
    );
    drop(db);
    let restarted = Served(command(BIN, &env).arg("serve").spawn().unwrap());
    wait_ready(port);
    let mut cached = String::new();
    request().read_to_string(&mut cached).unwrap();
    let terminal = cached
        .lines()
        .filter_map(|line| line.strip_prefix("data: "))
        .map(|payload| serde_json::from_str::<Value>(payload).unwrap())
        .find(|data| data.get("translated").is_some())
        .expect("cached terminal event");
    assert_eq!(terminal["cached"], true);
    assert_eq!(terminal["translated"], "uno");
    stop(restarted);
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

fn wait_ready(port: u16) {
    let deadline = Instant::now() + Duration::from_secs(20);
    while get(port, "/ping", None) != Some(200) {
        assert!(
            Instant::now() < deadline,
            "production serve never became ready"
        );
        thread::sleep(Duration::from_millis(100));
    }
}

fn stop(mut served: Served) {
    let pid = rustix::process::Pid::from_raw(served.0.id() as i32).unwrap();
    rustix::process::kill_process(pid, rustix::process::Signal::TERM).unwrap();
    assert!(served.0.wait().unwrap().success());
}

fn get_as(port: u16, path: &str, headers: &str) -> Option<u16> {
    let mut stream = std::net::TcpStream::connect((Ipv4Addr::LOCALHOST, port)).ok()?;
    stream.set_read_timeout(Some(Duration::from_secs(5))).ok()?;
    write!(
        stream,
        "GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n{headers}Connection: close\r\n\r\n"
    )
    .ok()?;
    let mut response = String::new();
    stream.read_to_string(&mut response).ok()?;
    response.split(' ').nth(1)?.parse().ok()
}

/// Serve once in `mode` (cwa_session creates the CWA tenant key; forwarded
/// from a trusted loopback edge reaches the operator credential, which
/// creates the cleanup token) and return the data directory's file modes.
fn served_modes(group: bool, mode: &str) -> Vec<(String, u32)> {
    let scratch = Scratch::new(if group { 0o2750 } else { 0o700 });
    let port = free_port();
    let mut env = production_env(&scratch.data(), port);
    env.remove("BT_API_TOKEN");
    for (name, value) in [
        ("BT_AUTH_MODE", mode),
        ("BT_CWA_AUTH_URL", "http://127.0.0.1:9/ajax/emailstat"),
        ("BT_IDENTITY_TRUSTED_PROXIES", "127.0.0.1/32"),
        ("BT_PUBLIC_ORIGIN", "https://books.example.test"),
        ("BT_ALLOWED_ORIGINS", "https://books.example.test"),
    ] {
        env.insert(name.into(), value.into());
    }
    if group {
        env.insert("BT_CACHE_OPERATOR_GROUP_ACCESS".into(), "true".into());
    }
    let served = Served(command(BIN, &env).arg("serve").spawn().unwrap());
    wait_ready(port);
    if mode == "forwarded" {
        let status = get_as(
            port,
            "/health/deep",
            "X-BT-Subject: synthetic-user\r\nX-BT-Token: wrong\r\n",
        );
        assert_eq!(status, Some(401), "operator credential checked");
    }
    stop(served);
    assert_eq!(
        fs::metadata(scratch.data()).unwrap().mode() & 0o7777,
        if group { 0o2750 } else { 0o700 }
    );
    scratch
        .names()
        .into_iter()
        .map(|name| {
            let mode = fs::metadata(scratch.data().join(&name)).unwrap().mode() & 0o7777;
            (name, mode)
        })
        .collect()
}

/// The operator-group modes reach exactly the files the reference widens:
/// the cache, the CWA tenant key and the cleanup token with its lock.
#[test]
fn operator_group_access_widens_exactly_the_reference_files() {
    let shared = |group: bool| if group { 0o640 } else { 0o600 };
    for group in [true, false] {
        let cwa = served_modes(group, "cwa_session");
        let names: Vec<&str> = cwa.iter().map(|(n, _)| n.as_str()).collect();
        assert!(names.contains(&"cwa_tenant_key"), "{cwa:?}");
        let forwarded = served_modes(group, "forwarded");
        let names: Vec<&str> = forwarded.iter().map(|(n, _)| n.as_str()).collect();
        assert!(names.contains(&"cleanup_token"), "{forwarded:?}");
        for (name, mode) in cwa.iter().chain(&forwarded) {
            if name.starts_with("translations.db")
                || matches!(
                    name.as_str(),
                    "cwa_tenant_key" | "cleanup_token" | "cleanup_token.lock"
                )
            {
                assert_eq!(*mode, shared(group), "{name} group={group}");
            } else {
                panic!("unexpected durable entry {name}");
            }
        }
    }
}

/// Only the standalone api role listens on the wildcard address.
#[test]
fn only_the_api_role_listens_beyond_loopback() {
    for (role, wildcard) in [("api", true), ("all", false)] {
        let scratch = Scratch::new(0o700);
        let port = free_port();
        let mut env = production_env(&scratch.data(), port);
        env.insert("BT_ROLE".into(), role.into());
        let served = Served(command(BIN, &env).arg("serve").spawn().unwrap());
        wait_ready(port);
        let table = fs::read_to_string("/proc/net/tcp").unwrap();
        let listening: Vec<&str> = table
            .lines()
            .filter(|line| {
                let fields: Vec<&str> = line.split_whitespace().collect();
                fields.get(3) == Some(&"0A")
                    && fields
                        .get(1)
                        .is_some_and(|local| local.ends_with(&format!(":{port:04X}")))
            })
            .map(|line| line.split_whitespace().nth(1).unwrap())
            .collect();
        let expected = if wildcard { "00000000" } else { "0100007F" };
        assert_eq!(listening, [format!("{expected}:{port:04X}")], "{role}");
        stop(served);
    }
}
