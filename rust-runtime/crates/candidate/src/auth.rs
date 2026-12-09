//! M4 request authentication: the frozen `auth.py` authenticator, the
//! `server.py` client-address and CWA binding rules, and the reader-session
//! wiring. Only opaque subjects leave this module; raw tokens, forwarded
//! identities and cookies never reach storage, metrics or diagnostics.
//!
//! Header text is latin-1 (one char per byte) and repeated request headers
//! are joined with "," exactly as Gunicorn builds the reference WSGI environ.
use crate::{
    budget::{BudgetLimits, WorkBudget},
    config::{ConfigError, Environment},
    cookies::{cwa_cookie_user, selected_simple_cookies},
    persistence::{Subject, python_lower, python_strip, sha256_hex},
    provider::urlsplit,
    reader_session::{Broker, BrokerError, BrokerSettings},
    transport::{self, Endpoint, Scheme, TransportError},
};
use axum::http::HeaderMap;
use futures_util::future::BoxFuture;
use hmac::{Hmac, KeyInit, Mac};
use ipnet::IpNet;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, HashMap},
    net::IpAddr,
    sync::{Arc, Mutex, MutexGuard},
    time::{Duration, Instant},
};
use subtle::ConstantTimeEq;
use tokio::sync::watch;

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    // Authentication state is never reused after a panic in its critical
    // section; the supervisor restarts the worker.
    mutex.lock().unwrap_or_else(|_| std::process::abort())
}

pub(crate) fn control(c: char) -> bool {
    (c as u32) < 32 || c as u32 == 127
}

/// One request header as the reference reads it: latin-1 text, repeated
/// fields joined with ",". `None` when absent.
pub fn wsgi_header(headers: &HeaderMap, name: &str) -> Option<String> {
    let mut joined: Option<String> = None;
    for value in headers.get_all(name) {
        let text: String = value.as_bytes().iter().map(|&b| b as char).collect();
        match &mut joined {
            Some(existing) => {
                existing.push(',');
                existing.push_str(&text);
            }
            None => joined = Some(text),
        }
    }
    joined
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Mode {
    Token,
    CwaSession,
    ReaderSession,
    Forwarded,
    Disabled,
}
impl Mode {
    pub fn name(self) -> &'static str {
        match self {
            Self::Token => "token",
            Self::CwaSession => "cwa_session",
            Self::ReaderSession => "reader_session",
            Self::Forwarded => "forwarded",
            Self::Disabled => "disabled",
        }
    }
    /// `_COOKIE_BROWSER_AUTH_MODES`: exact public Origin for unsafe methods,
    /// and a provider-policy binding required on translation requests.
    pub fn browser(self) -> bool {
        matches!(
            self,
            Self::CwaSession | Self::ReaderSession | Self::Forwarded
        )
    }
    /// Modes whose CWA-style binding is reconstructed from the request.
    pub fn cookie_session(self) -> bool {
        matches!(self, Self::CwaSession | Self::ReaderSession)
    }
}

/// Python `float(text)` finite and positive.
fn finite_positive(raw: &str, error: &'static str) -> Result<f64, ConfigError> {
    crate::config::python_float(raw)
        .filter(|n| n.is_finite() && *n > 0.0)
        .ok_or(ConfigError(error))
}
/// `btctl_core.parse_positive_int`: `int(str(value), 10) > 0`, saturating.
pub(crate) fn positive_int(raw: &str, error: &'static str) -> Result<usize, ConfigError> {
    crate::config::python_int(raw)
        .filter(|text| !text.starts_with('-') && text != "0")
        .map(|text| {
            text.bytes().fold(0usize, |n, d| {
                n.saturating_mul(10).saturating_add(usize::from(d - b'0'))
            })
        })
        .ok_or(ConfigError(error))
}

fn env<'a>(env: &'a Environment, name: &str, default: &'a str) -> &'a str {
    env.get(name).map_or(default, String::as_str)
}
fn truthy(raw: &str) -> bool {
    matches!(
        python_lower(python_strip(raw)).as_str(),
        "1" | "true" | "yes"
    )
}
fn header_name_ok(name: &str) -> bool {
    let bytes = name.as_bytes();
    (1..=64).contains(&bytes.len())
        && bytes[0].is_ascii_alphanumeric()
        && bytes
            .iter()
            .all(|b| b.is_ascii_alphanumeric() || *b == b'-')
}
fn role_ok(role: &str) -> bool {
    let bytes = role.as_bytes();
    (1..=64).contains(&role.chars().count())
        && bytes[0].is_ascii_alphanumeric()
        && bytes
            .iter()
            .all(|b| b.is_ascii_alphanumeric() || b"_.:@/+-".contains(b))
}
fn safe_token(value: &str) -> bool {
    !value.is_empty()
        && value.chars().count() <= 4096
        && value.chars().all(|c| ('!'..='~').contains(&c))
}

/// `ipaddress.ip_address(text)` acceptance (no leading zeros). An IPv6
/// scope id is dropped: the candidate has no scoped address type, and
/// `ipaddress` loopback/containment ignore the scope.
pub fn python_ip(text: &str) -> Option<IpAddr> {
    match text.split_once('%') {
        None => text.parse().ok(),
        Some((address, scope)) if !scope.is_empty() && !scope.contains(['%', '/']) => {
            address.parse::<IpAddr>().ok().filter(IpAddr::is_ipv6)
        }
        Some(_) => None,
    }
}

