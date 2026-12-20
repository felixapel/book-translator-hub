//! Byte-exact port of `proxy/render_config.py`, `proxy/edge_trust.py` and
//! `proxy/header_contract.py` (frozen reference revision ddcaa33).
//!
//! The library never reads the process environment or the fixed system paths;
//! callers pass an environment map and a [`SystemFiles`] value. Only the
//! `bth-proxy-config` binary supplies `/etc/resolv.conf`, `/etc/hosts` and
//! `/proc/net/route`.
use crate::{
    auth::{python_compressed, python_ip},
    persistence::{JsonProfile, casefold, python_json_object, python_strip, python_whitespace},
};
use serde_json::Value;
use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::{OsStr, OsString},
    fs,
    io::{self, Write},
    net::{IpAddr, Ipv4Addr},
    os::unix::{
        ffi::{OsStrExt, OsStringExt},
        fs::{OpenOptionsExt, PermissionsExt},
    },
    path::{Path, PathBuf},
};

/// Environment as Python's `os.environ` presents it.
pub type Environ = BTreeMap<String, String>;

/// Locations of the three system files the renderer consults.
#[derive(Debug, Clone)]
pub struct SystemFiles {
    pub resolv_conf: PathBuf,
    pub hosts_file: PathBuf,
    pub route_file: PathBuf,
}

#[derive(Debug)]
pub enum ProxyError {
    /// `ProxyConfigError`: the message names a variable, never its value.
    Config(String),
    /// `OSError` while reading the template or writing an output.
    Write(io::Error),
    /// Failures the reference does not catch (traceback, exit 1): a template
    /// that is not UTF-8 or an integer string beyond Python's 4300-digit cap.
    Internal,
}

impl From<io::Error> for ProxyError {
    fn from(error: io::Error) -> Self {
        Self::Write(error)
    }
}

fn config<T>(message: impl Into<String>) -> Result<T, ProxyError> {
    Err(ProxyError::Config(message.into()))
}

const EX_CONFIG: u8 = 78;
const EDGE_ERROR: &str =
    "BT_EDGE_TRUSTED_PROXIES must be a bounded list of at most 32 exact IPv4 peers";
const USAGE: &str = "usage: render_config.py TEMPLATE NGINX_OUTPUT BROWSER_CONFIG_OUTPUT";
const GATEWAY_WARNING: &str = "BT_EDGE_TRUSTED_PROXIES includes this container's default gateway. \
Docker relays host and other-container connections from that address, so each of them can choose \
its client address. Trust the edge container's own address instead, unless the reader port is \
published on 127.0.0.1 only.";
const MANAGED_HEADERS: &[&str] = &[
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
/// First code point of every Unicode 14 `Nd` run (ten consecutive digits);
/// Python's `str.isdecimal` and `int()` accept all of them.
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

/// Python's `os.environ`: UTF-8 with `surrogateescape`. Each undecodable byte
/// becomes a private-use stand-in (U+10FF80 + byte - 0x80) for the lone
/// surrogate; like it, it is non-ASCII, non-decimal and not whitespace.
pub fn environ_from_os(vars: impl IntoIterator<Item = (OsString, OsString)>) -> Environ {
    fn decode(raw: &OsStr) -> String {
        let mut bytes = raw.as_bytes();
        let mut text = String::new();
        loop {
            match std::str::from_utf8(bytes) {
                Ok(valid) => {
                    text.push_str(valid);
                    return text;
                }
                Err(error) => {
                    let (valid, rest) = bytes.split_at(error.valid_up_to());
                    text.push_str(std::str::from_utf8(valid).expect("validated prefix"));
                    let bad = error.error_len().unwrap_or(rest.len());
                    for byte in &rest[..bad] {
                        text.push(
                            char::from_u32(0x10FF00 + u32::from(*byte)).expect("private use"),
                        );
                    }
                    bytes = &rest[bad..];
                }
            }
        }
    }
    vars.into_iter()
        .map(|(name, value)| (decode(&name), decode(&value)))
        .collect()
}

// ---------------------------------------------------------------- helpers

fn required<'a>(name: &str, value: &'a str) -> Result<&'a str, ProxyError> {
    if value.is_empty() || value.chars().any(|c| !('!'..='~').contains(&c)) {
        return config(format!("{name} must be a clean non-empty ASCII value"));
    }
    Ok(value)
}

fn var<'a>(env: &'a Environ, name: &str) -> &'a str {
    env.get(name).map_or("", String::as_str)
}

