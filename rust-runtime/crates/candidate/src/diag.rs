//! Privacy-safe, single-line diagnostic formatting mirroring Python logging.
//!
//! # Python mirror: `server.py::after_request_hook`
//!
//! `server.py` registers `after_request_hook(response)` with
//! `@app.after_request`. It records the HTTP status metric, computes
//! `elapsed_ms` as `int((time.monotonic() - request.start_time) * 1000)`,
//! and logs at info level, verbatim:
//!
//! ```text
//! req=%s method=%s path=%s status=%d elapsed=%dms
//! ```
//!
//! with the request id (`request.request_id`, or `"unknown"`), the HTTP
//! method (`request.method`), the request path (`request.path`, which
//! excludes the query string), the response status code, and the elapsed
//! milliseconds. It also sets the `X-Request-ID` response header. The
//! Rust mirror here only formats and emits the log line via
//! [`format_request_line`] / [`log_request`]; setting the `X-Request-ID`
//! header remains the caller's responsibility, as it is in the HTTP layer.
//!
//! # Python mirror: `translator.py` provider error logging
//!
//! `translator.py` logs provider failures without ever logging provider
//! response bodies, credentials, or exception messages. Its warning lines
//! include `provider=%s status=%s attempt=%d/%d error_type=%s` (per-attempt
//! failures in `_call_provider`), `provider=%s exhausted status=%s
//! error_type=%s` and `provider=%s terminal error_type=%s` (in `_complete`).
//! The sanitized triple is carried by `_ProviderCallError`, which retains
//! only `provider`, `status_code`, and `error_type` (for example
//! `type(exc).__name__`) "only for retry decisions/logging". The same
//! error-type-only discipline appears in lines such as
//! `Group translation failed error_type=%s` and
//! `recovery metric sink failed error_type=%s`.
//!
//! [`format_provider_line`] / [`log_provider_call`] mirror that triple as
//! `provider={provider} status={status} error_type={error_type}`. The
//! retry attempt counter is omitted because the contracted signature has
//! no attempt parameters.
//!
//! # Privacy and log-injection hardening over the Python originals
//!
//! The Python lines interpolate `request.path` and provider/error-type
//! strings directly. This module hardens that boundary because paths and
//! tokens may be caller- or peer-controlled:
//!
//! - [`sanitize_path`] strips the query string from the first `?` onward,
//!   so secrets such as `?book_id=...` or `?token=...` never reach a log
//!   line, replaces ASCII and non-ASCII control characters with `?`, and
//!   truncates to at most 128 characters.
//! - [`sanitize_token`] replaces whitespace and control characters with
//!   `_` and truncates to at most 64 characters. It is applied to the
//!   method, provider, and error-type fields.
//!
//! Together these neutralize CRLF (`\r`, `\n`) log injection: a value such
//! as `GET\r\nFAKE` cannot forge a second log line. For ordinary inputs
//! (a normal method, path, provider, and error type) the output is exactly
//! the Python-shaped line.

use uuid::Uuid;

/// Maximum characters kept from a sanitized request path.
const MAX_PATH_CHARS: usize = 128;

/// Maximum characters kept from a sanitized token (method, provider,
/// or error type).
const MAX_TOKEN_CHARS: usize = 64;

/// Strip the query string, neutralize control characters, and truncate.
///
/// Everything from the first `?` onward is dropped. Every control
/// character (bytes below `0x20`, `0x7f`, and the non-ASCII controls
/// `0x80..=0x9f`, i.e. [`char::is_control`]) is replaced with `?`.
/// The result is at most 128 characters; truncation is by character,
/// never by byte, so multi-byte UTF-8 is never split.
pub fn sanitize_path(raw: &str) -> String {
    let mut out = String::new();
    for (kept, ch) in raw.chars().enumerate() {
        if ch == '?' || kept >= MAX_PATH_CHARS {
            break;
        }
        if ch.is_control() {
            out.push('?');
        } else {
            out.push(ch);
        }
    }
    out
}

