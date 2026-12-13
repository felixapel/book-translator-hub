//! Frozen proxy renderer observations (`tools/parity/m4_proxy.py`) replayed
//! through the library entry point and the real `bth-proxy-config` binary.
use bth_candidate::proxy_config::{
    Environ, ProxyError, SystemFiles, atomic_write, environ_from_os, parse_edge_trusted_proxies,
    render_outputs, run,
};
use serde_json::Value;
use std::{
    collections::BTreeMap,
    ffi::OsString,
    fs,
    os::unix::{
        ffi::OsStringExt,
        fs::{MetadataExt, PermissionsExt},
    },
    path::Path,
    process::Command,
};

fn fixture() -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../tests/parity/fixtures/reference-m4-proxy.json"
    );
    serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap()
}

/// A fixture string, or `{"hex": ...}` for bytes that are not text.
fn spec_bytes(spec: &Value) -> Vec<u8> {
    match spec.as_str() {
        Some(text) => text.as_bytes().to_vec(),
        None => {
            let hex = spec["hex"].as_str().unwrap();
            (0..hex.len())
                .step_by(2)
                .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
                .collect()
        }
    }
}

fn case_env(fixture: &Value, case: &Value) -> Vec<(OsString, OsString)> {
    let mut env: BTreeMap<String, Value> = fixture["base_env"]
        .as_object()
        .unwrap()
        .iter()
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    for (name, value) in case["env"].as_object().unwrap() {
        if value.is_null() {
            env.remove(name);
        } else {
            env.insert(name.clone(), value.clone());
        }
    }
    env.into_iter()
        .map(|(name, value)| (name.into(), OsString::from_vec(spec_bytes(&value))))
        .collect()
}

struct Prepared {
    _directory: tempdir::Dir,
    system: SystemFiles,
    args: Vec<OsString>,
    out: std::path::PathBuf,
}

mod tempdir {
    pub struct Dir(pub std::path::PathBuf);
    impl Dir {
        pub fn new(label: &str) -> Self {
            let path = std::env::temp_dir().join(format!(
                "bth-proxy-{label}-{}-{}",
                std::process::id(),
                std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .unwrap()
                    .as_nanos()
            ));
            std::fs::create_dir(&path).unwrap();
            Self(path)
        }
    }
    impl Drop for Dir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }
}

fn prepare(fixture: &Value, case: &Value, label: &str) -> Prepared {
    let directory = tempdir::Dir::new(label);
    let (inputs, out) = (directory.0.join("in"), directory.0.join("out"));
    fs::create_dir(&inputs).unwrap();
    fs::create_dir(&out).unwrap();
    let mut system = SystemFiles {
        resolv_conf: inputs.join("absent-resolv.conf"),
        hosts_file: inputs.join("absent-hosts"),
        route_file: inputs.join("absent-route"),
    };
    for (key, file, slot) in [
        ("resolv", "resolv.conf", &mut system.resolv_conf),
        ("hosts", "hosts", &mut system.hosts_file),
        ("route", "route", &mut system.route_file),
    ] {
        if let Some(spec) = case["system"].get(key) {
            *slot = inputs.join(file);
            fs::write(&*slot, spec_bytes(spec)).unwrap();
        }
    }
    let template = inputs.join("template.conf");
    match case["template"].as_str().unwrap() {
        "@missing" => {}
        "@dir" => fs::create_dir(&template).unwrap(),
        name => fs::write(&template, spec_bytes(&fixture["templates"][name])).unwrap(),
    }
    let template = if case["template"] == "@missing" {
        inputs.join("absent-template.conf")
    } else {
        template
    };
    for (relative, content) in case
        .get("prefill")
        .and_then(Value::as_object)
        .into_iter()
        .flatten()
    {
        let target = out.join(relative);
        if content.is_null() {
            fs::create_dir_all(&target).unwrap();
        } else {
            fs::create_dir_all(target.parent().unwrap()).unwrap();
            fs::write(&target, spec_bytes(content)).unwrap();
            let mode = case["modes"][relative].as_u64().unwrap_or(0o644);
            fs::set_permissions(&target, fs::Permissions::from_mode(mode as u32)).unwrap();
        }
    }
    let args = match case.get("args") {
        Some(extra) => std::iter::once("render_config.py".into())
            .chain(
                extra
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|a| a.as_str().unwrap().into()),
            )
            .collect(),
        None => vec![
            "render_config.py".into(),
            template.into_os_string(),
            format!(
                "{}/{}",
                out.display(),
                case["nginx"].as_str().unwrap_or("proxy.conf")
            )
            .into(),
            format!(
                "{}/{}",
                out.display(),
                case["browser"].as_str().unwrap_or("browser-config.json")
            )
            .into(),
        ],
    };
    Prepared {
        _directory: directory,
        system,
        args,
        out,
    }
}

