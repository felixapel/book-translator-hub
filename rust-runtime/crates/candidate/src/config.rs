//! Reference-compatible token-mode parser and a separate fail-closed local launch gate.
use crate::{
    epub::ExportLimits,
    storage::{MetadataLimits, StoreOptions},
};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    fmt, fs,
    net::{Ipv4Addr, SocketAddr},
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
};

pub type Environment = BTreeMap<String, String>;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConfigError(pub(crate) &'static str);

impl fmt::Display for ConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.0)
    }
}
impl std::error::Error for ConfigError {}
impl ConfigError {
    pub(crate) fn named(message: &'static str) -> Self {
        Self(message)
    }
}

fn value<'a>(env: &'a Environment, name: &str, default: &'a str) -> &'a str {
    env.get(name).map(String::as_str).unwrap_or(default)
}

/// Python 3.11/Unicode 14 whitespace, not the host Rust Unicode version.
pub fn py_trim(input: &str) -> &str {
    input.trim_matches(|c: char| {
        matches!(c as u32,
        0x09..=0x0D | 0x1C..=0x20 | 0x85 | 0xA0 | 0x1680 |
        0x2000..=0x200A | 0x2028 | 0x2029 | 0x202F | 0x205F | 0x3000)
    })
}

/// Whitespace bare `float()`/`int()` strip: the `str.strip()` set without
/// the ASCII separators U+001C..U+001F (`Py_UNICODE_ISSPACE` excludes them).
fn number_trim(input: &str) -> &str {
    input.trim_matches(|c: char| {
        matches!(c as u32,
        0x09..=0x0D | 0x20 | 0x85 | 0xA0 | 0x1680 |
        0x2000..=0x200A | 0x2028 | 0x2029 | 0x202F | 0x205F | 0x3000)
    })
}

// Decimal digit zeros from the pinned Python 3.11 Unicode 14 database.
const DECIMAL_ZERO: &[u32] = &[
    0x30, 0x660, 0x6F0, 0x7C0, 0x966, 0x9E6, 0xA66, 0xAE6, 0xB66, 0xBE6, 0xC66, 0xCE6, 0xD66,
    0xDE6, 0xE50, 0xED0, 0xF20, 0x1040, 0x1090, 0x17E0, 0x1810, 0x1946, 0x19D0, 0x1A80, 0x1A90,
    0x1B50, 0x1BB0, 0x1C40, 0x1C50, 0xA620, 0xA8D0, 0xA900, 0xA9D0, 0xA9F0, 0xAA50, 0xABF0, 0xFF10,
    0x104A0, 0x10D30, 0x11066, 0x110F0, 0x11136, 0x111D0, 0x112F0, 0x11450, 0x114D0, 0x11650,
    0x116C0, 0x11730, 0x118E0, 0x11950, 0x11C50, 0x11D50, 0x11DA0, 0x16A60, 0x16AC0, 0x16B50,
    0x1D7CE, 0x1D7D8, 0x1D7E2, 0x1D7EC, 0x1D7F6, 0x1E140, 0x1E2F0, 0x1E950, 0x1FBF0,
];

/// `envconfig` order: `str.strip()` first, then `int()`/`float()`.
fn normalize_number(raw: &str) -> Option<String> {
    normalize_number_with(raw, py_trim)
}

/// Bare `int()`/`float()` order: only the number whitespace set is stripped.
fn normalize_number_bare(raw: &str) -> Option<String> {
    normalize_number_with(raw, number_trim)
}

fn normalize_number_with(raw: &str, trim: fn(&str) -> &str) -> Option<String> {
    let normalized: String = trim(raw)
        .chars()
        .map(|c| {
            let n = c as u32;
            DECIMAL_ZERO
                .iter()
                .find_map(|&zero| {
                    if (zero..zero + 10).contains(&n) {
                        char::from_u32(0x30 + n - zero)
                    } else {
                        None
                    }
                })
                .unwrap_or(c)
        })
        .collect();
    let bytes = normalized.as_bytes();
    if bytes.iter().enumerate().any(|(i, &c)| {
        c == b'_'
            && (i == 0
                || i + 1 == bytes.len()
                || !bytes[i - 1].is_ascii_digit()
                || !bytes[i + 1].is_ascii_digit())
    }) {
        return None;
    }
    Some(normalized.replace('_', ""))
}

/// Python 3.11 `int()` rejects more than 4300 digits (`ValueError`).
const PY_MAX_INT_DIGITS: usize = 4300;

/// Split a normalized integer into sign and digits, as `int(text, 10)` does.
fn int_sign_digits(normalized: &str) -> Option<(bool, &str)> {
    let (negative, digits) = match normalized.as_bytes().first() {
        Some(b'-') => (true, &normalized[1..]),
        Some(b'+') => (false, &normalized[1..]),
        _ => (false, normalized),
    };
    if digits.is_empty()
        || digits.len() > PY_MAX_INT_DIGITS
        || !digits.bytes().all(|b| b.is_ascii_digit())
    {
        return None;
    }
    Some((negative, digits))
}

/// Digit magnitude saturating at `u64::MAX` (Python ints are exact; callers
/// only observe acceptance, minimum and maximum comparisons).
fn saturating_u64(digits: &str) -> u64 {
    digits.bytes().fold(0u64, |n, d| {
        n.saturating_mul(10).saturating_add(u64::from(d - b'0'))
    })
}

fn integer(env: &Environment, name: &'static str, default: usize) -> Result<usize, ConfigError> {
    integer_with(env, name, default, normalize_number)
}

/// Bare `int(raw)` with no preceding `str.strip()`, as in `cache.py`
/// `_positive_int_env`: U+001C..U+001F are not stripped and fail.
fn integer_bare(
    env: &Environment,
    name: &'static str,
    default: usize,
) -> Result<usize, ConfigError> {
    integer_with(env, name, default, normalize_number_bare)
}

fn integer_with(
    env: &Environment,
    name: &'static str,
    default: usize,
    normalize: fn(&str) -> Option<String>,
) -> Result<usize, ConfigError> {
    match env.get(name) {
        None => Ok(default),
        Some(raw) => normalize(raw)
            .and_then(|s| {
                let (negative, digits) = int_sign_digits(&s)?;
                (!negative && digits.bytes().any(|b| b != b'0'))
                    .then(|| usize::try_from(saturating_u64(digits)).unwrap_or(usize::MAX))
            })
            .ok_or(ConfigError(name)),
    }
}

