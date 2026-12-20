//! `bth-hub`: Rust port of the frozen `hub_runtime.py` (reference revision
//! ddcaa33): fail-closed configuration of the universal hub, preflight,
//! child supervision and the two container healthchecks.
//!
//! The configuration projection (`HubConfig::from_environment` and
//! `process_specs`) is checked against `reference-m5-hub.json`. Documented
//! adaptations from the Python reference:
//! - Every reader environment carries `BT_RUNTIME_ENGINE=rust`, the Rust API's
//!   production-mode selector. The API child is `/app/bth-candidate serve`; the
//!   gunicorn `--timeout` disappears because the Rust supervisor derives its
//!   watchdog from `BT_REQUEST_DEADLINE_SECONDS`. The deadline is still
//!   validated by [`process_specs`], so a malformed deadline fails the same
//!   way (after the readers are prepared, exactly where Python fails).
//! - The reader preflight runs `bth-candidate init-storage` instead of
//!   `python -c "from cache import init_db; ..."`.
//! - `--healthcheck` does not follow redirects (`urllib` would); a redirect is
//!   unhealthy. The 4 s limit is a total deadline per probe (`urllib` applies
//!   it to every socket operation) and ambient proxy variables are ignored.
//! - OS and child-process error text is not echoed: only static messages and
//!   `strerror` text reach the log, never paths, argv or environment values.
//! - The supervisor reacts to SIGTERM/SIGINT immediately instead of at the next
//!   one-second poll.
//! - A failure the reference does not catch (a traceback, exit 1) exits 1
//!   with `[hub] ERROR: unexpected failure`.
//! - `bth-hub` refuses to run as root (exit 78), like every candidate
//!   process (ADR-002); `hub_runtime.py` has no such check. This includes
//!   `--healthcheck` and `bt-admin probe-hub-providers` run as uid 0.
use crate::{
    admin::fetch,
    auth::python_ip,
    config::python_float,
    persistence::{python_lower, python_strip},
    proxy_config::{
        Environ, ProxyError, SystemFiles, check_bracketed_host, parse_edge_trusted_proxies,
        render_outputs,
    },
};
use rustix::process::{Pid, Signal, geteuid, kill_process};
use std::{
    cmp::Ordering,
    collections::BTreeSet,
    ffi::OsString,
    fmt, fs, io,
    io::Write,
    net::IpAddr,
    os::unix::{
        fs::{DirBuilderExt, MetadataExt},
        process::ExitStatusExt,
    },
    path::{Path, PathBuf},
    process::Stdio,
    time::Duration,
};
use tokio::{
    process::{Child, Command},
    signal::unix::{SignalKind, signal},
    time::{sleep, timeout},
};

/// Exit status for configuration and startup failures (`EX_CONFIG`).
pub const EX_CONFIG: u8 = 78;
pub const CANDIDATE_BIN: &str = "/app/bth-candidate";
pub const NGINX_BIN: &str = "nginx";
const NGINX_MAIN_CONF: &str = "/app/proxy/nginx-main.conf";
const HEALTHCHECK_TIMEOUT: Duration = Duration::from_secs(4);
const PROVIDER_PROBE_TIMEOUT: Duration = Duration::from_secs(120);

const READERS: [&str; 2] = ["cwa", "kavita"];
const KAVITA_CERTIFIED_CONTRACTS: [(&str, &str); 3] = [
    ("0.9.0.2", "kavita-0.9.0.2-epub-v1"),
    ("0.9.1.4", "kavita-0.9.1.4-epub-v1"),
    ("0.9.2.0", "kavita-0.9.2.0-epub-v1"),
];
const PROVIDER_OVERRIDES: [(&str, &str); 12] = [
    ("LLM_PROVIDER", "LLM_PROVIDER"),
    ("LLM_MODEL", "LLM_MODEL"),
    ("LLM_API_KEY", "LLM_API_KEY"),
    ("LLM_CUSTOM_ENDPOINT", "LLM_CUSTOM_ENDPOINT"),
    ("LLM_CUSTOM_API_KEY", "LLM_CUSTOM_API_KEY"),
    ("LLM_FALLBACK_PROVIDER", "LLM_FALLBACK_PROVIDER"),
    ("LLM_FALLBACK_MODEL", "LLM_FALLBACK_MODEL"),
    ("LLM_FALLBACK_API_KEY", "LLM_FALLBACK_API_KEY"),
    (
        "LLM_FALLBACK_CUSTOM_ENDPOINT",
        "LLM_FALLBACK_CUSTOM_ENDPOINT",
    ),
    ("LLM_FALLBACK_CUSTOM_API_KEY", "LLM_FALLBACK_CUSTOM_API_KEY"),
    ("LOCAL_URL", "BT_LOCAL_URL"),
    ("LOCAL_ALLOWED_IPV6", "BT_LOCAL_ALLOWED_IPV6"),
];
const PROCESS_KEYS: &[&str] = &[
    "HOME",
    "LANG",
    "LC_ALL",
    "PATH",
    "PYTHONDONTWRITEBYTECODE",
    "PYTHONPATH",
    "TZ",
    "BT_ALLOW_PRIVATE_LAN",
    "BT_API_TOKEN",
    "BT_AUTH_MAX_INFLIGHT_PER_CLIENT",
    "BT_AUTH_RATE_LIMIT_PER_MINUTE",
    "BT_BATCH_MAX_TOKENS",
    "BT_BATCH_SIZE",
    "BT_BATCH_SOURCE_TOKEN_BUDGET",
    "BT_CACHE_HARDEN_EXISTING_DIR",
    "BT_CACHE_HIT_FLUSH_THRESHOLD",
    "BT_CACHE_MAX_ENTRIES",
    "BT_CACHE_OPERATOR_GROUP_ACCESS",
    "BT_CACHE_SCOPE_MAX_CHARS",
    "BT_CACHE_TTL_DAYS",
    "BT_CONTEXT_WINDOW",
    "BT_GLOSSARY_MAX_ENTRIES",
    "BT_GLOSSARY_MAX_TENANT_ENTRIES",
    "BT_GLOSSARY_MAX_TERM_CHARS",
    "BT_GLOSSARY_MAX_TERMS_IN_PROMPT",
    "BT_FEEDBACK_MAX_ENTRIES",
    "BT_FEEDBACK_MAX_TENANT_ENTRIES",
    "BT_FEEDBACK_MAX_KEY_CHARS",
    "BT_CLIENT_PREFETCH_GAP_MS",
    "BT_MAX_BATCH_PARAGRAPHS",
    "BT_MAX_CONTENT_LENGTH",
    "BT_MAX_PARAGRAPH_CHARS",
    "BT_MAX_TOKENS",
    "BT_MAX_UPSTREAM_RESPONSE_BYTES",
    "BT_OUTPUT_TOKEN_FACTOR",
    "BT_OUTPUT_TOKEN_FLOOR",
    "BT_RATE_LIMIT_MAX_CLIENTS",
    "BT_RATE_LIMIT_PER_MINUTE",
    "BT_RATE_LIMIT_RETRY_AFTER",
    "BT_REQUEST_DEADLINE_SECONDS",
    "BT_REQUEST_MAX_ATTEMPTS",
    "BT_REQUEST_MAX_INPUT_BYTES",
    "BT_REQUEST_MAX_OUTPUT_TOKENS",
    "BT_READER_AUTH_MAX_RESPONSE_BYTES",
    "BT_READER_AUTH_TIMEOUT_SECONDS",
    "BT_SESSION_MAX_ENTRIES",
    "BT_SESSION_TTL_SECONDS",
    "BT_SINGLEFLIGHT_MAX_ENTRIES",
    "BT_TIMEOUT",
    "BT_UPSTREAM_QUEUE_TIMEOUT",
    // Values of `PROVIDER_OVERRIDES`.
    "LLM_PROVIDER",
    "LLM_MODEL",
    "LLM_API_KEY",
    "LLM_CUSTOM_ENDPOINT",
    "LLM_CUSTOM_API_KEY",
    "LLM_FALLBACK_PROVIDER",
    "LLM_FALLBACK_MODEL",
    "LLM_FALLBACK_API_KEY",
    "LLM_FALLBACK_CUSTOM_ENDPOINT",
    "LLM_FALLBACK_CUSTOM_API_KEY",
    "BT_LOCAL_URL",
    "BT_LOCAL_ALLOWED_IPV6",
];
const PROVIDERS: [&str; 10] = [
    "local",
    "openai",
    "anthropic",
    "gemini",
    "groq",
    "together",
    "minimax",
    "deepseek",
    "openrouter",
    "openai-compatible",
];
/// Code points above U+007F whose NFKC form contains one of `/?#@:`; Python's
/// `urlsplit` rejects a netloc holding any of them (`_checknetloc`). Derived
/// from `unicodedata` 14.0.0 of the reference interpreter.
pub(crate) const NFKC_URL_DELIMITERS: [u32; 19] = [
    0x2047, 0x2048, 0x2049, 0x2100, 0x2101, 0x2105, 0x2106, 0x2a74, 0xfe13, 0xfe16, 0xfe55, 0xfe56,
    0xfe5f, 0xfe6b, 0xff03, 0xff0f, 0xff1a, 0xff1f, 0xff20,
];
/// First code point of every Unicode 14 `Nd` run (ten consecutive digits);
/// `str.isdecimal()` and `int(text, 10)` accept all of them.
const DECIMAL_RUNS: &[u32] = &[
    0x30, 0x660, 0x6f0, 0x7c0, 0x966, 0x9e6, 0xa66, 0xae6, 0xb66, 0xbe6, 0xc66, 0xce6, 0xd66,
    0xde6, 0xe50, 0xed0, 0xf20, 0x1040, 0x1090, 0x17e0, 0x1810, 0x1946, 0x19d0, 0x1a80, 0x1a90,
    0x1b50, 0x1bb0, 0x1c40, 0x1c50, 0xa620, 0xa8d0, 0xa900, 0xa9d0, 0xa9f0, 0xaa50, 0xabf0, 0xff10,
    0x104a0, 0x10d30, 0x11066, 0x110f0, 0x11136, 0x111d0, 0x112f0, 0x11450, 0x114d0, 0x11650,
    0x116c0, 0x11730, 0x118e0, 0x11950, 0x11c50, 0x11d50, 0x11da0, 0x16a60, 0x16ac0, 0x16b50,
    0x1d7ce, 0x1d7d8, 0x1d7e2, 0x1d7ec, 0x1d7f6, 0x1e140, 0x1e2f0, 0x1e950, 0x1fbf0,
];
/// Python raises `ValueError` for integer strings with more digits than this.
const MAX_STR_DIGITS: usize = 4300;