/// Every file below `out` as `relative -> (text, octal mode)`; directories are `None`.
fn tree(out: &Path) -> BTreeMap<String, Option<(String, String)>> {
    fn walk(dir: &Path, root: &Path, into: &mut BTreeMap<String, Option<(String, String)>>) {
        for entry in fs::read_dir(dir).unwrap() {
            let path = entry.unwrap().path();
            let relative = path
                .strip_prefix(root)
                .unwrap()
                .to_str()
                .unwrap()
                .to_owned();
            if path.is_dir() {
                into.insert(relative, None);
                walk(&path, root, into);
            } else {
                let mode = format!("{:o}", fs::metadata(&path).unwrap().mode() & 0o777);
                into.insert(
                    relative,
                    Some((String::from_utf8(fs::read(&path).unwrap()).unwrap(), mode)),
                );
            }
        }
    }
    let mut into = BTreeMap::new();
    walk(out, out, &mut into);
    into
}

fn expected_tree(expect: &Value) -> BTreeMap<String, Option<(String, String)>> {
    expect["out"]
        .as_object()
        .unwrap()
        .iter()
        .map(|(name, entry)| {
            (
                name.clone(),
                (!entry.is_null()).then(|| {
                    (
                        entry["text"].as_str().unwrap().to_owned(),
                        entry["mode"].as_str().unwrap().to_owned(),
                    )
                }),
            )
        })
        .collect()
}

fn compare(case: &Value, status: i32, stderr: &[u8], out: &Path) -> Option<String> {
    let expect = &case["expect"];
    let name = case["name"].as_str().unwrap();
    if status != expect["exit"].as_i64().unwrap() as i32 {
        return Some(format!("{name}: exit {status} != {}", expect["exit"]));
    }
    if expect.get("crash").is_none() {
        let stderr = String::from_utf8_lossy(stderr);
        if stderr != expect["stderr"].as_str().unwrap() {
            return Some(format!("{name}: stderr {stderr:?} != {}", expect["stderr"]));
        }
    }
    (tree(out) != expected_tree(expect)).then(|| format!("{name}: output tree differs"))
}