/// `ipaddress.ip_network(text, strict=False)`.
pub fn python_ip_network(text: &str) -> Option<IpNet> {
    let (address, mask) = match text.split_once('/') {
        Some((address, mask)) if !mask.contains('/') => (address, Some(mask)),
        Some(_) => return None,
        None => (text, None),
    };
    let address = python_ip(address)?;
    let max = if address.is_ipv4() { 32 } else { 128 };
    let prefix = match mask {
        None => max as u8,
        Some(mask) if !mask.is_empty() && mask.bytes().all(|b| b.is_ascii_digit()) => {
            // `int(prefixlen_str)` accepts any number of leading zeros.
            let digits = mask.trim_start_matches('0');
            let prefix: u32 = if digits.len() > 3 {
                u32::MAX
            } else {
                digits.parse().unwrap_or(0)
            };
            if prefix > max {
                return None;
            }
            prefix as u8
        }
        Some(mask) => {
            // IPv4 only: a netmask, or a hostmask, in dotted form.
            let IpAddr::V4(_) = address else {
                return None;
            };
            let bits = u32::from(python_ip(mask).and_then(|m| match m {
                IpAddr::V4(v4) => Some(v4),
                IpAddr::V6(_) => None,
            })?);
            let ones = bits.leading_ones();
            if bits.checked_shl(ones).unwrap_or(0) == 0 {
                ones as u8
            } else if (!bits).checked_shl((!bits).leading_ones()).unwrap_or(0) == 0 {
                (!bits).leading_ones() as u8
            } else {
                return None;
            }
        }
    };
    IpNet::new(address, prefix).ok().map(|net| net.trunc())
}

/// `ipaddress` `.compressed` text. The frozen reference interpreter
/// (CPython 3.11.15) writes an IPv4-mapped address with a dotted tail
/// (`::ffff:1.2.3.4`); every other IPv6 address is hextets with the longest
/// zero run collapsed. The text reaches the wire as the reader probe's
/// `X-Forwarded-For`.
pub fn python_compressed(address: IpAddr) -> String {
    match address {
        IpAddr::V4(v4) => v4.to_string(),
        IpAddr::V6(v6) => {
            if let Some(v4) = v6.to_ipv4_mapped() {
                return format!("::ffff:{v4}");
            }
            let groups = v6.segments();
            let (mut best, mut best_len, mut run, mut run_len) = (0, 0, 0, 0);
            for (i, group) in groups.iter().enumerate() {
                if *group == 0 {
                    if run_len == 0 {
                        run = i;
                    }
                    run_len += 1;
                    if run_len > best_len {
                        best = run;
                        best_len = run_len;
                    }
                } else {
                    run_len = 0;
                }
            }
            let hex = |slice: &[u16]| {
                slice
                    .iter()
                    .map(|g| format!("{g:x}"))
                    .collect::<Vec<_>>()
                    .join(":")
            };
            if best_len > 1 {
                format!(
                    "{}::{}",
                    hex(&groups[..best]),
                    hex(&groups[best + best_len..])
                )
            } else {
                hex(&groups)
            }
        }
    }
}

/// The reference `_validate_http_url` / `_validate_auth_url` URL view: an
/// exact http(s) endpoint path, no credentials, query or fragment.
/// Neither reference checks the hostname charset (only `_validate_http_url`
/// rejects whitespace in it, applied by its caller below), so a Unicode
/// or space-bearing hostname passes here exactly as in the reference.
pub(crate) fn authority_endpoint(value: &str, path: &str) -> Result<Endpoint, bool> {
    // `Err(true)`: urlsplit/port raised; `Err(false)`: a shape rejection.
    let parts = urlsplit(value).map_err(|_| true)?;
    let bracketed = value
        .split_once("://")
        .map(|(_, rest)| rest.split(['/', '?', '#']).next().unwrap_or(""))
        .is_some_and(|netloc| netloc.contains('['));
    let host = parts.hostname.clone().ok_or(false)?;
    if bracketed && crate::proxy_config::check_bracketed_host(&host).is_err() {
        // Python 3.11.15 urlsplit rejects a bracketed host that is neither
        // an IPv6 literal (zone allowed) nor a vFuture name.
        return Err(true);
    }
    if !matches!(parts.scheme.as_str(), "http" | "https")
        || parts.has_userinfo
        || parts.has_query
        || parts.has_fragment
        || parts.path != path
    {
        return Err(false);
    }
    let scheme = if parts.scheme == "https" {
        Scheme::Https
    } else {
        Scheme::Http
    };
    Ok(Endpoint::new(scheme, &host, parts.port, path))
}

#[derive(Clone)]
pub struct CwaSettings {
    pub url: String,
    pub endpoint: Endpoint,
    pub cookie_names: Vec<String>,
}

#[derive(Clone)]
pub struct AuthSettings {
    pub mode: Mode,
    api_token: Option<String>,
    pub cwa: Option<CwaSettings>,
    pub cwa_timeout: f64,
    pub cwa_cache_ttl: f64,
    pub cwa_cache_max: usize,
    pub cwa_max_inflight: usize,
    pub cwa_max_response: usize,
    identity_networks: Vec<IpNet>,
    subject_header: String,
    roles_header: String,
    pub broker: Option<BrokerSettings>,
    /// The raw configured `BT_PUBLIC_ORIGIN` in browser modes.
    pub public_origin: String,
}
impl std::fmt::Debug for AuthSettings {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("AuthSettings")
            .field("mode", &self.mode)
            .finish_non_exhaustive()
    }
}

