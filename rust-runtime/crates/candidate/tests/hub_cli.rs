//! The `bth-hub` binary's startup contract that needs no container paths.
use std::process::Output;

#[path = "support/unprivileged.rs"]
mod unprivileged;

fn hub(args: &[&str], environment: &[(&str, &str)]) -> Output {
    unprivileged::command(env!("CARGO_BIN_EXE_bth-hub"))
        .args(args)
        .env_clear()
        .envs(environment.iter().copied())
        .output()
        .unwrap()
}

#[test]
fn configuration_failures_exit_78_with_a_value_free_message() {
    for args in [
        &[][..],
        &["--healthcheck"],
        &["--healthcheck-providers"],
        &["--nope"],
    ] {
        let output = hub(
            args,
            &[
                ("BT_ENABLE_CWA", "true"),
                (
                    "BT_CWA_PUBLIC_ORIGIN",
                    "https://secret-host.example.test:badport",
                ),
            ],
        );
        assert_eq!(output.status.code(), Some(78), "{args:?}");
        let stderr = String::from_utf8(output.stderr).unwrap();
        assert!(stderr.starts_with("[hub] ERROR: "), "{stderr}");
        assert!(!stderr.contains("secret-host"), "{stderr}");
        assert!(output.stdout.is_empty());
    }
    let none = hub(&[], &[]);
    assert_eq!(none.status.code(), Some(78));
    assert_eq!(
        String::from_utf8(none.stderr).unwrap(),
        "[hub] ERROR: at least one reader must be enabled\n"
    );
}

#[test]
fn unsupported_arguments_are_rejected_after_the_configuration_parses() {
    let environment = [
        ("BT_ENABLE_CWA", "true"),
        ("BT_CWA_PUBLIC_ORIGIN", "https://books.example.test"),
        ("BT_CWA_READER_UPSTREAM", "http://calibre-web:8083"),
        ("BT_CWA_READER_VERSION", "4.0.6"),
        ("BT_CWA_AUTH_PROFILE", "reader-session"),
        (
            "BT_CWA_READER_CONNECTOR_ID",
            "01234567-89ab-4cde-8123-0123456789ab",
        ),
        ("BT_CWA_PUBLISHED_PORT", "8385"),
        ("LLM_PROVIDER", "gemini"),
        ("LLM_MODEL", "m"),
        ("LLM_API_KEY", "synthetic-secret"),
    ];
    let output = hub(&["--bogus"], &environment);
    assert_eq!(output.status.code(), Some(78));
    let stderr = String::from_utf8(output.stderr).unwrap();
    assert_eq!(stderr, "[hub] ERROR: unsupported hub runtime argument\n");
    assert!(!stderr.contains("synthetic-secret"));
}
