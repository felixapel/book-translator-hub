//! Short-lived reader sessions (frozen `reader_session.py`). Raw reader
//! credentials are accepted only by the exchange; ordinary requests carry an
//! opaque five-minute cookie whose record holds no upstream credential.
use crate::{
    auth::{
        AuthorityClient, Binding, BodyError, authority_endpoint, constant_eq, hmac_sha256,
        json_media_type, positive_int, python_compressed, python_ip, read_bounded_json,
        wsgi_header,
    },
    config::{ConfigError, Environment},
    cookies::{cookie_name_ok, cwa_cookie_user, reader_cookie_header},
    persistence::{Subject, python_strip},
    transport::Endpoint,
};
use axum::http::HeaderMap;
use serde_json::Value;
use std::{
    collections::{BTreeMap, HashMap},
    net::IpAddr,
    sync::{Arc, Mutex, MutexGuard},
    time::{Duration, Instant},
};

const KAVITA_COOKIE: &str = ".AspNetCore.Cookies";
const KAVITA_CERTIFIED: [&str; 2] = ["0.9.0.2", "0.9.1.4"];

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|_| std::process::abort())
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BrokerError {
    Rejected,
    Unavailable,
}

#[derive(Clone)]
pub struct BrokerSettings {
    pub reader_type: String,
    pub reader_version: String,
    pub auth_url: String,
    endpoint: Endpoint,
    pub public_origin: String,
    pub secure_cookie: bool,
    pub cookie_name: String,
    pub ttl_seconds: u64,
    pub max_entries: usize,
    pub timeout: f64,
    pub max_response: usize,
}

/// `_clean_origin`: one exact http(s) origin, HTTPS outside loopback.
fn clean_origin(value: &str) -> Result<(String, bool), ConfigError> {
    if value != python_strip(value)
        || !value.is_ascii()
        || value.chars().any(|c| (c as u32) < 33 || c as u32 == 127)
    {
        return Err(ConfigError("BT_PUBLIC_ORIGIN must be one clean origin"));
    }
    let shape = ConfigError("BT_PUBLIC_ORIGIN must be one http(s) origin");
    if !netloc_valid(value) {
        return Err(shape);
    }
    let parts = crate::provider::urlsplit(value).map_err(|_| shape.clone())?;
    let host = parts.hostname.clone().ok_or(shape.clone())?;
    if value.contains('[') && !matches!(python_ip(&host), Some(IpAddr::V6(_))) {
        // Python 3.11.15 `urlsplit` rejects a bracketed non-IPv6 host.
        return Err(shape);
    }
    if !matches!(parts.scheme.as_str(), "http" | "https")
        || parts.has_userinfo
        || !matches!(parts.path.as_str(), "" | "/")
        || parts.has_query
        || parts.has_fragment
    {
        return Err(shape);
    }
    let host = host.to_ascii_lowercase();
    let loopback = host == "localhost" || python_ip(&host).is_some_and(python_loopback);
    if parts.scheme != "https" && !loopback {
        return Err(ConfigError(
            "reader sessions require HTTPS outside loopback development",
        ));
    }
    let mut authority = if host.contains(':') {
        format!("[{host}]")
    } else {
        host
    };
    if let Some(port) = parts.port {
        authority.push_str(&format!(":{port}"));
    }
    let normalized = format!("{}://{authority}", parts.scheme);
    if !value
        .trim_end_matches('/')
        .eq_ignore_ascii_case(&normalized)
    {
        return Err(ConfigError(
            "BT_PUBLIC_ORIGIN must contain one exact authority",
        ));
    }
    Ok((normalized, parts.scheme == "https"))
}

/// `ipaddress` `.is_loopback` (Python 3.11.15): an IPv4-mapped IPv6 address
/// is loopback exactly when its IPv4 address is.
fn python_loopback(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => v4.is_loopback(),
        IpAddr::V6(v6) => v6
            .to_ipv4_mapped()
            .map_or(v6.is_loopback(), |v4| v4.is_loopback()),
    }
}