impl AuthSettings {
    /// `RequestAuthenticator.from_environment`, then the `server.py`
    /// browser-origin setting, in reference validation order. Reader keys
    /// are loaded later, by the worker, never during validation.
    pub fn parse(source: &Environment) -> Result<Self, ConfigError> {
        let raw_mode = env(source, "BT_AUTH_MODE", "token");
        let normalized = python_lower(python_strip(raw_mode));
        if normalized == "disabled" && !truthy(env(source, "BT_ALLOW_INSECURE_AUTH", "false")) {
            return Err(ConfigError(
                "BT_AUTH_MODE=disabled requires BT_ALLOW_INSECURE_AUTH=true",
            ));
        }
        let split = |name: &str, default: &str| -> Vec<String> {
            env(source, name, default)
                .split(',')
                .map(python_strip)
                .filter(|v| !v.is_empty())
                .map(str::to_owned)
                .collect()
        };
        let cookie_names = split("BT_CWA_AUTH_COOKIE_NAMES", "session,remember_token");
        let trusted = split("BT_IDENTITY_TRUSTED_PROXIES", "");
        let broker = if normalized == "reader_session" {
            Some(BrokerSettings::parse(source)?)
        } else {
            None
        };
        let mode = match normalized.as_str() {
            "token" => Mode::Token,
            "cwa_session" => Mode::CwaSession,
            "reader_session" => Mode::ReaderSession,
            "forwarded" => Mode::Forwarded,
            "disabled" => Mode::Disabled,
            _ => {
                return Err(ConfigError(
                    "BT_AUTH_MODE must be one of ['cwa_session', 'disabled', 'forwarded', 'reader_session', 'token']",
                ));
            }
        };
        let token = env(source, "BT_API_TOKEN", "");
        if !token.is_empty() && !safe_token(token) {
            return Err(ConfigError(
                "BT_API_TOKEN must be a printable ASCII token without spaces",
            ));
        }
        if mode == Mode::Token && token.is_empty() {
            return Err(ConfigError("BT_API_TOKEN is required in token mode"));
        }
        let cwa_timeout = finite_positive(
            env(source, "BT_CWA_AUTH_TIMEOUT_SECONDS", "2"),
            "BT_CWA_AUTH_TIMEOUT_SECONDS must be a finite positive number",
        )?;
        let cwa_cache_ttl = finite_positive(
            env(source, "BT_CWA_AUTH_CACHE_TTL_SECONDS", "15"),
            "BT_CWA_AUTH_CACHE_TTL_SECONDS must be a finite positive number",
        )?;
        let cwa_cache_max = positive_int(
            env(source, "BT_CWA_AUTH_CACHE_MAX_ENTRIES", "10000"),
            "BT_CWA_AUTH_CACHE_MAX_ENTRIES must be a positive integer",
        )?;
        let cwa_max_inflight = positive_int(
            env(source, "BT_CWA_AUTH_MAX_INFLIGHT", "8"),
            "BT_CWA_AUTH_MAX_INFLIGHT must be a positive integer",
        )?;
        let cwa_max_response = positive_int(
            env(source, "BT_CWA_AUTH_MAX_RESPONSE_BYTES", "262144"),
            "BT_CWA_AUTH_MAX_RESPONSE_BYTES must be a positive integer",
        )?;
        let cwa = if mode == Mode::CwaSession {
            let url = env(source, "BT_CWA_AUTH_URL", "");
            if url.is_empty() {
                return Err(ConfigError(
                    "BT_CWA_AUTH_URL is required in cwa_session mode",
                ));
            }
            if url != python_strip(url) || url.chars().any(control) {
                return Err(ConfigError("BT_CWA_AUTH_URL must be a clean absolute URL"));
            }
            let endpoint = authority_endpoint(url, "/ajax/emailstat").map_err(|raised| {
                ConfigError(if raised {
                    "BT_CWA_AUTH_URL must be an http(s) URL"
                } else {
                    "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"
                })
            })?;
            // `_validate_http_url` alone rejects whitespace in the hostname.
            if endpoint.host.chars().any(char::is_whitespace) {
                return Err(ConfigError(
                    "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint",
                ));
            }
            let mut names: Vec<String> = Vec::new();
            for name in cookie_names {
                if !names.contains(&name) {
                    names.push(name);
                }
            }
            let name_ok = |n: &String| {
                (1..=64).contains(&n.len())
                    && n.bytes()
                        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
            };
            if names.is_empty() || names.len() > 16 || !names.iter().all(name_ok) {
                return Err(ConfigError(
                    "BT_CWA_AUTH_COOKIE_NAMES must contain 1-16 safe cookie names",
                ));
            }
            Some(CwaSettings {
                url: url.to_owned(),
                endpoint,
                cookie_names: names,
            })
        } else {
            None
        };
        let identity_networks = trusted
            .iter()
            .map(|t| python_ip_network(t))
            .collect::<Option<Vec<_>>>()
            .ok_or(ConfigError(
                "BT_IDENTITY_TRUSTED_PROXIES contains an invalid IP or CIDR",
            ))?;
        if mode == Mode::Forwarded && identity_networks.is_empty() {
            return Err(ConfigError(
                "BT_IDENTITY_TRUSTED_PROXIES is required in forwarded mode",
            ));
        }
        if mode == Mode::Forwarded
            && identity_networks
                .iter()
                .any(|n| n.prefix_len() != n.max_prefix_len())
        {
            return Err(ConfigError(
                "BT_IDENTITY_TRUSTED_PROXIES must contain only exact /32 or /128 peers",
            ));
        }
        let subject_header = env(source, "BT_FORWARDED_SUBJECT_HEADER", "X-BT-Subject");
        if !header_name_ok(subject_header) {
            return Err(ConfigError(
                "BT_FORWARDED_SUBJECT_HEADER must be a bounded HTTP header name",
            ));
        }
        let roles_header = env(source, "BT_FORWARDED_ROLES_HEADER", "X-BT-Roles");
        if !roles_header.is_empty() && !header_name_ok(roles_header) {
            return Err(ConfigError(
                "BT_FORWARDED_ROLES_HEADER must be empty or a bounded HTTP header name",
            ));
        }
        let public_origin = if mode.browser() {
            let origin = env(source, "BT_PUBLIC_ORIGIN", "");
            crate::config::cors_origin(origin).map_err(|_| {
                ConfigError(
                    "BT_PUBLIC_ORIGIN must be one exact http(s) origin in browser auth modes",
                )
            })?;
            origin.to_owned()
        } else {
            String::new()
        };
        Ok(Self {
            mode,
            api_token: (!token.is_empty()).then(|| token.to_owned()),
            cwa,
            cwa_timeout,
            cwa_cache_ttl,
            cwa_cache_max,
            cwa_max_inflight,
            cwa_max_response,
            identity_networks,
            subject_header: subject_header.to_ascii_lowercase(),
            roles_header: roles_header.to_ascii_lowercase(),
            broker,
            public_origin,
        })
    }