// ------------------------------------------------------------------- errors

#[derive(Debug, PartialEq, Eq)]
pub enum HubError {
    /// `HubConfigError`/`ProxyConfigError`/`OSError`/`SubprocessError`: exit 78.
    Config(String),
    /// A failure the reference does not catch (a traceback, exit 1).
    Internal,
}

impl fmt::Display for HubError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Config(message) => formatter.write_str(message),
            Self::Internal => formatter.write_str("unexpected failure"),
        }
    }
}

fn fail<T>(message: impl Into<String>) -> Result<T, HubError> {
    Err(HubError::Config(message.into()))
}

fn os_error(error: &io::Error) -> HubError {
    HubError::Config(error.to_string())
}

// ------------------------------------------------------------------ helpers

fn var<'a>(env: &'a Environ, name: &str) -> &'a str {
    env.get(name).map_or("", String::as_str)
}

fn boolean(env: &Environ, name: &str) -> Result<bool, HubError> {
    match env.get(name).map_or("false", String::as_str) {
        "true" => Ok(true),
        "false" => Ok(false),
        _ => fail(format!("{name} must be exactly true or false")),
    }
}

fn required<'a>(name: &str, value: &'a str) -> Result<&'a str, HubError> {
    if value.is_empty()
        || value != value.trim_matches(|c: char| c.is_ascii_whitespace() || c == '\x0b')
        || !value.is_ascii()
        || value.bytes().any(|b| b < 32 || b == 127)
    {
        return fail(format!("{name} must be one clean non-empty ASCII value"));
    }
    Ok(value)
}

fn digit_value(character: char) -> Option<u8> {
    let code = character as u32;
    let run = DECIMAL_RUNS.partition_point(|start| *start <= code);
    let digit = code - DECIMAL_RUNS[run.checked_sub(1)?];
    u8::try_from(digit).ok().filter(|d| *d <= 9)
}

/// `str.isdecimal()` then `int(text, 10)`: the canonical ASCII digits without
/// leading zeros, `None` when the text is not decimal, `Internal` beyond
/// Python's integer-string digit cap (an uncaught `ValueError`).
fn decimal(text: &str) -> Result<Option<String>, HubError> {
    if text.is_empty() {
        return Ok(None);
    }
    let mut digits = String::new();
    for character in text.chars() {
        match digit_value(character) {
            Some(value) => digits.push(char::from(b'0' + value)),
            None => return Ok(None),
        }
    }
    if digits.len() > MAX_STR_DIGITS {
        return Err(HubError::Internal);
    }
    let trimmed = digits.trim_start_matches('0');
    Ok(Some(
        if trimmed.is_empty() { "0" } else { trimmed }.to_owned(),
    ))
}

// Arbitrary-size natural numbers as canonical digit strings: the reference's
// `int` is unbounded and the allocations are echoed back as `str(int)`.
fn compare(left: &str, right: &str) -> Ordering {
    left.len().cmp(&right.len()).then_with(|| left.cmp(right))
}

fn add(left: &str, right: &str) -> String {
    let (left, right) = (left.as_bytes(), right.as_bytes());
    let (mut sum, mut carry) = (Vec::new(), 0u8);
    for index in 0..left.len().max(right.len()) {
        let at = |text: &[u8]| {
            text.len()
                .checked_sub(index + 1)
                .map_or(0, |i| text[i] - b'0')
        };
        let digit = at(left) + at(right) + carry;
        sum.push(b'0' + digit % 10);
        carry = digit / 10;
    }
    if carry > 0 {
        sum.push(b'0' + carry);
    }
    sum.reverse();
    String::from_utf8(sum).expect("ASCII digits")
}

/// `divmod(value, divisor)` for a small divisor.
fn divmod(value: &str, divisor: u32) -> (String, u32) {
    let (mut quotient, mut remainder) = (String::new(), 0u32);
    for byte in value.bytes() {
        let current = remainder * 10 + u32::from(byte - b'0');
        quotient.push(char::from(
            b'0' + u8::try_from(current / divisor).expect("one digit"),
        ));
        remainder = current % divisor;
    }
    let trimmed = quotient.trim_start_matches('0');
    (
        if trimmed.is_empty() { "0" } else { trimmed }.to_owned(),
        remainder,
    )
}