/// `ValueError` cases of Python 3.11.15 `urlsplit(...).port` that the shared
/// URL parser accepts: data before `[` or between `]` and the port delimiter,
/// an empty bracketed host, and an unbracketed port that is not all ASCII
/// digits (so a second `:` is never folded into the host).
fn netloc_valid(url: &str) -> bool {
    let scheme_end = url.find(':').filter(|&i| {
        url[..i]
            .chars()
            .next()
            .is_some_and(|c| c.is_ascii_alphabetic())
            && url[..i]
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'))
    });
    let rest = scheme_end.map_or(url, |i| &url[i + 1..]);
    let Some(after) = rest.strip_prefix("//") else {
        return true;
    };
    let netloc = &after[..after.find(['/', '?', '#']).unwrap_or(after.len())];
    let hostinfo = netloc.rsplit('@').next().unwrap_or("");
    if netloc.contains('[') && netloc.contains(']') {
        let Some((before, bracketed)) = hostinfo.split_once('[') else {
            return true;
        };
        let (host, after_bracket) = bracketed.split_once(']').unwrap_or((bracketed, ""));
        return before.is_empty()
            && !host.is_empty()
            && (after_bracket.is_empty() || after_bracket.starts_with(':'));
    }
    hostinfo
        .split_once(':')
        .is_none_or(|(_, port)| port.bytes().all(|b| b.is_ascii_digit()))
}

/// `proxy.header_contract.session_cookie_name`.
fn session_cookie_name(value: &str, secure: bool) -> Result<String, ConfigError> {
    let name = if value.is_empty() {
        if secure {
            "__Host-bt-session"
        } else {
            "bt-session"
        }
    } else {
        value
    };
    if !cookie_name_ok(name) {
        return Err(ConfigError("BT_SESSION_COOKIE_NAME is invalid"));
    }
    if secure != name.starts_with("__Host-") {
        return Err(ConfigError(
            "BT_SESSION_COOKIE_NAME must match the public origin security boundary",
        ));
    }
    Ok(name.to_owned())
}

fn canonical_uuid(value: &str) -> bool {
    let bytes = value.as_bytes();
    let hex = |b: &u8| b.is_ascii_digit() || (b'a'..=b'f').contains(b);
    bytes.len() == 36
        && bytes.iter().enumerate().all(|(i, b)| match i {
            8 | 13 | 18 | 23 => *b == b'-',
            14 => (b'1'..=b'5').contains(b),
            19 => matches!(b, b'8' | b'9' | b'a' | b'b'),
            _ => hex(b),
        })
}