fn positive_float(env: &Environment, name: &'static str, default: f64) -> Result<f64, ConfigError> {
    match env.get(name) {
        None => Ok(default),
        Some(raw) => normalize_number(raw)
            .and_then(|s| s.parse::<f64>().ok())
            .filter(|n| n.is_finite() && *n > 0.0)
            .ok_or(ConfigError(name)),
    }
}

/// `envconfig.env_int`: Python `int(raw.strip(), 10)` with an inclusive minimum.
pub(crate) fn int_setting(
    env: &Environment,
    name: &'static str,
    default: u64,
    minimum: u64,
) -> Result<u64, ConfigError> {
    match env.get(name) {
        None => Ok(default),
        Some(raw) => normalize_number(raw)
            .and_then(|s| {
                let (negative, digits) = int_sign_digits(&s)?;
                let magnitude = saturating_u64(digits);
                let zero = digits.bytes().all(|b| b == b'0');
                // A negative nonzero value is below every minimum (>= 0);
                // `-0` is zero. A huge positive saturates but stays >= minimum.
                if (negative && !zero) || magnitude < minimum {
                    None
                } else {
                    Some(magnitude)
                }
            })
            .ok_or(ConfigError(name)),
    }
}

/// `envconfig.env_float`: finite and greater than zero.
pub(crate) fn float_setting(
    env: &Environment,
    name: &'static str,
    default: f64,
) -> Result<f64, ConfigError> {
    positive_float(env, name, default)
}

fn decimal_port(raw: &str) -> Option<u16> {
    if raw.is_empty() || raw.len() > 5 || !raw.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    raw.parse::<u16>().ok().filter(|&port| port > 0)
}

fn api_port(env: &Environment) -> Result<u16, ConfigError> {
    let raw = ["PORT", "API_PORT", "BT_API_PORT"]
        .into_iter()
        .filter_map(|name| env.get(name))
        .find(|s| !s.is_empty())
        .map(String::as_str)
        .unwrap_or("8390");
    decimal_port(raw).ok_or(ConfigError("PORT"))
}

fn origins(raw: &str) -> Result<BTreeSet<String>, ConfigError> {
    if raw.is_empty() {
        return Ok(BTreeSet::new());
    }
    raw.split(',').map(cors_origin).collect()
}

/// `_validate_cors_origin` for one exact origin (no normalization).
/// Public because the differential example binary calls it directly.
pub fn cors_origin(origin: &str) -> Result<String, ConfigError> {
    let err = ConfigError("BT_ALLOWED_ORIGINS");
    if origin.is_empty()
        || origin != py_trim(origin)
        || origin.chars().any(char::is_whitespace)
        || origin.chars().any(|c| c.is_control())
    {
        return Err(err);
    }
    // The reference view is `urlsplit` plus `.port`: the WHATWG parser
    // additionally rejects spellings urlsplit accepts as a hostname
    // (an out-of-range dotted quad, an empty query/fragment marker), so
    // reuse the candidate's urlsplit rather than `url::Url`.
    let parsed = crate::provider::urlsplit(origin).map_err(|_| err.clone())?;
    if !matches!(parsed.scheme.as_str(), "http" | "https")
        || parsed.hostname.is_none()
        || parsed.has_userinfo
        || !parsed.path.is_empty()
        || parsed.has_query
        || parsed.has_fragment
    {
        return Err(err);
    }
    // Preserve configured spelling. Never normalize the match value.
    Ok(origin.to_owned())
}

/// Python `int(text, 10)` as exact canonical decimal text (`"-0"` is `"0"`).
/// `None` mirrors a `ValueError`, including the 4300-digit limit. Callers
/// that need a machine integer reduce the text themselves, saturating where
/// the reference value only feeds comparisons or a fixed-width field.
/// Public because the differential example binary calls it directly.
pub fn python_int(raw: &str) -> Option<String> {
    let normalized = normalize_number_bare(raw)?;
    let (negative, digits) = int_sign_digits(&normalized)?;
    let digits = digits.trim_start_matches('0');
    if digits.is_empty() {
        return Some("0".to_owned());
    }
    Some(if negative {
        format!("-{digits}")
    } else {
        digits.to_owned()
    })
}

/// Python `float(text)` of an environment string.
/// Public because the differential example binary calls it directly.
pub fn python_float(raw: &str) -> Option<f64> {
    normalize_number_bare(raw)?.parse::<f64>().ok()
}

fn proxy_networks(raw: &str) -> Result<BTreeSet<String>, ConfigError> {
    raw.split(',')
        .map(py_trim)
        .filter(|x| !x.is_empty())
        .map(|item| {
            // `ipaddress.ip_network(item, strict=False)`: also dotted net and
            // host masks and prefixes written with leading zeros.
            if crate::auth::python_ip_network(item).is_none() {
                return Err(ConfigError("BT_TRUSTED_PROXIES"));
            }
            Ok(item.to_owned())
        })
        .collect()
}

fn proxy_hostname(raw: &str) -> Result<String, ConfigError> {
    let host = py_trim(raw);
    let bytes = host.as_bytes();
    if !host.is_empty()
        && (host.len() > 253
            || !bytes[0].is_ascii_alphanumeric()
            || !bytes[bytes.len() - 1].is_ascii_alphanumeric()
            || !bytes
                .iter()
                .all(|b| b.is_ascii_alphanumeric() || *b == b'.' || *b == b'-'))
    {
        return Err(ConfigError("BT_TRUSTED_PROXY_HOST"));
    }
    Ok(host.to_owned())
}

#[derive(Debug, Clone)]
pub struct Config {
    /// Authentication mode and settings; secrets are never serialized.
    pub auth: crate::auth::AuthSettings,
    pub api_port: u16,
    pub max_content_length: usize,
    pub max_paragraph_chars: usize,
    pub max_batch_paragraphs: usize,
    pub scope_max_chars: usize,
    pub batch_size: usize,
    pub request_max_attempts: usize,
    pub auth_max_inflight: usize,
    pub auth_rate: usize,
    pub api_rate: usize,
    pub max_rate_clients: usize,
    pub retry_after: usize,
    pub upstream_inflight: usize,
    pub queue_timeout: f64,
    pub request_deadline: f64,
    pub allowed_origins: BTreeSet<String>,
    pub trust_proxy: bool,
    pub trusted_proxies: BTreeSet<String>,
    pub trusted_proxy_host: String,
}

impl Config {
    pub fn parse(env: &Environment) -> Result<Self, ConfigError> {
        Self::parse_with(env, value(env, "BT_CANDIDATE_AUTH", "") == "isolated-m4")
    }