    pub fn api_token(&self) -> Option<&str> {
        self.api_token.as_deref()
    }
}

/// Request outcome classes the API maps to 401 and 503.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum AuthError {
    Rejected,
    Unavailable,
}

#[derive(Clone, PartialEq, Eq)]
pub struct Identity {
    pub subject: Subject,
    pub roles: Vec<String>,
}

/// The CWA login-time request context (`CwaSessionBinding`): the validated
/// address text and the latin-1 User-Agent, if any.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Binding {
    pub remote_addr: String,
    pub user_agent: Option<String>,
}

/// `_clean_single_ip`.
pub(crate) fn clean_single_ip(value: &str) -> Result<String, AuthError> {
    if value.is_empty()
        || value.chars().count() > 64
        || value != python_strip(value)
        || value.contains([',', '%'])
        || value.chars().any(control)
        || python_ip(value).is_none()
    {
        return Err(AuthError::Rejected);
    }
    Ok(value.to_owned())
}

/// `_validated_cwa_binding` (the remote address check is `clean_single_ip`).
fn validated_binding(binding: &Binding) -> Result<(), AuthError> {
    clean_single_ip(&binding.remote_addr)?;
    if let Some(agent) = &binding.user_agent
        && (agent.chars().any(control)
            || agent.chars().count() > 4096
            || agent.chars().any(|c| c as u32 > 255))
    {
        return Err(AuthError::Rejected);
    }
    Ok(())
}

/// `_ValidationCache`: opaque decision hashes and booleans only (TTL, LRU).
struct ValidationCache {
    ttl: Duration,
    max: usize,
    state: Mutex<CacheState>,
}
#[derive(Default)]
struct CacheState {
    entries: HashMap<String, (Instant, bool, u64)>,
    recency: BTreeMap<u64, String>,
    clock: u64,
}
impl CacheState {
    fn touch(&mut self, key: &str) {
        self.clock += 1;
        let entry = self.entries.get_mut(key).expect("present");
        self.recency.remove(&entry.2);
        entry.2 = self.clock;
        self.recency.insert(self.clock, key.to_owned());
    }
}
impl ValidationCache {
    fn new(ttl: f64, max: usize) -> Self {
        Self {
            ttl: Duration::try_from_secs_f64(ttl).unwrap_or(Duration::MAX),
            max,
            state: Mutex::new(CacheState::default()),
        }
    }
    fn get(&self, key: &str) -> Option<bool> {
        let now = Instant::now();
        let mut state = lock(&self.state);
        let (expires, valid, stamp) = *state.entries.get(key)?;
        if expires <= now {
            state.entries.remove(key);
            state.recency.remove(&stamp);
            return None;
        }
        state.touch(key);
        Some(valid)
    }
    fn put(&self, key: &str, valid: bool) {
        let expires = Instant::now()
            .checked_add(self.ttl)
            .unwrap_or_else(far_future);
        let mut state = lock(&self.state);
        let stamp = state.entries.get(key).map_or(0, |e| e.2);
        state
            .entries
            .insert(key.to_owned(), (expires, valid, stamp));
        state.touch(key);
        while state.entries.len() > self.max {
            let Some((_, oldest)) = state.recency.pop_first() else {
                break;
            };
            state.entries.remove(&oldest);
        }
    }
}
fn far_future() -> Instant {
    Instant::now() + Duration::from_secs(100 * 365 * 24 * 3600)
}

type FlightResult = Option<Result<bool, AuthError>>;