impl BrokerSettings {
    /// `ReaderSessionBroker.__init__` validation for `broker_from_environment`.
    /// Unlike the reference, keys are created only after this succeeds.
    pub fn parse(source: &Environment) -> Result<Self, ConfigError> {
        let get = |name: &str, default: &'static str| -> String {
            source
                .get(name)
                .cloned()
                .unwrap_or_else(|| default.to_owned())
        };
        let reader_type = get("BT_READER_TYPE", "");
        if !matches!(reader_type.as_str(), "cwa" | "kavita") {
            return Err(ConfigError("BT_READER_TYPE must be cwa or kavita"));
        }
        let reader_version = get("BT_READER_VERSION", "");
        if reader_type == "kavita" && !KAVITA_CERTIFIED.contains(&reader_version.as_str()) {
            return Err(ConfigError("Kavita reader version is not certified"));
        }
        if reader_version.is_empty() {
            return Err(ConfigError("BT_READER_VERSION is required"));
        }
        if !canonical_uuid(&get("BT_READER_CONNECTOR_ID", "")) {
            return Err(ConfigError(
                "BT_READER_CONNECTOR_ID must be a canonical UUID",
            ));
        }
        let ttl = positive_int(
            &get("BT_SESSION_TTL_SECONDS", "300"),
            "BT_SESSION_TTL_SECONDS must be a positive integer",
        )?;
        if ttl > 300 {
            return Err(ConfigError("BT_SESSION_TTL_SECONDS must not exceed 300"));
        }
        let auth_url = get("BT_READER_AUTH_URL", "");
        let (path, message) = if reader_type == "kavita" {
            (
                "/api/Account",
                "BT_READER_AUTH_URL must target exact /api/Account",
            )
        } else {
            (
                "/ajax/emailstat",
                "BT_READER_AUTH_URL must target exact /ajax/emailstat",
            )
        };
        let endpoint = (if netloc_valid(&auth_url) {
            authority_endpoint(&auth_url, path)
        } else {
            Err(true)
        })
        .and_then(|e| {
            if auth_url == python_strip(&auth_url) {
                Ok(e)
            } else {
                Err(false)
            }
        })
        .map_err(|raised| {
            ConfigError(if raised {
                "BT_READER_AUTH_URL is invalid"
            } else {
                message
            })
        })?;
        let (public_origin, secure_cookie) = clean_origin(&get("BT_PUBLIC_ORIGIN", ""))?;
        let cookie_name = session_cookie_name(&get("BT_SESSION_COOKIE_NAME", ""), secure_cookie)?;
        let max_entries = positive_int(
            &get("BT_SESSION_MAX_ENTRIES", "10000"),
            "BT_SESSION_MAX_ENTRIES must be a positive integer",
        )?;
        let timeout = crate::config::python_float(&get("BT_READER_AUTH_TIMEOUT_SECONDS", "2"))
            .filter(|n| n.is_finite() && *n > 0.0)
            .ok_or(ConfigError(
                "BT_READER_AUTH_TIMEOUT_SECONDS must be finite and positive",
            ))?;
        let max_response = positive_int(
            &get("BT_READER_AUTH_MAX_RESPONSE_BYTES", "262144"),
            "BT_READER_AUTH_MAX_RESPONSE_BYTES must be a positive integer",
        )?;
        Ok(Self {
            reader_type,
            reader_version,
            auth_url,
            endpoint,
            public_origin,
            secure_cookie,
            cookie_name,
            ttl_seconds: ttl as u64,
            max_entries,
            timeout,
            max_response,
        })
    }
}

struct Record {
    subject: Subject,
    expires_at: Instant,
    address: [u8; 32],
    user_agent: [u8; 32],
    stamp: u64,
}

#[derive(Default)]
struct Store {
    records: HashMap<[u8; 32], Record>,
    order: BTreeMap<u64, [u8; 32]>,
    clock: u64,
}
impl Store {
    fn remove(&mut self, digest: &[u8; 32]) {
        if let Some(record) = self.records.remove(digest) {
            self.order.remove(&record.stamp);
        }
    }
    fn touch(&mut self, digest: &[u8; 32]) {
        self.clock += 1;
        let record = self.records.get_mut(digest).expect("present");
        self.order.remove(&record.stamp);
        record.stamp = self.clock;
        self.order.insert(self.clock, *digest);
    }
}

/// One issued session.
pub struct SessionIssue {
    pub expires_in: u64,
    pub set_cookie: String,
}

pub struct Broker {
    pub settings: BrokerSettings,
    secret: [u8; 32],
    tenant: [u8; 32],
    client: Arc<dyn AuthorityClient>,
    store: Mutex<Store>,
    #[cfg(test)]
    pub(crate) token_factory: Option<Box<dyn Fn() -> String + Send + Sync>>,
}

