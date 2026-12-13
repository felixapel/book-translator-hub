use super::*;
use std::os::unix::ffi::OsStringExt;

fn invoke(args: &[&str]) -> (u8, String, String) {
    let args: Vec<OsString> = args.iter().map(OsString::from).collect();
    let (mut out, mut err) = (Vec::new(), Vec::new());
    let code = run(&args, &mut out, &mut err);
    (
        code,
        String::from_utf8(out).unwrap(),
        String::from_utf8(err).unwrap(),
    )
}

/// Expected values come from `email.message.Message.get_content_type()`.
#[test]
fn content_type_matches_python_get_content_type() {
    let cases: [(Option<&[u8]>, &str); 10] = [
        (None, "text/plain"),
        (Some(b"text/html"), "text/html"),
        (Some(b"TEXT/HTML; charset=x"), "text/html"),
        (Some(b"  text/html ;a=b"), "text/html"),
        (Some(b"text"), "text/plain"),
        (Some(b"text/html/x"), "text/plain"),
        (Some(b""), "text/plain"),
        (Some(b"/"), "/"),
        (Some(b"a/b;c/d"), "a/b"),
        (Some(b"text/html;"), "text/html"),
    ];
    for (value, expected) in cases {
        assert_eq!(content_type(value), expected, "{value:?}");
    }
}

/// Expected exit codes come from `python3 bt_admin.py` on the same argv.
#[test]
fn grammar_exit_codes_match_python() {
    let usage = "bt-admin: unsupported invocation\n";
    let cases: [(&[&str], u8); 18] = [
        (&[], 64),
        (&["2", "image-version", "x"], 64),
        (&["01", "probe-http", "http://127.0.0.1:1/"], 64),
        (&["1"], 64),
        (&["1", "frobnicate"], 64),
        (&["1", "prepare-data", "a", "1", "2", "3"], 64),
        (&["1", "prepare-data", "a", "1"], 64),
        (&["1", "prepare-data", "a", "-1", "2"], 64),
        (&["1", "prepare-data", "a", "", "2"], 64),
        (&["1", "prepare-data", "a", "١٢", "2"], 64),
        (&["1", "prepare-hub-data", "a", "1", "2"], 64),
        (&["1", "prepare-hub-data", "a", "x", "2", "bogus"], 64),
        (&["1", "inspect-hub-keys", "a", "1"], 64),
        (&["1", "verify-hub-data", "a"], 64),
        (&["1", "remove-credential", "a", "other"], 64),
        (&["1", "probe-reader-auth", "other", "http://x"], 64),
        (&["1", "probe-providers", "x"], 64),
        (&["1", "probe-hub-providers", "x"], 64),
    ];
    for (args, expected) in cases {
        assert_eq!(
            invoke(args),
            (expected, String::new(), usage.to_owned()),
            "{args:?}"
        );
    }
}

#[test]
fn reader_list_rejections_exit_three_without_output() {
    for args in [
        &["1", "prepare-hub-data", "a", "1", "2", "cwa", "cwa"][..],
        &["1", "prepare-hub-data", "a", "1", "2", "cwa", "other"],
        &["1", "remove-hub-keys", "a", "cwa", "cwa"],
        &["1", "remove-hub-keys", "a", "other"],
        &["1", "inspect-hub-keys", "a", "1", "kavita", "kavita"],
        &["1", "verify-hub-data", "a", "cwa", "../cwa"],
    ] {
        assert_eq!(invoke(args), (3, String::new(), String::new()), "{args:?}");
    }
}

#[test]
fn non_utf8_argument_is_a_usage_error() {
    let args = vec![
        OsString::from("1"),
        OsString::from("probe-http"),
        OsString::from_vec(vec![0xff, 0xfe]),
    ];
    let (mut out, mut err) = (Vec::new(), Vec::new());
    assert_eq!(run(&args, &mut out, &mut err), 64);
    assert!(out.is_empty());
    assert_eq!(err, b"bt-admin: unsupported invocation\n");
}

#[test]
fn failure_message_is_generic() {
    let (code, out, err) = invoke(&["1", "remove-hub-keys", "/definitely/not/here", "cwa"]);
    assert_eq!((code, out.as_str()), (1, ""));
    assert_eq!(err, "bt-admin: operation failed\n");
}