fn positive_int(env: &Environ, name: &str, default: &str) -> Result<String, HubError> {
    let raw = env.get(name).map_or(default, String::as_str);
    match decimal(raw)? {
        Some(value) if value != "0" => Ok(value),
        _ => fail(format!("{name} must be a positive integer")),
    }
}

fn bounded_int(
    env: &Environ,
    name: &str,
    default: u64,
    minimum: u64,
    maximum: u64,
) -> Result<u64, HubError> {
    let fallback = default.to_string();
    let raw = env.get(name).map_or(fallback.as_str(), String::as_str);
    let digits = decimal(raw)?;
    let value = digits.and_then(|d| d.parse::<u64>().ok().or(Some(u64::MAX)));
    match value {
        Some(value) if (minimum..=maximum).contains(&value) => Ok(value),
        _ => fail(format!(
            "{name} must be an integer from {minimum} to {maximum}"
        )),
    }
}

/// `_worker_timeout`: the deadline must be a finite number above zero. The
/// value itself is no longer needed, the Rust API derives its own watchdog.
fn validate_request_deadline(env: &Environ) -> Result<(), HubError> {
    let raw = env
        .get("BT_REQUEST_DEADLINE_SECONDS")
        .map_or("90", String::as_str);
    // Bare `float(raw)`: `python_float` strips exactly the whitespace
    // `float()` strips, ASCII separators U+001C..U+001F included as rejects.
    let deadline = python_float(raw);
    match deadline {
        Some(deadline) if deadline.is_finite() && deadline > 0.0 => Ok(()),
        _ => fail("BT_REQUEST_DEADLINE_SECONDS must be a number greater than zero"),
    }
}

// ---------------------------------------------------------------- urlsplit

/// `urllib.parse.urlsplit` (Python 3.11.15) with the `.hostname`/`.port`
/// accessors. Any `ValueError` is `Err(())`; `.port` is evaluated lazily.
struct Split {
    scheme: String,
    netloc: String,
    path: String,
    query: String,
    fragment: String,
}

fn scheme_char(character: char) -> bool {
    character.is_ascii_alphanumeric() || matches!(character, '+' | '-' | '.')
}

fn urlsplit(url: &str) -> Result<Split, ()> {
    let url: String = url
        .trim_start_matches(|c: char| c <= ' ')
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let mut rest = url.as_str();
    let mut scheme = String::new();
    if let Some(at) = url.find(':')
        && at > 0
        && url.as_bytes()[0].is_ascii_alphabetic()
        && url[..at].chars().all(scheme_char)
    {
        scheme = url[..at].to_ascii_lowercase();
        rest = &url[at + 1..];
    }
    let mut netloc = "";
    if let Some(after) = rest.strip_prefix("//") {
        let end = after.find(['/', '?', '#']).unwrap_or(after.len());
        (netloc, rest) = (&after[..end], &after[end..]);
        let (open, close) = (netloc.contains('['), netloc.contains(']'));
        if open != close {
            return Err(());
        }
        if open {
            check_bracketed_netloc(netloc)?;
        }
    }
    let (rest, fragment) = rest.split_once('#').unwrap_or((rest, ""));
    let (path, query) = rest.split_once('?').unwrap_or((rest, ""));
    // `_checknetloc`: an NFKC expansion must not create a URL delimiter.
    if netloc
        .chars()
        .any(|c| NFKC_URL_DELIMITERS.contains(&(c as u32)))
    {
        return Err(());
    }
    Ok(Split {
        scheme,
        netloc: netloc.to_owned(),
        path: path.to_owned(),
        query: query.to_owned(),
        fragment: fragment.to_owned(),
    })
}

/// `_check_bracketed_netloc`, mirroring `_hostinfo`.
fn check_bracketed_netloc(netloc: &str) -> Result<(), ()> {
    let hostinfo = netloc.rsplit_once('@').map_or(netloc, |(_, host)| host);
    let host = match hostinfo.split_once('[') {
        Some((before, bracketed)) => {
            if !before.is_empty() {
                return Err(());
            }
            let (host, port) = bracketed.split_once(']').unwrap_or((bracketed, ""));
            if !port.is_empty() && !port.starts_with(':') {
                return Err(());
            }
            host
        }
        None => hostinfo.split_once(':').map_or(hostinfo, |(host, _)| host),
    };
    check_bracketed_host(host)
}

impl Split {
    fn hostinfo(&self) -> (&str, &str) {
        let hostinfo = self
            .netloc
            .rsplit_once('@')
            .map_or(self.netloc.as_str(), |(_, host)| host);
        match hostinfo.split_once('[') {
            Some((_, bracketed)) => {
                let (host, port) = bracketed.split_once(']').unwrap_or((bracketed, ""));
                (host, port.split_once(':').map_or("", |(_, port)| port))
            }
            None => hostinfo.split_once(':').unwrap_or((hostinfo, "")),
        }
    }

    fn has_userinfo(&self) -> bool {
        self.netloc.contains('@')
    }

    /// `.hostname`: `None` when empty, lowercased apart from an IPv6 zone.
    fn hostname(&self) -> Option<String> {
        let host = self.hostinfo().0;
        if host.is_empty() {
            return None;
        }
        Some(match host.split_once('%') {
            Some((name, zone)) => format!("{}%{zone}", python_lower(name)),
            None => python_lower(host),
        })
    }

    /// `.port`: `Err` for the `ValueError` cases.
    fn port(&self) -> Result<Option<u32>, ()> {
        let port = self.hostinfo().1;
        if port.is_empty() {
            return Ok(None);
        }
        if !port.bytes().all(|b| b.is_ascii_digit()) {
            return Err(());
        }
        let digits = port.trim_start_matches('0');
        if digits.len() > 5 {
            return Err(());
        }
        let value: u32 = if digits.is_empty() {
            0
        } else {
            digits.parse().map_err(|_| ())?
        };
        if value > 65535 {
            return Err(());
        }
        Ok(Some(value))
    }
}

/// `ipaddress.ip_address(text).is_loopback` on Python 3.11.15 (an IPv4-mapped
/// IPv6 address is loopback when its IPv4 address is); `None` when invalid.
fn ip_is_loopback(text: &str) -> Option<bool> {
    // `python_ip` applies the reference scope rule (a scope id containing
    // `/` or `%` is not an address at all); a scoped IPv4 stays rejected.
    match python_ip(text)? {
        IpAddr::V6(v6) => {
            Some(v6.is_loopback() || v6.to_ipv4_mapped().is_some_and(|v4| v4.is_loopback()))
        }
        IpAddr::V4(v4) => Some(v4.is_loopback()),
    }
}

// --------------------------------------------------------------- validators

