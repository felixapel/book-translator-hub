use super::*;
use std::{io::Read, net::TcpListener, os::unix::fs::PermissionsExt, time::Instant};

// ------------------------------------------------------------------ helpers

struct TempDir(PathBuf);

impl TempDir {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("bth-hub-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
    fn path(&self) -> &Path {
        &self.0
    }
    fn read(&self, name: &str) -> String {
        fs::read_to_string(self.0.join(name)).unwrap_or_default()
    }
    /// An executable `/bin/sh` script.
    fn script(&self, name: &str, body: &str) -> PathBuf {
        let path = self.0.join(name);
        fs::write(&path, format!("#!/bin/sh\n{body}\n")).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
        path
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn dual_environment() -> Environ {
    [
        ("BT_ENABLE_CWA", "true"),
        ("BT_ENABLE_KAVITA", "true"),
        ("BT_CWA_PUBLIC_ORIGIN", "https://books.example.test"),
        ("BT_CWA_READER_UPSTREAM", "http://calibre-web:8083"),
        ("BT_CWA_READER_VERSION", "4.0.6"),
        ("BT_CWA_AUTH_PROFILE", "reader-session"),
        (
            "BT_CWA_READER_CONNECTOR_ID",
            "01234567-89ab-4cde-8123-0123456789ab",
        ),
        ("BT_CWA_PUBLISHED_PORT", "8385"),
        ("BT_KAVITA_PUBLIC_ORIGIN", "https://kavita.example.test"),
        ("BT_KAVITA_READER_UPSTREAM", "http://kavita:5000"),
        ("BT_KAVITA_READER_VERSION", "0.9.0.2"),
        ("BT_KAVITA_AUTH_PROFILE", "reader-session"),
        (
            "BT_KAVITA_READER_CONNECTOR_ID",
            "11234567-89ab-4cde-8123-0123456789ab",
        ),
        ("BT_KAVITA_PUBLISHED_PORT", "8386"),
        ("LLM_PROVIDER", "gemini"),
        ("LLM_MODEL", "gemini-3.5-flash-lite"),
        ("LLM_API_KEY", "shared-secret"),
        ("BT_KAVITA_LLM_PROVIDER", "local"),
        ("BT_KAVITA_LLM_MODEL", "gemma4-12b"),
        ("BT_KAVITA_LLM_API_KEY", ""),
        (
            "BT_KAVITA_LOCAL_URL",
            "http://host.docker.internal:8000/v1/chat/completions",
        ),
        ("BT_MAX_CONCURRENT", "2"),
        ("BT_MAX_UPSTREAM_INFLIGHT", "2"),
        ("BT_BATCH_SIZE", "10"),
        ("BT_BATCH_SOURCE_TOKEN_BUDGET", "450"),
        ("BT_CLIENT_PREFETCH_GAP_MS", "1000"),
        ("PATH", "/usr/local/bin:/usr/bin:/bin"),
    ]
    .into_iter()
    .map(|(name, value)| (name.to_owned(), value.to_owned()))
    .collect()
}

fn config(changes: &[(&str, &str)]) -> HubConfig {
    let mut environment = dual_environment();
    for (name, value) in changes {
        environment.insert((*name).to_owned(), (*value).to_owned());
    }
    HubConfig::from_environment(&environment).unwrap()
}

#[test]
fn hub_rejects_malformed_local_ipv6_grants_before_starting_any_reader() {
    for name in ["BT_LOCAL_ALLOWED_IPV6", "BT_KAVITA_LOCAL_ALLOWED_IPV6"] {
        let mut env = dual_environment();
        env.insert(name.into(), "2001:db8::1/64".into());
        assert!(HubConfig::from_environment(&env).is_err());
        env.insert(name.into(), "2001:db8::1".into());
        assert!(HubConfig::from_environment(&env).is_ok());
    }
}

fn block_on<T>(future: impl Future<Output = T>) -> T {
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap()
        .block_on(future)
}

fn shell_environment() -> Environ {
    Environ::from([("PATH".to_owned(), "/usr/bin:/bin".to_owned())])
}

fn shell_spec(name: &str, script: &str) -> ProcessSpec {
    ProcessSpec {
        name: name.to_owned(),
        argv: vec!["/bin/sh".to_owned(), "-c".to_owned(), script.to_owned()],
        environment: shell_environment(),
    }
}

/// A child that records the signal it receives under `<dir>/<name>.<signal>`.
fn recording_child(dir: &TempDir, name: &str, exit_after: Option<&str>) -> ProcessSpec {
    let root = dir.path().display();
    let tail = match exit_after {
        Some(seconds) => format!("sleep {seconds}; exit 7"),
        None => "while :; do sleep 0.05; done".to_owned(),
    };
    shell_spec(
        name,
        &format!(
            "trap 'echo > {root}/{name}.TERM; exit 0' TERM; \
             trap 'echo > {root}/{name}.QUIT; exit 0' QUIT; \
             echo $$ > {root}/{name}.pid; {tail}"
        ),
    )
}

const FAST: Timing = Timing {
    poll: Duration::from_millis(20),
    stop_grace: Duration::from_secs(3),
};

fn never() -> impl Future<Output = ()> {
    std::future::pending()
}

/// Whether the child that recorded its pid is still running (a child stopped
/// before it got to record anything is gone by definition).
fn alive(dir: &TempDir, name: &str) -> bool {
    let Ok(pid) = dir.read(&format!("{name}.pid")).trim().parse::<i32>() else {
        return false;
    };
    rustix::process::test_kill_process(Pid::from_raw(pid).unwrap()).is_ok()
}

// ----------------------------------------------------- configuration facts

#[test]
fn process_specs_bind_apis_to_loopback_and_start_one_nginx() {
    let specs = process_specs(&config(&[])).unwrap();
    let names: Vec<_> = specs.iter().map(|spec| spec.name.as_str()).collect();
    assert_eq!(names, ["api-cwa", "api-kavita", "nginx"]);
    assert_eq!(specs[0].argv, ["/app/bth-candidate", "serve"]);
    assert_eq!(specs[1].argv, ["/app/bth-candidate", "serve"]);
    assert_eq!(specs[0].environment["PORT"], "8391");
    assert_eq!(specs[1].environment["PORT"], "8392");
    assert_eq!(specs[0].environment["BT_READER_TYPE"], "cwa");
    assert_eq!(specs[1].environment["BT_READER_TYPE"], "kavita");
    assert_eq!(specs[0].environment["BT_RUNTIME_ENGINE"], "rust");
    assert!(!specs[0].environment.contains_key("BT_KAVITA_LLM_API_KEY"));
    assert_eq!(
        specs[2].argv,
        [
            "nginx",
            "-c",
            "/app/proxy/nginx-main.conf",
            "-e",
            "/dev/stderr",
            "-g",
            "daemon off;"
        ]
    );
    assert_eq!(
        specs[2].environment,
        Environ::from([("PATH".to_owned(), "/usr/local/bin:/usr/bin:/bin".to_owned())])
    );
}

#[test]
fn a_malformed_request_deadline_fails_process_specs_but_not_the_config() {
    for value in ["abc", "-5", "nan", "inf", ""] {
        let config = config(&[("BT_REQUEST_DEADLINE_SECONDS", value)]);
        assert_eq!(
            process_specs(&config),
            Err(HubError::Config(
                "BT_REQUEST_DEADLINE_SECONDS must be a number greater than zero".to_owned()
            )),
            "{value:?}"
        );
    }
    for value in ["150.25", "1e2", " 90 ", "٩٠"] {
        assert!(process_specs(&config(&[("BT_REQUEST_DEADLINE_SECONDS", value)])).is_ok());
    }
}

#[test]
fn allocations_are_exact_for_arbitrary_sizes() {
    let big = "123456789012345678901234567890123456789";
    assert_eq!(
        add("999999999999999999999999", "1"),
        "1000000000000000000000000"
    );
    assert_eq!(
        divmod(big, 2),
        ("61728394506172839450617283945061728394".to_owned(), 1)
    );
    assert_eq!(divmod("0", 2), ("0".to_owned(), 0));
    assert_eq!(compare("99", "100"), Ordering::Less);
    let readers = config(&[("BT_MAX_CONCURRENT", big)]);
    assert_eq!(
        readers.readers[0].environment["BT_MAX_CONCURRENT"],
        "61728394506172839450617283945061728395"
    );
    assert_eq!(
        readers.readers[1].environment["BT_MAX_CONCURRENT"],
        "61728394506172839450617283945061728394"
    );
}

#[test]
fn exit_status_matches_python_system_exit() {
    assert_eq!(exit_status(7), 7);
    assert_eq!(exit_status(1), 1);
    assert_eq!(exit_status(-9), 247);
    assert_eq!(exit_status(-15), 241);
}

// --------------------------------------------------------------- preflight

struct Preflight {
    dir: TempDir,
    paths: HubPaths,
}

fn preflight() -> Preflight {
    let dir = TempDir::new();
    let data = dir.path().join("data");
    fs::create_dir(&data).unwrap();
    fs::set_permissions(&data, fs::Permissions::from_mode(0o700)).unwrap();
    let root = dir.path().display().to_string();
    let candidate = dir.script(
        "candidate",
        &format!(
            "echo \"$1 $PORT $BT_READER_TYPE $BT_RUNTIME_ENGINE $LLM_PROVIDER\" >> {root}/calls"
        ),
    );
    let nginx = dir.script("nginx", &format!("echo \"nginx $*\" >> {root}/calls"));
    fs::write(dir.path().join("resolv.conf"), "nameserver 192.0.2.53\n").unwrap();
    let paths = HubPaths {
        data_root: data,
        runtime_dir: dir.path().join("run/nginx"),
        template_path: Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../../proxy/nginx.conf.template"),
        candidate_bin: candidate,
        nginx_bin: nginx,
        system: SystemFiles {
            resolv_conf: dir.path().join("resolv.conf"),
            hosts_file: dir.path().join("hosts"),
            route_file: dir.path().join("route"),
        },
    };
    Preflight { dir, paths }
}

#[test]
fn prepare_runtime_renders_both_readers_and_preflights_before_start() {
    let state = preflight();
    prepare_runtime(&config(&[]), &state.paths).unwrap();
    let runtime = &state.paths.runtime_dir;
    for name in [
        "proxy-cwa.conf",
        "proxy-kavita.conf",
        "browser-config-cwa.json",
        "browser-config-kavita.json",
    ] {
        assert!(runtime.join(name).is_file(), "{name}");
    }
    for name in [
        "client_temp",
        "proxy_temp",
        "fastcgi_temp",
        "uwsgi_temp",
        "scgi_temp",
    ] {
        let mode = fs::metadata(runtime.join(name)).unwrap().mode() & 0o7777;
        assert_eq!(mode & 0o077, 0, "{name}");
    }
    for reader in ["cwa", "kavita"] {
        let mode = fs::metadata(state.paths.data_root.join(reader))
            .unwrap()
            .mode()
            & 0o7777;
        assert_eq!(mode, 0o700, "{reader}");
    }
    // Each reader's init-storage ran with exactly that reader's environment,
    // then the nginx syntax check ran last.
    assert_eq!(
        state.dir.read("calls"),
        "init-storage 8391 cwa rust gemini\n\
         init-storage 8392 kavita rust local\n\
         nginx -t -c /app/proxy/nginx-main.conf -e /dev/stderr\n"
    );
}

#[test]
fn hub_renders_exact_kavita_contract_for_each_supported_version() {
    for version in ["0.9.0.2", "0.9.1.4", "0.9.2.0"] {
        let state = preflight();
        let hub = config(&[("BT_KAVITA_READER_VERSION", version)]);
        prepare_runtime(&hub, &state.paths).unwrap();
        let path = state.paths.runtime_dir.join("browser-config-kavita.json");
        let browser: serde_json::Value = serde_json::from_slice(&fs::read(path).unwrap()).unwrap();
        assert_eq!(browser["readerVersion"], version);
        assert_eq!(
            browser["readerContractVersion"],
            format!("kavita-{version}-epub-v1")
        );
    }
    let mut env = dual_environment();
    env.insert("BT_KAVITA_READER_VERSION".into(), "0.9.2.1".into());
    assert!(HubConfig::from_environment(&env).is_err());
}

#[test]
fn prepare_runtime_accepts_private_operator_group_data_root() {
    let state = preflight();
    fs::set_permissions(&state.paths.data_root, fs::Permissions::from_mode(0o2750)).unwrap();
    prepare_runtime(&config(&[]), &state.paths).unwrap();
    let mode = fs::metadata(&state.paths.data_root).unwrap().mode() & 0o7777;
    assert_eq!(mode, 0o2750);
}

#[test]
fn prepare_runtime_removes_stale_rendered_files_and_keeps_existing_dirs() {
    let state = preflight();
    let runtime = &state.paths.runtime_dir;
    fs::create_dir_all(runtime).unwrap();
    fs::create_dir(runtime.join("client_temp")).unwrap();
    fs::write(runtime.join("proxy-cwa.conf"), "stale").unwrap();
    fs::write(runtime.join("browser-config-kavita.json"), "stale").unwrap();
    prepare_runtime(&config(&[]), &state.paths).unwrap();
    assert_ne!(
        fs::read_to_string(runtime.join("proxy-cwa.conf")).unwrap(),
        "stale"
    );
    assert_ne!(
        fs::read_to_string(runtime.join("browser-config-kavita.json")).unwrap(),
        "stale"
    );
}

#[test]
fn prepare_runtime_rejects_unsafe_data_roots_before_any_side_effect() {
    for (label, prepare) in [
        (
            "loose mode",
            Box::new(|p: &Path| {
                fs::set_permissions(p, fs::Permissions::from_mode(0o755)).unwrap();
            }) as Box<dyn Fn(&Path)>,
        ),
        (
            "group writable",
            Box::new(|p: &Path| {
                fs::set_permissions(p, fs::Permissions::from_mode(0o770)).unwrap();
            }),
        ),
        ("missing", Box::new(|p: &Path| fs::remove_dir(p).unwrap())),
    ] {
        let state = preflight();
        prepare(&state.paths.data_root);
        let error = prepare_runtime(&config(&[]), &state.paths).unwrap_err();
        assert!(matches!(error, HubError::Config(_)), "{label}");
        assert!(!state.paths.runtime_dir.exists(), "{label}");
        assert_eq!(state.dir.read("calls"), "", "{label}");
    }
    let state = preflight();
    let target = state.dir.path().join("elsewhere");
    fs::create_dir(&target).unwrap();
    fs::set_permissions(&target, fs::Permissions::from_mode(0o700)).unwrap();
    fs::remove_dir(&state.paths.data_root).unwrap();
    std::os::unix::fs::symlink(&target, &state.paths.data_root).unwrap();
    assert_eq!(
        prepare_runtime(&config(&[]), &state.paths),
        Err(HubError::Config(
            "hub data directories must not be symbolic links".to_owned()
        ))
    );
}

#[test]
fn prepare_runtime_rejects_a_symlinked_reader_directory() {
    let state = preflight();
    let target = state.dir.path().join("elsewhere");
    fs::create_dir(&target).unwrap();
    std::os::unix::fs::symlink(&target, state.paths.data_root.join("cwa")).unwrap();
    assert_eq!(
        prepare_runtime(&config(&[]), &state.paths),
        Err(HubError::Config(
            "hub data directories must not be symbolic links".to_owned()
        ))
    );
    assert_eq!(state.dir.read("calls"), "");
}

#[test]
fn prepare_runtime_requires_every_helper_to_succeed() {
    let state = preflight();
    let root = state.dir.path().display();
    let mut paths = state.paths.clone();
    paths.candidate_bin = state
        .dir
        .script("failing", &format!("echo $1 >> {root}/calls; exit 3"));
    let error = prepare_runtime(&config(&[]), &paths).unwrap_err();
    assert_eq!(
        error,
        HubError::Config("init-storage returned non-zero exit status 3".to_owned())
    );
    // The first failure stops the sequence: no second reader, no nginx check.
    assert_eq!(state.dir.read("calls"), "init-storage\n");

    let state = preflight();
    let mut paths = state.paths.clone();
    paths.nginx_bin = state.dir.script("failing-nginx", "kill -KILL $$");
    assert_eq!(
        prepare_runtime(&config(&[]), &paths),
        Err(HubError::Config(
            "nginx -t was terminated by signal 9".to_owned()
        ))
    );

    let mut paths = state.paths.clone();
    paths.candidate_bin = state.dir.path().join("missing");
    assert!(matches!(
        prepare_runtime(&config(&[]), &paths),
        Err(HubError::Config(_))
    ));
}

#[test]
fn prepare_runtime_rejects_a_bad_deadline_after_the_readers_are_prepared() {
    let state = preflight();
    let error = prepare_runtime(
        &config(&[("BT_REQUEST_DEADLINE_SECONDS", "nan")]),
        &state.paths,
    )
    .unwrap_err();
    assert_eq!(
        error,
        HubError::Config(
            "BT_REQUEST_DEADLINE_SECONDS must be a number greater than zero".to_owned()
        )
    );
    // Same order as the reference: both readers initialised, nginx not checked.
    assert_eq!(state.dir.read("calls").lines().count(), 2);
}

#[test]
fn prepare_runtime_reports_template_errors_without_values() {
    let state = preflight();
    let mut paths = state.paths.clone();
    paths.template_path = state.dir.path().join("missing.template");
    let error = prepare_runtime(&config(&[]), &paths).unwrap_err();
    let HubError::Config(message) = error else {
        panic!("{error:?}")
    };
    assert!(!message.contains("secret"), "{message}");
    assert_eq!(state.dir.read("calls"), "");
}

// ------------------------------------------------------------- supervision

#[test]
fn supervisor_stops_every_child_with_its_signal_when_one_exits() {
    let dir = TempDir::new();
    let specs = [
        recording_child(&dir, "api-cwa", Some("0.3")),
        recording_child(&dir, "api-kavita", None),
        recording_child(&dir, "nginx", None),
    ];
    let returncode = block_on(supervise(&specs, FAST, never())).unwrap();
    assert_eq!(returncode, 7);
    assert_eq!(dir.read("api-kavita.TERM"), "\n");
    assert_eq!(dir.read("nginx.QUIT"), "\n");
    // gunicorn-style children drain on SIGTERM, nginx on SIGQUIT only.
    assert!(!dir.path().join("nginx.TERM").exists());
    assert!(!dir.path().join("api-kavita.QUIT").exists());
    for name in ["api-cwa", "api-kavita", "nginx"] {
        assert!(!alive(&dir, name), "{name}");
    }
}

#[test]
fn supervisor_maps_child_exit_statuses_like_python() {
    for (script, expected) in [
        ("exit 3", 3),
        ("exit 0", 1),
        ("kill -KILL $$", -9),
        ("kill -TERM $$", -15),
        ("exit 255", 255),
    ] {
        let specs = [shell_spec("api-cwa", script)];
        let returncode = block_on(supervise(&specs, FAST, never())).unwrap();
        assert_eq!(returncode, expected, "{script}");
    }
    assert_eq!(exit_status(-9), 247);
}

#[test]
fn supervisor_polls_children_in_spec_order() {
    let specs = [
        shell_spec("api-cwa", "exit 4"),
        shell_spec("api-kavita", "exit 5"),
    ];
    block_on(async {
        let mut running: Vec<_> = specs
            .iter()
            .map(|spec| Running {
                name: spec.name.clone(),
                child: spawn(spec).unwrap(),
                stop_signal: Signal::TERM,
            })
            .collect();
        // Establish that both exits are observable before polling, instead of
        // assuming that a wall-clock delay makes the scheduling order certain.
        for entry in running.iter_mut().rev() {
            timeout(Duration::from_secs(5), entry.child.wait())
                .await
                .unwrap()
                .unwrap();
        }
        assert_eq!(poll_child_exit(&mut running), Some(4));
    });
}

/// Child entry for `supervisor_crash_diag_stays_off_stdout`: re-runs this
/// test binary so the parent can capture stdout and stderr separately. The
/// no-op result in a normal run is the point; the crash cases run only when
/// the parent sets the gate variable.
#[test]
fn supervise_crash_child_entry() {
    if std::env::var_os("HUB_DIAG_CRASH_CHILD").is_none() {
        return;
    }
    let exited = block_on(supervise(&[shell_spec("api-cwa", "exit 7")], FAST, never())).unwrap();
    assert_eq!(exited, 7);
    let killed = block_on(supervise(
        &[shell_spec("api-kavita", "kill -KILL $$")],
        FAST,
        never(),
    ))
    .unwrap();
    assert_eq!(killed, -9);
    assert_eq!(exit_status(killed), 247);
}

/// Crash exit paths keep their Python return codes, and the child_exit diag
/// lines reach stderr only: stdout stays free of both diag event names.
#[test]
fn supervisor_crash_diag_stays_off_stdout() {
    let exe = std::env::current_exe().unwrap();
    let output = std::process::Command::new(exe)
        .args([
            "hub::tests::supervise_crash_child_entry",
            "--exact",
            "--nocapture",
            "--test-threads=1",
        ])
        .env("HUB_DIAG_CRASH_CHILD", "1")
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .output()
        .unwrap();
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "{stdout}\n{stderr}");
    assert!(!stdout.contains("event=child_exit"), "{stdout}");
    assert!(!stdout.contains("event=worker_exit"), "{stdout}");
    assert!(
        stderr.contains("event=child_exit child=api-cwa code=7 signal=none"),
        "{stderr}"
    );
    assert!(
        stderr.contains("event=child_exit child=api-kavita code=none signal=9"),
        "{stderr}"
    );
}

#[test]
fn a_termination_request_stops_all_children_and_exits_zero() {
    let dir = TempDir::new();
    let specs = [
        recording_child(&dir, "api-cwa", None),
        recording_child(&dir, "api-kavita", None),
        recording_child(&dir, "nginx", None),
    ];
    let (stop, shutdown) = tokio::sync::oneshot::channel::<()>();
    let waiter = {
        let path = dir.path().to_owned();
        std::thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(5);
            while !["api-cwa", "api-kavita", "nginx"]
                .iter()
                .all(|name| path.join(format!("{name}.pid")).exists())
            {
                assert!(Instant::now() < deadline);
                std::thread::sleep(Duration::from_millis(10));
            }
            let _ = stop.send(());
        })
    };
    let started = Instant::now();
    let returncode = block_on(supervise(&specs, PRODUCTION_TIMING, async {
        let _ = shutdown.await;
    }))
    .unwrap();
    waiter.join().unwrap();
    assert_eq!(returncode, 0);
    // Immediate reaction, not at the next one-second poll.
    assert!(started.elapsed() < Duration::from_secs(5));
    assert_eq!(dir.read("api-cwa.TERM"), "\n");
    assert_eq!(dir.read("api-kavita.TERM"), "\n");
    assert_eq!(dir.read("nginx.QUIT"), "\n");
    for name in ["api-cwa", "api-kavita", "nginx"] {
        assert!(!alive(&dir, name), "{name}");
    }
}

