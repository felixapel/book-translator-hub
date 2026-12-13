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

#[test]
fn frozen_shell_port_edge_spellings() {
    // Recorded from ddcaa33 docker-entrypoint.sh validate_ports run under sh
    // (the `ports` rows of reference-m1-shell.json pin the same parser):
    // 1-5 ASCII digits with decimal value 1..=65535 accept -- leading zeros
    // bind decimal (gunicorn int()s the string: 0080 -> 80) -- and every
    // other spelling exits 78. The bare int() in server.py __main__ serves
    // only the dev path; production binds through the entrypoint-validated
    // PORT (gunicorn --bind), which is what Config::parse mirrors.
    let cases: [(&str, Option<u16>); 11] = [
        ("99999", None),
        ("0080", Some(80)),
        ("00080", Some(80)),
        ("000080", None),
        ("+80", None),
        ("80 ", None),
        ("8_0", None),
        ("\u{0668}\u{0660}", None),
        ("00000", None),
        ("09999", Some(9999)),
        ("70000", None),
    ];
    for (raw, expected) in cases {
        for carrier in ["PORT", "API_PORT", "BT_API_PORT"] {
            let env = Environment::from([
                ("BT_API_TOKEN".into(), "synthetic-test-token".into()),
                (carrier.into(), raw.to_owned()),
            ]);
            match (Config::parse(&env), expected) {
                (Ok(config), Some(port)) => assert_eq!(config.api_port, port, "{carrier}={raw:?}"),
                (Err(error), None) => assert_eq!(error.to_string(), "PORT", "{carrier}={raw:?}"),
                (got, _) => panic!("{carrier}={raw:?}: expected {expected:?}, got {got:?}"),
            }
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

#[test]
fn m2_storage_is_explicit_and_reopens_only_its_private_marked_root() {
    let root = Scratch::new();
    let mut env = Environment::from([
        ("BT_RUNTIME_ENGINE".into(), "rust-candidate".into()),
        ("BT_API_TOKEN".into(), "synthetic-test-token".into()),
        ("BT_CANDIDATE_PORT".into(), "19091".into()),
        (
            "BT_CANDIDATE_DATA_ROOT".into(),
            root.0.to_str().unwrap().into(),
        ),
        ("BT_CANDIDATE_STORAGE".into(), "isolated-m2".into()),
    ]);
    let policy = CandidateConfig::parse(&env).unwrap().m2.unwrap();
    assert_eq!(policy.store.ttl_days, 90);
    assert_eq!(policy.store.max_entries, 100000);
    assert_eq!(policy.store.hit_flush_threshold, 100);
    assert_eq!(policy.export.total_chars, 1048576);
    assert_eq!(policy.metadata.glossary_term, 200);
    for name in [
        "BT_CACHE_TTL_DAYS",
        "BT_CACHE_MAX_ENTRIES",
        "BT_CACHE_HIT_FLUSH_THRESHOLD",
        "BT_GLOSSARY_MAX_ENTRIES",
        "BT_GLOSSARY_MAX_TENANT_ENTRIES",
        "BT_GLOSSARY_MAX_TERM_CHARS",
        "BT_FEEDBACK_MAX_ENTRIES",
        "BT_FEEDBACK_MAX_TENANT_ENTRIES",
        "BT_FEEDBACK_MAX_KEY_CHARS",
        "BT_MAX_EXPORT_PARAGRAPHS",
        "BT_MAX_EXPORT_TOTAL_CHARS",
        "BT_MAX_EXPORT_TITLE_CHARS",
    ] {
        for invalid in ["invalid", "0", "-1"] {
            env.insert(name.into(), invalid.into());
            assert!(CandidateConfig::parse(&env).is_err(), "{name}: {invalid}");
        }
        env.insert(name.into(), "1024".into());
        // Title's isolated candidate cap is 500.
        assert_eq!(
            CandidateConfig::parse(&env).is_ok(),
            name != "BT_MAX_EXPORT_TITLE_CHARS"
        );
        env.remove(name);
    }
    let unknown = root.0.join("synthetic-unrelated");
    fs::write(&unknown, "fixture").unwrap();
    assert!(CandidateConfig::parse(&env).is_err());
    assert_eq!(fs::read_to_string(&unknown).unwrap(), "fixture");
    fs::remove_file(unknown).unwrap();
    bth_candidate::private_artifacts::initialize_m2_root(&root.0).unwrap();
    assert!(CandidateConfig::parse(&env).is_ok());
    env.remove("BT_CANDIDATE_STORAGE");
    assert!(CandidateConfig::parse(&env).is_err());
    fs::remove_file(root.0.join("candidate-m2.marker")).unwrap();
}

#[test]
fn glossary_feedback_limits_match_unbounded_env_int() {
    // Outcomes recorded from the frozen ddcaa33 glossary.py/feedback.py on
    // the Python 3.11.15 reference interpreter (fresh subprocess per case):
    // all six settings are env_int(name, default) -- strip + int, minimum 1,
    // no maximum. 50001 / 500001 / 4097 / 10^6 / 2^31 / 2^63-1 / 2^63 /
    // 10^30 and 4300 digits import and then serve writes (entry limits are
    // Python compares against COUNT(*), never bound to SQL, so >= 2^63
    // raises no OverflowError; term/key limits compare against len()).
    // 4301 digits, "" and malformed values fail at import, i.e. startup.
    // Spellings " 42 ", "+42", "4_2", Arabic-indic 42 and "\x1c42" all read
    // as 42 through the strip-first env_int. Rust saturates only at its
    // field widths (i64::MAX / usize::MAX), which no real count or term
    // length can reach, preserving every observable outcome.
    let root = Scratch::new();
    bth_candidate::private_artifacts::initialize_m2_root(&root.0).unwrap();
    let mut env = Environment::from([
        ("BT_RUNTIME_ENGINE".into(), "rust-candidate".into()),
        ("BT_API_TOKEN".into(), "synthetic-test-token".into()),
        ("BT_CANDIDATE_PORT".into(), "19093".into()),
        (
            "BT_CANDIDATE_DATA_ROOT".into(),
            root.0.to_str().unwrap().into(),
        ),
        ("BT_CANDIDATE_STORAGE".into(), "isolated-m2".into()),
    ]);
    let metadata = |env: &Environment| CandidateConfig::parse(env).unwrap().m2.unwrap().metadata;
    let entry_field = |metadata: &bth_candidate::storage::MetadataLimits, name: &str| match name {
        "BT_GLOSSARY_MAX_ENTRIES" => metadata.glossary_book,
        "BT_GLOSSARY_MAX_TENANT_ENTRIES" => metadata.glossary_tenant,
        "BT_FEEDBACK_MAX_ENTRIES" => metadata.feedback_book,
        _ => metadata.feedback_tenant,
    };
    for (name, above_cap, above_cap_value) in [
        ("BT_GLOSSARY_MAX_ENTRIES", "50001", 50001),
        ("BT_GLOSSARY_MAX_TENANT_ENTRIES", "500001", 500001),
        ("BT_FEEDBACK_MAX_ENTRIES", "50001", 50001),
        ("BT_FEEDBACK_MAX_TENANT_ENTRIES", "500001", 500001),
    ] {
        let cases: Vec<(String, i64)> = vec![
            (above_cap.into(), above_cap_value),
            ("1000000".into(), 1_000_000),
            ("9223372036854775807".into(), i64::MAX),
            ("9223372036854775808".into(), i64::MAX),
            ("1000000000000000000000000000000".into(), i64::MAX),
            ("9".repeat(4300), i64::MAX),
        ];
        for (value, expected) in cases {
            env.insert(name.into(), value.clone());
            assert_eq!(
                entry_field(&metadata(&env), name),
                expected,
                "{name}={} digits",
                value.len()
            );
            env.remove(name);
        }
    }
    for name in ["BT_GLOSSARY_MAX_TERM_CHARS", "BT_FEEDBACK_MAX_KEY_CHARS"] {
        let term_field = |metadata: &bth_candidate::storage::MetadataLimits| match name {
            "BT_GLOSSARY_MAX_TERM_CHARS" => metadata.glossary_term,
            _ => metadata.feedback_key,
        };
        let cases: Vec<(String, usize)> = vec![
            ("4097".into(), 4097),
            ("1000000".into(), 1_000_000),
            ("2147483648".into(), 2_147_483_648),
            ("9223372036854775808".into(), 9_223_372_036_854_775_808),
            ("1000000000000000000000000000000".into(), usize::MAX),
            ("9".repeat(4300), usize::MAX),
        ];
        for (value, expected) in cases {
            env.insert(name.into(), value.clone());
            assert_eq!(
                term_field(&metadata(&env)),
                expected,
                "{name}={} digits",
                value.len()
            );
            env.remove(name);
        }
    }
    for name in [
        "BT_GLOSSARY_MAX_ENTRIES",
        "BT_GLOSSARY_MAX_TENANT_ENTRIES",
        "BT_GLOSSARY_MAX_TERM_CHARS",
        "BT_FEEDBACK_MAX_ENTRIES",
        "BT_FEEDBACK_MAX_TENANT_ENTRIES",
        "BT_FEEDBACK_MAX_KEY_CHARS",
    ] {
        for value in [format!("1{}", "0".repeat(4300)), String::new()] {
            env.insert(name.into(), value);
            assert!(CandidateConfig::parse(&env).is_err(), "{name}");
            env.remove(name);
        }
    }
    for spelling in [" 42 ", "+42", "4_2", "\u{0664}\u{0662}", "\u{1c}42"] {
        env.insert("BT_GLOSSARY_MAX_ENTRIES".into(), spelling.into());
        assert_eq!(metadata(&env).glossary_book, 42, "{spelling:?}");
        env.remove("BT_GLOSSARY_MAX_ENTRIES");
    }
    fs::remove_file(root.0.join("candidate-m2.marker")).unwrap();
}

#[test]
fn m3_translation_requires_explicit_opt_in_on_top_of_m2_storage() {
    let root = Scratch::new();
    let mut env = Environment::from([
        ("BT_RUNTIME_ENGINE".into(), "rust-candidate".into()),
        ("BT_API_TOKEN".into(), "synthetic-test-token".into()),
        ("BT_CANDIDATE_PORT".into(), "19092".into()),
        (
            "BT_CANDIDATE_DATA_ROOT".into(),
            root.0.to_str().unwrap().into(),
        ),
        ("LLM_PROVIDER".into(), "local".into()),
        ("LLM_FALLBACK_PROVIDER".into(), "openai".into()),
        (
            "LLM_FALLBACK_API_KEY".into(),
            "synthetic-fallback-secret".into(),
        ),
    ]);
    // Provider settings are refused without the translation opt-in, and the
    // opt-in is refused without isolated M2 storage or with another value.
    assert!(CandidateConfig::parse(&env).is_err());
    env.insert("BT_CANDIDATE_TRANSLATION".into(), "isolated-m3".into());
    assert!(CandidateConfig::parse(&env).is_err());
    env.insert("BT_CANDIDATE_STORAGE".into(), "isolated-m2".into());
    env.insert("BT_CANDIDATE_TRANSLATION".into(), "isolated-m2".into());
    assert!(CandidateConfig::parse(&env).is_err());
    env.insert("BT_CANDIDATE_TRANSLATION".into(), "isolated-m3".into());
    let candidate = CandidateConfig::parse(&env).unwrap();
    let m3 = candidate.m3.as_ref().expect("M3 enabled");
    assert_eq!(m3.providers.primary.name(), "local");
    assert!(!format!("{candidate:?}").contains("synthetic-fallback-secret"));
    // Invalid provider or translator settings fail startup rather than a request.
    env.insert("BT_TIMEOUT".into(), "invalid".into());
    assert!(CandidateConfig::parse(&env).is_err());
    env.remove("BT_TIMEOUT");
    env.insert("LLM_FALLBACK_API_KEY".into(), String::new());
    assert!(CandidateConfig::parse(&env).is_err());
    // M2 alone keeps translation disabled.
    for name in [
        "BT_CANDIDATE_TRANSLATION",
        "LLM_PROVIDER",
        "LLM_FALLBACK_PROVIDER",
        "LLM_FALLBACK_API_KEY",
    ] {
        env.remove(name);
    }
    assert!(CandidateConfig::parse(&env).unwrap().m3.is_none());
    fs::remove_file(root.0.join("candidate-m2.marker")).ok();
}

fn settings_env(pairs: &[(&str, &str)]) -> Environment {
    pairs
        .iter()
        .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
        .collect()
}

#[test]
fn translator_settings_defaults_match_reference_translator_py() {
    // Values read from the frozen translator.py (and confirmed by importing it).
    use bth_candidate::provider::TranslatorSettings;
    let s = TranslatorSettings::parse(&Environment::new()).unwrap();
    assert_eq!(s.timeout, 60);
    assert_eq!(s.max_concurrent, 2);
    assert_eq!(s.batch_size, 5);
    assert_eq!(s.batch_source_token_budget, 0);
    assert_eq!(s.max_tokens, 4096);
    assert_eq!(s.batch_max_tokens, 8192);
    assert_eq!(s.output_token_factor, 2.0);
    assert_eq!(s.output_token_floor, 256);
    assert_eq!(s.context_window, 0);
    assert_eq!(s.singleflight_max_entries, 1024);
    assert_eq!(s.glossary_max_terms_in_prompt, 50);
    assert_eq!(s.max_upstream_inflight, 2);
    assert_eq!(s.upstream_queue_timeout, 15.0);
    assert_eq!(s.request_max_attempts, 20);
    assert_eq!(s.request_max_input_bytes, 5_000_000);
    assert_eq!(s.request_max_output_tokens, 163_840);
    assert_eq!(s.request_deadline, 90.0);
    assert_eq!(s.max_upstream_response_bytes, 1_048_576);
}

#[test]
fn invalid_numeric_limits_are_rejected_naming_the_setting() {
    // The exact list from test_provider_budget.py::test_invalid_numeric_limits_fail_at_import.
    use bth_candidate::provider::TranslatorSettings;
    for (name, value) in [
        ("BT_OUTPUT_TOKEN_FACTOR", "0"),
        ("BT_OUTPUT_TOKEN_FACTOR", "-1"),
        ("BT_OUTPUT_TOKEN_FACTOR", "inf"),
        ("BT_OUTPUT_TOKEN_FACTOR", "nan"),
        ("BT_REQUEST_DEADLINE_SECONDS", "inf"),
        ("BT_REQUEST_DEADLINE_SECONDS", "nan"),
        ("BT_UPSTREAM_QUEUE_TIMEOUT", "inf"),
        ("BT_UPSTREAM_QUEUE_TIMEOUT", "nan"),
        ("BT_MAX_UPSTREAM_RESPONSE_BYTES", "0"),
        ("BT_BATCH_SOURCE_TOKEN_BUDGET", "-1"),
    ] {
        let error = TranslatorSettings::parse(&settings_env(&[(name, value)]))
            .expect_err(&format!("{name}={value} must be rejected"));
        assert!(error.to_string().contains(name), "{name}={value}: {error}");
    }
}

#[test]
fn output_cap_never_exceeds_the_ceiling_even_when_the_floor_is_larger() {
    // Reference `_output_cap("x", 64)` is min(64, max(1, 256, 258)) == 64.
    use bth_candidate::{
        provider::{Providers, TranslatorSettings},
        translate::Translator,
    };
    let env = settings_env(&[("LLM_PROVIDER", "local"), ("LLM_MODEL", "synthetic-model")]);
    let translator = Translator::new(
        TranslatorSettings::parse(&env).unwrap(),
        Providers::parse(&env).unwrap(),
    );
    assert_eq!(translator.settings.output_token_floor, 256);
    assert_eq!(translator.output_cap("x", 64), 64);
    assert_eq!(translator.output_cap("x", 1000), 258);
}
