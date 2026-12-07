use bth_candidate::config::Config;
use std::collections::BTreeMap;

#[test]
fn token_configuration_defaults_to_reference_limits() {
    let mut env = BTreeMap::new();
    env.insert("BT_API_TOKEN".to_owned(), "synthetic-test-token".to_owned());
    let config = Config::parse(&env).unwrap();
    assert_eq!(config.max_content_length, 2 * 1024 * 1024);
    assert_eq!(config.max_paragraph_chars, 8000);
    assert_eq!(config.max_batch_paragraphs, 50);
    assert_eq!(config.scope_max_chars, 512);
    assert_eq!(config.api_port, 8390);
}

use bth_candidate::config::{CandidateConfig, Environment};
use serde_json::Value;
use std::{fs, os::unix::fs::DirBuilderExt, path::PathBuf};

const CONFIG_FIXTURE: &str =
    include_str!("../../../../tests/parity/fixtures/reference-configuration.json");
const SHELL_FIXTURE: &str =
    include_str!("../../../../tests/parity/fixtures/reference-m1-shell.json");

fn fixture_env(overrides: &Value) -> Environment {
    let mut env = Environment::from([("BT_API_TOKEN".into(), "synthetic-test-token".into())]);
    for (name, val) in overrides.as_object().unwrap() {
        if let Some(s) = val.as_str() {
            env.insert(name.clone(), s.to_owned());
        } else {
            assert!(val.is_null());
            env.remove(name);
        }
    }
    env
}

#[test]
fn frozen_m1_configuration_vectors() {
    let fixture: Value = serde_json::from_str(CONFIG_FIXTURE).unwrap();
    let mut count = 0;
    for case in fixture["cases"].as_array().unwrap() {
        let id = case["id"].as_str().unwrap();
        let supported_invalid = [
            "BT_MAX_CONTENT_LENGTH",
            "BT_MAX_PARAGRAPH_CHARS",
            "BT_MAX_BATCH_PARAGRAPHS",
            "BT_CACHE_SCOPE_MAX_CHARS",
            "BT_BATCH_SIZE",
            "BT_REQUEST_MAX_ATTEMPTS",
            "BT_AUTH_MAX_INFLIGHT_PER_CLIENT",
            "BT_AUTH_RATE_LIMIT_PER_MINUTE",
            "BT_RATE_LIMIT_PER_MINUTE",
            "BT_RATE_LIMIT_MAX_CLIENTS",
            "BT_RATE_LIMIT_RETRY_AFTER",
            "BT_MAX_UPSTREAM_INFLIGHT",
            "BT_UPSTREAM_QUEUE_TIMEOUT",
            "BT_REQUEST_DEADLINE_SECONDS",
        ]
        .iter()
        .any(|name| id == format!("{name}-invalid-number"));
        if !(supported_invalid
            || id.starts_with("m1-")
            || matches!(
                id,
                "defaults"
                    | "missing-operator-token"
                    | "origin-list"
                    | "origin-list-malformed"
                    | "trusted-proxy-list"
                    | "trusted-proxy-host"
                    | "trust-proxy-default-explicit"
                    | "batch-size-over-limit"
                    | "batch-size-over-api-limit"
                    | "attempt-budget-too-low"
                    | "deadline-derived"
                    | "zero-queue-timeout"
            ))
        {
            continue;
        }
        count += 1;
        let env = fixture_env(&case["environment_overrides"]);
        let expected = &case["result"];
        let got = Config::parse(&env);
        assert_eq!(
            got.is_ok(),
            expected["accepted"].as_bool().unwrap(),
            "{id}: {got:?}"
        );
        if let Err(error) = &got {
            let diagnostic = expected["diagnostic"].as_str().unwrap();
            let overrides = case["environment_overrides"].as_object().unwrap();
            let named: Vec<_> = overrides
                .keys()
                .filter(|name| diagnostic.contains(name.as_str()))
                .collect();
            if !named.is_empty() {
                assert!(
                    named
                        .iter()
                        .any(|name| error.to_string().contains(name.as_str())),
                    "{id}: wrong setting in candidate diagnostic"
                );
            } else if overrides.len() == 1 {
                assert!(
                    error.to_string().contains(overrides.keys().next().unwrap()),
                    "{id}: missing setting in candidate diagnostic"
                );
            }
        }
        if let Ok(config) = got {
            let projection = config.reference_projection();
            for (key, found) in projection.as_object().unwrap() {
                if key == "numeric" {
                    for (name, val) in found.as_object().unwrap() {
                        assert_eq!(*val, expected["numeric"][name], "{id}: {name}");
                    }
                } else {
                    assert_eq!(*found, expected[key], "{id}: {key}");
                }
            }
        }
    }
    assert_eq!(count, 94, "tracked M1 startup slice changed");
}

#[test]
fn frozen_shell_api_port_aliases() {
    let fixture: Value = serde_json::from_str(SHELL_FIXTURE).unwrap();
    for case in fixture["ports"].as_array().unwrap() {
        let env = fixture_env(&case["environment"]);
        let got = Config::parse(&env);
        assert_eq!(got.is_ok(), case["exit_code"] == 0, "{}", case["id"]);
        if let Ok(config) = got {
            assert_eq!(
                config.api_port.to_string(),
                case["api_port"].as_str().unwrap()
            );
        }
    }
}

struct Scratch(PathBuf);
impl Scratch {
    fn new() -> Self {
        let path =
            std::env::temp_dir().join(format!("bth-candidate-test-{}", uuid::Uuid::new_v4()));
        fs::DirBuilder::new().mode(0o700).create(&path).unwrap();
        Self(path)
    }
}
impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir(&self.0);
    }
}

#[test]
fn local_launch_gate_requires_opt_in_and_private_empty_data_root() {
    let root = Scratch::new();
    let mut env = Environment::from([("BT_API_TOKEN".into(), "synthetic-test-token".into())]);
    assert!(CandidateConfig::parse(&env).is_err());
    env.insert("BT_RUNTIME_ENGINE".into(), "rust-candidate".into());
    env.insert("BT_CANDIDATE_PORT".into(), "19090".into());
    env.insert(
        "BT_CANDIDATE_DATA_ROOT".into(),
        root.0.to_str().unwrap().into(),
    );
    let candidate = CandidateConfig::parse(&env).unwrap();
    assert!(candidate.listen.ip().is_loopback());
    assert_eq!(candidate.listen.port(), 19090);
    env.insert("BT_TRUSTED_PROXIES".into(), "127.0.0.1/32".into());
    assert!(CandidateConfig::parse(&env).is_err());
    env.remove("BT_TRUSTED_PROXIES");
    env.insert("BT_CACHE_DIR".into(), root.0.to_str().unwrap().into());
    assert!(CandidateConfig::parse(&env).is_err());
    env.remove("BT_CACHE_DIR");
    let marker = root.0.join("synthetic-existing-file");
    fs::write(&marker, b"synthetic fixture").unwrap();
    assert!(CandidateConfig::parse(&env).is_err());
    fs::remove_file(marker).unwrap();
    assert!(!format!("{candidate:?}").contains("synthetic-test-token"));
}