/// `SingleFlight(max_entries=max_inflight, result_ttl_seconds=0)`: one
/// authority probe per decision key; followers wait their own deadline.
struct Flights {
    max: usize,
    active: Mutex<HashMap<String, watch::Receiver<FlightResult>>>,
}
impl Flights {
    async fn run(
        &self,
        key: &str,
        timeout: Duration,
        probe: BoxFuture<'static, Result<bool, AuthError>>,
    ) -> Result<bool, AuthError> {
        let leader = {
            let mut active = lock(&self.active);
            // A completed flight is retained for zero seconds.
            active.retain(|_, rx| rx.borrow().is_none());
            match active.get(key) {
                Some(rx) => Err(rx.clone()),
                None => {
                    if active.len() >= self.max {
                        return Err(AuthError::Unavailable);
                    }
                    let (tx, rx) = watch::channel(None);
                    active.insert(key.to_owned(), rx);
                    // The leader's probe completes even if its own request
                    // is abandoned, as the reference thread would.
                    Ok(tokio::spawn(async move {
                        let result = probe.await;
                        let _ = tx.send(Some(result));
                        result
                    }))
                }
            }
        };
        let follower = match leader {
            Ok(task) => return task.await.unwrap_or(Err(AuthError::Unavailable)),
            Err(rx) => Some(rx),
        };
        let mut rx = follower.expect("follower");
        match tokio::time::timeout(timeout, rx.wait_for(Option::is_some)).await {
            Ok(Ok(result)) => result.expect("completed"),
            _ => Err(AuthError::Unavailable),
        }
    }
}

/// One authority response, as the reference probes read it.
pub trait AuthorityResponse: Send {
    fn status(&self) -> u16;
    /// Latin-1 header text, repeated fields joined with ", ".
    fn header(&self, name: &str) -> Option<String>;
    fn chunk(&mut self) -> BoxFuture<'_, Result<Option<bytes::Bytes>, ()>>;
}

/// The authority transport; production uses the deadline HTTP client and
/// tests inject scripted responses (the reference `http_get` seam).
pub trait AuthorityClient: Send + Sync {
    fn get<'a>(
        &'a self,
        endpoint: &'a Endpoint,
        headers: Vec<(&'static str, String)>,
        timeout: Duration,
        deadline: Instant,
    ) -> BoxFuture<'a, Result<Box<dyn AuthorityResponse>, ()>>;
}

struct HttpResponse(transport::UpstreamResponse);
impl AuthorityResponse for HttpResponse {
    fn status(&self) -> u16 {
        self.0.status
    }
    fn header(&self, name: &str) -> Option<String> {
        let mut values = self.0.headers.get_all(name).iter().peekable();
        values.peek()?;
        Some(
            values
                .map(|v| v.as_bytes().iter().map(|&b| b as char).collect::<String>())
                .collect::<Vec<_>>()
                .join(", "),
        )
    }
    fn chunk(&mut self) -> BoxFuture<'_, Result<Option<bytes::Bytes>, ()>> {
        Box::pin(async move { self.0.chunk().await.map_err(|_: TransportError| ()) })
    }
}

/// No ambient proxy, no redirects, a fresh connection per probe, bounded
/// DNS on the authority resolver pool and one absolute deadline.
pub struct HttpAuthority;
impl AuthorityClient for HttpAuthority {
    fn get<'a>(
        &'a self,
        endpoint: &'a Endpoint,
        headers: Vec<(&'static str, String)>,
        timeout: Duration,
        deadline: Instant,
    ) -> BoxFuture<'a, Result<Box<dyn AuthorityResponse>, ()>> {
        Box::pin(async move {
            let now = Instant::now();
            let budget = WorkBudget::starting_at(
                BudgetLimits {
                    max_attempts: u64::MAX,
                    max_input_bytes: u64::MAX,
                    max_output_tokens: u64::MAX,
                    deadline: deadline.saturating_duration_since(now),
                },
                now,
            );
            let response = transport::get(transport::GetRequest {
                endpoint,
                headers: &headers,
                timeout,
                budget: &budget,
            })
            .await
            .map_err(|_| ())?;
            Ok(Box::new(HttpResponse(response)) as Box<dyn AuthorityResponse>)
        })
    }
}

/// Python `int(text, 10)` for a stripped Content-Length, saturating; the
/// caller only compares against zero and the body limit.
fn content_length(raw: &str) -> Option<i128> {
    crate::config::python_int(raw).map(|text| {
        let (negative, digits) = match text.strip_prefix('-') {
            Some(rest) => (true, rest),
            None => (false, text.as_str()),
        };
        let magnitude = digits.bytes().fold(0i128, |n, d| {
            n.saturating_mul(10).saturating_add(i128::from(d - b'0'))
        });
        if negative { -magnitude } else { magnitude }
    })
}

/// How a probe body failed: the shape is a rejection, transport/size/deadline
/// failures leave the authority unavailable.
pub(crate) enum BodyError {
    Unavailable,
    NotJson,
}

/// `iter_content` under the absolute deadline and byte cap, then the
/// declared length check that precedes it in the reference.
pub(crate) async fn read_bounded_json(
    response: &mut dyn AuthorityResponse,
    limit: usize,
    deadline: Instant,
) -> Result<Value, BodyError> {
    let payload = read_bounded_body(response, limit, deadline).await?;
    serde_json::from_slice(&payload).map_err(|_| BodyError::NotJson)
}