/// Replace whitespace and control characters with `_`, then truncate.
///
/// A character is replaced when it is whitespace ([`char::is_whitespace`]),
/// a control character ([`char::is_control`], covering bytes at or below
/// `0x20` controls and `0x7f` plus non-ASCII controls), or at or below
/// `0x20` / equal to `0x7f` by code point. The result is at most 64
/// characters, truncated by character so UTF-8 is never split.
pub fn sanitize_token(raw: &str) -> String {
    let mut out = String::new();
    for (kept, ch) in raw.chars().enumerate() {
        if kept >= MAX_TOKEN_CHARS {
            break;
        }
        if ch.is_whitespace() || ch.is_control() || (ch as u32) <= 0x20 || (ch as u32) == 0x7f {
            out.push('_');
        } else {
            out.push(ch);
        }
    }
    out
}

/// Format one request line mirroring `server.py::after_request_hook`:
/// `req={request_id} method={method} path={clean_path} status={status} elapsed={elapsed_ms}ms`.
///
/// `method` is sanitized with [`sanitize_token`] and `path` with
/// [`sanitize_path`]; for normal inputs the output is unchanged.
pub fn format_request_line(
    request_id: Uuid,
    method: &str,
    path: &str,
    status: u16,
    elapsed_ms: u128,
) -> String {
    format!(
        "req={request_id} method={} path={} status={status} elapsed={elapsed_ms}ms",
        sanitize_token(method),
        sanitize_path(path),
    )
}

/// Emit one request line to stderr via [`format_request_line`].
pub fn log_request(request_id: Uuid, method: &str, path: &str, status: u16, elapsed_ms: u128) {
    eprintln!(
        "{}",
        format_request_line(request_id, method, path, status, elapsed_ms)
    );
}

/// Format one provider line mirroring `translator.py` provider error
/// logging: `provider={provider} status={status} error_type={error_type}`.
///
/// Both `provider` and `error_type` are sanitized with [`sanitize_token`];
/// for normal inputs the output is unchanged.
pub fn format_provider_line(provider: &str, status: u16, error_type: &str) -> String {
    format!(
        "provider={} status={status} error_type={}",
        sanitize_token(provider),
        sanitize_token(error_type),
    )
}

/// Emit one provider line to stderr via [`format_provider_line`].
pub fn log_provider_call(provider: &str, status: u16, error_type: &str) {
    eprintln!("{}", format_provider_line(provider, status, error_type));
}

fn format_opt_i32(value: Option<i32>) -> String {
    match value {
        Some(v) => v.to_string(),
        None => "none".to_string(),
    }
}

/// Format one worker exit line:
/// `event=worker_exit reason={reason} code={code} signal={signal} rapid_failures={rapid_failures}`.
///
/// `reason` is sanitized with [`sanitize_token`]; `code` and `signal`
/// are rendered via [`format_opt_i32`].
pub fn format_worker_exit_line(
    reason: &str,
    code: Option<i32>,
    signal: Option<i32>,
    rapid_failures: usize,
) -> String {
    format!(
        "event=worker_exit reason={} code={} signal={} rapid_failures={rapid_failures}",
        sanitize_token(reason),
        format_opt_i32(code),
        format_opt_i32(signal),
    )
}

/// Emit one worker exit line to stderr via [`format_worker_exit_line`].
pub fn log_worker_exit(
    reason: &str,
    code: Option<i32>,
    signal: Option<i32>,
    rapid_failures: usize,
) {
    eprintln!(
        "{}",
        format_worker_exit_line(reason, code, signal, rapid_failures)
    );
}

/// Format one child exit line:
/// `event=child_exit child={child} code={code} signal={signal}`.
///
/// `child` is sanitized with [`sanitize_token`]; `code` and `signal`
/// are rendered via [`format_opt_i32`].
pub fn format_child_exit_line(child: &str, code: Option<i32>, signal: Option<i32>) -> String {
    format!(
        "event=child_exit child={} code={} signal={}",
        sanitize_token(child),
        format_opt_i32(code),
        format_opt_i32(signal),
    )
}