/// `_origin`: one exact http(s) origin, optionally an upstream connection
/// target (`upstream_port`), normalised exactly as the reference does.
/// Public because the differential example binary calls it directly.
pub fn origin(name: &str, raw: &str, upstream_port: Option<u16>) -> Result<String, HubError> {
    let raw = required(name, raw)?;
    let exact = || HubError::Config(format!("{name} must be one exact http(s) origin"));
    let parsed = urlsplit(raw).map_err(|()| exact())?;
    let mut port = parsed.port().map_err(|()| exact())?;
    let hostname = parsed.hostname().unwrap_or_default();
    if !matches!(parsed.scheme.as_str(), "http" | "https")
        || hostname.is_empty()
        || parsed.has_userinfo()
        || !matches!(parsed.path.as_str(), "" | "/")
        || !parsed.query.is_empty()
        || !parsed.fragment.is_empty()
    {
        return Err(exact());
    }
    if upstream_port.is_some() && parsed.scheme != "http" {
        return fail(format!("{name} must use http for upstream connection"));
    }
    let host_only = if hostname.contains(':') {
        format!("[{hostname}]")
    } else {
        hostname.clone()
    };
    let default_port = if parsed.scheme == "https" { 443 } else { 80 };
    if upstream_port.is_none() && port == Some(default_port) {
        port = None;
    }
    let (normalized, acceptable) = match (port, upstream_port) {
        (Some(port), _) => {
            let normalized = format!("{host_only}:{port}");
            (normalized.clone(), vec![normalized])
        }
        (None, Some(upstream)) => (
            format!("{host_only}:{upstream}"),
            vec![format!("{host_only}:{upstream}"), host_only.clone()],
        ),
        (None, None) => (
            host_only.clone(),
            vec![host_only.clone(), format!("{host_only}:{default_port}")],
        ),
    };
    let netloc = parsed.netloc.to_ascii_lowercase();
    if !acceptable
        .iter()
        .any(|candidate| candidate.to_ascii_lowercase() == netloc)
    {
        return fail(format!("{name} must contain one exact authority"));
    }
    if upstream_port.is_none()
        && parsed.scheme != "https"
        && hostname != "localhost"
        && ip_is_loopback(&hostname) != Some(true)
    {
        return fail(format!(
            "{name} requires HTTPS outside loopback development"
        ));
    }
    Ok(format!("{}://{normalized}", parsed.scheme))
}

/// `_connector_id`: a canonical (lowercase, hyphenated) UUID.
fn connector_id(name: &str, raw: &str) -> Result<String, HubError> {
    let value = required(name, raw)?;
    let groups: Vec<&str> = value.split('-').collect();
    let canonical = groups.len() == 5
        && groups.iter().zip([8, 4, 4, 4, 12]).all(|(group, length)| {
            group.len() == length
                && group
                    .bytes()
                    .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
        });
    if !canonical {
        return fail(format!("{name} must be a canonical UUID"));
    }
    Ok(value.to_owned())
}

/// `validate_reader_identity_header`.
/// Public because the differential example binary calls it directly.
pub fn identity_header(value: &str) -> Result<String, String> {
    const MANAGED: [&str; 18] = [
        "authorization",
        "connection",
        "content-length",
        "cookie",
        "forwarded",
        "host",
        "transfer-encoding",
        "upgrade",
        "user-agent",
        "x-authentik-groups",
        "x-authentik-uid",
        "x-bt-roles",
        "x-bt-subject",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-port",
        "x-forwarded-proto",
        "x-real-ip",
    ];
    let bytes = value.as_bytes();
    let valid = value.is_ascii()
        && (1..=64).contains(&bytes.len())
        && bytes[0].is_ascii_alphanumeric()
        && bytes[1..]
            .iter()
            .all(|b| b.is_ascii_alphanumeric() || *b == b'-');
    if !valid {
        return Err("BT_CWA_IDENTITY_HEADER must be one bounded HTTP header name".to_owned());
    }
    if MANAGED.contains(&value.to_ascii_lowercase().as_str()) {
        return Err(
            "BT_CWA_IDENTITY_HEADER conflicts with a proxy-managed security header".to_owned(),
        );
    }
    Ok(value.to_owned())
}

fn provider_environment(env: &Environ, reader: &str) -> Environ {
    let mut environment: Environ = env
        .iter()
        .filter(|(name, _)| PROCESS_KEYS.contains(&name.as_str()))
        .map(|(name, value)| (name.clone(), value.clone()))
        .collect();
    let prefix = format!("BT_{}_", reader.to_ascii_uppercase());
    for (override_name, target) in PROVIDER_OVERRIDES {
        if let Some(value) = env.get(&format!("{prefix}{override_name}")) {
            environment.insert(target.to_owned(), value.clone());
        }
    }
    environment
}

fn validate_provider_environment(environment: &Environ, reader: &str) -> Result<(), HubError> {
    if let Err(error) = crate::provider::parse_local_ipv6(var(environment, "BT_LOCAL_ALLOWED_IPV6"))
    {
        return fail(format!("{reader} {error}"));
    }
    validate_provider_role(environment, reader, "LLM_", false)?;
    validate_provider_role(environment, reader, "LLM_FALLBACK_", true)
}

fn validate_provider_role(
    environment: &Environ,
    reader: &str,
    prefix: &str,
    fallback: bool,
) -> Result<(), HubError> {
    let get = |suffix: &str| var(environment, &format!("{prefix}{suffix}"));
    let (provider, model) = (get("PROVIDER"), get("MODEL"));
    let api_key = python_strip(get("API_KEY"));
    let custom_endpoint = get("CUSTOM_ENDPOINT");
    let custom_key = python_strip(get("CUSTOM_API_KEY"));
    if fallback
        && provider.is_empty()
        && model.is_empty()
        && api_key.is_empty()
        && custom_endpoint.is_empty()
        && custom_key.is_empty()
    {
        return Ok(());
    }
    if !PROVIDERS.contains(&provider) || model.is_empty() {
        return fail(format!(
            "{reader} provider and model must be explicit and supported"
        ));
    }
    match provider {
        "local" => {
            let Ok(parsed) = urlsplit(var(environment, "BT_LOCAL_URL")) else {
                return fail(format!("{reader} local provider URL is invalid"));
            };
            if !matches!(parsed.scheme.as_str(), "http" | "https")
                || parsed.hostname().is_none()
                || parsed.has_userinfo()
                || parsed.path != "/v1/chat/completions"
                || !parsed.query.is_empty()
                || !parsed.fragment.is_empty()
                || !api_key.is_empty()
                || !custom_endpoint.is_empty()
                || !custom_key.is_empty()
            {
                return fail(format!(
                    "{reader} local provider requires one exact local endpoint and no key"
                ));
            }
        }
        "openai-compatible" => {
            let Ok(parsed) = urlsplit(custom_endpoint) else {
                return fail(format!("{reader} custom provider endpoint is invalid"));
            };
            if parsed.scheme != "https"
                || parsed.hostname().is_none()
                || parsed.has_userinfo()
                || parsed.path != "/v1/chat/completions"
                || !parsed.query.is_empty()
                || !parsed.fragment.is_empty()
                || !api_key.is_empty()
                || custom_key.is_empty()
            {
                return fail(format!(
                    "{reader} custom provider requires HTTPS endpoint and dedicated key"
                ));
            }
        }
        _ => {
            if api_key.is_empty() || !custom_endpoint.is_empty() || !custom_key.is_empty() {
                return fail(format!(
                    "{reader} remote provider requires its generic API key only"
                ));
            }
        }
    }
    Ok(())
}