    /// `all_auth_modes` is the M4 opt-in or the production engine; without
    /// it only the M1 token profile exists.
    fn parse_with(env: &Environment, all_auth_modes: bool) -> Result<Self, ConfigError> {
        if !all_auth_modes {
            let mode = py_trim(value(env, "BT_AUTH_MODE", "token")).to_ascii_lowercase();
            if mode != "token" {
                return Err(ConfigError(
                    "BT_AUTH_MODE: candidate supports token mode only",
                ));
            }
            let token = value(env, "BT_API_TOKEN", "");
            if token.is_empty()
                || token.len() > 4096
                || !token.bytes().all(|b| (33..=126).contains(&b))
            {
                return Err(ConfigError("BT_API_TOKEN"));
            }
        }
        let max_batch_paragraphs = integer(env, "BT_MAX_BATCH_PARAGRAPHS", 50)?;
        let batch_size = integer(env, "BT_BATCH_SIZE", 5)?;
        let request_max_attempts = integer(env, "BT_REQUEST_MAX_ATTEMPTS", 20)?;
        if max_batch_paragraphs > 1000 {
            return Err(ConfigError("BT_MAX_BATCH_PARAGRAPHS"));
        }
        if batch_size > 50 || batch_size > max_batch_paragraphs {
            return Err(ConfigError("BT_BATCH_SIZE"));
        }
        if request_max_attempts < max_batch_paragraphs.div_ceil(batch_size) {
            return Err(ConfigError("BT_REQUEST_MAX_ATTEMPTS"));
        }
        let auth = crate::auth::AuthSettings::parse(env)?;
        Ok(Self {
            auth,
            api_port: api_port(env)?,
            max_content_length: integer(env, "BT_MAX_CONTENT_LENGTH", 2 * 1024 * 1024)?,
            max_paragraph_chars: integer(env, "BT_MAX_PARAGRAPH_CHARS", 8000)?,
            max_batch_paragraphs,
            scope_max_chars: integer(env, "BT_CACHE_SCOPE_MAX_CHARS", 512)?,
            batch_size,
            request_max_attempts,
            auth_max_inflight: integer(env, "BT_AUTH_MAX_INFLIGHT_PER_CLIENT", 2)?,
            auth_rate: integer(env, "BT_AUTH_RATE_LIMIT_PER_MINUTE", 300)?,
            api_rate: integer(env, "BT_RATE_LIMIT_PER_MINUTE", 300)?,
            max_rate_clients: integer(env, "BT_RATE_LIMIT_MAX_CLIENTS", 10000)?,
            retry_after: integer(env, "BT_RATE_LIMIT_RETRY_AFTER", 10)?,
            upstream_inflight: integer(env, "BT_MAX_UPSTREAM_INFLIGHT", 2)?,
            queue_timeout: positive_float(env, "BT_UPSTREAM_QUEUE_TIMEOUT", 15.0)?,
            request_deadline: positive_float(env, "BT_REQUEST_DEADLINE_SECONDS", 90.0)?,
            allowed_origins: origins(value(env, "BT_ALLOWED_ORIGINS", ""))?,
            trust_proxy: matches!(
                value(env, "BT_TRUST_PROXY", "false")
                    .to_ascii_lowercase()
                    .as_str(),
                "1" | "true" | "yes"
            ),
            trusted_proxies: proxy_networks(value(env, "BT_TRUSTED_PROXIES", ""))?,
            trusted_proxy_host: proxy_hostname(value(env, "BT_TRUSTED_PROXY_HOST", ""))?,
        })
    }

    /// Stable projection of the implemented reference settings; never serialize the token.
    pub fn reference_projection(&self) -> Value {
        json!({
            "numeric": {
                "BT_MAX_CONTENT_LENGTH": self.max_content_length,
                "BT_MAX_PARAGRAPH_CHARS": self.max_paragraph_chars,
                "BT_MAX_BATCH_PARAGRAPHS": self.max_batch_paragraphs,
                "BT_CACHE_SCOPE_MAX_CHARS": self.scope_max_chars,
                "BT_BATCH_SIZE": self.batch_size,
                "BT_REQUEST_MAX_ATTEMPTS": self.request_max_attempts,
                "BT_AUTH_MAX_INFLIGHT_PER_CLIENT": self.auth_max_inflight,
                "BT_AUTH_RATE_LIMIT_PER_MINUTE": self.auth_rate,
                "BT_RATE_LIMIT_PER_MINUTE": self.api_rate,
                "BT_RATE_LIMIT_MAX_CLIENTS": self.max_rate_clients,
                "BT_RATE_LIMIT_RETRY_AFTER": self.retry_after,
                "BT_MAX_UPSTREAM_INFLIGHT": self.upstream_inflight,
                "BT_UPSTREAM_QUEUE_TIMEOUT": self.queue_timeout,
                "BT_REQUEST_DEADLINE_SECONDS": self.request_deadline
            },
            "auth_mode": self.auth.mode.name(), "public_origin": self.auth.public_origin,
            "allowed_origins": self.allowed_origins,
            "trust_proxy": self.trust_proxy, "trusted_proxies": self.trusted_proxies,
            "trusted_proxy_host": self.trusted_proxy_host,
            "stream_total_deadline_seconds": self.request_deadline + 60.0
        })
    }
}

#[derive(Debug)]
pub struct CandidateConfig {
    pub policy: Config,
    pub listen: SocketAddr,
    pub data_root: PathBuf,
    pub m2: Option<M2Policy>,
    pub m3: Option<M3Policy>,
    /// `BT_RUNTIME_ENGINE=rust` (ADR-024): the image's reference data layout
    /// instead of a marked synthetic root.
    pub production: bool,
    /// `BT_CACHE_OPERATOR_GROUP_ACCESS`: 2750 root, 0640 shared files.
    pub operator_group: bool,
}

/// Explicit M3 opt-in: provider roles and translation tunables.
#[derive(Debug, Clone)]
pub struct M3Policy {
    pub settings: crate::provider::TranslatorSettings,
    pub providers: crate::provider::Providers,
}