#[test]
fn every_case_matches_the_reference_through_the_library_entry_point() {
    let fixture = fixture();
    let cases = fixture["cases"].as_array().unwrap();
    assert!(cases.len() > 1000);
    let mut failures = Vec::new();
    for case in cases {
        let prepared = prepare(&fixture, case, "lib");
        let env = environ_from_os(case_env(&fixture, case));
        let mut stderr = Vec::new();
        let status = run(&prepared.args, &env, &prepared.system, &mut stderr);
        failures.extend(compare(case, i32::from(status), &stderr, &prepared.out));
    }
    assert!(
        failures.is_empty(),
        "{} mismatches:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

#[test]
fn binary_flagged_cases_match_the_reference_through_the_real_binary() {
    let fixture = fixture();
    let mut replayed = 0;
    let mut failures = Vec::new();
    for case in fixture["cases"].as_array().unwrap() {
        if case["binary"] != true {
            continue;
        }
        replayed += 1;
        let prepared = prepare(&fixture, case, "bin");
        let output = Command::new(env!("CARGO_BIN_EXE_bth-proxy-config"))
            .args(&prepared.args[1..])
            .env_clear()
            .envs(case_env(&fixture, case))
            .output()
            .unwrap();
        failures.extend(compare(
            case,
            output.status.code().unwrap(),
            &output.stderr,
            &prepared.out,
        ));
    }
    assert!(replayed > 500, "{replayed}");
    assert!(
        failures.is_empty(),
        "{} mismatches:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

// ------------------------------------------------------------ CLI contract

fn minimal_env() -> Vec<(&'static str, &'static str)> {
    vec![
        ("CWA_UPSTREAM", "http://192.0.2.50:8083"),
        ("BT_API_UPSTREAM", "http://192.0.2.51:8390"),
        ("BT_PROXY_PORT", "8080"),
        ("BT_UI_VERSION", "2.1.4"),
        ("BT_PUBLIC_ORIGIN", "https://books.example.test:8443"),
        ("BT_CWA_MAX_BODY_SIZE", "2g"),
        ("BT_CWA_IDENTITY_HEADER", "Remote-User"),
        ("BT_BROWSER_AUTH_MODE", "cwa_session"),
        ("BT_BROWSER_CREDENTIALS", "same-origin"),
    ]
}

fn template() -> String {
    fixture()["templates"]["complete"]
        .as_str()
        .unwrap()
        .to_owned()
}

fn binary(args: &[&Path], env: &[(&str, &str)]) -> std::process::Output {
    Command::new(env!("CARGO_BIN_EXE_bth-proxy-config"))
        .args(args)
        .env_clear()
        .envs(env.iter().copied())
        .output()
        .unwrap()
}

#[test]
fn cli_usage_exits_64_without_touching_anything() {
    let directory = tempdir::Dir::new("usage");
    for count in [0usize, 1, 2, 4] {
        let args: Vec<_> = (0..count)
            .map(|i| directory.0.join(format!("x{i}")))
            .collect();
        let refs: Vec<&Path> = args.iter().map(Path::new).collect();
        let output = binary(&refs, &minimal_env());
        assert_eq!(output.status.code(), Some(64));
        assert_eq!(
            String::from_utf8(output.stderr).unwrap(),
            "usage: render_config.py TEMPLATE NGINX_OUTPUT BROWSER_CONFIG_OUTPUT\n"
        );
        assert!(output.stdout.is_empty());
    }
    assert_eq!(fs::read_dir(&directory.0).unwrap().count(), 0);
}

#[test]
fn cli_success_writes_private_files_and_leaves_no_temporaries() {
    let directory = tempdir::Dir::new("success");
    let (template_path, nginx, browser) = (
        directory.0.join("t.conf"),
        directory.0.join("out/nginx.conf"),
        directory.0.join("out/browser.json"),
    );
    fs::write(&template_path, template()).unwrap();
    let output = binary(&[&template_path, &nginx, &browser], &minimal_env());
    assert_eq!(output.status.code(), Some(0));
    assert!(output.stderr.is_empty() && output.stdout.is_empty());
    let rendered = fs::read_to_string(&nginx).unwrap();
    assert!(rendered.contains("http://192.0.2.50:8083"));
    assert_eq!(
        fs::read_to_string(&browser).unwrap(),
        "{\"apiUrl\":\"/bt-api\",\"authMode\":\"cwa_session\",\"batchSize\":5,\
         \"credentials\":\"same-origin\",\"prefetchGapMs\":0}\n"
    );
    for path in [&nginx, &browser] {
        assert_eq!(fs::metadata(path).unwrap().mode() & 0o777, 0o600);
    }
    let names: Vec<_> = fs::read_dir(directory.0.join("out"))
        .unwrap()
        .map(|e| e.unwrap().file_name())
        .collect();
    assert_eq!(names.len(), 2, "{names:?}");
}

#[test]
fn cli_validation_failure_keeps_prior_outputs_and_never_prints_values() {
    let directory = tempdir::Dir::new("failure");
    let (template_path, nginx, browser) = (
        directory.0.join("t.conf"),
        directory.0.join("nginx.conf"),
        directory.0.join("browser.json"),
    );
    fs::write(&template_path, template()).unwrap();
    fs::write(&nginx, "retained nginx configuration").unwrap();
    fs::write(&browser, "retained browser configuration").unwrap();
    let mut env = minimal_env();
    env.retain(|(name, _)| *name != "BT_PROXY_PORT");
    env.push(("BT_PROXY_PORT", "seventeen"));
    let output = binary(&[&template_path, &nginx, &browser], &env);
    assert_eq!(output.status.code(), Some(78));
    let stderr = String::from_utf8(output.stderr).unwrap();
    assert_eq!(
        stderr,
        "[proxy-config] ERROR: BT_PROXY_PORT must be an integer from 1 to 65535\n"
    );
    assert!(!stderr.contains("seventeen"));
    assert_eq!(
        fs::read_to_string(&nginx).unwrap(),
        "retained nginx configuration"
    );
    assert_eq!(
        fs::read_to_string(&browser).unwrap(),
        "retained browser configuration"
    );
}

#[test]
fn cli_write_failure_is_generic_and_cleans_up() {
    let directory = tempdir::Dir::new("blocked");
    let template_path = directory.0.join("t.conf");
    let blocker = directory.0.join("blocker");
    fs::write(&template_path, template()).unwrap();
    fs::write(&blocker, "regular file").unwrap();
    let output = binary(
        &[
            &template_path,
            &blocker.join("proxy.conf"),
            &blocker.join("browser.json"),
        ],
        &minimal_env(),
    );
    assert_eq!(output.status.code(), Some(78));
    let stderr = String::from_utf8(output.stderr).unwrap();
    assert_eq!(
        stderr,
        "[proxy-config] ERROR: proxy configuration could not be written\n"
    );
    assert!(!stderr.contains("192.0.2"));

    let blocked_dir = directory.0.join("blocked");
    fs::create_dir(&blocked_dir).unwrap();
    let output = binary(
        &[&template_path, &blocked_dir, &directory.0.join("b.json")],
        &minimal_env(),
    );
    assert_eq!(output.status.code(), Some(78));
    let leftovers: Vec<_> = fs::read_dir(&directory.0)
        .unwrap()
        .map(|e| e.unwrap().file_name().into_string().unwrap())
        .filter(|name| name.starts_with(".blocked."))
        .collect();
    assert!(leftovers.is_empty(), "{leftovers:?}");
}

#[test]
fn cli_does_not_refuse_root_or_read_candidate_configuration() {
    // The renderer is an image build step: it takes only its own variables.
    let directory = tempdir::Dir::new("plain");
    let template_path = directory.0.join("t.conf");
    fs::write(&template_path, template()).unwrap();
    let mut env = minimal_env();
    env.push(("BT_RUNTIME_ENGINE", "rust-candidate"));
    env.push(("BT_API_TOKEN", "synthetic"));
    let output = binary(
        &[
            &template_path,
            &directory.0.join("n"),
            &directory.0.join("b"),
        ],
        &env,
    );
    assert_eq!(output.status.code(), Some(0));
}

#[test]
fn cli_reads_the_process_environment_like_python_os_environ() {
    // Invalid UTF-8 survives as distinct non-ASCII text (surrogateescape),
    // so two different bad values still conflict instead of comparing equal.
    let directory = tempdir::Dir::new("environ");
    let template_path = directory.0.join("t.conf");
    fs::write(&template_path, template()).unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_bth-proxy-config"))
        .args([
            &template_path,
            &directory.0.join("n"),
            &directory.0.join("b"),
        ])
        .env_clear()
        .envs(minimal_env())
        .env("BT_READER_UPSTREAM", OsString::from_vec(vec![0xff]))
        .env("CWA_UPSTREAM", OsString::from_vec(vec![0xfe]))
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(78));
    assert_eq!(
        String::from_utf8(output.stderr).unwrap(),
        "[proxy-config] ERROR: BT_READER_UPSTREAM conflicts with CWA_UPSTREAM\n"
    );
    let env: Environ = environ_from_os([(
        OsString::from("A"),
        OsString::from_vec(b"a\xffz\xe2\x82".to_vec()),
    )]);
    assert_eq!(env["A"], "a\u{10FFFF}z\u{10FFE2}\u{10FF82}");
}

// ----------------------------------------- Python-semantics focused tests

fn render_with(
    over: &[(&str, &str)],
    system: &SystemFiles,
) -> (Result<(), ProxyError>, Vec<String>) {
    let directory = tempdir::Dir::new("focus");
    let template_path = directory.0.join("t.conf");
    fs::write(&template_path, template()).unwrap();
    let mut env: Environ = minimal_env()
        .into_iter()
        .map(|(k, v)| (k.to_owned(), v.to_owned()))
        .collect();
    env.extend(over.iter().map(|(k, v)| ((*k).to_owned(), (*v).to_owned())));
    let mut warnings = Vec::new();
    let result = render_outputs(
        &template_path,
        &directory.0.join("n"),
        &directory.0.join("b"),
        &env,
        system,
        &mut warnings,
    );
    (result, warnings)
}

fn absent() -> SystemFiles {
    SystemFiles {
        resolv_conf: "/nonexistent/resolv".into(),
        hosts_file: "/nonexistent/hosts".into(),
        route_file: "/nonexistent/route".into(),
    }
}

fn config_error(over: &[(&str, &str)]) -> String {
    match render_with(over, &absent()).0 {
        Err(ProxyError::Config(message)) => message,
        other => panic!("expected a configuration error, got {other:?}"),
    }
}

#[test]
fn non_ascii_unicode_never_passes_the_ascii_gates() {
    // str.isalnum/isdecimal accept these in Python; only the ASCII gates and
    // regexes keep them out, and Unicode decimals still count as integers.
    for value in ["caf\u{e9}", "\u{ff21}\u{ff22}", "\u{661}"] {
        assert_eq!(
            config_error(&[("BT_SESSION_COOKIE_NAME", value)]),
            "BT_SESSION_COOKIE_NAME is invalid"
        );
        assert_eq!(
            config_error(&[("BT_UI_VERSION", value)]),
            "BT_UI_VERSION must be a clean non-empty ASCII value"
        );
    }
    let (result, _) = render_with(
        &[
            ("BT_BATCH_SIZE", "\u{663}"),
            ("BT_CLIENT_PREFETCH_GAP_MS", "\u{ff11}\u{ff10}"),
        ],
        &absent(),
    );
    assert!(result.is_ok());
}

#[test]
fn integer_strings_beyond_python_limit_are_an_uncaught_failure() {
    let long = format!("{}5", "0".repeat(4300));
    assert!(matches!(
        render_with(&[("BT_BATCH_SIZE", &long)], &absent()).0,
        Err(ProxyError::Internal)
    ));
    let ok = format!("{}5", "0".repeat(4299));
    assert!(render_with(&[("BT_BATCH_SIZE", &ok)], &absent()).0.is_ok());
}

#[test]
fn urlsplit_port_and_netloc_quirks_follow_python_3_11() {
    for (value, message) in [
        (
            "http://h:65536",
            "BT_API_UPSTREAM must be an exact http(s) origin",
        ),
        ("http://h:0", "BT_API_UPSTREAM contains an invalid port"),
        (
            "http://h:0080",
            "BT_API_UPSTREAM must contain only a host and optional port",
        ),
        (
            "http://h:",
            "BT_API_UPSTREAM must contain only a host and optional port",
        ),
        (
            "http://[1.2.3.4]",
            "BT_API_UPSTREAM must be an exact http(s) origin",
        ),
        (
            "http://[::1]x",
            "BT_API_UPSTREAM must be an exact http(s) origin",
        ),
        ("http://a_-", "BT_API_UPSTREAM contains an invalid hostname"),
    ] {
        assert_eq!(
            config_error(&[("BT_API_UPSTREAM", value)]),
            message,
            "{value}"
        );
    }
    for value in [
        "http://h?",
        "http://h#",
        "HTTP://H.Example.TEST:8080/",
        "http://[2001:DB8::1%Eth0]",
    ] {
        assert!(
            render_with(&[("BT_API_UPSTREAM", value)], &absent())
                .0
                .is_ok(),
            "{value}"
        );
    }
}

#[test]
fn edge_peers_are_canonical_sorted_text_and_ipv6_is_rejected() {
    assert_eq!(
        parse_edge_trusted_proxies("192.0.2.10, 192.0.2.9/32,192.0.2.10").unwrap(),
        ["192.0.2.10", "192.0.2.9"]
    );
    for value in [
        "::1",
        "::ffff:192.0.2.1/128",
        "192.0.2.1/032",
        "01.2.3.4",
        " 192.0.2.1",
        "192.0.2.1\u{a0}",
    ] {
        assert!(parse_edge_trusted_proxies(value).is_err(), "{value:?}");
    }
}

#[test]
fn default_gateway_warning_never_prints_the_peer() {
    let directory = tempdir::Dir::new("route");
    let route = directory.0.join("route");
    fs::write(
        &route,
        "Iface\tDestination\tGateway\neth0\t00000000\t010019AC\t0003\n\
         eth0\t00000000\tNOTHEX\t0003\neth0\t00000000\t010019ACAC\t0003\neth0\t00000000\t-1\t0003\n",
    )
    .unwrap();
    let mut system = absent();
    system.route_file = route;
    let (result, warnings) = render_with(
        &[("BT_EDGE_TRUSTED_PROXIES", "192.0.2.8, 172.25.0.1")],
        &system,
    );
    assert!(result.is_ok());
    assert_eq!(warnings.len(), 1);
    assert!(warnings[0].contains("BT_EDGE_TRUSTED_PROXIES") && warnings[0].contains("gateway"));
    assert!(!warnings[0].contains("172.25.0.1"));
    for peers in ["172.25.0.5", "192.0.2.8"] {
        assert!(
            render_with(&[("BT_EDGE_TRUSTED_PROXIES", peers)], &system)
                .1
                .is_empty()
        );
    }
    assert!(
        render_with(&[("BT_EDGE_TRUSTED_PROXIES", "172.25.0.1")], &absent())
            .1
            .is_empty()
    );
}

#[test]
fn atomic_write_failure_leaves_no_temporary_file_and_keeps_the_target() {
    let directory = tempdir::Dir::new("atomic");
    let blocked = directory.0.join("blocked");
    fs::create_dir(&blocked).unwrap();
    assert!(atomic_write(&blocked, "rendered configuration").is_err());
    assert!(blocked.is_dir());
    assert_eq!(fs::read_dir(&directory.0).unwrap().count(), 1);

    let target = directory.0.join("kept");
    fs::write(&target, "old").unwrap();
    atomic_write(&target, "new").unwrap();
    assert_eq!(fs::read_to_string(&target).unwrap(), "new");
    assert_eq!(fs::metadata(&target).unwrap().mode() & 0o777, 0o600);
    assert_eq!(fs::read_dir(&directory.0).unwrap().count(), 2);
}