/// `_allocations`: split one hub-wide budget over the enabled readers.
fn allocations(
    env: &Environ,
    readers: &[&str],
    name: &str,
    default: &str,
) -> Result<Vec<String>, HubError> {
    let total = positive_int(env, name, default)?;
    let overrides: Vec<String> = readers
        .iter()
        .map(|reader| format!("BT_{}_{}", reader.to_ascii_uppercase(), &name[3..]))
        .collect();
    let present = overrides.iter().filter(|o| env.contains_key(*o)).count();
    if present > 0 {
        if present != readers.len() {
            return fail(format!(
                "all enabled readers must define a {name} allocation"
            ));
        }
        let mut values = Vec::new();
        for override_name in &overrides {
            values.push(positive_int(env, override_name, "1")?);
        }
        let sum = values
            .iter()
            .fold("0".to_owned(), |sum, value| add(&sum, value));
        if compare(&sum, &total) == Ordering::Greater {
            return fail(format!(
                "per-reader {name} allocations exceed the hub total"
            ));
        }
        return Ok(values);
    }
    if readers.len() == 1 {
        return Ok(vec![total]);
    }
    let count = u32::try_from(readers.len()).expect("two readers");
    if compare(&total, &count.to_string()) == Ordering::Less {
        return fail(format!(
            "{name} must provide at least one slot per enabled reader"
        ));
    }
    let (base, remainder) = divmod(&total, count);
    Ok((0..count)
        .map(|index| {
            if index < remainder {
                add(&base, "1")
            } else {
                base.clone()
            }
        })
        .collect())
}