/// `str.isdecimal()` then `int(text, 10)`; `None` when not decimal. The value
/// saturates (callers only compare against small bounds).
fn decimal(text: &str) -> Result<Option<u64>, ProxyError> {
    let digit = |c: char| {
        let cp = c as u32;
        let at = DECIMAL_RUNS.partition_point(|start| *start <= cp);
        at.checked_sub(1)
            .map(|i| cp - DECIMAL_RUNS[i])
            .filter(|d| *d <= 9)
    };
    if text.is_empty() || !text.chars().all(|c| digit(c).is_some()) {
        return Ok(None);
    }
    if text.chars().count() > MAX_STR_DIGITS {
        return Err(ProxyError::Internal);
    }
    Ok(Some(text.chars().fold(0u64, |n, c| {
        n.saturating_mul(10)
            .saturating_add(u64::from(digit(c).unwrap_or(0)))
    })))
}

/// `ipaddress.ip_address`: the address and whether an IPv6 scope id follows.
/// Delegates to `python_ip`, which applies the reference scope rule (a scope
/// id containing `/` or `%` rejects the address; scoped IPv4 is rejected).
fn ip_address(text: &str) -> Option<(IpAddr, bool)> {
    let address = python_ip(text)?;
    Some((address, text.contains('%')))
}

fn token(
    value: &str,
    first: impl Fn(char) -> bool,
    rest: impl Fn(char) -> bool,
    max: usize,
) -> bool {
    let chars: Vec<char> = value.chars().collect();
    chars.len() <= max
        && chars.first().is_some_and(|c| first(*c))
        && chars[1..].iter().all(|c| rest(*c))
}

fn hostname_ok(host: &str) -> bool {
    let alnum = |c: char| c.is_ascii_alphanumeric();
    let last = host.chars().next_back();
    token(
        host,
        alnum,
        |c| alnum(c) || matches!(c, '.' | '_' | '-'),
        253,
    ) && last.is_some_and(alnum)
}

// ---------------------------------------------------------------- urlsplit

struct Origin {
    scheme: String,
    netloc: String,
    path: String,
    query: bool,
    fragment: bool,
    userinfo: bool,
    hostname: String,
    port: Option<u32>,
}

pub(crate) fn check_bracketed_host(host: &str) -> Result<(), ()> {
    if let Some(rest) = host.strip_prefix('v') {
        let hex = rest.chars().take_while(char::is_ascii_hexdigit).count();
        let tail = &rest[hex..];
        return match tail.strip_prefix('.') {
            Some(after) if hex > 0 && !after.is_empty() && !after.contains('\n') => Ok(()),
            _ => Err(()),
        };
    }
    match ip_address(host) {
        Some((IpAddr::V6(_), _)) => Ok(()),
        _ => Err(()),
    }
}

fn hostinfo(netloc: &str) -> (&str, Option<&str>) {
    let info = netloc.rsplit_once('@').map_or(netloc, |(_, h)| h);
    let (host, port) = match info.split_once('[') {
        Some((_, bracketed)) => {
            let (host, after) = bracketed.split_once(']').unwrap_or((bracketed, ""));
            (host, after.split_once(':').map_or("", |(_, p)| p))
        }
        None => info.split_once(':').unwrap_or((info, "")),
    };
    (host, Some(port).filter(|p| !p.is_empty()))
}

/// `urlsplit(value)` plus `.hostname`, `.port` and `.username` for a value
/// that `required` already limited to printable ASCII. Any `ValueError`
/// (including from `.port`) is `Err`.
fn urlsplit(value: &str) -> Result<Origin, ()> {
    let scheme_char = |c: char| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.');
    let (scheme, mut rest) = match value.find(':') {
        Some(i)
            if i > 0
                && value.as_bytes()[0].is_ascii_alphabetic()
                && value[..i].chars().all(scheme_char) =>
        {
            (value[..i].to_ascii_lowercase(), &value[i + 1..])
        }
        _ => (String::new(), value),
    };
    let mut netloc = "";
    if let Some(after) = rest.strip_prefix("//") {
        let end = after.find(['/', '?', '#']).unwrap_or(after.len());
        (netloc, rest) = (&after[..end], &after[end..]);
        if netloc.contains('[') != netloc.contains(']') {
            return Err(());
        }
        if netloc.contains('[') {
            let info = netloc.rsplit_once('@').map_or(netloc, |(_, h)| h);
            let host = match info.split_once('[') {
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
                None => info.split_once(':').map_or(info, |(h, _)| h),
            };
            check_bracketed_host(host)?;
        }
    }
    let (rest, fragment) = rest.split_once('#').map_or((rest, ""), |(r, f)| (r, f));
    let (path, query) = rest.split_once('?').map_or((rest, ""), |(p, q)| (p, q));
    let (host, port_text) = hostinfo(netloc);
    let port = match port_text {
        None => None,
        Some(text) if text.bytes().all(|b| b.is_ascii_digit()) => {
            let digits = text.trim_start_matches('0');
            let value = match digits.len() {
                0 => 0,
                1..=5 => digits.parse::<u32>().map_err(|_| ())?,
                _ => return Err(()),
            };
            if value > 65535 {
                return Err(());
            }
            Some(value)
        }
        Some(_) => return Err(()),
    };
    let hostname = match host.split_once('%') {
        Some((name, zone)) => format!("{}%{zone}", name.to_ascii_lowercase()),
        None => host.to_ascii_lowercase(),
    };
    Ok(Origin {
        scheme,
        netloc: netloc.to_owned(),
        path: path.to_owned(),
        query: !query.is_empty(),
        fragment: !fragment.is_empty(),
        userinfo: netloc.contains('@'),
        hostname,
        port,
    })
}