#[derive(Clone, Copy, Debug)]
pub struct M2Policy {
    pub store: StoreOptions,
    pub metadata: MetadataLimits,
    pub export: ExportLimits,
}
impl M2Policy {
    fn parse(
        env: &Environment,
        paragraph_chars: usize,
        operator_group: bool,
        harden_existing: bool,
    ) -> Result<Self, ConfigError> {
        let bounded = |name, default, maximum| {
            integer(env, name, default).and_then(|value| {
                if value <= maximum {
                    Ok(value)
                } else {
                    Err(ConfigError(name))
                }
            })
        };
        // ddcaa33 glossary.py/feedback.py read all six limits with env_int
        // (strip + int, minimum 1, no maximum). Probed on Python 3.11.15:
        // every magnitude up to 4300 digits imports and serves writes --
        // entry limits are only compared against COUNT(*) in Python (never
        // bound to SQL, so >= 2**63 raises no OverflowError) and term/key
        // limits only against len(). The import-time int() parse is the
        // only failure (malformed, < 1, > 4300 digits), which integer()
        // reproduces here at startup, the same phase as server.py's
        // top-level imports. Entry fields saturate at i64::MAX: no real
        // count reaches it, so compares and the then-unreachable limit
        // messages keep Python's observable outcomes at every magnitude.
        let entries = |name, default| {
            integer(env, name, default).map(|value| i64::try_from(value).unwrap_or(i64::MAX))
        };
        Ok(Self {
            store: store_options(env, operator_group, harden_existing)?,
            metadata: MetadataLimits {
                glossary_book: entries("BT_GLOSSARY_MAX_ENTRIES", 200)?,
                glossary_tenant: entries("BT_GLOSSARY_MAX_TENANT_ENTRIES", 5000)?,
                glossary_term: integer(env, "BT_GLOSSARY_MAX_TERM_CHARS", 200)?,
                feedback_book: entries("BT_FEEDBACK_MAX_ENTRIES", 5000)?,
                feedback_tenant: entries("BT_FEEDBACK_MAX_TENANT_ENTRIES", 50000)?,
                feedback_key: integer(env, "BT_FEEDBACK_MAX_KEY_CHARS", 128)?,
            },
            export: ExportLimits {
                paragraphs: bounded("BT_MAX_EXPORT_PARAGRAPHS", 500, 5000)?,
                paragraph_chars,
                total_chars: {
                    let n = bounded("BT_MAX_EXPORT_TOTAL_CHARS", 1048576, 10 * 1048576)?;
                    if n < 1024 {
                        return Err(ConfigError("BT_MAX_EXPORT_TOTAL_CHARS"));
                    }
                    n
                },
                title_chars: bounded("BT_MAX_EXPORT_TITLE_CHARS", 200, 500)?,
            },
        })
    }
}

impl CandidateConfig {
    pub fn parse(env: &Environment) -> Result<Self, ConfigError> {
        match value(env, "BT_RUNTIME_ENGINE", "") {
            "rust-candidate" => Self::parse_isolated(env),
            "rust" => Self::parse_production(env),
            _ => Err(ConfigError(
                "BT_RUNTIME_ENGINE: explicit rust-candidate selection required",
            )),
        }
    }

    /// The production engine inside the Rust image (ADR-024 section 4):
    /// the reference environment, ports and data layout, with every auth,
    /// storage and translation rule of the isolated M2-M4 modes. Only the
    /// image entrypoint and `bth-hub` select it.
    fn parse_production(env: &Environment) -> Result<Self, ConfigError> {
        refuse_isolated_settings(env)?;
        let policy = Config::parse_with(env, true)?;
        let operator_group = reference_flag(env, "BT_CACHE_OPERATOR_GROUP_ACCESS")?;
        let harden_existing = reference_flag(env, "BT_CACHE_HARDEN_EXISTING_DIR")?;
        let data_root = production_root(env)?;
        if policy.auth.mode == crate::auth::Mode::ReaderSession
            && Path::new(value(
                env,
                "BT_SESSION_KEY_PATH",
                "/app/data/reader_session_key",
            )) != data_root.join("reader_session_key")
        {
            return Err(ConfigError(LAYOUT));
        }
        let m2 = M2Policy::parse(
            env,
            policy.max_paragraph_chars,
            operator_group,
            harden_existing,
        )?;
        let m3 = M3Policy {
            settings: crate::provider::TranslatorSettings::parse(env)?,
            providers: crate::provider::Providers::parse(env)?,
        };
        safety_envelope(&policy)?;
        // The standalone api role publishes its port; the combined and hub
        // roles keep the API behind nginx on loopback (docker-entrypoint.sh).
        let host = if value(env, "BT_ROLE", "") == "api" {
            Ipv4Addr::UNSPECIFIED
        } else {
            Ipv4Addr::LOCALHOST
        };
        Ok(Self {
            listen: SocketAddr::from((host, policy.api_port)),
            policy,
            data_root,
            m2: Some(m2),
            m3: Some(m3),
            production: true,
            operator_group,
        })
    }

    fn parse_isolated(env: &Environment) -> Result<Self, ConfigError> {
        let m4 = match value(env, "BT_CANDIDATE_AUTH", "") {
            "" => false,
            "isolated-m4" => true,
            _ => return Err(ConfigError("BT_CANDIDATE_AUTH: expected isolated-m4")),
        };
        let policy = Config::parse(env)?;
        // Proxy and identity-edge trust exist only with the explicit M4
        // authentication opt-in, which implements their reference rules.
        if !m4
            && (policy.trust_proxy
                || !policy.trusted_proxies.is_empty()
                || !policy.trusted_proxy_host.is_empty()
                || env
                    .get("BT_IDENTITY_TRUSTED_PROXIES")
                    .is_some_and(|s| !s.is_empty()))
        {
            return Err(ConfigError("candidate does not support proxy trust"));
        }
        // Key and credential paths are owned by the candidate data root.
        for name in [
            "DB_PATH",
            "BT_CACHE_DIR",
            "BT_DATA_DIR",
            "BT_STATE_DIR",
            "BT_SESSION_KEY_PATH",
        ] {
            if env.get(name).is_some_and(|s| !s.is_empty()) {
                return Err(ConfigError(
                    "candidate rejects production data/authority settings",
                ));
            }
        }
        let translation = value(env, "BT_CANDIDATE_TRANSLATION", "");
        if translation.is_empty()
            && env
                .iter()
                .any(|(name, value)| name.starts_with("LLM_") && !value.is_empty())
        {
            return Err(ConfigError("candidate rejects provider configuration"));
        }
        let port = decimal_port(value(env, "BT_CANDIDATE_PORT", ""))
            .filter(|&port| port >= 1024 && ![8390, 8080].contains(&port))
            .ok_or(ConfigError(
                "BT_CANDIDATE_PORT: explicit separate unprivileged port required",
            ))?;
        if ["PORT", "API_PORT", "BT_API_PORT"]
            .iter()
            .any(|key| env.get(*key).is_some_and(|v| !v.is_empty()))
            && policy.api_port != port
        {
            return Err(ConfigError(
                "candidate port conflicts with runtime port aliases",
            ));
        }
        let data_root = PathBuf::from(value(env, "BT_CANDIDATE_DATA_ROOT", ""));
        let m2 = match value(env, "BT_CANDIDATE_STORAGE", "") {
            "" => {
                validate_root(&data_root)?;
                None
            }
            "isolated-m2" => {
                crate::private_artifacts::validate_m2_root(&data_root).map_err(|_| {
                    ConfigError("BT_CANDIDATE_DATA_ROOT: marked private synthetic M2 root required")
                })?;
                Some(M2Policy::parse(
                    env,
                    policy.max_paragraph_chars,
                    false,
                    false,
                )?)
            }
            _ => return Err(ConfigError("BT_CANDIDATE_STORAGE: expected isolated-m2")),
        };
        let m3 = match translation {
            "" => None,
            "isolated-m3" if m2.is_some() => Some(M3Policy {
                settings: crate::provider::TranslatorSettings::parse(env)?,
                providers: crate::provider::Providers::parse(env)?,
            }),
            "isolated-m3" => {
                return Err(ConfigError(
                    "BT_CANDIDATE_TRANSLATION: isolated-m3 requires isolated-m2 storage",
                ));
            }
            _ => {
                return Err(ConfigError(
                    "BT_CANDIDATE_TRANSLATION: expected isolated-m3",
                ));
            }
        };
        if m4 && m2.is_none() {
            return Err(ConfigError(
                "BT_CANDIDATE_AUTH: isolated-m4 requires isolated-m2 storage",
            ));
        }
        safety_envelope(&policy)?;
        Ok(Self {
            policy,
            listen: SocketAddr::from((Ipv4Addr::LOCALHOST, port)),
            data_root,
            m2,
            m3,
            production: false,
            operator_group: false,
        })
    }
}