#[test]
fn a_termination_request_before_the_first_poll_still_stops_children() {
    let dir = TempDir::new();
    let specs = [recording_child(&dir, "api-cwa", None)];
    let returncode = block_on(supervise(&specs, FAST, std::future::ready(()))).unwrap();
    assert_eq!(returncode, 0);
    assert!(!alive(&dir, "api-cwa"));
}

#[test]
fn a_child_that_ignores_its_stop_signal_is_killed_after_the_grace_period() {
    let dir = TempDir::new();
    let root = dir.path().display();
    let stubborn = shell_spec(
        "api-cwa",
        &format!("trap '' TERM; echo $$ > {root}/api-cwa.pid; while :; do sleep 0.05; done"),
    );
    let specs = [stubborn, recording_child(&dir, "api-kavita", Some("0.3"))];
    let timing = Timing {
        poll: Duration::from_millis(20),
        stop_grace: Duration::from_millis(400),
    };
    let started = Instant::now();
    let returncode = block_on(supervise(&specs, timing, never())).unwrap();
    assert_eq!(returncode, 7);
    assert!(started.elapsed() >= Duration::from_millis(400));
    assert!(started.elapsed() < Duration::from_secs(5));
    assert!(!alive(&dir, "api-cwa"));
}

/// H12: every child is signalled together, so the stop grace is one
/// overall budget for the whole stop, not a per-child allowance that
/// stacks past the outer (docker) budget.
#[test]
fn stop_grace_is_one_overall_budget_not_per_child() {
    let dir = TempDir::new();
    let root = dir.path().display();
    let stubborn = |name: &str| {
        shell_spec(
            name,
            &format!("trap '' TERM; echo $$ > {root}/{name}.pid; while :; do sleep 0.05; done"),
        )
    };
    let specs = [stubborn("api-cwa"), stubborn("api-kavita")];
    let timing = Timing {
        poll: Duration::from_millis(20),
        stop_grace: Duration::from_millis(500),
    };
    let started = Instant::now();
    let returncode = block_on(supervise(&specs, timing, async {
        tokio::time::sleep(Duration::from_millis(200)).await;
    }))
    .unwrap();
    assert_eq!(returncode, 0);
    // 200 ms to the shutdown request, then one shared 500 ms grace:
    // about 700 ms in total, never the 200 + 2 x 500 ms of per-child
    // stacking.
    assert!(started.elapsed() >= Duration::from_millis(650));
    assert!(
        started.elapsed() < Duration::from_millis(950),
        "two stubborn children must share one {}ms grace, took {:?}",
        500,
        started.elapsed()
    );
    assert!(!alive(&dir, "api-cwa"));
    assert!(!alive(&dir, "api-kavita"));
}