pub struct Upstream {
    pub url: String,
    pub scheme: String,
    pub host: String,
    pub netloc: String,
    pub is_ip: bool,
}

/// Public because the differential example binary calls it directly.
pub fn validated_base_url(name: &str, raw: &str) -> Result<Upstream, ProxyError> {
    let value = required(name, raw)?;
    let exact = || format!("{name} must be an exact http(s) origin");
    let Ok(parsed) = urlsplit(value) else {
        return config(exact());
    };
    if !matches!(parsed.scheme.as_str(), "http" | "https")
        || parsed.hostname.is_empty()
        || parsed.userinfo
        || parsed.query
        || parsed.fragment
        || !matches!(parsed.path.as_str(), "" | "/")
    {
        return config(exact());
    }
    let (is_ip, is_ipv6) = match ip_address(&parsed.hostname) {
        Some(_) => (true, parsed.hostname.contains(':')),
        None if hostname_ok(&parsed.hostname) => (false, false),
        None => return config(format!("{name} contains an invalid hostname")),
    };
    if parsed.port == Some(0) {
        return config(format!("{name} contains an invalid port"));
    }
    let mut netloc = if is_ipv6 {
        format!("[{}]", parsed.hostname)
    } else {
        parsed.hostname.clone()
    };
    if let Some(port) = parsed.port {
        netloc.push_str(&format!(":{port}"));
    }
    if !parsed.netloc.eq_ignore_ascii_case(&netloc) {
        return config(format!("{name} must contain only a host and optional port"));
    }
    Ok(Upstream {
        url: format!("{}://{netloc}", parsed.scheme),
        scheme: parsed.scheme,
        host: parsed.hostname,
        netloc,
        is_ip,
    })
}

// ---------------------------------------------------------- field validators

fn validated_port(env: &Environ, name: &str) -> Result<String, ProxyError> {
    let value = required(name, var(env, name))?;
    match decimal(value)? {
        Some(port @ 1..=65535) => Ok(port.to_string()),
        _ => config(format!("{name} must be an integer from 1 to 65535")),
    }
}

fn validated_size(env: &Environ, name: &str) -> Result<String, ProxyError> {
    let value = required(name, var(env, name))?;
    let digits = value
        .strip_suffix(|c: char| "kKmMgG".contains(c))
        .unwrap_or(value);
    if !(1..=10).contains(&digits.len())
        || digits.starts_with('0')
        || !digits.bytes().all(|b| b.is_ascii_digit())
    {
        return config(format!("{name} must be a finite positive nginx size"));
    }
    Ok(value.to_ascii_lowercase())
}

fn validated_version(env: &Environ, name: &str) -> Result<String, ProxyError> {
    let value = required(name, var(env, name))?;
    let alnum = |c: char| c.is_ascii_alphanumeric();
    if !token(
        value,
        alnum,
        |c| alnum(c) || matches!(c, '.' | '_' | '-'),
        64,
    ) {
        return config(format!("{name} must be a bounded version token"));
    }
    Ok(value.to_owned())
}

/// Public because the differential example binary calls it directly.
pub fn validated_header_name(env: &Environ) -> Result<String, ProxyError> {
    let name = "BT_CWA_IDENTITY_HEADER";
    let value = required(name, var(env, name))?;
    let alnum = |c: char| c.is_ascii_alphanumeric();
    if !token(value, alnum, |c| alnum(c) || c == '-', 64) {
        return config("BT_CWA_IDENTITY_HEADER must be one bounded HTTP header name");
    }
    if MANAGED_HEADERS.contains(&value.to_ascii_lowercase().as_str()) {
        return config("BT_CWA_IDENTITY_HEADER conflicts with a proxy-managed security header");
    }
    Ok(value.to_owned())
}