/// The candidate's local safety envelope. The reference parser above still
/// records the wider accepted numeric grammar; these bounds fail closed.
fn safety_envelope(policy: &Config) -> Result<(), ConfigError> {
    if policy.max_content_length > 64 * 1024 * 1024
        || policy.max_rate_clients > 100_000
        || policy.auth_rate > 100_000
        || policy.api_rate > 100_000
        || policy.request_deadline > 600.0
        || policy.retry_after > 86_400
        || policy
            .max_rate_clients
            .saturating_mul(policy.auth_rate.saturating_add(policy.api_rate))
            > 10_000_000
    {
        return Err(ConfigError(
            "candidate configuration exceeds local safety envelope",
        ));
    }
    Ok(())
}

/// The reference reads its cache flags with `.lower() in (1, true, yes)` in
/// `cache.py` and with an extra `.strip()` in the key loaders; a spelling
/// on which the two disagree is refused instead of half-applied.
fn reference_flag(env: &Environment, name: &'static str) -> Result<bool, ConfigError> {
    let raw = value(env, name, "false");
    let truthy = |text: &str| matches!(text.to_lowercase().as_str(), "1" | "true" | "yes");
    let cache = truthy(raw);
    if cache != truthy(py_trim(raw)) {
        return Err(ConfigError(name));
    }
    Ok(cache)
}

/// The reference layout as the image and `bth-hub` configure it: one data
/// directory holding `translations.db`, the cleanup token and the reader
/// keys. The reference resolves each path separately; split spellings are
/// refused rather than reproduced.
const LAYOUT: &str = "DB_PATH, BT_CACHE_DIR and BT_SESSION_KEY_PATH must share one data directory";

fn production_root(env: &Environment) -> Result<PathBuf, ConfigError> {
    let layout = ConfigError(LAYOUT);
    let db = Path::new(value(env, "DB_PATH", ""));
    if !db.is_absolute() || db.file_name().and_then(|n| n.to_str()) != Some("translations.db") {
        return Err(ConfigError(
            "DB_PATH must be an absolute path to translations.db",
        ));
    }
    let root = db.parent().ok_or_else(|| layout.clone())?.to_path_buf();
    if root.components().any(|c| {
        !matches!(
            c,
            std::path::Component::RootDir | std::path::Component::Normal(_)
        )
    }) {
        return Err(layout);
    }
    if Path::new(value(env, "BT_CACHE_DIR", "/app/data")) != root {
        return Err(layout);
    }
    Ok(root)
}

/// `from cache import init_db; init_db()` reads only the cache settings: the
/// rest of the configuration is reported by name when the API starts, as in
/// the reference. Only the production engine has an image cache to create.
pub fn production_store(env: &Environment) -> Result<(PathBuf, StoreOptions), ConfigError> {
    if value(env, "BT_RUNTIME_ENGINE", "") != "rust" {
        return Err(ConfigError("init-storage requires BT_RUNTIME_ENGINE=rust"));
    }
    refuse_isolated_settings(env)?;
    let root = production_root(env)?;
    let options = store_options(
        env,
        reference_flag(env, "BT_CACHE_OPERATOR_GROUP_ACCESS")?,
        reference_flag(env, "BT_CACHE_HARDEN_EXISTING_DIR")?,
    )?;
    Ok((root, options))
}

/// The cache limits shared by `init-storage` and every storage mode.
fn store_options(
    env: &Environment,
    operator_group: bool,
    harden_existing: bool,
) -> Result<StoreOptions, ConfigError> {
    // `cache.py` `_positive_int_env` uses bare `int(raw)` for these three,
    // unlike `envconfig.env_int` callers that strip first: any positive
    // value (up to Python's 4300-digit `int()` limit) parses. There is no
    // upper bound at parse time; oversized values fail where Python fails,
    // at store open (`init_db()`): a TTL whose cutoff precedes year 1
    // raises `OverflowError` in datetime arithmetic, and a `max_entries`
    // above `i64::MAX` overflows the SQLite OFFSET binding. Magnitudes
    // past the Rust field widths saturate (see `Store::open`): a saturated
    // TTL still fails the cutoff check, a saturated cap still exceeds
    // `i64::MAX`, and a saturated hit-flush threshold simply never
    // auto-flushes, as in Python.
    Ok(StoreOptions {
        ttl_days: i64::try_from(integer_bare(env, "BT_CACHE_TTL_DAYS", 90)?).unwrap_or(i64::MAX),
        max_entries: u64::try_from(integer_bare(env, "BT_CACHE_MAX_ENTRIES", 100_000)?)
            .unwrap_or(u64::MAX),
        hit_flush_threshold: u64::try_from(integer_bare(env, "BT_CACHE_HIT_FLUSH_THRESHOLD", 100)?)
            .unwrap_or(u64::MAX),
        operator_group,
        harden_existing,
    })
}