fn valid_token(token: &str) -> bool {
    (32..=128).contains(&token.len())
        && token
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

/// `secrets.token_urlsafe(32)`: 43 unpadded base64url characters.
pub(crate) fn token_urlsafe32() -> String {
    let mut bytes = [0u8; 32];
    getrandom::fill(&mut bytes).unwrap_or_else(|_| std::process::abort());
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    let mut out = String::with_capacity(43);
    for chunk in bytes.chunks(3) {
        let n = chunk
            .iter()
            .enumerate()
            .fold(0u32, |n, (i, b)| n | (u32::from(*b) << (16 - 8 * i)));
        for i in 0..=chunk.len() {
            out.push(ALPHABET[((n >> (18 - 6 * i)) & 63) as usize] as char);
        }
    }
    out
}

/// `ipaddress` `.compressed` (Python 3.11.15): IPv6 in hextets, except that
/// an IPv4-mapped address keeps a dotted-quad tail.
fn compressed_address(ip: IpAddr) -> String {
    match ip {
        IpAddr::V6(v6) => v6
            .to_ipv4_mapped()
            .map_or_else(|| python_compressed(ip), |v4| format!("::ffff:{v4}")),
        IpAddr::V4(_) => python_compressed(ip),
    }
}

/// `_binding_parts`: compressed address bytes and tagged user agent.
fn binding_parts(binding: &Binding) -> Result<(Vec<u8>, Vec<u8>), BrokerError> {
    let address = &binding.remote_addr;
    if address.is_empty()
        || address.chars().count() > 64
        || address.as_str() != python_strip(address)
        || address.contains([',', '%'])
    {
        return Err(BrokerError::Rejected);
    }
    let ip = python_ip(address).ok_or(BrokerError::Rejected)?;
    let address = compressed_address(ip).into_bytes();
    let agent = match &binding.user_agent {
        None => vec![0],
        Some(agent) => {
            if agent
                .chars()
                .any(|c| (c as u32) < 32 || c as u32 == 127 || c as u32 > 255)
                || agent.chars().count() > 4096
            {
                return Err(BrokerError::Rejected);
            }
            std::iter::once(1u8)
                .chain(agent.chars().map(|c| c as u32 as u8))
                .collect()
        }
    };
    Ok((address, agent))
}

impl Broker {
    pub fn new(
        settings: BrokerSettings,
        secret: [u8; 32],
        tenant: [u8; 32],
        client: Arc<dyn AuthorityClient>,
    ) -> Self {
        Self {
            settings,
            secret,
            tenant,
            client,
            store: Mutex::new(Store::default()),
            #[cfg(test)]
            token_factory: None,
        }
    }

    fn hmac(&self, label: &[u8], value: &[u8]) -> [u8; 32] {
        hmac_sha256(&self.secret, &[label, b"\0", value])
    }
    fn token_digest(&self, token: &str) -> [u8; 32] {
        self.hmac(b"token", token.as_bytes())
    }

    fn new_token(&self) -> String {
        #[cfg(test)]
        if let Some(factory) = &self.token_factory {
            return factory();
        }
        token_urlsafe32()
    }

    /// `_validate_origin`: the exact public origin, same-origin fetches only.
    fn validate_origin(&self, headers: &HeaderMap) -> Result<(), BrokerError> {
        let origin = wsgi_header(headers, "origin").unwrap_or_default();
        if origin.is_empty() || origin != self.settings.public_origin {
            return Err(BrokerError::Rejected);
        }
        let site = wsgi_header(headers, "sec-fetch-site").unwrap_or_default();
        if !site.is_empty() && site != "same-origin" {
            return Err(BrokerError::Rejected);
        }
        Ok(())
    }

    /// `_credentials`: the one upstream credential and any prior BT token.
    fn credentials(
        &self,
        headers: &HeaderMap,
    ) -> Result<((&'static str, String), Option<String>), BrokerError> {
        let authorization = wsgi_header(headers, "authorization").unwrap_or_default();
        let mut cookies = reader_cookie_header(&wsgi_header(headers, "cookie").unwrap_or_default())
            .map_err(|_| BrokerError::Rejected)?;
        let prior = cookies
            .iter()
            .position(|(n, _)| *n == self.settings.cookie_name)
            .map(|i| cookies.remove(i).1);
        let value = |name: &str| {
            cookies
                .iter()
                .find(|(n, _)| n == name)
                .map(|(_, v)| v.clone())
        };
        if self.settings.reader_type == "cwa" {
            if !authorization.is_empty() || cookies.is_empty() {
                return Err(BrokerError::Rejected);
            }
            let ordered: Vec<String> = ["session", "remember_token"]
                .iter()
                .filter_map(|name| value(name).map(|v| format!("{name}={v}")))
                .collect();
            if ordered.is_empty() {
                return Err(BrokerError::Rejected);
            }
            return Ok((("cookie", ordered.join("; ")), prior));
        }
        let mut bearer = String::new();
        if !authorization.is_empty() {
            if authorization.chars().count() > 8192
                || !authorization.starts_with("Bearer ")
                || authorization.matches(' ').count() != 1
            {
                return Err(BrokerError::Rejected);
            }
            bearer = authorization[7..].to_owned();
            if bearer.is_empty() || !bearer.chars().all(|c| ('!'..='~').contains(&c)) {
                return Err(BrokerError::Rejected);
            }
        }
        let oidc: Vec<&String> = cookies
            .iter()
            .map(|(n, _)| n)
            .filter(|n| *n == KAVITA_COOKIE || n.starts_with(&format!("{KAVITA_COOKIE}C")))
            .collect();
        if !bearer.is_empty() && !oidc.is_empty() {
            return Err(BrokerError::Rejected);
        }
        if !bearer.is_empty() {
            return Ok((("authorization", format!("Bearer {bearer}")), prior));
        }
        let Some(base) = value(KAVITA_COOKIE) else {
            return Err(BrokerError::Rejected);
        };
        let chunks = base
            .strip_prefix("chunks-")
            .filter(|n| {
                matches!(n.len(), 1 | 2)
                    && n.as_bytes()[0] != b'0'
                    && n.bytes().all(|b| b.is_ascii_digit())
            })
            .map(|n| n.parse::<usize>().expect("one or two digits"));
        let ordered: Vec<String> = match chunks {
            Some(count) => {
                if count > 16 {
                    return Err(BrokerError::Rejected);
                }
                let expected: Vec<String> = std::iter::once(KAVITA_COOKIE.to_owned())
                    .chain((1..=count).map(|i| format!("{KAVITA_COOKIE}C{i}")))
                    .collect();
                let mut seen: Vec<&str> = oidc.iter().map(|n| n.as_str()).collect();
                seen.sort_unstable();
                let mut wanted: Vec<&str> = expected.iter().map(String::as_str).collect();
                wanted.sort_unstable();
                if seen != wanted {
                    return Err(BrokerError::Rejected);
                }
                expected
            }
            None => {
                if oidc.len() != 1 {
                    return Err(BrokerError::Rejected);
                }
                vec![KAVITA_COOKIE.to_owned()]
            }
        };
        let header = ordered
            .iter()
            .map(|name| format!("{name}={}", value(name).expect("validated")))
            .collect::<Vec<_>>()
            .join("; ");
        Ok((("cookie", header), prior))
    }

    /// `_probe`: one authority request; the upstream identity on success.
    async fn probe(
        &self,
        credential: &(&'static str, String),
        binding: &Binding,
    ) -> Result<String, BrokerError> {
        let (address, agent) = binding_parts(binding)?;
        let timeout = Duration::try_from_secs_f64(self.settings.timeout).unwrap_or(Duration::MAX);
        let deadline = Instant::now()
            .checked_add(timeout)
            .unwrap_or_else(|| Instant::now() + Duration::from_secs(100 * 365 * 24 * 3600));
        let mut headers = vec![
            ("accept", "application/json".to_owned()),
            credential.clone(),
        ];
        headers.push((
            "x-forwarded-for",
            String::from_utf8(address).expect("ASCII address"),
        ));
        if agent[0] == 1 {
            headers.push((
                "user-agent",
                agent[1..].iter().map(|&b| b as char).collect(),
            ));
        }
        let unavailable = Err(BrokerError::Unavailable);
        let Ok(Ok(mut response)) = tokio::time::timeout_at(
            deadline.into(),
            self.client
                .get(&self.settings.endpoint, headers, timeout, deadline),
        )
        .await
        else {
            return unavailable;
        };
        if Instant::now() >= deadline {
            return unavailable;
        }
        match response.status() {
            200 => {}
            401 | 403 | 300..=399 => return Err(BrokerError::Rejected),
            _ => return unavailable,
        }
        if !json_media_type(response.as_ref()) {
            return Err(BrokerError::Rejected);
        }
        let payload = match read_bounded_json(
            response.as_mut(),
            self.settings.max_response,
            deadline,
        )
        .await
        {
            Ok(payload) => payload,
            Err(BodyError::NotJson) => return Err(BrokerError::Rejected),
            Err(BodyError::Unavailable) => return unavailable,
        };
        if self.settings.reader_type == "cwa" {
            let Value::Array(items) = &payload else {
                return Err(BrokerError::Rejected);
            };
            if !items.iter().all(Value::is_object) {
                return Err(BrokerError::Rejected);
            }
            // `credential.encode("ascii")` fails closed as unavailable.
            if !credential.1.is_ascii() {
                return unavailable;
            }
            return Ok(crate::auth::opaque_sha256(&credential.1));
        }
        let object = payload.as_object().ok_or(BrokerError::Rejected)?;
        // A positive JSON integer (never a bool or float).
        let id = object
            .get("id")
            .and_then(Value::as_u64)
            .filter(|id| *id > 0)
            .map(|id| id.to_string());
        let version_ok = object.get("kavitaVersion")
            == Some(&Value::String(self.settings.reader_version.clone()));
        match id {
            Some(id) if version_ok => Ok(id),
            _ => Err(BrokerError::Rejected),
        }
    }

    /// `_probe_cwa`: prefer a CWA user id proven by a single-cookie probe.
    async fn probe_cwa(
        &self,
        cookie_header: &str,
        binding: &Binding,
    ) -> Result<String, BrokerError> {
        let cookies = reader_cookie_header(cookie_header).map_err(|_| BrokerError::Rejected)?;
        let mut tried = Vec::new();
        for (name, value) in &cookies {
            let Some(user) = cwa_cookie_user(name, value) else {
                continue;
            };
            tried.push(name.clone());
            match self
                .probe(&("cookie", format!("{name}={value}")), binding)
                .await
            {
                Ok(_) => return Ok(format!("cwa-user:{user}")),
                Err(BrokerError::Rejected) => continue,
                Err(error) => return Err(error),
            }
        }
        if cookies.iter().all(|(name, _)| tried.contains(name)) {
            return Err(BrokerError::Rejected);
        }
        self.probe(&("cookie", cookie_header.to_owned()), binding)
            .await
    }

    /// `ReaderSessionBroker.exchange`.
    pub async fn exchange(
        &self,
        headers: &HeaderMap,
        binding: &Binding,
    ) -> Result<SessionIssue, BrokerError> {
        self.validate_origin(headers)?;
        let (credential, prior) = self.credentials(headers)?;
        let upstream = if self.settings.reader_type == "cwa" {
            self.probe_cwa(&credential.1, binding).await?
        } else {
            self.probe(&credential, binding).await?
        };
        let (address, agent) = binding_parts(binding)?;
        let subject = Subject::reader_verified(
            &self.settings.reader_type,
            &self.settings.auth_url,
            &upstream,
            &self.tenant,
        )
        .map_err(|_| BrokerError::Unavailable)?;
        let token = self.new_token();
        if !valid_token(&token) {
            return Err(BrokerError::Unavailable);
        }
        let now = Instant::now();
        let expires_at = now + Duration::from_secs(self.settings.ttl_seconds);
        let digest = self.token_digest(&token);
        let record = Record {
            subject,
            expires_at,
            address: self.hmac(b"address", &address),
            user_agent: self.hmac(b"user-agent", &agent),
            stamp: 0,
        };
        {
            let mut store = lock(&self.store);
            if let Some(prior) = prior.filter(|p| valid_token(p)) {
                let prior = self.token_digest(&prior);
                store.remove(&prior);
            }
            store.remove(&digest);
            store.records.insert(digest, record);
            store.touch(&digest);
            let expired: Vec<[u8; 32]> = store
                .records
                .iter()
                .filter(|(_, r)| r.expires_at <= now)
                .map(|(d, _)| *d)
                .collect();
            for digest in expired {
                store.remove(&digest);
            }
            while store.records.len() > self.settings.max_entries {
                let Some((_, oldest)) = store.order.pop_first() else {
                    break;
                };
                store.records.remove(&oldest);
            }
        }
        Ok(SessionIssue {
            expires_in: self.settings.ttl_seconds,
            set_cookie: self.cookie(&token, self.settings.ttl_seconds),
        })
    }

    fn cookie(&self, value: &str, max_age: u64) -> String {
        let mut flags = format!(
            "{}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict",
            self.settings.cookie_name
        );
        if self.settings.secure_cookie {
            flags.push_str("; Secure");
        }
        flags
    }

    /// `clear_cookie`.
    pub fn clear_cookie(&self) -> String {
        self.cookie("", 0)
    }

    /// `ReaderSessionBroker.authenticate`: the bound, unexpired session.
    pub fn authenticate(
        &self,
        headers: &HeaderMap,
        binding: &Binding,
    ) -> Result<Subject, BrokerError> {
        if wsgi_header(headers, "authorization").is_some_and(|a| !a.is_empty()) {
            return Err(BrokerError::Rejected);
        }
        let cookies = reader_cookie_header(&wsgi_header(headers, "cookie").unwrap_or_default())
            .map_err(|_| BrokerError::Rejected)?;
        let [(name, token)] = cookies.as_slice() else {
            return Err(BrokerError::Rejected);
        };
        if *name != self.settings.cookie_name || !valid_token(token) {
            return Err(BrokerError::Rejected);
        }
        let (address, agent) = binding_parts(binding)?;
        let digest = self.token_digest(token);
        let now = Instant::now();
        let mut store = lock(&self.store);
        let Some(record) = store.records.get(&digest).filter(|r| r.expires_at > now) else {
            store.remove(&digest);
            return Err(BrokerError::Rejected);
        };
        if !constant_eq(&record.address, &self.hmac(b"address", &address))
            || !constant_eq(&record.user_agent, &self.hmac(b"user-agent", &agent))
        {
            return Err(BrokerError::Rejected);
        }
        let subject = record.subject.clone();
        store.touch(&digest);
        Ok(subject)
    }

    /// `ReaderSessionBroker.revoke`.
    pub fn revoke(&self, headers: &HeaderMap, binding: &Binding) -> Result<(), BrokerError> {
        let cookies = reader_cookie_header(&wsgi_header(headers, "cookie").unwrap_or_default())
            .map_err(|_| BrokerError::Rejected)?;
        if cookies.is_empty() {
            return Ok(());
        }
        let [(name, token)] = cookies.as_slice() else {
            return Err(BrokerError::Rejected);
        };
        if *name != self.settings.cookie_name {
            return Err(BrokerError::Rejected);
        }
        if valid_token(token) {
            // Authenticate first: a binding mismatch is not an oracle.
            self.authenticate(headers, binding)?;
            let digest = self.token_digest(token);
            lock(&self.store).remove(&digest);
        }
        Ok(())
    }
}

#[cfg(test)]
#[path = "reader_session_tests.rs"]
mod tests;