fn validated_session_cookie_name(env: &Environ, secure: bool) -> Result<String, ProxyError> {
    let raw = var(env, "BT_SESSION_COOKIE_NAME");
    let name = match (raw.is_empty(), secure) {
        (false, _) => raw,
        (true, true) => "__Host-bt-session",
        (true, false) => "bt-session",
    };
    let valid = |c: char| c.is_ascii_alphanumeric() || "!#$%&'*+.^_`|~-".contains(c);
    if name.is_empty() || name.chars().count() > 128 || !name.chars().all(valid) {
        return config("BT_SESSION_COOKIE_NAME is invalid");
    }
    if secure != name.starts_with("__Host-") {
        return config("BT_SESSION_COOKIE_NAME must match the public origin security boundary");
    }
    Ok(name.to_owned())
}

fn validated_proxy_namespace(env: &Environ) -> Result<String, ProxyError> {
    let value = var(env, "BT_PROXY_NAMESPACE");
    if value.is_empty() {
        return Ok(String::new());
    }
    if !token(
        value,
        |c| c.is_ascii_lowercase(),
        |c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_',
        32,
    ) {
        return config("BT_PROXY_NAMESPACE must be a bounded lowercase token");
    }
    Ok(format!("_{value}"))
}

fn validated_browser_config_path(env: &Environ) -> Result<String, ProxyError> {
    let value = env
        .get("BT_BROWSER_CONFIG_PATH")
        .map_or("/tmp/nginx/browser-config.json", String::as_str);
    let valid = value
        .strip_prefix("/tmp/nginx/browser-config")
        .and_then(|rest| rest.strip_suffix(".json"))
        .is_some_and(|middle| {
            middle.is_empty()
                || middle.strip_prefix('-').is_some_and(|name| {
                    token(
                        name,
                        |c| c.is_ascii_lowercase(),
                        |c| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, '_' | '-'),
                        32,
                    )
                })
        });
    if !valid {
        return config("BT_BROWSER_CONFIG_PATH is outside the runtime directory");
    }
    Ok(value.to_owned())
}

fn bounded_integer(
    env: &Environ,
    name: &str,
    default: u64,
    minimum: u64,
    maximum: u64,
) -> Result<u64, ProxyError> {
    let fallback = default.to_string();
    let raw = env.get(name).map_or(fallback.as_str(), String::as_str);
    match decimal(raw)? {
        Some(value) if (minimum..=maximum).contains(&value) => Ok(value),
        _ => config(format!(
            "{name} must be an integer from {minimum} to {maximum}"
        )),
    }
}

struct BrowserConfig {
    auth_mode: String,
    json: String,
}

fn validated_browser_config(env: &Environ) -> Result<BrowserConfig, ProxyError> {
    let auth_mode = required("BT_BROWSER_AUTH_MODE", var(env, "BT_BROWSER_AUTH_MODE"))?;
    let credentials = required("BT_BROWSER_CREDENTIALS", var(env, "BT_BROWSER_CREDENTIALS"))?;
    let supported = match auth_mode {
        "cwa_session" | "reader_session" => Some("same-origin"),
        "forwarded" => Some("include"),
        _ => None,
    };
    if supported != Some(credentials) {
        return config("BT_BROWSER_AUTH_MODE and BT_BROWSER_CREDENTIALS are not a supported pair");
    }
    let string = |text: &str| Value::String(text.to_owned());
    let mut pairs = vec![
        ("apiUrl".to_owned(), string("/bt-api")),
        ("authMode".to_owned(), string(auth_mode)),
        ("credentials".to_owned(), string(credentials)),
        (
            "batchSize".to_owned(),
            bounded_integer(env, "BT_BATCH_SIZE", 5, 1, 50)?.into(),
        ),
        (
            "prefetchGapMs".to_owned(),
            bounded_integer(env, "BT_CLIENT_PREFETCH_GAP_MS", 0, 0, 10_000)?.into(),
        ),
    ];
    if auth_mode == "reader_session" {
        let reader_type = required("BT_READER_TYPE", var(env, "BT_READER_TYPE"))?;
        if !matches!(reader_type, "cwa" | "kavita") {
            return config("BT_READER_TYPE is unsupported");
        }
        let version = validated_version(env, "BT_READER_VERSION")?;
        let contract = required(
            "BT_READER_CONTRACT_VERSION",
            var(env, "BT_READER_CONTRACT_VERSION"),
        )?;
        if reader_type == "kavita" {
            let expected = match version.as_str() {
                "0.9.0.2" => "kavita-0.9.0.2-epub-v1",
                "0.9.1.4" => "kavita-0.9.1.4-epub-v1",
                "0.9.2.0" => "kavita-0.9.2.0-epub-v1",
                _ => return config("BT_READER_VERSION is not certified for Kavita"),
            };
            if contract != expected {
                return config("BT_READER_CONTRACT_VERSION is unsupported");
            }
        } else if contract != "cwa-epub-v1" {
            return config("BT_READER_CONTRACT_VERSION is unsupported");
        }
        let cwa_version = version == "3.1.4"
            || version.strip_prefix("4.").is_some_and(|rest| {
                rest.split_once('.').is_some_and(|(minor, patch)| {
                    [minor, patch]
                        .iter()
                        .all(|p| !p.is_empty() && p.bytes().all(|b| b.is_ascii_digit()))
                })
            });
        if reader_type == "cwa" && !cwa_version {
            return config("BT_READER_VERSION is unsupported for CWA");
        }
        pairs.push(("readerType".to_owned(), string(reader_type)));
        pairs.push(("readerVersion".to_owned(), string(&version)));
        pairs.push(("readerContractVersion".to_owned(), string(contract)));
    }
    let json = python_json_object(&pairs, JsonProfile::SortedCompactAscii)
        .map_err(|_| ProxyError::Internal)?;
    Ok(BrowserConfig {
        auth_mode: auth_mode.to_owned(),
        json: json + "\n",
    })
}