#[test]
fn a_failed_spawn_stops_the_children_already_started() {
    let dir = TempDir::new();
    let missing = ProcessSpec {
        name: "api-kavita".to_owned(),
        argv: vec![dir.path().join("missing").display().to_string()],
        environment: shell_environment(),
    };
    let specs = [recording_child(&dir, "api-cwa", None), missing];
    let error = block_on(supervise(&specs, FAST, never())).unwrap_err();
    let HubError::Config(message) = error else {
        panic!("{error:?}")
    };
    assert!(
        message.starts_with("child api-kavita could not be started"),
        "{message}"
    );
    assert!(!alive(&dir, "api-cwa"));
}

#[test]
fn children_receive_exactly_their_environment() {
    let dir = TempDir::new();
    let root = dir.path().display();
    let mut spec = shell_spec(
        "api-cwa",
        &format!("echo \"$ONLY-$HOME\" > {root}/env; exit 2"),
    );
    spec.environment
        .insert("ONLY".to_owned(), "mine".to_owned());
    assert_eq!(block_on(supervise(&[spec], FAST, never())).unwrap(), 2);
    assert_eq!(dir.read("env"), "mine-\n");
}

// ------------------------------------------------------------- healthchecks

/// A loopback HTTP server answering every connection with `response` after
/// `delay`; `None` never answers. Returns its port.
fn serve(response: Option<&'static str>, delay: Duration) -> u16 {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            std::thread::spawn(move || {
                let mut request = [0u8; 1024];
                let mut seen = Vec::new();
                while !seen.windows(4).any(|w| w == b"\r\n\r\n") {
                    match stream.read(&mut request) {
                        Ok(0) | Err(_) => return,
                        Ok(n) => seen.extend_from_slice(&request[..n]),
                    }
                }
                assert!(seen.starts_with(b"GET /bt-api/ping HTTP/1.1\r\n"));
                match response {
                    Some(text) => {
                        std::thread::sleep(delay);
                        let _ = stream.write_all(text.as_bytes());
                    }
                    None => std::thread::sleep(Duration::from_secs(30)),
                }
            });
        }
    });
    port
}