/// The bounded body bytes of `_read_bounded_json`, before JSON decoding.
pub(crate) async fn read_bounded_body(
    response: &mut dyn AuthorityResponse,
    limit: usize,
    deadline: Instant,
) -> Result<Vec<u8>, BodyError> {
    if let Some(declared) = response.header("content-length") {
        let declared = python_strip(&declared);
        if !declared.is_empty() {
            let size = content_length(declared).ok_or(BodyError::Unavailable)?;
            if size < 0 || size > limit as i128 {
                return Err(BodyError::Unavailable);
            }
        }
    }
    // Requests decodes gzip/deflate bodies; the candidate never requests a
    // coding, so a coded body fails closed rather than being read raw.
    if response.header("content-encoding").is_some_and(|coding| {
        !matches!(
            python_strip(&coding).to_ascii_lowercase().as_str(),
            "" | "identity"
        )
    }) {
        return Err(BodyError::Unavailable);
    }
    let mut payload = Vec::new();
    loop {
        let chunk = match tokio::time::timeout_at(deadline.into(), response.chunk()).await {
            Ok(Ok(Some(chunk))) => chunk,
            Ok(Ok(None)) => break,
            _ => return Err(BodyError::Unavailable),
        };
        if Instant::now() >= deadline || payload.len() + chunk.len() > limit {
            return Err(BodyError::Unavailable);
        }
        payload.extend_from_slice(&chunk);
    }
    if Instant::now() >= deadline {
        return Err(BodyError::Unavailable);
    }
    Ok(payload)
}

pub(crate) fn json_media_type(response: &dyn AuthorityResponse) -> bool {
    let content_type = response.header("content-type").unwrap_or_default();
    let main = content_type.split(';').next().unwrap_or("");
    python_lower(python_strip(main)) == "application/json"
}

struct Cwa {
    settings: CwaSettings,
    timeout: Duration,
    max_response: usize,
    tenant_key: [u8; 32],
    cache: ValidationCache,
    flights: Flights,
    client: Arc<dyn AuthorityClient>,
}

impl Cwa {
    /// `_cwa_cookie_valid`: cached, coalesced authority decision.
    async fn cookie_valid(
        &self,
        cookie_header: &str,
        canonical: &str,
        binding: &Binding,
    ) -> Result<bool, AuthError> {
        let session_key = Sha256::digest(canonical.as_bytes());
        let decision = decision_key(&session_key, binding);
        if let Some(valid) = self.cache.get(&decision) {
            return Ok(valid);
        }
        let probe = probe_cwa(
            self.client.clone(),
            self.settings.endpoint.clone(),
            cookie_header.to_owned(),
            binding.clone(),
            self.timeout,
            self.max_response,
        );
        let valid = self
            .flights
            .run(&decision, self.timeout + Duration::from_millis(250), probe)
            .await?;
        self.cache.put(&decision, valid);
        Ok(valid)
    }
}

/// `_cwa_decision_key`: no cookie, address or user agent is retained.
fn decision_key(session_key: &[u8], binding: &Binding) -> String {
    let agent = match &binding.user_agent {
        None => vec![0u8],
        Some(agent) => std::iter::once(1u8)
            .chain(agent.chars().map(|c| c as u32 as u8))
            .collect(),
    };
    let mut digest = Sha256::new();
    digest.update(b"book-translator:cwa-validation:v1\0");
    for part in [session_key, binding.remote_addr.as_bytes(), &agent] {
        digest.update((part.len() as u64).to_be_bytes());
        digest.update(part);
    }
    crate::persistence::hex(&digest.finalize())
}

/// Requests' `check_header_validity` for a value: empty, or not starting
/// with (Unicode) whitespace. It raises before any connection is made.
pub(crate) fn requests_header_value(value: &str) -> bool {
    value
        .chars()
        .next()
        .is_none_or(|first| !crate::persistence::python_whitespace(first))
}

/// `_probe_cwa`: `Ok(true)` only for an authenticated JSON task list.
fn probe_cwa(
    client: Arc<dyn AuthorityClient>,
    endpoint: Endpoint,
    cookie_header: String,
    binding: Binding,
    timeout: Duration,
    max_response: usize,
) -> BoxFuture<'static, Result<bool, AuthError>> {
    Box::pin(async move {
        let deadline = Instant::now() + timeout;
        let mut headers = vec![
            ("accept", "application/json".to_owned()),
            ("cookie", cookie_header),
            ("x-forwarded-for", binding.remote_addr.clone()),
        ];
        let unavailable = Err(AuthError::Unavailable);
        if let Some(agent) = binding.user_agent {
            if !requests_header_value(&agent) {
                return unavailable;
            }
            headers.push(("user-agent", agent));
        }
        let Ok(Ok(mut response)) = tokio::time::timeout_at(
            deadline.into(),
            client.get(&endpoint, headers, timeout, deadline),
        )
        .await
        else {
            return unavailable;
        };
        if Instant::now() >= deadline {
            return unavailable;
        }
        match response.status() {
            200 => {
                if !json_media_type(response.as_ref()) {
                    return Ok(false);
                }
                match read_bounded_json(response.as_mut(), max_response, deadline).await {
                    Ok(Value::Array(items)) => Ok(items.iter().all(Value::is_object)),
                    Ok(_) | Err(BodyError::NotJson) => Ok(false),
                    Err(BodyError::Unavailable) => unavailable,
                }
            }
            401 | 403 | 300..=399 => Ok(false),
            _ => unavailable,
        }
    })
}

/// The reference `RequestAuthenticator` for one reader.
pub struct Authenticator {
    pub mode: Mode,
    api_token: Option<String>,
    identity_networks: Vec<IpNet>,
    subject_header: String,
    roles_header: String,
    cwa: Option<Cwa>,
    pub broker: Option<Broker>,
}