fn validated_reader_upstream(env: &Environ) -> Result<Upstream, ProxyError> {
    let reader_type = env.get("BT_READER_TYPE").map_or("cwa", String::as_str);
    if !matches!(reader_type, "cwa" | "kavita") {
        return config("BT_READER_TYPE is unsupported");
    }
    let first = |names: &[&str]| {
        names
            .iter()
            .map(|name| var(env, name))
            .find(|value| !value.is_empty())
            .unwrap_or("")
    };
    let mut generic = var(env, "BT_READER_UPSTREAM");
    let legacy = var(env, "CWA_UPSTREAM");
    if generic.is_empty() && reader_type == "kavita" {
        generic = first(&["KAVITA_URL", "KAVITA_UPSTREAM"]);
    } else if generic.is_empty() && legacy.is_empty() && reader_type == "cwa" {
        generic = first(&["CWA_URL", "CALIBRE_WEB_URL", "CALIBRE_URL"]);
    }
    if reader_type == "kavita" && !legacy.is_empty() {
        return config("CWA_UPSTREAM is forbidden for Kavita");
    }
    if !generic.is_empty() && !legacy.is_empty() && generic != legacy {
        return config("BT_READER_UPSTREAM conflicts with CWA_UPSTREAM");
    }
    if generic.is_empty() {
        validated_base_url("CWA_UPSTREAM", legacy)
    } else {
        validated_base_url("BT_READER_UPSTREAM", generic)
    }
}

// ------------------------------------------------------------- edge trust

/// `parse_edge_trusted_proxies`: sorted canonical exact IPv4 peers.
pub fn parse_edge_trusted_proxies(value: &str) -> Result<Vec<String>, String> {
    let error = || EDGE_ERROR.to_owned();
    if value.chars().count() > 4096
        || python_strip(value) != value
        || value
            .chars()
            .any(|c| !c.is_ascii() || (c as u32) < 32 || c == '\x7f')
    {
        return Err(error());
    }
    if value.is_empty() {
        return Ok(Vec::new());
    }
    let mut peers = BTreeSet::new();
    for item in value.split(',') {
        let peer = python_strip(item);
        if peer.is_empty() || peer.contains('%') {
            return Err(error());
        }
        let (address, prefix) = match peer.split_once('/') {
            Some((address, prefix)) => (address, Some(prefix)),
            None => (peer, None),
        };
        let Some((parsed, _)) = ip_address(address) else {
            return Err(error());
        };
        let IpAddr::V4(v4) = parsed else {
            return Err(error());
        };
        if prefix.is_some_and(|p| p != "32") || v4.is_unspecified() || v4.is_multicast() {
            return Err(error());
        }
        peers.insert(v4.to_string());
        if peers.len() > 32 {
            return Err(error());
        }
    }
    Ok(peers.into_iter().collect())
}

// ------------------------------------------------------------ system files