// -------------------------------------------------------------------- model

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ReaderRuntime {
    pub name: String,
    pub api_port: u16,
    pub proxy_port: u16,
    pub published_port: u32,
    pub public_origin: String,
    pub upstream: String,
    pub version: String,
    pub auth_profile: String,
    pub environment: Environ,
    pub proxy_environment: Environ,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProcessSpec {
    pub name: String,
    pub argv: Vec<String>,
    pub environment: Environ,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HubConfig {
    pub readers: Vec<ReaderRuntime>,
}

impl HubConfig {
    /// `HubConfig.from_environment`: validate everything before any process starts.
    pub fn from_environment(values: &Environ) -> Result<Self, HubError> {
        let mut enabled = Vec::new();
        for reader in READERS {
            if boolean(
                values,
                &format!("BT_ENABLE_{}", reader.to_ascii_uppercase()),
            )? {
                enabled.push(reader);
            }
        }
        if enabled.is_empty() {
            return fail("at least one reader must be enabled");
        }
        let edge_trusted_proxies =
            parse_edge_trusted_proxies(var(values, "BT_EDGE_TRUSTED_PROXIES"))
                .map_err(HubError::Config)?;
        let identity = values
            .get("BT_CWA_IDENTITY_HEADER")
            .map_or("Remote-User", String::as_str);
        let reader_identity_header = identity_header(identity).map_err(HubError::Config)?;

        let concurrency = allocations(values, &enabled, "BT_MAX_CONCURRENT", "2")?;
        let upstream_inflight = allocations(values, &enabled, "BT_MAX_UPSTREAM_INFLIGHT", "2")?;
        let batch_size = bounded_int(values, "BT_BATCH_SIZE", 5, 1, 50)?;
        let batch_source_token_budget =
            bounded_int(values, "BT_BATCH_SOURCE_TOKEN_BUDGET", 0, 0, 1_000_000)?;
        let batch_max_tokens = bounded_int(values, "BT_BATCH_MAX_TOKENS", 8192, 1, 1_000_000)?;
        let client_prefetch_gap_ms =
            bounded_int(values, "BT_CLIENT_PREFETCH_GAP_MS", 0, 0, 10_000)?;
        let max_batch_paragraphs = bounded_int(values, "BT_MAX_BATCH_PARAGRAPHS", 50, 1, 1_000)?;
        if batch_size > max_batch_paragraphs {
            return fail("BT_BATCH_SIZE must not exceed BT_MAX_BATCH_PARAGRAPHS");
        }
        let mut readers = Vec::new();
        let mut published_ports = BTreeSet::new();
        for (index, reader) in enabled.iter().enumerate() {
            readers.push(reader_runtime(
                values,
                reader,
                &ReaderLimits {
                    concurrency: &concurrency[index],
                    upstream_inflight: &upstream_inflight[index],
                    batch_size,
                    batch_source_token_budget,
                    batch_max_tokens,
                    client_prefetch_gap_ms,
                    max_batch_paragraphs,
                },
                &edge_trusted_proxies,
                &reader_identity_header,
                &mut published_ports,
            )?);
        }
        Ok(Self { readers })
    }
}

struct ReaderLimits<'a> {
    concurrency: &'a str,
    upstream_inflight: &'a str,
    batch_size: u64,
    batch_source_token_budget: u64,
    batch_max_tokens: u64,
    client_prefetch_gap_ms: u64,
    max_batch_paragraphs: u64,
}

fn reader_runtime(
    values: &Environ,
    reader: &str,
    limits: &ReaderLimits<'_>,
    edge_trusted_proxies: &[String],
    reader_identity_header: &str,
    published_ports: &mut BTreeSet<String>,
) -> Result<ReaderRuntime, HubError> {
    let upper = reader.to_ascii_uppercase();
    let prefix = format!("BT_{upper}_");
    let (expected_upstream_port, api_port, proxy_port) = if reader == "cwa" {
        (8083, 8391, 8080)
    } else {
        (5000, 8392, 8081)
    };
    let public_origin = origin(
        &format!("{prefix}PUBLIC_ORIGIN"),
        var(values, &format!("{prefix}PUBLIC_ORIGIN")),
        None,
    )?;
    // CWA_URL/KAVITA_URL (then *_UPSTREAM) stand in for a missing
    // BT_<READER>_READER_UPSTREAM; an empty alias falls through to the next.
    let upstream_key = format!("{prefix}READER_UPSTREAM");
    let upstream_raw = match values.get(&upstream_key) {
        Some(value) => value.as_str(),
        None => {
            let (url, fallback) = (format!("{upper}_URL"), format!("{upper}_UPSTREAM"));
            if values.contains_key(&url) || values.contains_key(&fallback) {
                Some(var(values, &url))
                    .filter(|value| !value.is_empty())
                    .unwrap_or_else(|| var(values, &fallback))
            } else {
                ""
            }
        }
    };
    let upstream = origin(&upstream_key, upstream_raw, Some(expected_upstream_port))?;
    let version = required(
        &format!("{prefix}READER_VERSION"),
        var(values, &format!("{prefix}READER_VERSION")),
    )?
    .to_owned();
    let kavita_contract = KAVITA_CERTIFIED_CONTRACTS
        .iter()
        .find(|(certified, _)| *certified == version)
        .map(|(_, contract)| *contract);
    if reader == "kavita" && kavita_contract.is_none() {
        return fail("Kavita reader version is not certified");
    }
    if reader == "cwa" && !cwa_version(&version) {
        return fail("CWA reader version is unsupported");
    }
    let auth_profile = required(
        &format!("{prefix}AUTH_PROFILE"),
        var(values, &format!("{prefix}AUTH_PROFILE")),
    )?
    .to_owned();
    if auth_profile != "reader-session" {
        return fail(format!("{prefix}AUTH_PROFILE is unsupported"));
    }
    let connector = connector_id(
        &format!("{prefix}READER_CONNECTOR_ID"),
        var(values, &format!("{prefix}READER_CONNECTOR_ID")),
    )?;
    let published_port = positive_int(values, &format!("{prefix}PUBLISHED_PORT"), "0")?;
    if compare(&published_port, "65535") == Ordering::Greater
        || !published_ports.insert(published_port.clone())
    {
        return fail("enabled reader published ports must be distinct");
    }
    let published_port: u32 = published_port.parse().expect("bounded by 65535");

    let mut environment = provider_environment(values, reader);
    validate_provider_environment(&environment, reader)?;
    let contract = kavita_contract.unwrap_or("cwa-epub-v1");
    let cookie_name = if public_origin.starts_with("https://") {
        format!("__Host-bt-{reader}-session")
    } else {
        format!("bt-{reader}-session")
    };
    let auth_url = if reader == "cwa" {
        format!("{upstream}/ajax/emailstat")
    } else {
        format!("{upstream}/api/Account")
    };
    for (name, value) in [
        ("PORT", api_port.to_string()),
        ("DB_PATH", format!("/app/data/{reader}/translations.db")),
        ("BT_CACHE_DIR", format!("/app/data/{reader}")),
        ("BT_AUTH_MODE", "reader_session".to_owned()),
        ("BT_READER_TYPE", reader.to_owned()),
        ("BT_READER_AUTH_URL", auth_url),
        ("BT_READER_VERSION", version.clone()),
        ("BT_READER_CONTRACT_VERSION", contract.to_owned()),
        ("BT_READER_CONNECTOR_ID", connector),
        ("BT_PUBLIC_ORIGIN", public_origin.clone()),
        ("BT_ALLOWED_ORIGINS", public_origin.clone()),
        (
            "BT_SESSION_KEY_PATH",
            format!("/app/data/{reader}/reader_session_key"),
        ),
        ("BT_SESSION_COOKIE_NAME", cookie_name.clone()),
        ("BT_TRUSTED_PROXIES", "127.0.0.1/32".to_owned()),
        ("BT_MAX_CONCURRENT", limits.concurrency.to_owned()),
        (
            "BT_MAX_UPSTREAM_INFLIGHT",
            limits.upstream_inflight.to_owned(),
        ),
        ("BT_BATCH_SIZE", limits.batch_size.to_string()),
        (
            "BT_BATCH_SOURCE_TOKEN_BUDGET",
            limits.batch_source_token_budget.to_string(),
        ),
        ("BT_BATCH_MAX_TOKENS", limits.batch_max_tokens.to_string()),
        (
            "BT_CLIENT_PREFETCH_GAP_MS",
            limits.client_prefetch_gap_ms.to_string(),
        ),
        (
            "BT_MAX_BATCH_PARAGRAPHS",
            limits.max_batch_paragraphs.to_string(),
        ),
        // The Rust API's production-mode selector (not in the reference).
        ("BT_RUNTIME_ENGINE", "rust".to_owned()),
    ] {
        environment.insert(name.to_owned(), value);
    }
    let mut proxy_environment: Environ = [
        ("BT_PROXY_NAMESPACE", reader.to_owned()),
        ("BT_PROXY_PORT", proxy_port.to_string()),
        ("BT_API_UPSTREAM", format!("http://127.0.0.1:{api_port}")),
        ("BT_PUBLIC_ORIGIN", public_origin.clone()),
        ("BT_READER_TYPE", reader.to_owned()),
        ("BT_READER_UPSTREAM", upstream.clone()),
        ("BT_READER_VERSION", version.clone()),
        ("BT_READER_CONTRACT_VERSION", contract.to_owned()),
        ("BT_BROWSER_AUTH_MODE", "reader_session".to_owned()),
        ("BT_BROWSER_CREDENTIALS", "same-origin".to_owned()),
        ("BT_SESSION_COOKIE_NAME", cookie_name),
        (
            "BT_BROWSER_CONFIG_PATH",
            format!("/tmp/nginx/browser-config-{reader}.json"),
        ),
        (
            "BT_CWA_MAX_BODY_SIZE",
            values
                .get("BT_CWA_MAX_BODY_SIZE")
                .map_or("2g", String::as_str)
                .to_owned(),
        ),
        ("BT_CWA_IDENTITY_HEADER", reader_identity_header.to_owned()),
        (
            "BT_UI_VERSION",
            values
                .get("BT_UI_VERSION")
                .map_or("dev", String::as_str)
                .to_owned(),
        ),
        ("BT_BATCH_SIZE", limits.batch_size.to_string()),
        (
            "BT_CLIENT_PREFETCH_GAP_MS",
            limits.client_prefetch_gap_ms.to_string(),
        ),
    ]
    .into_iter()
    .map(|(name, value)| (name.to_owned(), value))
    .collect();
    if !edge_trusted_proxies.is_empty() {
        proxy_environment.insert(
            "BT_EDGE_TRUSTED_PROXIES".to_owned(),
            edge_trusted_proxies.join(","),
        );
    }
    Ok(ReaderRuntime {
        name: reader.to_owned(),
        api_port,
        proxy_port,
        published_port,
        public_origin,
        upstream,
        version,
        auth_profile,
        environment,
        proxy_environment,
    })
}

/// `4\.[0-9]+\.[0-9]+` or exactly `3.1.4`.
fn cwa_version(version: &str) -> bool {
    version == "3.1.4"
        || version.strip_prefix("4.").is_some_and(|rest| {
            rest.split_once('.').is_some_and(|(minor, patch)| {
                [minor, patch]
                    .iter()
                    .all(|p| !p.is_empty() && p.bytes().all(|b| b.is_ascii_digit()))
            })
        })
}

/// `process_specs`: the exact fail-fast child process contract of one hub.
/// Fails on a malformed `BT_REQUEST_DEADLINE_SECONDS` like the reference.
pub fn process_specs(config: &HubConfig) -> Result<Vec<ProcessSpec>, HubError> {
    let mut specs = Vec::new();
    for reader in &config.readers {
        validate_request_deadline(&reader.environment)?;
        specs.push(ProcessSpec {
            name: format!("api-{}", reader.name),
            argv: vec![CANDIDATE_BIN.to_owned(), "serve".to_owned()],
            environment: reader.environment.clone(),
        });
    }
    let nginx_environment = config.readers[0]
        .environment
        .iter()
        .filter(|(name, _)| matches!(name.as_str(), "HOME" | "LANG" | "LC_ALL" | "PATH" | "TZ"))
        .map(|(name, value)| (name.clone(), value.clone()))
        .collect();
    specs.push(ProcessSpec {
        name: "nginx".to_owned(),
        argv: [
            "-c",
            NGINX_MAIN_CONF,
            "-e",
            "/dev/stderr",
            "-g",
            "daemon off;",
        ]
        .into_iter()
        .fold(vec![NGINX_BIN.to_owned()], |mut argv, argument| {
            argv.push(argument.to_owned());
            argv
        }),
        environment: nginx_environment,
    });
    Ok(specs)
}

// ---------------------------------------------------------------- preflight

/// Every filesystem location and helper binary the hub touches.
#[derive(Debug, Clone)]
pub struct HubPaths {
    pub data_root: PathBuf,
    pub runtime_dir: PathBuf,
    pub template_path: PathBuf,
    pub candidate_bin: PathBuf,
    pub nginx_bin: PathBuf,
    pub system: SystemFiles,
}

impl HubPaths {
    pub fn production() -> Self {
        Self {
            data_root: "/app/data".into(),
            runtime_dir: "/tmp/nginx".into(),
            template_path: "/app/proxy/nginx.conf.template".into(),
            candidate_bin: CANDIDATE_BIN.into(),
            nginx_bin: NGINX_BIN.into(),
            system: SystemFiles {
                resolv_conf: "/etc/resolv.conf".into(),
                hosts_file: "/etc/hosts".into(),
                route_file: "/proc/net/route".into(),
            },
        }
    }
}

/// `mkdir(mode=0o700, parents=False, exist_ok=True)`.
fn make_private_directory(path: &Path) -> io::Result<()> {
    match fs::DirBuilder::new().mode(0o700).create(path) {
        Err(error) if error.kind() == io::ErrorKind::AlreadyExists && path.is_dir() => Ok(()),
        other => other,
    }
}

fn ensure_private_directory(path: &Path, create: bool) -> Result<(), HubError> {
    if fs::symlink_metadata(path).is_ok_and(|metadata| metadata.file_type().is_symlink()) {
        return fail("hub data directories must not be symbolic links");
    }
    if create {
        make_private_directory(path).map_err(|error| os_error(&error))?;
    }
    let Ok(metadata) = fs::metadata(path) else {
        return fail("hub data directory is unavailable");
    };
    let mode = metadata.mode() & 0o7777;
    if !metadata.is_dir()
        || metadata.uid() != geteuid().as_raw()
        || !matches!(mode, 0o700 | 0o750 | 0o2700 | 0o2750)
    {
        return fail("hub data directories must be owned and privately mode 0700 or 2750");
    }
    Ok(())
}

/// Run one preflight helper to completion with exactly `environment`.
fn run_checked(
    label: &str,
    program: &Path,
    arguments: &[&str],
    environment: &Environ,
) -> Result<(), HubError> {
    let status = std::process::Command::new(program)
        .args(arguments)
        .env_clear()
        .envs(environment)
        .status()
        .map_err(|error| os_error(&error))?;
    if status.success() {
        return Ok(());
    }
    match (status.code(), status.signal()) {
        (Some(code), _) => fail(format!("{label} returned non-zero exit status {code}")),
        (None, Some(signal)) => fail(format!("{label} was terminated by signal {signal}")),
        (None, None) => fail(format!("{label} failed")),
    }
}

/// `prepare_runtime`: validate all mutable state and generated config before
/// serving traffic. Same order and checks as the reference.
pub fn prepare_runtime(config: &HubConfig, paths: &HubPaths) -> Result<(), HubError> {
    ensure_private_directory(&paths.data_root, false)?;
    let runtime = &paths.runtime_dir;
    if let Some(parent) = runtime.parent() {
        fs::create_dir_all(parent).map_err(|error| os_error(&error))?;
    }
    make_private_directory(runtime).map_err(|error| os_error(&error))?;
    for stale in [
        "proxy-cwa.conf",
        "proxy-kavita.conf",
        "browser-config-cwa.json",
        "browser-config-kavita.json",
    ] {
        match fs::remove_file(runtime.join(stale)) {
            Err(error) if error.kind() != io::ErrorKind::NotFound => {
                return Err(os_error(&error));
            }
            _ => {}
        }
    }
    for temporary in [
        "client_temp",
        "proxy_temp",
        "fastcgi_temp",
        "uwsgi_temp",
        "scgi_temp",
    ] {
        make_private_directory(&runtime.join(temporary)).map_err(|error| os_error(&error))?;
    }

    for reader in &config.readers {
        ensure_private_directory(&paths.data_root.join(&reader.name), true)?;
        let mut warnings = Vec::new();
        let rendered = render_outputs(
            &paths.template_path,
            &runtime.join(format!("proxy-{}.conf", reader.name)),
            &runtime.join(format!("browser-config-{}.json", reader.name)),
            &reader.proxy_environment,
            &paths.system,
            &mut warnings,
        );
        let mut stderr = io::stderr().lock();
        for warning in warnings {
            let _ = writeln!(stderr, "[proxy-config] WARNING: {warning}");
        }
        drop(stderr);
        rendered.map_err(|error| match error {
            ProxyError::Config(message) => HubError::Config(message),
            ProxyError::Write(_) => {
                HubError::Config("proxy configuration could not be written".to_owned())
            }
            ProxyError::Internal => HubError::Internal,
        })?;
        run_checked(
            "init-storage",
            &paths.candidate_bin,
            &["init-storage"],
            &reader.environment,
        )?;
    }

    let nginx = process_specs(config)?.pop().expect("nginx spec is last");
    run_checked(
        "nginx -t",
        &paths.nginx_bin,
        &["-t", "-c", NGINX_MAIN_CONF, "-e", "/dev/stderr"],
        &nginx.environment,
    )
}

// -------------------------------------------------------------- supervision

#[derive(Debug, Clone, Copy)]
pub struct Timing {
    /// Interval between child liveness polls.
    pub poll: Duration,
    /// Grace per child between its stop signal and SIGKILL.
    pub stop_grace: Duration,
}

pub const PRODUCTION_TIMING: Timing = Timing {
    poll: Duration::from_secs(1),
    stop_grace: Duration::from_secs(10),
};

/// Bounded reap allowance after a forced kill (SIGKILL) before giving
/// up on the handle and reporting it.
const REAP_GRACE: Duration = crate::runtime::REAP_GRACE;

/// Production supervision timing with the nested stop budget: the
/// overall stop grace sits above each reader API child's worker drain
/// (`max(120, ceil(deadline + 30)) + 60`, mirroring `runtime.rs`) plus
/// a reap margin, so busy children drain instead of being cut at a
/// fixed 10 s while the outer docker stop budget is still running.
fn production_timing(config: &HubConfig) -> Timing {
    let stop_grace = config
        .readers
        .iter()
        .map(|reader| {
            let deadline = reader
                .environment
                .get("BT_REQUEST_DEADLINE_SECONDS")
                .map_or(90.0, |raw| python_float(raw).unwrap_or(90.0));
            let drain = crate::runtime::worker_drain_budget(deadline);
            crate::runtime::worker_stop_budget(drain) + REAP_GRACE + Duration::from_secs(10)
        })
        .max()
        .unwrap_or(PRODUCTION_TIMING.stop_grace);
    Timing {
        poll: PRODUCTION_TIMING.poll,
        stop_grace,
    }
}

fn log(message: &str) {
    let _ = writeln!(io::stderr().lock(), "{message}");
}

struct Running {
    name: String,
    child: Child,
    stop_signal: Signal,
}

/// Python's `Popen.returncode`: the exit code, or minus the signal number.
fn python_returncode(status: std::process::ExitStatus) -> i32 {
    status
        .code()
        .or_else(|| status.signal().map(|signal| -signal))
        .unwrap_or(1)
}

/// The process exit status for a Python return code (`SystemExit(code)`).
pub fn exit_status(returncode: i32) -> u8 {
    u8::try_from(returncode & 0xFF).expect("masked")
}

fn spawn(spec: &ProcessSpec) -> io::Result<Child> {
    let (program, arguments) = spec
        .argv
        .split_first()
        .ok_or_else(|| io::Error::from(io::ErrorKind::InvalidInput))?;
    // Stdio is inherited, like `Popen` without redirections.
    Command::new(program)
        .args(arguments)
        .env_clear()
        .envs(&spec.environment)
        .spawn()
}

/// `_stop_processes`: send each child its signal, then reap them within
/// one overall grace budget shared by all children (they were signalled
/// together, so the budget must not stack per child past the outer
/// docker stop budget). Expiry is an explicit, logged forced kill with
/// a bounded reap. nginx drains on SIGQUIT, the APIs on SIGTERM.
async fn stop_processes(running: &mut [Running], grace: Duration) {
    for entry in running.iter() {
        if let Some(pid) = entry
            .child
            .id()
            .and_then(|id| i32::try_from(id).ok())
            .and_then(Pid::from_raw)
        {
            let _ = kill_process(pid, entry.stop_signal);
        }
    }
    let deadline = std::time::Instant::now() + grace;
    for entry in running.iter_mut() {
        let remaining = deadline.saturating_duration_since(std::time::Instant::now());
        if timeout(remaining, entry.child.wait()).await.is_err() {
            log(&format!(
                "[hub] event=forced_kill name={} budget_secs={}",
                entry.name,
                grace.as_secs()
            ));
            let _ = entry.child.start_kill();
            let reap = (deadline + REAP_GRACE).saturating_duration_since(std::time::Instant::now());
            if timeout(reap, entry.child.wait()).await.is_err() {
                log(&format!(
                    "[hub] event=forced_kill_timeout name={}",
                    entry.name
                ));
            }
        }
    }
}

fn poll_child_exit(running: &mut [Running]) -> Option<i32> {
    for entry in running.iter_mut() {
        if let Ok(Some(status)) = entry.child.try_wait() {
            let returncode = python_returncode(status);
            log(&format!(
                "[hub] event=child_exit name={} status={returncode}",
                entry.name
            ));
            crate::diag::log_child_exit(&entry.name, status.code(), status.signal());
            return Some(if returncode == 0 { 1 } else { returncode });
        }
    }
    None
}

/// Spawn in order, then poll until a child exits (`Some(returncode or 1)`) or
/// shutdown is requested (`None`).
async fn monitor(
    specs: &[ProcessSpec],
    running: &mut Vec<Running>,
    timing: Timing,
    shutdown: &mut std::pin::Pin<&mut impl Future<Output = ()>>,
) -> Result<Option<i32>, HubError> {
    for spec in specs {
        log(&format!("[hub] event=child_start name={}", spec.name));
        let child = spawn(spec).map_err(|error| {
            HubError::Config(format!("child {} could not be started: {error}", spec.name))
        })?;
        running.push(Running {
            name: spec.name.clone(),
            child,
            stop_signal: if spec.name == "nginx" {
                Signal::QUIT
            } else {
                Signal::TERM
            },
        });
    }
    loop {
        tokio::select! {
            biased;
            () = &mut *shutdown => return Ok(None),
            () = std::future::ready(()) => {}
        }
        if let Some(returncode) = poll_child_exit(running) {
            return Ok(Some(returncode));
        }
        tokio::select! {
            biased;
            () = &mut *shutdown => return Ok(None),
            () = sleep(timing.poll) => {}
        }
    }
}

/// `supervise`: run every spec and fail the whole container on one child
/// exit. Returns the Python-style return code (negative for a signal death);
/// a requested shutdown stops all children and returns 0. A failed spawn stops
/// the children already started before failing.
pub async fn supervise(
    specs: &[ProcessSpec],
    timing: Timing,
    shutdown: impl Future<Output = ()>,
) -> Result<i32, HubError> {
    tokio::pin!(shutdown);
    let mut running = Vec::new();
    let outcome = monitor(specs, &mut running, timing, &mut shutdown).await;
    stop_processes(&mut running, timing.stop_grace).await;
    outcome.map(|returncode| returncode.unwrap_or(0))
}

/// Resolves on SIGTERM or SIGINT. Handlers are installed on creation.
pub fn termination_signal() -> io::Result<impl Future<Output = ()>> {
    let mut term = signal(SignalKind::terminate())?;
    let mut interrupt = signal(SignalKind::interrupt())?;
    Ok(async move {
        tokio::select! {
            _ = term.recv() => {},
            _ = interrupt.recv() => {},
        }
    })
}

// ------------------------------------------------------------- healthchecks

fn runtime() -> Result<tokio::runtime::Runtime, HubError> {
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|error| os_error(&error))
}