impl Authenticator {
    /// Build the runtime authenticator; durable keys were loaded by the
    /// worker after configuration validation.
    pub fn new(settings: &AuthSettings, keys: AuthKeys, client: Arc<dyn AuthorityClient>) -> Self {
        let cwa = settings.cwa.clone().map(|cwa| Cwa {
            settings: cwa,
            timeout: Duration::try_from_secs_f64(settings.cwa_timeout).unwrap_or(Duration::MAX),
            max_response: settings.cwa_max_response,
            tenant_key: keys.cwa_tenant.expect("cwa_session tenant key"),
            cache: ValidationCache::new(settings.cwa_cache_ttl, settings.cwa_cache_max),
            flights: Flights {
                max: settings.cwa_max_inflight,
                active: Mutex::new(HashMap::new()),
            },
            client: client.clone(),
        });
        let broker = settings.broker.clone().map(|broker| {
            let (session, tenant) = keys.reader.expect("reader_session keys");
            Broker::new(broker, session, tenant, client.clone())
        });
        Self {
            mode: settings.mode,
            api_token: settings.api_token.clone(),
            identity_networks: settings.identity_networks.clone(),
            subject_header: settings.subject_header.clone(),
            roles_header: settings.roles_header.clone(),
            cwa,
            broker,
        }
    }

    /// `RequestAuthenticator.authenticate`.
    pub async fn authenticate(
        &self,
        headers: &HeaderMap,
        peer: &str,
        binding: Option<&Binding>,
    ) -> Result<Identity, AuthError> {
        let identity = |subject| Identity {
            subject,
            roles: Vec::new(),
        };
        match self.mode {
            Mode::Disabled => Ok(identity(Subject::legacy_anonymous())),
            Mode::Token => {
                let provided = wsgi_header(headers, "x-bt-token").unwrap_or_default();
                let expected = self.api_token.as_deref().unwrap_or("");
                if !safe_token(&provided)
                    || !bool::from(provided.as_bytes().ct_eq(expected.as_bytes()))
                {
                    return Err(AuthError::Rejected);
                }
                Ok(Identity {
                    subject: Subject::token(expected),
                    roles: vec!["operator".into()],
                })
            }
            Mode::Forwarded => self.forwarded(headers, peer),
            Mode::ReaderSession => {
                let broker = self.broker.as_ref().ok_or(AuthError::Rejected)?;
                let binding = binding.ok_or(AuthError::Rejected)?;
                broker
                    .authenticate(headers, binding)
                    .map(identity)
                    .map_err(|e| match e {
                        BrokerError::Rejected => AuthError::Rejected,
                        BrokerError::Unavailable => AuthError::Unavailable,
                    })
            }
            Mode::CwaSession => self.cwa_session(headers, binding).await.map(identity),
        }
    }

    fn forwarded(&self, headers: &HeaderMap, peer: &str) -> Result<Identity, AuthError> {
        // The browser cookie belongs only at the identity edge.
        if wsgi_header(headers, "cookie").is_some_and(|c| !c.is_empty()) {
            return Err(AuthError::Rejected);
        }
        let peer = python_ip(peer).ok_or(AuthError::Rejected)?;
        if !self.identity_networks.iter().any(|n| n.contains(&peer)) {
            return Err(AuthError::Rejected);
        }
        let subject = wsgi_header(headers, &self.subject_header).unwrap_or_default();
        if subject.is_empty()
            || subject != python_strip(&subject)
            || subject.chars().count() > 512
            || subject.chars().any(control)
        {
            return Err(AuthError::Rejected);
        }
        let roles_header = if self.roles_header.is_empty() {
            String::new()
        } else {
            wsgi_header(headers, &self.roles_header).unwrap_or_default()
        };
        if roles_header.chars().count() > 2048 {
            return Err(AuthError::Rejected);
        }
        let roles: Vec<String> = roles_header
            .split(',')
            .map(python_strip)
            .filter(|r| !r.is_empty())
            .map(str::to_owned)
            .collect();
        if roles.len() > 32 || !roles.iter().all(|r| role_ok(r)) {
            return Err(AuthError::Rejected);
        }
        Ok(Identity {
            subject: Subject::forwarded_verified(&subject),
            roles,
        })
    }

    /// `_selected_cookies` with Python's `SimpleCookie`.
    fn selected_cookies(
        &self,
        cwa: &Cwa,
        headers: &HeaderMap,
    ) -> Result<Vec<(String, String)>, AuthError> {
        let raw = wsgi_header(headers, "cookie").unwrap_or_default();
        let names: Vec<&str> = cwa
            .settings
            .cookie_names
            .iter()
            .map(String::as_str)
            .collect();
        selected_simple_cookies(&raw, &names).map_err(|_| AuthError::Rejected)
    }

    /// `_authenticate_cwa_session`: a user id proven by a single-cookie
    /// probe names a stable tenant; otherwise the per-credential tenant.
    async fn cwa_session(
        &self,
        headers: &HeaderMap,
        binding: Option<&Binding>,
    ) -> Result<Subject, AuthError> {
        let cwa = self.cwa.as_ref().ok_or(AuthError::Rejected)?;
        let binding = binding.ok_or(AuthError::Rejected)?;
        validated_binding(binding)?;
        let selected = self.selected_cookies(cwa, headers)?;
        let join = |sep: &str| {
            selected
                .iter()
                .map(|(n, v)| format!("{n}={v}"))
                .collect::<Vec<_>>()
                .join(sep)
        };
        let (cookie_header, canonical) = (join("; "), join("\0"));
        let mut tried: Vec<&str> = Vec::new();
        for (name, value) in &selected {
            if !matches!(name.as_str(), "session" | "remember_token") || value.contains(['"', '\\'])
            {
                continue;
            }
            let Some(user) = cwa_cookie_user(name, value) else {
                continue;
            };
            tried.push(name);
            let single = format!("{name}={value}");
            if cwa.cookie_valid(&single, &single, binding).await? {
                return Subject::cwa_user_verified(&cwa.settings.url, &user, &cwa.tenant_key)
                    .map_err(|_| AuthError::Rejected);
            }
        }
        if selected
            .iter()
            .all(|(name, _)| tried.contains(&name.as_str()))
        {
            return Err(AuthError::Rejected);
        }
        if !cwa
            .cookie_valid(&cookie_header, &canonical, binding)
            .await?
        {
            return Err(AuthError::Rejected);
        }
        Ok(Subject::cwa_opaque_verified(&canonical))
    }
}