fn refuse_isolated_settings(env: &Environment) -> Result<(), ConfigError> {
    if env
        .iter()
        .any(|(name, value)| name.starts_with("BT_CANDIDATE_") && !value.is_empty())
    {
        return Err(ConfigError(
            "BT_RUNTIME_ENGINE=rust does not accept isolated candidate settings",
        ));
    }
    Ok(())
}

fn validate_root(path: &Path) -> Result<(), ConfigError> {
    let err = ConfigError("BT_CANDIDATE_DATA_ROOT: private empty scratch directory required");
    if !path.is_absolute() || fs::canonicalize(path).map_err(|_| err.clone())? != path {
        return Err(err);
    }
    let meta = fs::symlink_metadata(path).map_err(|_| err.clone())?;
    if !meta.is_dir()
        || meta.mode() & 0o7777 != 0o700
        || meta.uid() != rustix::process::geteuid().as_raw()
    {
        return Err(err);
    }
    // M1 does not read or write persistent data. This prevents accidental use
    // of any existing installation root, even when it is privately owned.
    if fs::read_dir(path)
        .map_err(|_| err.clone())?
        .next()
        .is_some()
    {
        return Err(err);
    }
    Ok(())
}

/// Only settings that the validated local worker actually consumes are
/// inherited. The supervisor never copies the ambient process environment.
pub(crate) fn worker_environment(env: &Environment) -> Environment {
    const KEYS: &[&str] = &[
        "BT_RUNTIME_ENGINE",
        "BT_ROLE",
        "DB_PATH",
        "BT_CACHE_DIR",
        "BT_SESSION_KEY_PATH",
        "BT_CACHE_OPERATOR_GROUP_ACCESS",
        "BT_CACHE_HARDEN_EXISTING_DIR",
        "BT_CANDIDATE_PORT",
        "BT_CANDIDATE_DATA_ROOT",
        "BT_CANDIDATE_STORAGE",
        "BT_CANDIDATE_TRANSLATION",
        "BT_CANDIDATE_AUTH",
        "BT_ALLOW_INSECURE_AUTH",
        "BT_CWA_AUTH_URL",
        "BT_CWA_AUTH_COOKIE_NAMES",
        "BT_CWA_AUTH_TIMEOUT_SECONDS",
        "BT_CWA_AUTH_CACHE_TTL_SECONDS",
        "BT_CWA_AUTH_CACHE_MAX_ENTRIES",
        "BT_CWA_AUTH_MAX_INFLIGHT",
        "BT_CWA_AUTH_MAX_RESPONSE_BYTES",
        "BT_IDENTITY_TRUSTED_PROXIES",
        "BT_FORWARDED_SUBJECT_HEADER",
        "BT_FORWARDED_ROLES_HEADER",
        "BT_PUBLIC_ORIGIN",
        "BT_READER_TYPE",
        "BT_READER_AUTH_URL",
        "BT_READER_VERSION",
        "BT_READER_CONNECTOR_ID",
        "BT_SESSION_COOKIE_NAME",
        "BT_SESSION_TTL_SECONDS",
        "BT_SESSION_MAX_ENTRIES",
        "BT_READER_AUTH_TIMEOUT_SECONDS",
        "BT_READER_AUTH_MAX_RESPONSE_BYTES",
        "LLM_PROVIDER",
        "LLM_API_KEY",
        "LLM_MODEL",
        "LLM_CUSTOM_ENDPOINT",
        "LLM_CUSTOM_API_KEY",
        "LLM_FALLBACK_PROVIDER",
        "LLM_FALLBACK_API_KEY",
        "LLM_FALLBACK_MODEL",
        "LLM_FALLBACK_CUSTOM_ENDPOINT",
        "LLM_FALLBACK_CUSTOM_API_KEY",
        "BT_LOCAL_URL",
        "BT_LOCAL_ALLOWED_IPV6",
        "LOCAL_LLM_URL",
        "LOCAL_URL",
        "VLLM_URL",
        "OLLAMA_URL",
        "BT_TIMEOUT",
        "BT_MAX_CONCURRENT",
        "BT_BATCH_SOURCE_TOKEN_BUDGET",
        "BT_MAX_TOKENS",
        "BT_BATCH_MAX_TOKENS",
        "BT_OUTPUT_TOKEN_FACTOR",
        "BT_OUTPUT_TOKEN_FLOOR",
        "BT_CONTEXT_WINDOW",
        "BT_SINGLEFLIGHT_MAX_ENTRIES",
        "BT_GLOSSARY_MAX_TERMS_IN_PROMPT",
        "BT_REQUEST_MAX_INPUT_BYTES",
        "BT_REQUEST_MAX_OUTPUT_TOKENS",
        "BT_MAX_UPSTREAM_RESPONSE_BYTES",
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
        "BT_API_TOKEN",
        "BT_AUTH_MODE",
        "BT_ALLOWED_ORIGINS",
        "PORT",
        "API_PORT",
        "BT_API_PORT",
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
        "BT_TRUST_PROXY",
        "BT_TRUSTED_PROXIES",
        "BT_TRUSTED_PROXY_HOST",
    ];
    env.iter()
        .filter(|(key, _)| KEYS.contains(&key.as_str()))
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn worker_environment_is_an_explicit_allowlist() {
        let env = Environment::from([
            ("BT_API_TOKEN".into(), "synthetic-test-token".into()),
            ("BT_CANDIDATE_PORT".into(), "19090".into()),
            (
                "BT_UNKNOWN_PRIVATE_SETTING".into(),
                "synthetic-private".into(),
            ),
            ("OPENAI_API_KEY".into(), "synthetic-provider".into()),
            ("PATH".into(), "/fixture/path".into()),
        ]);
        let worker = worker_environment(&env);
        assert_eq!(worker.len(), 2);
        assert_eq!(worker["BT_API_TOKEN"], "synthetic-test-token");
        assert_eq!(worker["BT_CANDIDATE_PORT"], "19090");
    }

    fn env_with(name: &str, value: &str) -> Environment {
        Environment::from([(name.to_owned(), value.to_owned())])
    }

    #[test]
    fn cors_origin_matches_urlsplit_hostname_rules() {
        // `urlsplit` accepts these as hostnames and empty query/fragment
        // markers; the WHATWG parser rejects the out-of-range quad.
        for origin in [
            "http://999.1.1.1:?",
            "http://01.2.3.4:?",
            "https://books.example.test#",
            "https://books.example.test?#",
            "https://books.example.test:0",
        ] {
            assert_eq!(cors_origin(origin).unwrap(), origin, "{origin:?}");
        }
        for origin in [
            "https://books.example.test?x=1",
            "https://books.example.test#f",
            "https://books.example.test#?",
            "https://books.example.test/",
        ] {
            assert!(cors_origin(origin).is_err(), "{origin:?}");
        }
    }

    #[test]
    fn python_numbers_reject_ascii_separator_edges() {
        for cp in 0x1C..=0x1F_u32 {
            let c = char::from_u32(cp).unwrap();
            for text in [format!("{c}1.5"), format!("1.5{c}"), format!("{c}1.5{c}")] {
                assert_eq!(python_float(&text), None, "float {text:?}");
            }
            for text in [format!("{c}123"), format!("123{c}"), format!("{c}123{c}")] {
                assert_eq!(python_int(&text), None, "int {text:?}");
            }
        }
    }

    #[test]
    fn python_numbers_accept_their_whitespace_set() {
        let accepted = [
            0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0x85, 0xA0, 0x1680, 0x2028, 0x2029, 0x202F, 0x205F,
            0x3000,
        ]
        .into_iter()
        .chain(0x2000..=0x200A);
        for cp in accepted {
            let c = char::from_u32(cp).unwrap();
            assert_eq!(
                python_float(&format!("{c}1.5{c}")),
                Some(1.5),
                "float U+{cp:04X}"
            );
            assert_eq!(
                python_int(&format!("{c}123{c}")).as_deref(),
                Some("123"),
                "int U+{cp:04X}"
            );
        }
    }

    #[test]
    fn python_int_is_exact_and_canonical() {
        let nines = "9".repeat(42);
        assert_eq!(python_int(&nines).as_deref(), Some(nines.as_str()));
        assert_eq!(
            python_int(&format!("-{nines}")).as_deref(),
            Some(format!("-{nines}").as_str())
        );
        assert_eq!(python_int("+007").as_deref(), Some("7"));
        assert_eq!(python_int("-0").as_deref(), Some("0"));
        assert_eq!(python_int("1_000").as_deref(), Some("1000"));
        assert_eq!(python_int("_1"), None);
        assert_eq!(python_int("1_"), None);
        assert_eq!(python_int("1__0"), None);
        // Arabic-Indic digits normalize before the exact-text result.
        assert_eq!(python_int("١٢٣").as_deref(), Some("123"));
        assert!(python_int(&"9".repeat(4300)).is_some());
        assert_eq!(python_int(&"9".repeat(4301)), None);
        // Python counts digits including leading zeros, excluding the sign
        // and underscores.
        assert_eq!(python_int(&"0".repeat(4301)), None);
        assert_eq!(python_int(&"0".repeat(4300)).as_deref(), Some("0"));
        assert!(python_int(&format!("+{}", "9".repeat(4300))).is_some());
        assert!(python_int(&format!("{}{}", "9_".repeat(100), "9".repeat(4200))).is_some());
        assert_eq!(
            python_int(&format!("{}{}", "9_".repeat(100), "9".repeat(4201))),
            None
        );
        // Every decimal digit block in the Unicode 14 table (66 blocks):
        // each zero..nine digit alone and the whole block as one number.
        // Recorded against Python 3.11 `int()` on the reference interpreter.
        assert_eq!(DECIMAL_ZERO.len(), 66);
        for &zero in DECIMAL_ZERO {
            for digit in 0..10_u32 {
                let c = char::from_u32(zero + digit).unwrap();
                let expected = ((b'0' + digit as u8) as char).to_string();
                assert_eq!(
                    python_int(&c.to_string()).as_deref(),
                    Some(expected.as_str()),
                    "U+{:04X}",
                    zero + digit
                );
            }
            let block: String = (0..10_u32)
                .map(|digit| char::from_u32(zero + digit).unwrap())
                .collect();
            assert_eq!(
                python_int(&block).as_deref(),
                Some("123456789"),
                "block U+{zero:04X}"
            );
        }
    }

    #[test]
    fn python_float_pins_inf_and_nan_spellings() {
        // Recorded from Python 3.11.15 `float()` on the reference
        // interpreter: bits are the IEEE-754 encoding Python returns,
        // including the sign bit on `-nan`.
        let cases: [(&str, u64); 6] = [
            ("inf", 0x7ff0_0000_0000_0000),
            ("-Infinity", 0xfff0_0000_0000_0000),
            ("INFINITY", 0x7ff0_0000_0000_0000),
            ("nan", 0x7ff8_0000_0000_0000),
            ("-nan", 0xfff8_0000_0000_0000),
            ("+NaN", 0x7ff8_0000_0000_0000),
        ];
        for (text, bits) in cases {
            let value = python_float(text).unwrap_or_else(|| panic!("float {text:?}"));
            assert_eq!(value.to_bits(), bits, "float {text:?}");
        }
        assert!(python_float("inf").unwrap().is_infinite());
        assert!(python_float("-Infinity").unwrap().is_sign_negative());
        assert!(python_float("nan").unwrap().is_nan());
        assert!(!python_float("nan").unwrap().is_sign_negative());
        assert!(python_float("-nan").unwrap().is_sign_negative());
        assert!(!python_float("+NaN").unwrap().is_sign_negative());
    }

    #[test]
    fn envconfig_callers_strip_separators_first() {
        // `env_int`/`env_float` run `str.strip()` before `int()`/`float()`.
        let env = env_with("BT_TIMEOUT", "\u{1c}5\u{1f}");
        assert_eq!(int_setting(&env, "BT_TIMEOUT", 60, 1).unwrap(), 5);
        let env = env_with("BT_MAX_CONTENT_LENGTH", "\u{1c}7");
        assert_eq!(integer(&env, "BT_MAX_CONTENT_LENGTH", 1).unwrap(), 7);
        let env = env_with("BT_UPSTREAM_QUEUE_TIMEOUT", "\u{1d}1.5");
        assert_eq!(
            positive_float(&env, "BT_UPSTREAM_QUEUE_TIMEOUT", 15.0).unwrap(),
            1.5
        );
    }

    #[test]
    fn envconfig_callers_handle_huge_ints_like_python() {
        let nines = "9".repeat(42);
        // Python `env_int` accepts a huge positive; the u64 saturates.
        let env = env_with("BT_TIMEOUT", &nines);
        assert_eq!(int_setting(&env, "BT_TIMEOUT", 60, 1).unwrap(), u64::MAX);
        let env = env_with("BT_MAX_CONTENT_LENGTH", &nines);
        assert_eq!(
            integer(&env, "BT_MAX_CONTENT_LENGTH", 1).unwrap(),
            usize::MAX
        );
        // Negative huge is below the minimum; `-0` is zero.
        let env = env_with("BT_TIMEOUT", &format!("-{nines}"));
        assert_eq!(
            int_setting(&env, "BT_TIMEOUT", 60, 1)
                .unwrap_err()
                .to_string(),
            "BT_TIMEOUT"
        );
        let env = env_with("BT_BATCH_SOURCE_TOKEN_BUDGET", "-0");
        assert_eq!(
            int_setting(&env, "BT_BATCH_SOURCE_TOKEN_BUDGET", 0, 0).unwrap(),
            0
        );
        let env = env_with("BT_MAX_CONTENT_LENGTH", &format!("-{nines}"));
        assert_eq!(
            integer(&env, "BT_MAX_CONTENT_LENGTH", 1)
                .unwrap_err()
                .to_string(),
            "BT_MAX_CONTENT_LENGTH"
        );
        // Over the 4300-digit `int()` limit is a `ValueError` in Python.
        let env = env_with("BT_TIMEOUT", &"9".repeat(4301));
        assert_eq!(
            int_setting(&env, "BT_TIMEOUT", 60, 1)
                .unwrap_err()
                .to_string(),
            "BT_TIMEOUT"
        );
    }

    #[test]
    fn cache_settings_use_bare_int_like_cache_py() {
        // Outcomes recorded from the reference interpreter
        // (`/var/tmp/bth-ref-venv/bin/python`, Python 3.11.15) running
        // ddcaa33 `cache.py` `_positive_int_env` (bare `int(raw)`, no
        // `str.strip()`): "\u{1c}90", "\u{1f}90" and "" raise
        // `ValueError("<name> must be a positive integer")`, while
        // " 90 ", "\u{a0}90", "\u{85}90" and "9_0" all parse to 90.
        // Absent variables take the defaults 90 / 100000 / 100.
        // Large magnitudes (probed from the same interpreter, 2026-12-09):
        // bare `int()` accepts any positive value up to 4300 digits, with no
        // upper bound. Parse-time saturation here is unobservable downstream:
        // a TTL past `i64::MAX` saturates and still fails the store-open
        // cutoff exactly as Python's `init_db()` OverflowError does, a cap
        // past `u64::MAX` saturates and still exceeds `i64::MAX` at open, and
        // a hit-flush threshold past `u64::MAX` never auto-flushes as in
        // Python. 4301 digits is a Python `ValueError` at parse.
        let value_of = |o: &StoreOptions, name: &str| -> u64 {
            match name {
                "BT_CACHE_TTL_DAYS" => o.ttl_days as u64,
                "BT_CACHE_MAX_ENTRIES" => o.max_entries,
                _ => o.hit_flush_threshold,
            }
        };
        let fields: [(&str, u64); 3] = [
            ("BT_CACHE_TTL_DAYS", 90),
            ("BT_CACHE_MAX_ENTRIES", 100_000),
            ("BT_CACHE_HIT_FLUSH_THRESHOLD", 100),
        ];
        let rejected = [
            "\u{1c}90", "\u{1f}90", "90\u{1c}", "", "0", "-0", "-1", "-5",
        ];
        let accepted = [" 90 ", "\u{a0}90", "\u{85}90", "9_0", "+90", "  +9_0  "];
        for (name, default) in fields {
            assert_eq!(
                value_of(
                    &store_options(&Environment::new(), false, false).unwrap(),
                    name
                ),
                default,
                "{name} absent"
            );
            for raw in rejected {
                let env = env_with(name, raw);
                assert_eq!(
                    store_options(&env, false, false).unwrap_err().to_string(),
                    name,
                    "{name}={raw:?}"
                );
            }
            for raw in accepted {
                let env = env_with(name, raw);
                assert_eq!(
                    value_of(&store_options(&env, false, false).unwrap(), name),
                    90,
                    "{name}={raw:?}"
                );
            }
        }
        // Values past the former candidate-only caps (3650 / 1000000 /
        // 100000) parse exactly, as bare `int()` does in the reference.
        let large: [(&str, &str, u64); 11] = [
            ("BT_CACHE_TTL_DAYS", "3651", 3651),
            ("BT_CACHE_TTL_DAYS", "5000", 5000),
            ("BT_CACHE_TTL_DAYS", "100000", 100_000),
            ("BT_CACHE_TTL_DAYS", "9223372036854775807", i64::MAX as u64),
            ("BT_CACHE_TTL_DAYS", "9223372036854775808", i64::MAX as u64),
            ("BT_CACHE_MAX_ENTRIES", "2000000", 2_000_000),
            (
                "BT_CACHE_MAX_ENTRIES",
                "9223372036854775807",
                i64::MAX as u64,
            ),
            (
                "BT_CACHE_MAX_ENTRIES",
                "9223372036854775808",
                9_223_372_036_854_775_808,
            ),
            ("BT_CACHE_MAX_ENTRIES", "18446744073709551615", u64::MAX),
            ("BT_CACHE_HIT_FLUSH_THRESHOLD", "100001", 100_001),
            (
                "BT_CACHE_HIT_FLUSH_THRESHOLD",
                "9223372036854775808",
                9_223_372_036_854_775_808,
            ),
        ];
        for (name, raw, expected) in large {
            let env = env_with(name, raw);
            assert_eq!(
                value_of(&store_options(&env, false, false).unwrap(), name),
                expected,
                "{name}={raw}"
            );
        }
        // Past `u64::MAX` the parse saturates but still accepts (Python
        // keeps the exact integer); 4301 digits exceeds `int()`'s limit and
        // is rejected by name, as `ValueError` at import in the reference.
        let nines_100 = "9".repeat(100);
        let nines_4300 = "9".repeat(4300);
        for (name, raw, expected) in [
            ("BT_CACHE_MAX_ENTRIES", nines_100.as_str(), u64::MAX),
            (
                "BT_CACHE_HIT_FLUSH_THRESHOLD",
                nines_4300.as_str(),
                u64::MAX,
            ),
            ("BT_CACHE_TTL_DAYS", nines_4300.as_str(), i64::MAX as u64),
        ] {
            let env = env_with(name, raw);
            assert_eq!(
                value_of(&store_options(&env, false, false).unwrap(), name),
                expected,
                "{name}=<-digits>"
            );
        }
        let too_many_digits = "9".repeat(4301);
        for name in [
            "BT_CACHE_TTL_DAYS",
            "BT_CACHE_MAX_ENTRIES",
            "BT_CACHE_HIT_FLUSH_THRESHOLD",
        ] {
            let env = env_with(name, &too_many_digits);
            assert_eq!(
                store_options(&env, false, false).unwrap_err().to_string(),
                name,
                "{name}=4301 digits"
            );
        }
    }
}