/// One reader ping: healthy only on an exact HTTP 200 inside `limit`.
async fn ping(port: u16, limit: Duration) -> bool {
    let url = format!("http://127.0.0.1:{port}/bt-api/ping");
    matches!(timeout(limit, fetch(&url, false)).await, Ok(Ok((200, _))))
}

/// `--healthcheck` for the given loopback listener ports: 0 when every
/// listener is healthy, else 1. Readers are probed concurrently.
pub fn healthcheck_ports(ports: &[u16], limit: Duration) -> u8 {
    let Ok(runtime) = runtime() else { return 1 };
    runtime.block_on(async {
        let probes: Vec<_> = ports
            .iter()
            .map(|port| tokio::spawn(ping(*port, limit)))
            .collect();
        let mut healthy = true;
        for probe in probes {
            healthy &= probe.await.unwrap_or(false);
        }
        u8::from(!healthy)
    })
}

pub fn healthcheck(config: &HubConfig) -> u8 {
    let ports: Vec<u16> = config.readers.iter().map(|r| r.proxy_port).collect();
    healthcheck_ports(&ports, HEALTHCHECK_TIMEOUT)
}

/// One reader provider probe in an isolated, bounded child process.
async fn probe_reader_providers(candidate: PathBuf, environment: Environ, limit: Duration) -> bool {
    let spawned = Command::new(candidate)
        .arg("probe-providers")
        .env_clear()
        .envs(&environment)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
    let Ok(mut child) = spawned else { return false };
    match timeout(limit, child.wait()).await {
        Ok(Ok(status)) => status.success(),
        Ok(Err(_)) => false,
        Err(_) => {
            let _ = child.kill().await;
            false
        }
    }
}