/// Python `str.splitlines()` (no line ends kept).
fn splitlines(text: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut start = 0;
    let mut chars = text.char_indices().peekable();
    while let Some((i, c)) = chars.next() {
        if !matches!(
            c,
            '\n' | '\r'
                | '\x0b'
                | '\x0c'
                | '\x1c'
                | '\x1d'
                | '\x1e'
                | '\u{85}'
                | '\u{2028}'
                | '\u{2029}'
        ) {
            continue;
        }
        lines.push(&text[start..i]);
        start = i + c.len_utf8();
        if c == '\r' && chars.next_if(|(_, next)| *next == '\n').is_some() {
            start += 1;
        }
    }
    if start < text.len() {
        lines.push(&text[start..]);
    }
    lines
}

fn fields(line: &str) -> Vec<&str> {
    line.split(python_whitespace)
        .filter(|field| !field.is_empty())
        .collect()
}

fn config_lines(path: &Path) -> Vec<Vec<String>> {
    let Ok(bytes) = fs::read(path) else {
        return Vec::new();
    };
    let text = String::from_utf8_lossy(&bytes);
    splitlines(&text)
        .into_iter()
        .map(|line| {
            let end = line.find(['#', ';']).unwrap_or(line.len());
            fields(&line[..end])
                .into_iter()
                .map(str::to_owned)
                .collect()
        })
        .collect()
}

fn resolver_addresses(resolv_conf: &Path) -> Vec<String> {
    let mut addresses = Vec::new();
    for fields in config_lines(resolv_conf) {
        if fields.len() < 2 || fields[0] != "nameserver" {
            continue;
        }
        match ip_address(&fields[1]) {
            Some((IpAddr::V6(_), true)) | None => {}
            Some((address @ IpAddr::V6(_), false)) => {
                addresses.push(format!("[{}]", python_compressed(address)));
            }
            Some((address, _)) => addresses.push(address.to_string()),
        }
    }
    addresses
}

fn reader_upstream_routing(upstream: &Upstream, namespace: &str, system: &SystemFiles) -> String {
    let host = casefold(&upstream.host);
    let fixed = upstream.is_ip
        || config_lines(&system.hosts_file)
            .iter()
            .any(|fields| fields.iter().skip(1).any(|name| casefold(name) == host));
    let resolvers = if fixed {
        Vec::new()
    } else {
        resolver_addresses(&system.resolv_conf)
    };
    if resolvers.is_empty() {
        return format!("proxy_pass {};", upstream.url);
    }
    let variable = format!("$bt{namespace}_reader_upstream");
    format!(
        "resolver {} valid=10s ipv6=off;\n        set {variable} {};\n        proxy_pass {variable};",
        resolvers.join(" "),
        upstream.url
    )
}

/// Python `int(text, 16)` for an already whitespace-free field.
fn python_hex(text: &str) -> Option<i128> {
    let (negative, unsigned) = match text.as_bytes().first()? {
        b'-' => (true, &text[1..]),
        b'+' => (false, &text[1..]),
        _ => (false, text),
    };
    let body = match unsigned.get(..2) {
        Some("0x" | "0X") => &unsigned[2..],
        _ => unsigned,
    };
    let mut value: i128 = 0;
    let mut after_digit = body.len() != unsigned.len();
    let mut seen = false;
    for c in body.chars() {
        if c == '_' {
            if !after_digit {
                return None;
            }
            after_digit = false;
            continue;
        }
        value = value
            .saturating_mul(16)
            .saturating_add(i128::from(c.to_digit(16)?));
        after_digit = true;
        seen = true;
    }
    (seen && after_digit).then_some(if negative { -value } else { value })
}

fn default_gateways(route_file: &Path) -> BTreeSet<String> {
    let Some(text) = fs::read(route_file)
        .ok()
        .and_then(|bytes| String::from_utf8(bytes).ok())
        .filter(|text| text.is_ascii())
    else {
        return BTreeSet::new();
    };
    let mut gateways = BTreeSet::new();
    for line in splitlines(&text).into_iter().skip(1) {
        let fields = fields(line);
        if fields.len() < 3 || fields[1] != "00000000" {
            continue;
        }
        if let Some(raw) = python_hex(fields[2]).and_then(|v| u32::try_from(v).ok()) {
            gateways.insert(Ipv4Addr::from(raw.to_le_bytes()).to_string());
        }
    }
    gateways
}

fn edge_gateway_warning(peers: &[String], route_file: &Path) -> Option<&'static str> {
    let gateways = default_gateways(route_file);
    peers
        .iter()
        .any(|peer| gateways.contains(peer))
        .then_some(GATEWAY_WARNING)
}

// ------------------------------------------------------------------ writing