/// Emit one child exit line to stderr via [`format_child_exit_line`].
pub fn log_child_exit(child: &str, code: Option<i32>, signal: Option<i32>) {
    eprintln!("{}", format_child_exit_line(child, code, signal));
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_id() -> Uuid {
        Uuid::from_u128(1)
    }

    // -- exact formatting ------------------------------------------------

    #[test]
    fn request_line_exact_for_normal_inputs() {
        assert_eq!(
            format_request_line(test_id(), "GET", "/health", 200, 12),
            "req=00000000-0000-0000-0000-000000000001 method=GET path=/health status=200 elapsed=12ms"
        );
    }

    #[test]
    fn request_line_exact_with_parseable_uuid() {
        let id = Uuid::parse_str("123e4567-e89b-12d3-a456-426614174000").unwrap();
        assert_eq!(
            format_request_line(id, "POST", "/translate", 503, 0),
            "req=123e4567-e89b-12d3-a456-426614174000 method=POST path=/translate status=503 elapsed=0ms"
        );
    }

    #[test]
    fn provider_line_exact_for_normal_inputs() {
        assert_eq!(
            format_provider_line("ollama", 503, "ConnectionError"),
            "provider=ollama status=503 error_type=ConnectionError"
        );
    }

    #[test]
    fn provider_line_exact_with_zero_status() {
        assert_eq!(
            format_provider_line("openai", 0, "Timeout"),
            "provider=openai status=0 error_type=Timeout"
        );
    }

    // -- query stripping ---------------------------------------------------

    #[test]
    fn path_query_string_is_stripped() {
        assert_eq!(sanitize_path("/books/1?book_id=secret"), "/books/1");
        assert_eq!(sanitize_path("/x?token=abc&book_id=secret"), "/x");
    }

    #[test]
    fn request_line_never_contains_query_secret() {
        let line = format_request_line(test_id(), "GET", "/books/1?book_id=secret", 200, 3);
        assert_eq!(
            line,
            "req=00000000-0000-0000-0000-000000000001 method=GET path=/books/1 status=200 elapsed=3ms"
        );
        assert!(!line.contains("secret"));
        assert!(!line.contains('?'));
    }

    #[test]
    fn path_without_query_is_unchanged_and_leading_question_mark_empties() {
        assert_eq!(sanitize_path("/a/b-c_d.txt"), "/a/b-c_d.txt");
        assert_eq!(sanitize_path("?book_id=secret"), "");
        assert_eq!(sanitize_path(""), "");
        // Only the first '?' starts the query; later ones are dropped too.
        assert_eq!(sanitize_path("/a?x=1?y=2"), "/a");
    }

    // -- CRLF / control neutralization ------------------------------------

    #[test]
    fn path_crlf_is_neutralized_with_question_marks() {
        assert_eq!(sanitize_path("/x\r\nFAKE"), "/x??FAKE");
        assert_eq!(sanitize_path("/x\nFAKE"), "/x?FAKE");
        assert_eq!(sanitize_path("/x\rFAKE"), "/x?FAKE");
        assert_eq!(sanitize_path("/x\tFAKE"), "/x?FAKE");
        assert_eq!(sanitize_path("/x\x00\x1f\x7fFAKE"), "/x???FAKE");
        // Non-ASCII control (NEL, U+0085) is also replaced.
        assert_eq!(sanitize_path("/x\u{85}FAKE"), "/x?FAKE");
    }

    #[test]
    fn request_line_crlf_in_path_cannot_forge_a_line() {
        let line = format_request_line(test_id(), "GET", "/x\r\nFAKE status=999", 200, 1);
        assert!(!line.contains('\r'));
        assert!(!line.contains('\n'));
        // The embedded space is preserved in a path (only < 0x20 is
        // replaced), but no new log line can be forged.
        assert_eq!(
            line,
            "req=00000000-0000-0000-0000-000000000001 method=GET path=/x??FAKE status=999 status=200 elapsed=1ms"
        );
    }

    #[test]
    fn token_crlf_and_whitespace_become_underscores() {
        assert_eq!(sanitize_token("GET\r\nFAKE"), "GET__FAKE");
        assert_eq!(sanitize_token("a b\tc\nd\re"), "a_b_c_d_e");
        assert_eq!(sanitize_token("a\x00b\x1fc\x7fd"), "a_b_c_d");
        assert_eq!(sanitize_token("Connection Error"), "Connection_Error");
    }

    #[test]
    fn request_line_sanitizes_method() {
        let line = format_request_line(test_id(), "GET\r\nFAKE", "/health", 200, 12);
        assert!(!line.contains('\r'));
        assert!(!line.contains('\n'));
        assert_eq!(
            line,
            "req=00000000-0000-0000-0000-000000000001 method=GET__FAKE path=/health status=200 elapsed=12ms"
        );
    }

    #[test]
    fn provider_line_sanitizes_provider_and_error_type() {
        let line = format_provider_line("evil\r\nFAKE", 500, "Bad\nError");
        assert!(!line.contains('\r'));
        assert!(!line.contains('\n'));
        assert_eq!(line, "provider=evil__FAKE status=500 error_type=Bad_Error");
    }

    #[test]
    fn normal_tokens_are_unchanged() {
        assert_eq!(sanitize_token("GET"), "GET");
        assert_eq!(sanitize_token("ollama"), "ollama");
        assert_eq!(sanitize_token("ConnectionError"), "ConnectionError");
        assert_eq!(sanitize_token("my-provider_1.2"), "my-provider_1.2");
        assert_eq!(sanitize_token(""), "");
    }

    // -- truncation ---------------------------------------------------------

    #[test]
    fn path_truncates_to_at_most_128_chars() {
        let raw = "a".repeat(200);
        let clean = sanitize_path(&raw);
        assert_eq!(clean.chars().count(), 128);
        assert_eq!(clean, "a".repeat(128));

        // Exactly 128 is kept whole; 129 loses only the last char.
        let exact = "b".repeat(128);
        assert_eq!(sanitize_path(&exact), exact);
        let over = "b".repeat(129);
        assert_eq!(sanitize_path(&over).chars().count(), 128);
    }

    #[test]
    fn path_truncation_counts_chars_not_bytes() {
        // 'é' is two bytes in UTF-8; 200 of them truncate to 128 chars.
        let raw = "é".repeat(200);
        let clean = sanitize_path(&raw);
        assert_eq!(clean.chars().count(), 128);
        assert_eq!(clean.len(), 256);
    }

    #[test]
    fn request_line_path_truncates_to_128_chars() {
        let raw_path = format!("/{}", "a".repeat(200));
        let line = format_request_line(test_id(), "GET", &raw_path, 200, 5);
        let expected_path = format!("/{}", "a".repeat(127));
        assert_eq!(
            line,
            format!(
                "req=00000000-0000-0000-0000-000000000001 method=GET path={expected_path} status=200 elapsed=5ms"
            )
        );
    }

    #[test]
    fn token_truncates_to_at_most_64_chars() {
        let raw = "p".repeat(100);
        let clean = sanitize_token(&raw);
        assert_eq!(clean.chars().count(), 64);
        assert_eq!(clean, "p".repeat(64));

        let exact = "q".repeat(64);
        assert_eq!(sanitize_token(&exact), exact);
    }

    #[test]
    fn provider_line_truncates_provider_and_error_type() {
        let line = format_provider_line(&"p".repeat(100), 500, &"e".repeat(100));
        assert_eq!(
            line,
            format!(
                "provider={} status=500 error_type={}",
                "p".repeat(64),
                "e".repeat(64)
            )
        );
    }

    #[test]
    fn truncation_happens_after_query_strip_boundary() {
        // A '?' beyond the limit is dropped by the strip anyway, and a
        // '?' inside the limit ends the kept prefix.
        let raw = format!("{}?secret", "a".repeat(200));
        assert_eq!(sanitize_path(&raw), "a".repeat(128));
        let raw = format!("{}?secret", "a".repeat(10));
        assert_eq!(sanitize_path(&raw), "a".repeat(10));
    }

    // -- worker / child exit lines -----------------------------------------

    #[test]
    fn format_opt_i32_renders_some_and_none() {
        assert_eq!(format_opt_i32(Some(0)), "0");
        assert_eq!(format_opt_i32(Some(1)), "1");
        assert_eq!(format_opt_i32(Some(-1)), "-1");
        assert_eq!(format_opt_i32(None), "none");
    }

    #[test]
    fn worker_exit_line_exact_for_normal_inputs() {
        assert_eq!(
            format_worker_exit_line("exited", Some(0), None, 0),
            "event=worker_exit reason=exited code=0 signal=none rapid_failures=0"
        );
        assert_eq!(
            format_worker_exit_line("signaled", None, Some(9), 3),
            "event=worker_exit reason=signaled code=none signal=9 rapid_failures=3"
        );
        assert_eq!(
            format_worker_exit_line("failed", Some(1), Some(2), 5),
            "event=worker_exit reason=failed code=1 signal=2 rapid_failures=5"
        );
        assert_eq!(
            format_worker_exit_line("unknown", None, None, 0),
            "event=worker_exit reason=unknown code=none signal=none rapid_failures=0"
        );
    }

    #[test]
    fn child_exit_line_exact_for_normal_inputs() {
        assert_eq!(
            format_child_exit_line("worker", Some(0), None),
            "event=child_exit child=worker code=0 signal=none"
        );
        assert_eq!(
            format_child_exit_line("worker", None, Some(15)),
            "event=child_exit child=worker code=none signal=15"
        );
        assert_eq!(
            format_child_exit_line("sidecar", None, None),
            "event=child_exit child=sidecar code=none signal=none"
        );
    }

    #[test]
    fn worker_exit_line_sanitizes_reason_crlf_and_whitespace() {
        let line = format_worker_exit_line("bad\r\nFAKE reason", Some(1), None, 1);
        assert!(!line.contains('\r'));
        assert!(!line.contains('\n'));
        assert_eq!(
            line,
            "event=worker_exit reason=bad__FAKE_reason code=1 signal=none rapid_failures=1"
        );
        assert_eq!(
            format_worker_exit_line("a b\tc\nd", None, None, 0),
            "event=worker_exit reason=a_b_c_d code=none signal=none rapid_failures=0"
        );
    }

    #[test]
    fn child_exit_line_sanitizes_child_crlf_and_whitespace() {
        let line = format_child_exit_line("evil\r\nFAKE child", Some(2), None);
        assert!(!line.contains('\r'));
        assert!(!line.contains('\n'));
        assert_eq!(
            line,
            "event=child_exit child=evil__FAKE_child code=2 signal=none"
        );
        assert_eq!(
            format_child_exit_line("a b\tc", None, Some(9)),
            "event=child_exit child=a_b_c code=none signal=9"
        );
    }

    #[test]
    fn exit_lines_handle_edge_values_without_panic() {
        assert_eq!(format_opt_i32(Some(i32::MIN)), "-2147483648");
        assert_eq!(format_opt_i32(Some(i32::MAX)), "2147483647");
        assert_eq!(
            format_worker_exit_line("edge", Some(i32::MIN), Some(i32::MAX), 0),
            "event=worker_exit reason=edge code=-2147483648 signal=2147483647 rapid_failures=0"
        );
        assert_eq!(
            format_worker_exit_line("edge", Some(i32::MAX), Some(i32::MIN), usize::MAX),
            "event=worker_exit reason=edge code=2147483647 signal=-2147483648 rapid_failures=18446744073709551615"
        );
        assert_eq!(
            format_child_exit_line("edge", Some(i32::MIN), Some(i32::MAX)),
            "event=child_exit child=edge code=-2147483648 signal=2147483647"
        );
        assert_eq!(
            format_child_exit_line("", Some(i32::MAX), None),
            "event=child_exit child= code=2147483647 signal=none"
        );
    }

    #[test]
    fn exit_log_wrappers_do_not_panic() {
        log_worker_exit("exited\r\nFAKE", Some(i32::MIN), None, usize::MAX);
        log_worker_exit("signaled", None, Some(i32::MAX), 0);
        log_child_exit("child\r\nFAKE", None, Some(9));
        log_child_exit("", Some(0), None);
    }

    // -- log_* wrappers ------------------------------------------------------

    #[test]
    fn log_wrappers_do_not_panic() {
        // eprintln! output cannot be captured portably here; the exact
        // formatting is asserted via the format_* counterparts above and
        // the wrappers are exercised for panic-freedom on hostile input.
        log_request(test_id(), "GET\r\nFAKE", "/x?book_id=secret", 200, 1);
        log_provider_call("evil\r\nFAKE", 500, "Bad Error");
        log_request(test_id(), "GET", "/health", 200, 0);
        log_provider_call("ollama", 200, "");
    }
}