/// Durable keys the worker loads after validating the configuration.
#[derive(Default)]
pub struct AuthKeys {
    pub cwa_tenant: Option<[u8; 32]>,
    pub reader: Option<([u8; 32], [u8; 32])>,
}

/// The trusted-proxy view `server.py` derives from `BT_TRUSTED_PROXIES`,
/// `BT_TRUSTED_PROXY_HOST` and `BT_TRUST_PROXY`.
pub struct ProxyTrust {
    networks: Vec<IpNet>,
    host: String,
    legacy_any_peer: bool,
    resolved: tokio::sync::Mutex<(Instant, Vec<IpAddr>)>,
}

impl ProxyTrust {
    pub fn new(networks: &[String], host: &str, legacy_any_peer: bool) -> Self {
        Self {
            networks: networks
                .iter()
                .filter_map(|n| python_ip_network(n))
                .collect(),
            host: host.to_owned(),
            legacy_any_peer,
            resolved: tokio::sync::Mutex::new((Instant::now(), Vec::new())),
        }
    }

    /// `_resolved_trusted_proxy_addresses`: one managed Docker alias,
    /// re-resolved at most every five seconds; failures resolve to nothing.
    async fn resolved(&self) -> Vec<IpAddr> {
        if self.host.is_empty() {
            return Vec::new();
        }
        let mut cache = self.resolved.lock().await;
        let now = Instant::now();
        if now < cache.0 {
            return cache.1.clone();
        }
        let host = self.host.clone();
        let addresses = tokio::task::spawn_blocking(move || {
            use std::net::ToSocketAddrs;
            (host.as_str(), 0)
                .to_socket_addrs()
                .map(|a| a.map(|s| s.ip()).collect::<Vec<_>>())
                .unwrap_or_default()
        })
        .await
        .unwrap_or_default();
        *cache = (now + Duration::from_secs(5), addresses.clone());
        addresses
    }

    async fn trusted_peer(&self, peer: IpAddr, exact_only: bool) -> bool {
        self.networks
            .iter()
            .filter(|n| !exact_only || n.prefix_len() == n.max_prefix_len())
            .any(|n| n.contains(&peer))
            || self.resolved().await.contains(&peer)
    }

    /// `_client_ip`: the rate-limit key. X-Forwarded-For's last hop only
    /// from a trusted peer (or any peer under the legacy switch).
    pub async fn client_ip(&self, peer: &str, headers: &HeaderMap) -> String {
        let forwarded = wsgi_header(headers, "x-forwarded-for").unwrap_or_default();
        let last_hop = if forwarded.is_empty() {
            String::new()
        } else {
            python_strip(forwarded.rsplit(',').next().unwrap_or("")).to_owned()
        };
        if (!self.networks.is_empty() || !self.host.is_empty()) && !last_hop.is_empty() {
            let Some(peer_ip) = python_ip(peer) else {
                return peer.to_owned();
            };
            if self.trusted_peer(peer_ip, false).await {
                return last_hop;
            }
            return peer.to_owned();
        }
        if self.legacy_any_peer && !last_hop.is_empty() {
            return last_hop;
        }
        peer.to_owned()
    }

    /// `_cwa_session_binding`: X-Forwarded-For is authentication material,
    /// accepted only from the managed alias or an exact /32 or /128 peer.
    pub async fn binding(&self, peer: &str, headers: &HeaderMap) -> Result<Binding, AuthError> {
        let peer_text = clean_single_ip(peer)?;
        let peer_ip = python_ip(&peer_text).ok_or(AuthError::Rejected)?;
        let exact_networks = self
            .networks
            .iter()
            .any(|n| n.prefix_len() == n.max_prefix_len());
        let explicit_authority = !self.host.is_empty() || exact_networks;
        let remote_addr = match wsgi_header(headers, "x-forwarded-for") {
            Some(forwarded) => {
                if !self.trusted_peer(peer_ip, true).await {
                    return Err(AuthError::Rejected);
                }
                clean_single_ip(&forwarded)?
            }
            None if explicit_authority => return Err(AuthError::Rejected),
            None => peer_text,
        };
        Ok(Binding {
            remote_addr,
            user_agent: wsgi_header(headers, "user-agent"),
        })
    }
}

/// HMAC-SHA256 helper shared with the reader-session broker.
pub(crate) fn hmac_sha256(key: &[u8], data: &[&[u8]]) -> [u8; 32] {
    let mut mac = Hmac::<Sha256>::new_from_slice(key).expect("HMAC accepts any key length");
    for part in data {
        mac.update(part);
    }
    mac.finalize().into_bytes().into()
}

/// `secrets.compare_digest` on equal-purpose secrets.
pub(crate) fn constant_eq(a: &[u8], b: &[u8]) -> bool {
    a.ct_eq(b).into()
}

pub(crate) fn opaque_sha256(text: &str) -> String {
    sha256_hex(text.as_bytes())
}

#[cfg(test)]
#[path = "auth_tests.rs"]
mod tests;