/// Write `content` through a private temporary file in the same directory;
/// nothing is left behind on failure.
pub fn atomic_write(output: &Path, content: &str) -> io::Result<()> {
    let output: PathBuf = output.components().collect();
    let output = if output.as_os_str().is_empty() {
        PathBuf::from(".")
    } else {
        output
    };
    let parent = match output.parent() {
        Some(parent) if !parent.as_os_str().is_empty() => parent,
        _ => Path::new("."),
    };
    fs::create_dir_all(parent)?;
    let alphabet = b"abcdefghijklmnopqrstuvwxyz0123456789_";
    let (mut file, temporary) = (0..100)
        .find_map(|_| {
            let mut random = [0u8; 8];
            if getrandom::fill(&mut random).is_err() {
                return Some(Err(io::Error::other("randomness unavailable")));
            }
            let mut name = b".".to_vec();
            name.extend_from_slice(output.file_name().unwrap_or_default().as_bytes());
            name.push(b'.');
            name.extend(
                random
                    .iter()
                    .map(|b| alphabet[usize::from(*b) % alphabet.len()]),
            );
            let path = parent.join(OsString::from_vec(name));
            match fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(&path)
            {
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => None,
                other => Some(other.map(|file| (file, path))),
            }
        })
        .unwrap_or_else(|| Err(io::Error::from(io::ErrorKind::AlreadyExists)))?;
    let written = (|| {
        file.write_all(content.as_bytes())?;
        file.flush()?;
        file.sync_all()?;
        file.set_permissions(fs::Permissions::from_mode(0o600))?;
        fs::rename(&temporary, &output)
    })();
    if written.is_err() {
        let _ = fs::remove_file(&temporary);
    }
    written
}

// ----------------------------------------------------------------- render

fn contains_unresolved_placeholder(text: &str) -> bool {
    text.match_indices("${").any(|(at, _)| {
        let rest = &text[at + 2..];
        rest.strip_prefix("BT_")
            .or_else(|| rest.strip_prefix("CWA_"))
            .is_some_and(|tail| {
                let name = tail
                    .find(|c: char| !(c.is_ascii_uppercase() || c.is_ascii_digit() || c == '_'))
                    .unwrap_or(tail.len());
                tail[name..].starts_with('}')
            })
    })
}

/// Python `Path.read_text(encoding="utf-8")`: universal newlines, strict.
fn read_template(path: &Path) -> Result<String, ProxyError> {
    let bytes = fs::read(path)?;
    let text = String::from_utf8(bytes).map_err(|_| ProxyError::Internal)?;
    Ok(text.replace("\r\n", "\n").replace('\r', "\n"))
}

/// `render`: validate everything, then atomically write the nginx file.
/// `warnings` receives each `[proxy-config] WARNING:` detail in order.
fn render(
    template: &Path,
    output: &Path,
    env: &Environ,
    browser_config: &BrowserConfig,
    system: &SystemFiles,
    warnings: &mut Vec<String>,
) -> Result<(), ProxyError> {
    let edge_peers = parse_edge_trusted_proxies(var(env, "BT_EDGE_TRUSTED_PROXIES"))
        .map_err(ProxyError::Config)?;
    let mut edge_directives = String::new();
    if !edge_peers.is_empty() {
        if let Some(warning) = edge_gateway_warning(&edge_peers, &system.route_file) {
            warnings.push(warning.to_owned());
        }
        edge_directives = edge_peers
            .iter()
            .map(|peer| format!("set_real_ip_from {peer};"))
            .chain([
                "real_ip_header X-Forwarded-For;".to_owned(),
                "real_ip_recursive off;".to_owned(),
            ])
            .collect::<Vec<_>>()
            .join("\n    ");
    }
    let reader_upstream = validated_reader_upstream(env)?;
    let api_upstream = validated_base_url("BT_API_UPSTREAM", var(env, "BT_API_UPSTREAM"))?;
    let public = validated_base_url("BT_PUBLIC_ORIGIN", var(env, "BT_PUBLIC_ORIGIN"))?;
    let cookie_name = validated_session_cookie_name(env, public.scheme == "https")?;
    let namespace = validated_proxy_namespace(env)?;
    let browser_config_path = validated_browser_config_path(env)?;
    let routing = reader_upstream_routing(&reader_upstream, &namespace, system);
    let port = validated_port(env, "BT_PROXY_PORT")?;
    let ui_version = validated_version(env, "BT_UI_VERSION")?;
    let header = validated_header_name(env)?;
    // Punctuation becomes PCRE hex literals inside the nginx quoted string.
    let cookie_literal: String = cookie_name
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '_' || c == '-' {
                c.to_string()
            } else {
                format!("\\\\x{:02x}", c as u32)
            }
        })
        .collect();
    let cookie_source = match browser_config.auth_mode.as_str() {
        "cwa_session" => "$http_cookie".to_owned(),
        "reader_session" => format!("$bt{namespace}_session_cookie"),
        _ => "\"\"".to_owned(),
    };
    let max_body = validated_size(env, "BT_CWA_MAX_BODY_SIZE")?;
    let replacements = [
        ("${BT_EDGE_REAL_IP_DIRECTIVES}", edge_directives),
        ("${BT_PROXY_NAMESPACE}", namespace),
        ("${BT_BROWSER_CONFIG_PATH}", browser_config_path),
        ("${BT_READER_UPSTREAM_ROUTING}", routing),
        ("${BT_READER_UPSTREAM}", reader_upstream.url),
        ("${BT_API_UPSTREAM}", api_upstream.url),
        ("${BT_PROXY_PORT}", port),
        ("${BT_UI_VERSION}", ui_version),
        ("${BT_CWA_IDENTITY_HEADER}", header),
        ("${BT_PUBLIC_SCHEME}", public.scheme),
        ("${BT_PUBLIC_HOST}", public.netloc),
        ("${BT_SESSION_COOKIE_NAME}", cookie_literal),
        ("${BT_API_COOKIE_SOURCE}", cookie_source),
        ("${BT_CWA_MAX_BODY_SIZE}", max_body),
    ];
    let mut rendered = read_template(template)?;
    for (placeholder, value) in &replacements {
        if !rendered.contains(placeholder) {
            return config(format!("proxy template is missing {placeholder}"));
        }
        rendered = rendered.replace(placeholder, value);
    }
    if contains_unresolved_placeholder(&rendered) {
        return config("proxy template contains an unresolved placeholder");
    }
    Ok(atomic_write(output, &rendered)?)
}