fn closed_port() -> u16 {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.local_addr().unwrap().port()
}

const OK: &str = "HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
const SHORT: Duration = Duration::from_millis(400);

#[test]
fn healthcheck_is_healthy_only_on_exactly_http_200() {
    let cases: [(&'static str, u8); 7] = [
        (OK, 0),
        ("HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n", 1),
        (
            "HTTP/1.1 500 Internal Server Error\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
            1,
        ),
        (
            "HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
            1,
        ),
        // Redirects are not followed (urllib would follow this one to a 200).
        (
            "HTTP/1.1 302 Found\r\nLocation: /bt-api/ping\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
            1,
        ),
        // An HTTP framing fault is unhealthy, not a crash.
        ("garbage\r\n\r\n", 1),
        ("HTTP/9 200 OK\r\n\r\n", 1),
    ];
    for (response, expected) in cases {
        let port = serve(Some(response), Duration::ZERO);
        assert_eq!(
            healthcheck_ports(&[port], Duration::from_secs(3)),
            expected,
            "{response:?}"
        );
    }
}

#[test]
fn healthcheck_fails_on_refused_connections_and_timeouts() {
    assert_eq!(healthcheck_ports(&[closed_port()], SHORT), 1);
    let silent = serve(None, Duration::ZERO);
    let started = Instant::now();
    assert_eq!(healthcheck_ports(&[silent], SHORT), 1);
    assert!(started.elapsed() < Duration::from_secs(3));
    // A slow answer past the limit is unhealthy even though it is a 200.
    let slow = serve(Some(OK), Duration::from_millis(1500));
    assert_eq!(healthcheck_ports(&[slow], SHORT), 1);
}

#[test]
fn healthcheck_requires_every_reader_and_probes_them_concurrently() {
    let (first, second) = (
        serve(Some(OK), Duration::from_millis(1000)),
        serve(Some(OK), Duration::from_millis(1000)),
    );
    let started = Instant::now();
    assert_eq!(
        healthcheck_ports(&[first, second], Duration::from_secs(4)),
        0
    );
    let elapsed = started.elapsed();
    assert!(elapsed >= Duration::from_millis(1000), "{elapsed:?}");
    assert!(
        elapsed < Duration::from_millis(1900),
        "probed serially: {elapsed:?}"
    );

    let healthy = serve(Some(OK), Duration::ZERO);
    assert_eq!(healthcheck_ports(&[healthy, closed_port()], SHORT), 1);
    assert_eq!(healthcheck_ports(&[closed_port(), healthy], SHORT), 1);
    assert_eq!(healthcheck_ports(&[], SHORT), 0);
}

// ------------------------------------------------------- provider healthcheck

#[test]
fn provider_healthcheck_uses_isolated_reader_env_and_fixed_argv() {
    let dir = TempDir::new();
    let root = dir.path().display();
    let candidate = dir.script(
        "candidate",
        &format!(
            "echo \"$# $1 $LLM_PROVIDER $LLM_API_KEY $BT_KAVITA_LLM_API_KEY $HOME\" > {root}/$LLM_PROVIDER.call; \
             cat >/dev/null; echo ignored; echo ignored >&2"
        ),
    );
    let config = config(&[]);
    assert_eq!(
        healthcheck_providers_with(&config, &candidate, Duration::from_secs(5)),
        0
    );
    assert_eq!(
        dir.read("gemini.call"),
        "1 probe-providers gemini shared-secret  \n"
    );
    assert_eq!(dir.read("local.call"), "1 probe-providers local   \n");
}

#[test]
fn provider_healthcheck_fails_on_any_failed_reader() {
    let dir = TempDir::new();
    let failing_local = dir.script("failing-local", "test \"$LLM_PROVIDER\" != local");
    let failing_all = dir.script("failing-all", "exit 3");
    let config = config(&[]);
    for (candidate, expected) in [
        (failing_local, 1),
        (failing_all, 1),
        (dir.path().join("missing"), 1),
    ] {
        assert_eq!(
            healthcheck_providers_with(&config, &candidate, Duration::from_secs(5)),
            expected
        );
    }
    let single = HubConfig::from_environment(&{
        let mut environment = dual_environment();
        environment.insert("BT_ENABLE_KAVITA".to_owned(), "false".to_owned());
        environment
    })
    .unwrap();
    let passing = dir.script("passing", "exit 0");
    assert_eq!(
        healthcheck_providers_with(&single, &passing, Duration::from_secs(5)),
        0
    );
}

#[test]
fn provider_healthcheck_kills_and_reaps_a_probe_that_exceeds_its_limit() {
    let dir = TempDir::new();
    let root = dir.path().display();
    let hanging = dir.script(
        "hanging",
        &format!("echo $$ > {root}/$LLM_PROVIDER.pid; exec sleep 30"),
    );
    let started = Instant::now();
    assert_eq!(
        healthcheck_providers_with(&config(&[]), &hanging, Duration::from_millis(500)),
        1
    );
    assert!(started.elapsed() < Duration::from_secs(5));
    for name in ["gemini", "local"] {
        assert!(!alive(&dir, name), "{name} survived its timeout");
    }
}

#[test]
fn provider_probes_run_concurrently() {
    let dir = TempDir::new();
    let slow = dir.script("slow", "sleep 1");
    let started = Instant::now();
    assert_eq!(
        healthcheck_providers_with(&config(&[]), &slow, Duration::from_secs(5)),
        0
    );
    let elapsed = started.elapsed();
    assert!(elapsed >= Duration::from_millis(1000), "{elapsed:?}");
    assert!(
        elapsed < Duration::from_millis(1900),
        "probed serially: {elapsed:?}"
    );
}

// --------------------------------------------------------------------- main

fn arguments(values: &[&str]) -> Vec<OsString> {
    values.iter().map(OsString::from).collect()
}

#[test]
fn a_configuration_error_exits_78_even_for_the_healthchecks() {
    let state = preflight();
    let mut broken = dual_environment();
    broken.insert("BT_BATCH_SIZE".to_owned(), "0".to_owned());
    for args in [
        &[][..],
        &["--healthcheck"],
        &["--healthcheck-providers"],
        &["--other"],
    ] {
        assert_eq!(
            run(&arguments(args), &broken, &state.paths),
            EX_CONFIG,
            "{args:?}"
        );
    }
    assert_eq!(state.dir.read("calls"), "");
}

#[test]
fn unsupported_arguments_exit_78_without_preparing_anything() {
    let state = preflight();
    for args in [
        &["--unknown"][..],
        &["--healthcheck", "extra"],
        &["--healthcheck-providers", "--healthcheck"],
        &["serve"],
        &[""],
    ] {
        assert_eq!(
            run(&arguments(args), &dual_environment(), &state.paths),
            EX_CONFIG,
            "{args:?}"
        );
    }
    assert!(!state.paths.runtime_dir.exists());
    assert_eq!(state.dir.read("calls"), "");
}

#[test]
fn a_failed_preflight_exits_78_before_any_child_starts() {
    let state = preflight();
    let mut paths = state.paths.clone();
    paths.data_root = state.dir.path().join("missing");
    assert_eq!(run(&[], &dual_environment(), &paths), EX_CONFIG);
    assert_eq!(state.dir.read("calls"), "");
}

#[test]
fn an_uncaught_reference_failure_exits_1() {
    let state = preflight();
    let mut environment = dual_environment();
    environment.insert("BT_BATCH_SIZE".to_owned(), "9".repeat(4301));
    assert_eq!(run(&[], &environment, &state.paths), 1);
}

/// Reader APIs listen on loopback only because the container's `BT_ROLE` and
/// any isolated-candidate setting never reach their environment.
#[test]
fn container_role_and_candidate_settings_never_reach_a_reader_api() {
    let config = config(&[
        ("BT_ROLE", "api"),
        ("BT_CANDIDATE_AUTH", "isolated-m4"),
        ("BT_CANDIDATE_PORT", "19090"),
        ("BT_RUNTIME_ENGINE", "rust-candidate"),
    ]);
    let specs = process_specs(&config).unwrap();
    for spec in specs.iter().filter(|spec| spec.name.starts_with("api-")) {
        assert!(!spec.environment.contains_key("BT_ROLE"), "{}", spec.name);
        assert!(
            !spec
                .environment
                .keys()
                .any(|k| k.starts_with("BT_CANDIDATE_")),
            "{}",
            spec.name
        );
        assert_eq!(spec.environment["BT_RUNTIME_ENGINE"], "rust");
        let parsed = crate::config::CandidateConfig::parse(&spec.environment).unwrap();
        assert!(
            parsed.production && parsed.listen.ip().is_loopback(),
            "{}",
            spec.name
        );
    }
}

/// `ip_is_loopback` delegates scope handling to `auth::python_ip`:
/// `ipaddress.ip_address(text).is_loopback` on Python 3.11.15 rejects a
/// scope id containing `/` (or `%`), an empty scope, and scoped IPv4.
#[test]
fn ip_is_loopback_scope_rules_match_python_ipaddress() {
    assert_eq!(ip_is_loopback("::1%lo"), Some(true));
    assert_eq!(ip_is_loopback("fe80::1%eth0"), Some(false));
    assert_eq!(ip_is_loopback("::ffff:127.0.0.1%lo"), Some(true));
    assert_eq!(ip_is_loopback("127.0.0.1"), Some(true));
    assert_eq!(ip_is_loopback("8.8.8.8"), Some(false));
    for rejected in ["::1%lo/128", "::1%lo%x", "::1%", "127.0.0.1%lo"] {
        assert_eq!(ip_is_loopback(rejected), None, "{rejected}");
    }
}

#[test]
fn shutdown_includes_worker_storage_and_reap_grace() {
    for (raw, watchdog) in [("90", 120), ("600.5", 631), ("0600", 630), ("6e2", 630)] {
        let cfg = config(&[("BT_REQUEST_DEADLINE_SECONDS", raw)]);
        let grace = production_timing(&cfg).stop_grace;
        // HTTP drain plus storage shutdown, child exit and forced reap.
        assert!(
            grace > Duration::from_secs(watchdog + 60 + 30 + 10 + 10),
            "{raw}: {grace:?}"
        );
        assert_eq!(grace, Duration::from_secs(watchdog + 120));
    }
}