/// `--healthcheck-providers`: every reader's probe must succeed; the probes
/// run concurrently so their budgets do not stack.
pub fn healthcheck_providers_with(config: &HubConfig, candidate: &Path, limit: Duration) -> u8 {
    let Ok(runtime) = runtime() else { return 1 };
    runtime.block_on(async {
        let probes: Vec<_> = config
            .readers
            .iter()
            .map(|reader| {
                tokio::spawn(probe_reader_providers(
                    candidate.to_owned(),
                    reader.environment.clone(),
                    limit,
                ))
            })
            .collect();
        let mut healthy = true;
        for probe in probes {
            healthy &= probe.await.unwrap_or(false);
        }
        u8::from(!healthy)
    })
}

pub fn healthcheck_providers(config: &HubConfig) -> u8 {
    healthcheck_providers_with(config, Path::new(CANDIDATE_BIN), PROVIDER_PROBE_TIMEOUT)
}

// --------------------------------------------------------------------- main

fn dispatch(args: &[OsString], env: &Environ, paths: &HubPaths) -> Result<u8, HubError> {
    let config = HubConfig::from_environment(env)?;
    if args == ["--healthcheck"] {
        return Ok(healthcheck(&config));
    }
    if args == ["--healthcheck-providers"] {
        return Ok(healthcheck_providers(&config));
    }
    if !args.is_empty() {
        return fail("unsupported hub runtime argument");
    }
    prepare_runtime(&config, paths)?;
    for reader in &config.readers {
        log(&format!(
            "[hub] event=reader_ready reader={} listener={} api={}",
            reader.name, reader.proxy_port, reader.api_port
        ));
    }
    let specs = process_specs(&config)?;
    let runtime = runtime()?;
    runtime.block_on(async {
        let shutdown = termination_signal().map_err(|error| os_error(&error))?;
        let returncode = supervise(&specs, production_timing(&config), shutdown).await?;
        Ok(exit_status(returncode))
    })
}

/// `main`: `args` excludes the program name. Returns the exit status; any
/// configuration or startup failure is `[hub] ERROR: ...` with status 78.
pub fn run(args: &[OsString], env: &Environ, paths: &HubPaths) -> u8 {
    match dispatch(args, env, paths) {
        Ok(code) => code,
        Err(HubError::Config(message)) => {
            log(&format!("[hub] ERROR: {message}"));
            EX_CONFIG
        }
        Err(HubError::Internal) => {
            log("[hub] ERROR: unexpected failure");
            1
        }
    }
}

#[cfg(test)]
#[path = "hub_tests.rs"]
mod tests;