/// `render_outputs`: one reader listener and its matching browser contract.
pub fn render_outputs(
    template: &Path,
    nginx_output: &Path,
    browser_output: &Path,
    env: &Environ,
    system: &SystemFiles,
    warnings: &mut Vec<String>,
) -> Result<(), ProxyError> {
    let browser_config = validated_browser_config(env)?;
    render(
        template,
        nginx_output,
        env,
        &browser_config,
        system,
        warnings,
    )?;
    Ok(atomic_write(browser_output, &browser_config.json)?)
}

/// `main(argv)`: `args` includes the program name. Returns the exit status.
pub fn run(args: &[OsString], env: &Environ, system: &SystemFiles, stderr: &mut dyn Write) -> u8 {
    if args.len() != 4 {
        let _ = writeln!(stderr, "{USAGE}");
        return 64;
    }
    let mut warnings = Vec::new();
    let result = render_outputs(
        Path::new(&args[1]),
        Path::new(&args[2]),
        Path::new(&args[3]),
        env,
        system,
        &mut warnings,
    );
    for warning in warnings {
        let _ = writeln!(stderr, "[proxy-config] WARNING: {warning}");
    }
    // Never print environment values: only variable names reach the log.
    let detail = match result {
        Ok(()) => return 0,
        Err(ProxyError::Config(message)) => message,
        Err(ProxyError::Write(_)) => "proxy configuration could not be written".to_owned(),
        Err(ProxyError::Internal) => {
            let _ = writeln!(stderr, "[proxy-config] ERROR: unexpected failure");
            return 1;
        }
    };
    let _ = writeln!(stderr, "[proxy-config] ERROR: {detail}");
    EX_CONFIG
}

#[cfg(test)]
mod scope_tests {
    use super::*;

    #[test]
    fn ip_address_scope_rules_match_python_ipaddress() {
        // `ipaddress.ip_address` on the reference interpreter (3.11.15):
        // a scope id is part of an IPv6 address; `/` or a second `%` in the
        // scope, an empty scope, and any scope on IPv4 all reject.
        assert_eq!(
            ip_address("fe80::1%eth0"),
            Some((IpAddr::V6("fe80::1".parse().unwrap()), true))
        );
        assert_eq!(
            ip_address("1.2.3.4"),
            Some((IpAddr::V4("1.2.3.4".parse().unwrap()), false))
        );
        for rejected in [
            "fe80::1%eth0/64",
            "fe80::1%eth0%lo",
            "fe80::1%",
            "1.2.3.4%eth0",
            "::1%lo/128",
        ] {
            assert_eq!(ip_address(rejected), None, "{rejected}");
        }
    }
}
