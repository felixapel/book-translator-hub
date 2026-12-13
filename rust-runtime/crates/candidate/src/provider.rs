//! Provider configuration, wire adapters and response validation
//! (reference `translator.py` provider/adapter sections).
use crate::{
    config::{ConfigError, Environment, float_setting, int_setting},
    persistence::{
        JsonProfile, python_json_value, python_lower, python_strip, python_whitespace, sha256_hex,
    },
    transport::{Endpoint, Scheme},
};
use serde_json::{Map, Value, json};
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};

pub const CUSTOM_PROVIDER_ID: &str = "openai-compatible";
const DEFAULT_LOCAL_URL: &str = "http://localhost:1234/v1/chat/completions";
const THINK_OPEN: &str = "<think>";
const THINK_CLOSE: &str = "</think>";

/// Numeric translation tunables with the reference names, defaults and minimums.
#[derive(Clone, Debug)]
pub struct TranslatorSettings {
    pub timeout: u64,
    pub max_concurrent: usize,
    pub batch_size: usize,
    pub batch_source_token_budget: u64,
    pub max_tokens: u64,
    pub batch_max_tokens: u64,
    pub output_token_factor: f64,
    pub output_token_floor: u64,
    pub context_window: usize,
    pub singleflight_max_entries: u64,
    pub glossary_max_terms_in_prompt: usize,
    pub max_upstream_inflight: usize,
    pub upstream_queue_timeout: f64,
    pub request_max_attempts: u64,
    pub request_max_input_bytes: u64,
    pub request_max_output_tokens: u64,
    pub request_deadline: f64,
    pub max_upstream_response_bytes: usize,
}

impl TranslatorSettings {
    pub fn parse(env: &Environment) -> Result<Self, ConfigError> {
        let settings = Self {
            timeout: int_setting(env, "BT_TIMEOUT", 60, 1)?,
            max_concurrent: int_setting(env, "BT_MAX_CONCURRENT", 2, 1)? as usize,
            batch_size: int_setting(env, "BT_BATCH_SIZE", 5, 1)? as usize,
            batch_source_token_budget: int_setting(env, "BT_BATCH_SOURCE_TOKEN_BUDGET", 0, 0)?,
            max_tokens: int_setting(env, "BT_MAX_TOKENS", 4096, 1)?,
            batch_max_tokens: int_setting(env, "BT_BATCH_MAX_TOKENS", 8192, 1)?,
            output_token_factor: float_setting(env, "BT_OUTPUT_TOKEN_FACTOR", 2.0)?,
            output_token_floor: int_setting(env, "BT_OUTPUT_TOKEN_FLOOR", 256, 0)?,
            context_window: int_setting(env, "BT_CONTEXT_WINDOW", 0, 0)? as usize,
            singleflight_max_entries: int_setting(env, "BT_SINGLEFLIGHT_MAX_ENTRIES", 1024, 1)?,
            glossary_max_terms_in_prompt: int_setting(
                env,
                "BT_GLOSSARY_MAX_TERMS_IN_PROMPT",
                50,
                1,
            )? as usize,
            max_upstream_inflight: int_setting(env, "BT_MAX_UPSTREAM_INFLIGHT", 2, 1)? as usize,
            upstream_queue_timeout: float_setting(env, "BT_UPSTREAM_QUEUE_TIMEOUT", 15.0)?,
            request_max_attempts: int_setting(env, "BT_REQUEST_MAX_ATTEMPTS", 20, 1)?,
            request_max_input_bytes: int_setting(env, "BT_REQUEST_MAX_INPUT_BYTES", 5_000_000, 1)?,
            request_max_output_tokens: int_setting(
                env,
                "BT_REQUEST_MAX_OUTPUT_TOKENS",
                163_840,
                1,
            )?,
            request_deadline: float_setting(env, "BT_REQUEST_DEADLINE_SECONDS", 90.0)?,
            max_upstream_response_bytes: int_setting(
                env,
                "BT_MAX_UPSTREAM_RESPONSE_BYTES",
                1_048_576,
                1,
            )? as usize,
        };
        Ok(settings)
    }
}

/// Immutable non-secret identity of one resolved provider endpoint.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ProviderSpec {
    pub provider_id: String,
    pub url: String,
    pub endpoint: Endpoint,
    pub protocol: Protocol,
    pub local: bool,
    pub cache_namespace: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Protocol {
    OpenAi,
    Anthropic,
}

#[derive(Clone)]
pub struct Provider {
    pub spec: ProviderSpec,
    pub model: String,
    api_key: String,
}

impl std::fmt::Debug for Provider {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Provider")
            .field("spec", &self.spec)
            .field("model", &self.model)
            .finish_non_exhaustive()
    }
}

impl Provider {
    pub fn name(&self) -> &str {
        &self.spec.provider_id
    }
    /// Exact cache identity binding namespace to model. A plain namespace
    /// cannot name the serving model when primary and fallback share one
    /// with distinct models, so cache scopes carry this versioned form;
    /// plain-namespace rows are preserved but never probed again.
    pub fn cache_identity(&self) -> String {
        format!(
            "{}#{}",
            self.spec.cache_namespace,
            &sha256_hex(self.model.as_bytes())[..20]
        )
    }
    pub fn locality(&self) -> &'static str {
        if self.spec.local { "local" } else { "remote" }
    }
    pub fn url_hash(&self) -> String {
        sha256_hex(self.spec.url.as_bytes())
    }
    pub fn protocol_name(&self) -> &'static str {
        match self.spec.protocol {
            Protocol::OpenAi => "openai",
            Protocol::Anthropic => "anthropic",
        }
    }
}

/// The reference `urlsplit` view needed by provider validation.
#[derive(Debug, PartialEq, Eq)]
pub struct SplitUrl {
    pub scheme: String,
    pub hostname: Option<String>,
    pub port: Option<u16>,
    pub has_userinfo: bool,
    pub path: String,
    pub has_query: bool,
    pub has_fragment: bool,
}

/// `urllib.parse.urlsplit` for the validated provider shapes, including
/// its leading-C0-strip and tab/CR/LF removal preprocessing.
pub(crate) fn urlsplit(url: &str) -> Result<SplitUrl, ()> {
    // Python 3.11.15 `urlsplit` preprocessing: strip leading C0 controls
    // and space, then remove every tab/CR/LF anywhere in the string.
    // Validators that forbid those characters check before this view.
    let cleaned: String = url
        .trim_start_matches(|c: char| c <= ' ')
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let url = cleaned.as_str();
    let (scheme, rest) = match url.find(':') {
        Some(i)
            if url[..i]
                .chars()
                .next()
                .is_some_and(|c| c.is_ascii_alphabetic())
                && url[..i]
                    .chars()
                    .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.')) =>
        {
            (url[..i].to_ascii_lowercase(), &url[i + 1..])
        }
        _ => (String::new(), url),
    };
    let (rest, fragment) = match rest.split_once('#') {
        Some((r, f)) => (r, Some(f)),
        None => (rest, None),
    };
    let (rest, query) = match rest.split_once('?') {
        Some((r, q)) => (r, Some(q)),
        None => (rest, None),
    };
    let (netloc, path) = match rest.strip_prefix("//") {
        Some(after) => match after.find('/') {
            Some(i) => (Some(&after[..i]), &after[i..]),
            None => (Some(after), ""),
        },
        None => (None, rest),
    };
    let mut hostname = None;
    let mut port = None;
    let mut has_userinfo = false;
    if let Some(netloc) = netloc {
        if netloc.contains('[') != netloc.contains(']') {
            return Err(());
        }
        // `_checknetloc`: an NFKC expansion must not create a delimiter.
        if netloc
            .chars()
            .any(|c| crate::hub::NFKC_URL_DELIMITERS.contains(&(c as u32)))
        {
            return Err(());
        }
        let hostinfo = match netloc.rsplit_once('@') {
            Some((_, h)) => {
                has_userinfo = true;
                h
            }
            None => netloc,
        };
        // `_check_bracketed_netloc` (3.11.15) then `_hostinfo`: the port is
        // everything after the first colon, so `h:1:2` has no valid port.
        let (host, port_text) = match hostinfo.split_once('[') {
            Some((before, bracketed)) => {
                let (inside, after) = bracketed.split_once(']').ok_or(())?;
                if !before.is_empty() || !(after.is_empty() || after.starts_with(':')) {
                    return Err(());
                }
                crate::proxy_config::check_bracketed_host(inside)?;
                (inside, after.strip_prefix(':'))
            }
            None => {
                let (host, port) = match hostinfo.split_once(':') {
                    Some((h, p)) => (h, Some(p)),
                    None => (hostinfo, None),
                };
                // Brackets only in the userinfo: the plain host must still
                // pass `_check_bracketed_host`.
                if netloc.contains('[') {
                    crate::proxy_config::check_bracketed_host(host)?;
                }
                (host, port)
            }
        };
        if let Some(text) = port_text.filter(|p| !p.is_empty()) {
            if !text.bytes().all(|b| b.is_ascii_digit()) {
                return Err(());
            }
            let value: u32 = text.parse().map_err(|_| ())?;
            if value > 65535 {
                return Err(());
            }
            port = Some(value as u16);
        }
        if !host.is_empty() {
            // `.hostname` lowercases only the part before the first `%`
            // (the IPv6 zone separator); the rest stays verbatim.
            hostname = Some(match host.split_once('%') {
                Some((name, zone)) => format!("{}%{zone}", python_lower(name)),
                None => python_lower(host),
            });
        }
    }
    Ok(SplitUrl {
        scheme,
        hostname,
        port,
        has_userinfo,
        path: path.to_owned(),
        has_query: query.is_some_and(|q| !q.is_empty()),
        has_fragment: fragment.is_some_and(|f| !f.is_empty()),
    })
}

/// `Err(true)`: `urlsplit`/`.port` raised `ValueError`; `Err(false)`: shape.
fn exact_endpoint(url: &str, schemes: &[&str]) -> Result<Endpoint, bool> {
    let parts = urlsplit(url).map_err(|()| true)?;
    let host = parts.hostname.as_ref().ok_or(false)?;
    if !schemes.contains(&parts.scheme.as_str())
        || parts.has_userinfo
        || parts.has_query
        || parts.has_fragment
        || parts.path != "/v1/chat/completions"
        || parts.port == Some(0)
    {
        return Err(false);
    }
    let scheme = if parts.scheme == "https" {
        Scheme::Https
    } else {
        Scheme::Http
    };
    Ok(Endpoint::new_with_url(
        scheme,
        host,
        parts.port,
        &parts.path,
        url,
    ))
}

fn in_network(address: IpAddr, network: &str) -> bool {
    let net: ipnet::IpNet = network.parse().expect("static network table");
    net.contains(&address)
}

/// `ipaddress.ip_address(x).is_global` on the reference image's Python 3.11.15.
pub fn python_is_global(address: IpAddr) -> bool {
    const V4_PRIVATE: &[&str] = &[
        "0.0.0.0/8",
        "10.0.0.0/8",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.0.0.170/31",
        "192.0.2.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "240.0.0.0/4",
        "255.255.255.255/32",
    ];
    const V4_EXCEPTIONS: &[&str] = &["192.0.0.9/32", "192.0.0.10/32"];
    const V6_PRIVATE: &[&str] = &[
        "::1/128",
        "::/128",
        "::ffff:0.0.0.0/96",
        "64:ff9b:1::/48",
        "100::/64",
        "2001::/23",
        "2001:db8::/32",
        "2002::/16",
        "3fff::/20",
        "fc00::/7",
        "fe80::/10",
    ];
    const V6_EXCEPTIONS: &[&str] = &[
        "2001:1::1/128",
        "2001:1::2/128",
        "2001:3::/32",
        "2001:4:112::/48",
        "2001:20::/28",
        "2001:30::/28",
    ];
    fn v4_private(a: Ipv4Addr) -> bool {
        let a = IpAddr::V4(a);
        V4_PRIVATE.iter().any(|n| in_network(a, n))
            && V4_EXCEPTIONS.iter().all(|n| !in_network(a, n))
    }
    fn v4_global(a: Ipv4Addr) -> bool {
        !in_network(IpAddr::V4(a), "100.64.0.0/10") && !v4_private(a)
    }
    match address {
        IpAddr::V4(a) => v4_global(a),
        IpAddr::V6(a) => match a.to_ipv4_mapped() {
            Some(mapped) => v4_global(mapped),
            None => {
                let a6 = IpAddr::V6(a);
                let private = V6_PRIVATE.iter().any(|n| in_network(a6, n))
                    && V6_EXCEPTIONS.iter().all(|n| !in_network(a6, n));
                !private
            }
        },
    }
}

/// Validate a custom endpoint's syntax; DNS vetting is performed per attempt.
pub(crate) fn custom_endpoint_shape(endpoint: &str) -> Result<Endpoint, ProviderConfigError> {
    if endpoint != python_strip(endpoint) {
        return Err(ProviderConfigError::CustomEndpointUnclean);
    }
    exact_endpoint(endpoint, &["https"]).map_err(|invalid| {
        if invalid {
            ProviderConfigError::CustomEndpointInvalid
        } else {
            ProviderConfigError::CustomEndpoint
        }
    })
}

/// IP-literal hosts are checked without DNS. Scoped IPv6 literals count:
/// `ipaddress.ip_address` accepts the scope (including the `%25` form the
/// URL spelling produces, whose scope id is literally `25eth0`) and
/// `is_global` ignores it, exactly as the reference vetting does.
pub fn literal_host(endpoint: &Endpoint) -> Option<IpAddr> {
    crate::auth::python_ip(&endpoint.host)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProviderConfigError {
    Model,
    CustomKey,
    CustomValues,
    LocalKey,
    MissingKey,
    LocalUrl,
    LocalUrlInvalid,
    CustomEndpoint,
    CustomEndpointUnclean,
    CustomEndpointInvalid,
    CustomEndpointNonPublic,
    Unknown,
    Duplicate,
}
impl From<ProviderConfigError> for ConfigError {
    fn from(error: ProviderConfigError) -> Self {
        ConfigError::named(match error {
            ProviderConfigError::Model => "LLM model must be a non-empty clean value",
            ProviderConfigError::CustomKey => {
                "openai-compatible requires its dedicated custom API key"
            }
            ProviderConfigError::CustomValues => "custom endpoint values require openai-compatible",
            ProviderConfigError::LocalKey => "local provider forbids an API key",
            ProviderConfigError::MissingKey => "LLM provider requires an API key",
            ProviderConfigError::LocalUrl => "BT_LOCAL_URL must target exact /v1/chat/completions",
            ProviderConfigError::LocalUrlInvalid => "BT_LOCAL_URL must be one valid URL",
            ProviderConfigError::CustomEndpointUnclean => {
                "LLM custom endpoint must be one clean URL"
            }
            ProviderConfigError::CustomEndpointInvalid => {
                "LLM custom endpoint must be one valid URL"
            }
            ProviderConfigError::CustomEndpointNonPublic => {
                "LLM custom endpoint must resolve only to public addresses"
            }
            ProviderConfigError::CustomEndpoint => {
                "LLM custom endpoint must be public HTTPS with exact /v1/chat/completions path"
            }
            ProviderConfigError::Unknown => "Unknown LLM provider",
            ProviderConfigError::Duplicate => "primary and fallback providers must be distinct",
        })
    }
}

fn named_endpoint(name: &str, local_url: &str) -> Option<(String, Protocol)> {
    let (url, protocol) = match name {
        "openai" => (
            "https://api.openai.com/v1/chat/completions",
            Protocol::OpenAi,
        ),
        "anthropic" => ("https://api.anthropic.com/v1/messages", Protocol::Anthropic),
        "gemini" => (
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            Protocol::OpenAi,
        ),
        "groq" => (
            "https://api.groq.com/openai/v1/chat/completions",
            Protocol::OpenAi,
        ),
        "together" => (
            "https://api.together.xyz/v1/chat/completions",
            Protocol::OpenAi,
        ),
        "minimax" => (
            "https://api.minimax.io/anthropic/v1/messages",
            Protocol::Anthropic,
        ),
        "deepseek" => (
            "https://api.deepseek.com/chat/completions",
            Protocol::OpenAi,
        ),
        "openrouter" => (
            "https://openrouter.ai/api/v1/chat/completions",
            Protocol::OpenAi,
        ),
        "local" => (local_url, Protocol::OpenAi),
        _ => return None,
    };
    Some((url.to_owned(), protocol))
}

/// Named remote endpoints are fixed, valid HTTPS URLs.
fn fixed_endpoint(url: &str) -> Endpoint {
    let parts = urlsplit(url).expect("static provider URL");
    Endpoint::new_with_url(
        Scheme::Https,
        &parts.hostname.expect("static host"),
        parts.port,
        &parts.path,
        url,
    )
}

pub struct RoleInput<'a> {
    pub name: &'a str,
    pub model: &'a str,
    pub api_key: &'a str,
    pub custom_endpoint: &'a str,
    pub custom_api_key: &'a str,
}

/// `_provider_from_config` and `_provider_spec`. A custom endpoint's DNS is
/// vetted at startup by the caller and again before every attempt.
pub fn provider_from_config(
    input: RoleInput<'_>,
    local_url: &str,
) -> Result<Provider, ProviderConfigError> {
    let model = input.model;
    if python_strip(model).is_empty() || model != python_strip(model) {
        return Err(ProviderConfigError::Model);
    }
    let api_key = python_strip(input.api_key);
    let custom_key = python_strip(input.custom_api_key);
    if input.name == CUSTOM_PROVIDER_ID {
        if !api_key.is_empty() || custom_key.is_empty() {
            return Err(ProviderConfigError::CustomKey);
        }
        let endpoint = custom_endpoint_shape(input.custom_endpoint)?;
        // Literal addresses need no DNS lookup. Reject them at the same
        // boundary as the reference and retain startup and per-call checks.
        if literal_host(&endpoint).is_some_and(|ip| !python_is_global(ip)) {
            return Err(ProviderConfigError::CustomEndpointNonPublic);
        }
        let digest = sha256_hex(input.custom_endpoint.as_bytes());
        return Ok(Provider {
            spec: ProviderSpec {
                provider_id: CUSTOM_PROVIDER_ID.into(),
                url: input.custom_endpoint.into(),
                endpoint,
                protocol: Protocol::OpenAi,
                local: false,
                cache_namespace: format!("{CUSTOM_PROVIDER_ID}:{}", &digest[..20]),
            },
            model: model.into(),
            api_key: custom_key.into(),
        });
    }
    if !input.custom_endpoint.is_empty() || !custom_key.is_empty() {
        return Err(ProviderConfigError::CustomValues);
    }
    let (url, protocol) =
        named_endpoint(input.name, local_url).ok_or(ProviderConfigError::Unknown)?;
    let local = input.name == "local";
    let endpoint = if local {
        exact_endpoint(&url, &["http", "https"]).map_err(|invalid| {
            if invalid {
                ProviderConfigError::LocalUrlInvalid
            } else {
                ProviderConfigError::LocalUrl
            }
        })?
    } else {
        fixed_endpoint(&url)
    };
    if local && !api_key.is_empty() {
        return Err(ProviderConfigError::LocalKey);
    }
    if !local && api_key.is_empty() {
        return Err(ProviderConfigError::MissingKey);
    }
    Ok(Provider {
        spec: ProviderSpec {
            provider_id: input.name.into(),
            url,
            endpoint,
            protocol,
            local,
            cache_namespace: input.name.into(),
        },
        model: model.into(),
        api_key: api_key.into(),
    })
}

/// Primary plus optional fallback, validated at startup like the reference.
#[derive(Clone, Debug)]
pub struct Providers {
    pub primary: Provider,
    pub fallback: Option<Provider>,
    /// Reference startup warnings raised while resolving the roles.
    pub startup_warnings: Vec<String>,
    pub local_allowed_ipv6: Option<Ipv6Addr>,
}

pub(crate) fn parse_local_ipv6(raw: &str) -> Result<Option<Ipv6Addr>, ConfigError> {
    Ok(match raw {
        "" => None,
        raw => Some(
            raw.parse::<Ipv6Addr>()
                .ok()
                .filter(|ip| {
                    (0x2000..=0x3fff).contains(&ip.segments()[0])
                        && ip.segments()[0] != 0x2002
                        && ip.octets()[..4] != [0x20, 0x01, 0, 0]
                })
                .ok_or_else(|| {
                    ConfigError::named("BT_LOCAL_ALLOWED_IPV6 must be one global IPv6 LAN address")
                })?,
        ),
    })
}

impl Providers {
    pub fn parse(env: &Environment) -> Result<Self, ConfigError> {
        let get = |name: &str| env.get(name).map(String::as_str).unwrap_or("");
        let local_url = [
            "BT_LOCAL_URL",
            "LOCAL_LLM_URL",
            "LOCAL_URL",
            "VLLM_URL",
            "OLLAMA_URL",
        ]
        .iter()
        .map(|name| get(name))
        .find(|value| !value.is_empty())
        .unwrap_or(DEFAULT_LOCAL_URL);
        let primary_name = python_lower(
            env.get("LLM_PROVIDER")
                .map(String::as_str)
                .unwrap_or("local"),
        );
        let primary_model = env
            .get("LLM_MODEL")
            .map(String::as_str)
            .unwrap_or("gemma4-12b");
        let primary = provider_from_config(
            RoleInput {
                name: &primary_name,
                model: primary_model,
                api_key: get("LLM_API_KEY"),
                custom_endpoint: get("LLM_CUSTOM_ENDPOINT"),
                custom_api_key: get("LLM_CUSTOM_API_KEY"),
            },
            local_url,
        )?;
        let fallback_name = python_lower(get("LLM_FALLBACK_PROVIDER"));
        let mut startup_warnings = Vec::new();
        let fallback = if fallback_name.is_empty() {
            None
        } else {
            let model = match get("LLM_FALLBACK_MODEL") {
                "" => {
                    startup_warnings.push(format!(
                        "LLM_FALLBACK_MODEL not set; reusing primary model '{primary_model}' for \
                         fallback provider '{fallback_name}' (this may be invalid for that provider)."
                    ));
                    primary_model
                }
                model => model,
            };
            let fallback = provider_from_config(
                RoleInput {
                    name: &fallback_name,
                    model,
                    api_key: get("LLM_FALLBACK_API_KEY"),
                    custom_endpoint: get("LLM_FALLBACK_CUSTOM_ENDPOINT"),
                    custom_api_key: get("LLM_FALLBACK_CUSTOM_API_KEY"),
                },
                local_url,
            )?;
            if fallback.cache_identity() == primary.cache_identity() {
                return Err(ProviderConfigError::Duplicate.into());
            }
            Some(fallback)
        };
        let local_allowed_ipv6 = parse_local_ipv6(get("BT_LOCAL_ALLOWED_IPV6"))?;
        Ok(Self {
            primary,
            fallback,
            local_allowed_ipv6,
            startup_warnings,
        })
    }
    pub fn eligible(&self, allow_cloud_fallback: bool) -> Vec<&Provider> {
        let mut providers = vec![&self.primary];
        if let Some(fallback) = &self.fallback
            && (fallback.spec.local || allow_cloud_fallback)
        {
            providers.push(fallback);
        }
        providers
    }
    pub fn model_for(&self, namespace: &str) -> &str {
        if namespace == self.primary.cache_identity() {
            return &self.primary.model;
        }
        if let Some(f) = &self.fallback
            && namespace == f.cache_identity()
        {
            return &f.model;
        }
        // Legacy plain namespace: distinct providers resolve; an ambiguous
        // shared namespace defaults to the primary (legacy callers only).
        if namespace == self.primary.spec.cache_namespace {
            return &self.primary.model;
        }
        match &self.fallback {
            Some(f) if f.spec.cache_namespace == namespace => &f.model,
            _ => &self.primary.model,
        }
    }
    /// Plain provider namespace for a cache identity (public attribution).
    /// Unknown values pass through unchanged.
    pub fn public_name(&self, identity: &str) -> String {
        let primary_identity = self.primary.cache_identity();
        if identity == primary_identity {
            return self.primary.spec.cache_namespace.clone();
        }
        if let Some(f) = &self.fallback {
            let fallback_identity = f.cache_identity();
            if identity == fallback_identity {
                return f.spec.cache_namespace.clone();
            }
        }
        identity.to_owned()
    }
}

/// Reference body serialization: `requests` uses `json.dumps` defaults.
fn request_body(payload: &Value) -> Vec<u8> {
    python_json_value(payload, JsonProfile::DefaultAscii)
        .expect("provider payload contains no floats except the fixed temperature")
        .into_bytes()
}

/// Header values exactly as the reference HTTP stack would accept them,
/// split by the two stages that judge them.
#[derive(Debug, PartialEq, Eq)]
pub enum HeaderProblem {
    /// `requests` `prepare_headers` (`check_header_validity`):
    /// `InvalidHeader`, a definitive `RequestException`.
    Invalid,
    /// http.client `putheader` latin-1 encode failure
    /// (`UnicodeEncodeError`, a fallback-eligible `ValueError`).
    Encoding,
}

/// `requests` `_VALID_HEADER_VALUE_RE_STR` (`^\S[^\r\n]*\Z|^\Z`): the
/// value is empty, or its first character is not Unicode whitespace
/// and it contains no CR or LF. Other controls (NUL, VT, FF, DEL, ...)
/// pass this stage and are sent raw by the reference stack.
pub fn header_value_check(value: &str) -> Result<(), HeaderProblem> {
    if value.chars().next().is_some_and(python_whitespace)
        || value.bytes().any(|b| matches!(b, b'\r' | b'\n'))
    {
        return Err(HeaderProblem::Invalid);
    }
    Ok(())
}

/// http.client `putheader` encoding: a `str` value is encoded latin-1
/// strict, one byte per codepoint; any wider character fails.
pub fn header_value_latin1(value: &str) -> Result<Vec<u8>, HeaderProblem> {
    let mut bytes = Vec::with_capacity(value.len());
    for c in value.chars() {
        let cp = c as u32;
        if cp > 0xFF {
            return Err(HeaderProblem::Encoding);
        }
        bytes.push(cp as u8);
    }
    Ok(bytes)
}

pub struct WireRequest {
    pub headers: Vec<(&'static str, String)>,
    pub body: Vec<u8>,
}

/// Completion request (non-streaming response handling, `stream=True` transport).
pub fn completion_request(
    p: &Provider,
    user: &str,
    system: &str,
    max_tokens: u64,
    stream: bool,
) -> WireRequest {
    let mut headers = vec![("content-type", "application/json".to_owned())];
    let mut payload = Map::new();
    match p.spec.protocol {
        Protocol::OpenAi => {
            if !p.api_key.is_empty() {
                headers.push(("authorization", format!("Bearer {}", p.api_key)));
            }
            payload.insert("model".into(), json!(p.model));
            payload.insert("max_tokens".into(), json!(max_tokens));
            if stream {
                payload.insert("stream".into(), json!(true));
            }
            payload.insert(
                "messages".into(),
                json!([{"role": "system", "content": system}, {"role": "user", "content": user}]),
            );
            if p.name() != "gemini" {
                payload.insert("temperature".into(), Value::String(TEMPERATURE.into()));
            }
        }
        Protocol::Anthropic => {
            if p.spec.url.contains("minimax") {
                headers.push(("authorization", format!("Bearer {}", p.api_key)));
            } else {
                headers.push(("x-api-key", p.api_key.clone()));
                headers.push(("anthropic-version", "2023-06-01".into()));
            }
            payload.insert("model".into(), json!(p.model));
            payload.insert("max_tokens".into(), json!(max_tokens));
            payload.insert("temperature".into(), Value::String(TEMPERATURE.into()));
            payload.insert("system".into(), json!(system));
            payload.insert(
                "messages".into(),
                json!([{"role": "user", "content": user}]),
            );
        }
    }
    let body = request_body(&Value::Object(payload));
    WireRequest {
        headers,
        body: body_with_temperature(body),
    }
}

/// The only float in any payload is the fixed 0.3 temperature. A sentinel
/// string keeps the integer-only Python JSON writer exact, then is replaced.
const TEMPERATURE: &str = "\u{0}bth-temperature\u{0}";
fn body_with_temperature(body: Vec<u8>) -> Vec<u8> {
    let text = String::from_utf8(body).expect("JSON writer emits UTF-8");
    text.replace("\"\\u0000bth-temperature\\u0000\"", "0.3")
        .into_bytes()
}

/// Provider response/validation failure classes (reference ValueError family).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ResponseError {
    Invalid,
    Incomplete,
    TooLarge,
}

/// Python truthiness for JSON values.
pub fn py_truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().is_some_and(|f| f != 0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

fn strip_leading_reasoning(text: &str) -> Result<&str, ResponseError> {
    let body = text.trim_start_matches(python_whitespace);
    let Some(after) = body.strip_prefix(THINK_OPEN) else {
        return Ok(text);
    };
    match after.find(THINK_CLOSE) {
        Some(end) => Ok(&after[end + THINK_CLOSE.len()..]),
        None => Err(ResponseError::Invalid),
    }
}

/// `_validate_provider_text`.
pub fn validate_provider_text(
    value: Option<&Value>,
    user: &str,
    cap: usize,
) -> Result<String, ResponseError> {
    let Some(Value::String(text)) = value else {
        return Err(ResponseError::Invalid);
    };
    let text = if user.contains(THINK_OPEN) {
        text.as_str()
    } else {
        strip_leading_reasoning(text)?
    };
    let translated = python_strip(text);
    if translated.is_empty() {
        return Err(ResponseError::Invalid);
    }
    if translated.len() > cap {
        return Err(ResponseError::TooLarge);
    }
    Ok(translated.to_owned())
}

/// Parse a decoded provider body for the protocol.
pub fn parse_completion(
    protocol: Protocol,
    body: &Value,
    user: &str,
    cap: usize,
) -> Result<String, ResponseError> {
    match protocol {
        Protocol::OpenAi => {
            let choice = body
                .get("choices")
                .and_then(Value::as_array)
                .and_then(|c| c.first())
                .and_then(Value::as_object)
                .ok_or(ResponseError::Invalid)?;
            if choice.get("finish_reason").and_then(Value::as_str) != Some("stop") {
                return Err(ResponseError::Incomplete);
            }
            let message = choice
                .get("message")
                .and_then(Value::as_object)
                .ok_or(ResponseError::Invalid)?;
            let content = message
                .get("content")
                .cloned()
                .unwrap_or(Value::String(String::new()));
            validate_provider_text(Some(&content), user, cap)
        }
        Protocol::Anthropic => {
            let object = body.as_object().ok_or(ResponseError::Incomplete)?;
            if !matches!(
                object.get("stop_reason").and_then(Value::as_str),
                Some("end_turn" | "stop_sequence")
            ) {
                return Err(ResponseError::Incomplete);
            }
            let mut translated = String::new();
            match object.get("content") {
                // Missing content is the reference default empty list.
                None => {}
                Some(Value::Array(blocks)) => {
                    for block in blocks {
                        let Some(block) = block.as_object() else {
                            continue;
                        };
                        if block.get("type").and_then(Value::as_str) != Some("text") {
                            continue;
                        }
                        match block.get("text") {
                            None => {}
                            Some(Value::String(text)) => translated.push_str(text),
                            Some(_) => return Err(ResponseError::Invalid),
                        }
                    }
                }
                // Strings/objects iterate to no text blocks; other values raise TypeError.
                Some(Value::String(_) | Value::Object(_)) => {}
                Some(_) => return Err(ResponseError::Invalid),
            }
            validate_provider_text(Some(&Value::String(translated)), user, cap)
        }
    }
}

/// One parsed OpenAI-compatible SSE `data:` payload.
#[derive(Debug, PartialEq, Eq)]
pub enum StreamEvent {
    Skip,
    Done,
    Delta {
        text: Option<String>,
        finished: bool,
    },
}

/// `_call_provider_stream` event validation; `finished` is the prior state.
pub fn parse_stream_line(line: &[u8], finished: bool) -> Result<StreamEvent, ResponseError> {
    let Some(rest) = line.strip_prefix(b"data:") else {
        return Ok(StreamEvent::Skip);
    };
    let data = rest.trim_ascii();
    if data == b"[DONE]" {
        return if finished {
            Ok(StreamEvent::Done)
        } else {
            Err(ResponseError::Incomplete)
        };
    }
    let data = data.strip_prefix(b"\xef\xbb\xbf").unwrap_or(data);
    let event: Value = serde_json::from_slice(data).map_err(|_| ResponseError::Invalid)?;
    let Some(object) = event.as_object() else {
        return Err(ResponseError::Invalid);
    };
    if object.get("error").is_some_and(py_truthy) {
        return Err(ResponseError::Invalid);
    }
    let choices = object.get("choices").ok_or(ResponseError::Invalid)?;
    if choices.as_array().is_some_and(Vec::is_empty) {
        return Ok(StreamEvent::Skip);
    }
    let choice = choices
        .as_array()
        .and_then(|c| c.first())
        .and_then(Value::as_object)
        .ok_or(ResponseError::Invalid)?;
    let reason = choice.get("finish_reason").unwrap_or(&Value::Null);
    let stop = reason.as_str() == Some("stop");
    if finished || !(reason.is_null() || stop) {
        return Err(ResponseError::Incomplete);
    }
    let delta = if stop {
        match choice.get("delta") {
            None | Some(Value::Null) => {
                return Ok(StreamEvent::Delta {
                    text: None,
                    finished: true,
                });
            }
            Some(delta) => delta,
        }
    } else {
        choice.get("delta").ok_or(ResponseError::Invalid)?
    };
    let delta = delta.as_object().ok_or(ResponseError::Invalid)?;
    let text = match delta.get("content") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => Some(s.clone()),
        Some(_) => return Err(ResponseError::Invalid),
    };
    Ok(StreamEvent::Delta {
        text: text.filter(|s| !s.is_empty()),
        finished: stop,
    })
}

/// `_skip_leading_reasoning` as an incremental state machine.
pub struct ReasoningFilter {
    held: String,
    held_bytes: usize,
    phase: Phase,
    cap: usize,
}
#[derive(PartialEq, Eq)]
enum Phase {
    Start,
    Reasoning,
    Gap,
    Text,
}
impl ReasoningFilter {
    pub fn new(cap: usize) -> Self {
        Self {
            held: String::new(),
            held_bytes: 0,
            phase: Phase::Start,
            cap,
        }
    }
    pub fn push(&mut self, delta: String) -> Result<Option<String>, ResponseError> {
        if self.phase == Phase::Text {
            return Ok(Some(delta));
        }
        self.held_bytes += delta.len();
        if self.held_bytes > self.cap {
            return Err(ResponseError::TooLarge);
        }
        self.held.push_str(&delta);
        if self.phase == Phase::Start {
            self.held = self.held.trim_start_matches(python_whitespace).to_owned();
            if self.held.chars().count() < THINK_OPEN.len()
                && THINK_OPEN.starts_with(self.held.as_str())
            {
                return Ok(None);
            }
            if !self.held.starts_with(THINK_OPEN) {
                self.phase = Phase::Text;
                return Ok(Some(std::mem::take(&mut self.held)));
            }
            self.held = self.held[THINK_OPEN.len()..].to_owned();
            self.phase = Phase::Reasoning;
        }
        if self.phase == Phase::Reasoning {
            match self.held.find(THINK_CLOSE) {
                None => {
                    let keep = THINK_CLOSE.len() - 1;
                    let chars: Vec<char> = self.held.chars().collect();
                    let start = chars.len().saturating_sub(keep);
                    self.held = chars[start..].iter().collect();
                    return Ok(None);
                }
                Some(end) => {
                    self.held = self.held[end + THINK_CLOSE.len()..].to_owned();
                    self.phase = Phase::Gap;
                }
            }
        }
        self.held = self.held.trim_start_matches(python_whitespace).to_owned();
        if !self.held.is_empty() {
            self.phase = Phase::Text;
            return Ok(Some(std::mem::take(&mut self.held)));
        }
        Ok(None)
    }
    pub fn finish(&mut self) -> Result<Option<String>, ResponseError> {
        match self.phase {
            Phase::Reasoning => Err(ResponseError::Invalid),
            Phase::Start if !self.held.is_empty() => Ok(Some(std::mem::take(&mut self.held))),
            _ => Ok(None),
        }
    }
}

/// Sanitized delta-seconds Retry-After, capped at 30.
pub fn retry_after_seconds(raw: Option<&str>) -> Option<u64> {
    let value = python_strip(raw?);
    if value.is_empty() || value.len() > 6 || !value.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let seconds: u64 = value.parse().ok()?;
    (seconds > 0).then(|| seconds.min(30))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Oracle: live `requests` pipeline (reference deadline adapter,
    /// loopback listener) sweep over header-value bytes 0x00-0xFF in
    /// leading/middle/trailing positions plus selected non-Latin-1
    /// chars. `prepare_headers` rejects only a leading-whitespace or
    /// CR/LF-bearing value (`InvalidHeader`); every other Latin-1
    /// value reaches the wire byte-for-byte (one byte per codepoint);
    /// a non-Latin-1 char fails the later `putheader` latin-1 encode
    /// (`Encoding`) unless the value already failed `prepare_headers`.
    #[test]
    fn header_value_sweep_matches_live_oracle() {
        const LEAD_INVALID: &[u32] = &[
            0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x85, 0xA0,
        ];
        for i in 0u32..=0xFF {
            let ch = char::from_u32(i).unwrap();
            for (lead, value) in [
                (false, format!("a{ch}b")),
                (true, format!("{ch}ab")),
                (false, format!("ab{ch}")),
            ] {
                let oracle_invalid = LEAD_INVALID.contains(&i) && lead || matches!(i, 0x0A | 0x0D);
                let expected = if oracle_invalid {
                    Err(HeaderProblem::Invalid)
                } else {
                    Ok(())
                };
                assert_eq!(header_value_check(&value), expected, "U+{i:04X} {value:?}");
                if expected.is_ok() {
                    // The `putheader` encode is one byte per codepoint;
                    // the transport separately refuses C0/DEL bytes
                    // hyper cannot represent (documented divergence).
                    let wire: Vec<u8> = value.chars().map(|c| c as u32 as u8).collect();
                    assert_eq!(header_value_latin1(&value), Ok(wire), "U+{i:04X} wire");
                }
            }
        }
        // Non-Latin-1: validity passes (except a leading Unicode
        // whitespace char, rejected by `prepare_headers`); the
        // `putheader` encode fails everywhere else.
        for cp in [
            0x100u32, 0x17F, 0x1C0, 0x300, 0x391, 0x5D0, 0x627, 0x901, 0x2603, 0x20AC, 0xFFFD,
            0x1F600, 0x200B, 0xFEFF, 0x180E,
        ] {
            let ch = char::from_u32(cp).unwrap();
            for value in [format!("a{ch}b"), format!("{ch}ab"), format!("ab{ch}")] {
                assert_eq!(header_value_check(&value), Ok(()), "U+{cp:04X} {value:?}");
                assert_eq!(
                    header_value_latin1(&value),
                    Err(HeaderProblem::Encoding),
                    "U+{cp:04X} {value:?}"
                );
            }
        }
        for cp in [0x2028u32, 0x2029] {
            let ch = char::from_u32(cp).unwrap();
            assert_eq!(
                header_value_check(&format!("{ch}ab")),
                Err(HeaderProblem::Invalid),
                "U+{cp:04X} lead"
            );
            for value in [format!("a{ch}b"), format!("ab{ch}")] {
                assert_eq!(header_value_check(&value), Ok(()), "U+{cp:04X} {value:?}");
                assert_eq!(
                    header_value_latin1(&value),
                    Err(HeaderProblem::Encoding),
                    "U+{cp:04X} {value:?}"
                );
            }
        }
        // Empty value is valid; a lone tab is leading whitespace.
        assert_eq!(header_value_check(""), Ok(()));
        assert_eq!(header_value_latin1(""), Ok(Vec::new()));
        assert_eq!(header_value_check("\t"), Err(HeaderProblem::Invalid));
        assert_eq!(header_value_check(" Bearer"), Err(HeaderProblem::Invalid));
    }

    fn env(pairs: &[(&str, &str)]) -> Environment {
        pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect()
    }

    #[test]
    fn url_value_errors_keep_the_reference_messages() {
        // Observed from the frozen reference `_provider_spec('local')` and
        // `_validate_custom_endpoint` (Python 3.11.15).
        let local = |url: &str| {
            exact_endpoint(url, &["http", "https"])
                .map(|_| ())
                .map_err(|invalid| {
                    ConfigError::from(if invalid {
                        ProviderConfigError::LocalUrlInvalid
                    } else {
                        ProviderConfigError::LocalUrl
                    })
                    .0
                })
        };
        for (url, message) in [
            (
                "http://h:1:2/v1/chat/completions",
                "BT_LOCAL_URL must be one valid URL",
            ),
            (
                "http://h:70000/v1/chat/completions",
                "BT_LOCAL_URL must be one valid URL",
            ),
            (
                "http://[127.0.0.1]/v1/chat/completions",
                "BT_LOCAL_URL must be one valid URL",
            ),
            (
                "http://h:0/v1/chat/completions",
                "BT_LOCAL_URL must target exact /v1/chat/completions",
            ),
            (
                "http://h/v1/x",
                "BT_LOCAL_URL must target exact /v1/chat/completions",
            ),
        ] {
            assert_eq!(local(url), Err(message), "{url}");
        }
        for (url, message) in [
            (
                " https://h/v1/chat/completions",
                "LLM custom endpoint must be one clean URL",
            ),
            (
                "https://h:1:2/v1/chat/completions",
                "LLM custom endpoint must be one valid URL",
            ),
            (
                "https://[]/v1/chat/completions",
                "LLM custom endpoint must be one valid URL",
            ),
            (
                "https://h/v1/x",
                "LLM custom endpoint must be public HTTPS with exact /v1/chat/completions path",
            ),
        ] {
            let error = custom_endpoint_shape(url)
                .map(|_| ())
                .map_err(|e| ConfigError::from(e).0);
            assert_eq!(error, Err(message), "{url}");
        }
    }

    #[test]
    fn urlsplit_and_exact_endpoint_rules() {
        assert!(
            exact_endpoint(
                "http://127.0.0.1:1234/v1/chat/completions",
                &["http", "https"]
            )
            .is_ok()
        );
        assert!(
            exact_endpoint("HTTP://LOCALHOST/v1/chat/completions", &["http"]).is_ok_and(|e| {
                e.host == "localhost" && e.url == "HTTP://LOCALHOST/v1/chat/completions"
            })
        );
        for bad in [
            "http://127.0.0.1:1234/v1/chat/completions/",
            "http://u:p@127.0.0.1/v1/chat/completions",
            "http://127.0.0.1/v1/chat/completions?x=1",
            "http://127.0.0.1/v1/chat/completions#f",
            "http://127.0.0.1:0/v1/chat/completions",
            "http://127.0.0.1:70000/v1/chat/completions",
            "http://127.0.0.1:x/v1/chat/completions",
            "ftp://127.0.0.1/v1/chat/completions",
            "http:///v1/chat/completions",
            "http://[::1/v1/chat/completions",
            "http://h:1:2/v1/chat/completions",
            "http://h::1/v1/chat/completions",
            "http://h:8080:/v1/chat/completions",
            "http://[::1]x/v1/chat/completions",
            "http://a[::1]/v1/chat/completions",
            "http://[]/v1/chat/completions",
            "http://[127.0.0.1]/v1/chat/completions",
            "http://[::1]@h/v1/chat/completions",
        ] {
            assert!(exact_endpoint(bad, &["http", "https"]).is_err(), "{bad}");
        }
        // An empty query/fragment marker is not a query in urlsplit.
        assert!(exact_endpoint("http://h/v1/chat/completions?", &["http"]).is_ok());
        assert_eq!(
            exact_endpoint("http://[::1]:8080/v1/chat/completions", &["http"])
                .unwrap()
                .authority,
            "[::1]:8080"
        );
    }

    #[test]
    fn urlsplit_preprocessing_matches_python_3_11_15() {
        // Leading C0 controls strip and tab/CR/LF removal happen inside
        // urlsplit; an NFKC-dangerous netloc raises like `_checknetloc`.
        for url in [
            "\u{0}http://127.0.0.1/v1/chat/completions",
            "\tHTTP://LOCALHOST/v1/chat/completions\t",
            "http://127.0.0.1/v1/chat/com\tpletions",
            "http://[v1.x]/v1/chat/completions",
        ] {
            assert!(exact_endpoint(url, &["http", "https"]).is_ok(), "{url:?}");
        }
        assert_eq!(
            exact_endpoint("http://\u{2100}ost.example/v1/chat/completions", &["http"]),
            Err(true)
        );
        // `.hostname` folds case only before the `%` zone separator: the
        // uppercase zone survives verbatim (recorded from Python 3.11.15
        // `urlsplit('HTTPS://[fe80::1%ETH0]:65535/x')`: hostname
        // 'fe80::1%ETH0', port 65535).
        let zoned = exact_endpoint(
            "HTTPS://[fe80::1%ETH0]:65535/v1/chat/completions",
            &["http", "https"],
        )
        .unwrap();
        assert_eq!(zoned.host, "fe80::1%ETH0");
        assert_eq!(zoned.port, 65535);
        assert_eq!(zoned.authority, "[fe80::1%ETH0]:65535");
        assert_eq!(
            exact_endpoint("http://[1::2::3]/v1/chat/completions", &["http"]),
            Err(true)
        );
    }

    #[test]
    fn global_address_tables_match_python_3_11_15() {
        for (address, global) in [
            ("8.8.8.8", true),
            ("100.64.0.1", false),
            ("192.0.0.9", true),
            ("192.0.0.1", false),
            ("224.0.0.1", true),
            ("10.1.2.3", false),
            ("::ffff:10.0.0.1", false),
            ("::ffff:8.8.8.8", true),
            ("2001:db8::1", false),
            ("2001:4860:4860::8888", true),
            ("fe80::1", false),
            ("2001:20::1", true),
        ] {
            assert_eq!(
                python_is_global(address.parse().unwrap()),
                global,
                "{address}"
            );
        }
    }

    /// One address just inside and just outside every network in both
    /// `python_is_global` tables, plus IPv4-mapped, IPv4-compatible and
    /// NAT64 embeddings. Expected values were printed from the reference
    /// interpreter's `ipaddress` (Python 3.11.15, ddcaa33):
    /// deleting any single observable table row flips at least one row here.
    #[test]
    fn global_address_table_boundaries_match_python_ipaddress() {
        for (address, global) in [
            ("0.0.0.0", false),
            ("0.255.255.255", false),
            ("1.0.0.0", true),
            ("10.0.0.0", false),
            ("10.255.255.255", false),
            ("9.255.255.255", true),
            ("11.0.0.0", true),
            ("127.0.0.0", false),
            ("127.255.255.255", false),
            ("126.255.255.255", true),
            ("128.0.0.0", true),
            ("169.254.0.0", false),
            ("169.254.255.255", false),
            ("169.253.255.255", true),
            ("169.255.0.0", true),
            ("172.16.0.0", false),
            ("172.31.255.255", false),
            ("172.15.255.255", true),
            ("172.32.0.0", true),
            ("192.0.0.0", false),
            ("192.0.0.255", false),
            ("191.255.255.255", true),
            ("192.0.1.0", true),
            ("192.0.0.170", false),
            ("192.0.0.171", false),
            ("192.0.2.0", false),
            ("192.0.2.255", false),
            ("192.0.1.255", true),
            ("192.0.3.0", true),
            ("192.168.0.0", false),
            ("192.168.255.255", false),
            ("192.167.255.255", true),
            ("192.169.0.0", true),
            ("198.18.0.0", false),
            ("198.19.255.255", false),
            ("198.17.255.255", true),
            ("198.20.0.0", true),
            ("198.51.100.0", false),
            ("198.51.100.255", false),
            ("198.51.99.255", true),
            ("198.51.101.0", true),
            ("203.0.113.0", false),
            ("203.0.113.255", false),
            ("203.0.112.255", true),
            ("203.0.114.0", true),
            ("240.0.0.0", false),
            ("255.255.255.255", false),
            ("239.255.255.255", true),
            ("255.255.255.254", false),
            ("100.64.0.0", false),
            ("100.127.255.255", false),
            ("100.63.255.255", true),
            ("100.128.0.0", true),
            ("192.0.0.9", true),
            ("192.0.0.8", false),
            ("192.0.0.10", true),
            ("192.0.0.11", false),
            ("224.0.0.1", true),
            ("223.255.255.255", true),
            ("::1", false),
            ("::", false),
            ("::2", true),
            ("::ffff:0.0.0.0", false),
            ("::ffff:255.255.255.255", false),
            ("::fffe:ffff:ffff", true),
            ("::1:0:0:0", true),
            ("64:ff9b:1::", false),
            ("64:ff9b:1:ffff:ffff:ffff:ffff:ffff", false),
            ("64:ff9b:0:ffff:ffff:ffff:ffff:ffff", true),
            ("64:ff9b:2::", true),
            ("100::", false),
            ("100::ffff:ffff:ffff:ffff", false),
            ("ff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", true),
            ("100:0:0:1::", true),
            ("2001::", false),
            ("2001:1ff:ffff:ffff:ffff:ffff:ffff:ffff", false),
            ("2000:ffff:ffff:ffff:ffff:ffff:ffff:ffff", true),
            ("2001:200::", true),
            ("2001:db8::", false),
            ("2001:db8:ffff:ffff:ffff:ffff:ffff:ffff", false),
            ("2001:db7:ffff:ffff:ffff:ffff:ffff:ffff", true),
            ("2001:db9::", true),
            ("2002::", false),
            ("2002:ffff:ffff:ffff:ffff:ffff:ffff:ffff", false),
            ("2001:ffff:ffff:ffff:ffff:ffff:ffff:ffff", true),
            ("2003::", true),
            ("3fff::", false),
            ("3fff:fff:ffff:ffff:ffff:ffff:ffff:ffff", false),
            ("3ffe:ffff:ffff:ffff:ffff:ffff:ffff:ffff", true),
            ("3fff:1000::", true),
            ("fc00::", false),
            ("fdff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", false),
            ("fbff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", true),
            ("fe00::", true),
            ("fe80::", false),
            ("febf:ffff:ffff:ffff:ffff:ffff:ffff:ffff", false),
            ("fe7f:ffff:ffff:ffff:ffff:ffff:ffff:ffff", true),
            ("fec0::", true),
            ("2001:1::1", true),
            ("2001:1::", false),
            ("2001:1::2", true),
            ("2001:1::3", false),
            ("2001:3::", true),
            ("2001:3:ffff:ffff:ffff:ffff:ffff:ffff", true),
            ("2001:2:ffff:ffff:ffff:ffff:ffff:ffff", false),
            ("2001:4::", false),
            ("2001:4:112::", true),
            ("2001:4:112:ffff:ffff:ffff:ffff:ffff", true),
            ("2001:4:111:ffff:ffff:ffff:ffff:ffff", false),
            ("2001:4:113::", false),
            ("2001:20::", true),
            ("2001:2f:ffff:ffff:ffff:ffff:ffff:ffff", true),
            ("2001:1f:ffff:ffff:ffff:ffff:ffff:ffff", false),
            ("2001:30::", true),
            ("2001:3f:ffff:ffff:ffff:ffff:ffff:ffff", true),
            ("2001:40::", false),
            ("::ffff:10.0.0.1", false),
            ("::ffff:8.8.8.8", true),
            ("::ffff:100.64.0.1", false),
            ("::8.8.8.8", true),
            ("::10.0.0.1", true),
            ("64:ff9b::8.8.8.8", true),
            ("64:ff9b::10.0.0.1", true),
            ("64:ff9b::0.0.0.0", true),
            ("64:ff9b:1::8.8.8.8", false),
            ("64:ff9b:1::10.0.0.1", false),
            ("64:ff9b:2::1", true),
            ("2002:808:808::1", false),
            ("2002:a00:1::1", false),
            ("2001:4860:4860::8888", true),
            ("8.8.4.4", true),
            ("100.128.0.1", true),
            ("172.32.0.1", true),
            ("198.20.0.1", true),
            ("169.253.0.1", true),
            ("169.255.0.1", true),
            ("192.0.1.1", true),
            ("192.0.3.1", true),
            ("198.51.101.1", true),
            ("203.0.114.1", true),
            ("240.0.0.1", false),
            ("fc00::1", false),
            ("fdff::1", false),
            ("fe7f:ffff::1", true),
            ("fec0::1", true),
            ("3ffe:ffff::1", true),
            ("4000::1", true),
            ("100::1", false),
            ("100:0:1::1", true),
            ("2001:db9::1", true),
            ("2001:2::1", false),
            ("2001:3:ffff:ffff::1", true),
            ("2001:4:113::1", false),
            ("2001:4:112:1::1", true),
            ("2001:20::1", true),
            ("2001:2f:ffff::1", true),
            ("2001:21::1", true),
            ("2001:30::1", true),
            ("2001:3f:ffff::1", true),
            ("2001:31::1", true),
            ("64:ff9b:0:ffff::1", true),
            ("64:ff9b:1:ffff:ffff::1", false),
        ] {
            assert_eq!(
                python_is_global(address.parse().unwrap()),
                global,
                "{address}"
            );
        }
    }

    /// `literal_host` is `ipaddress.ip_address(hostname)`: scoped IPv6
    /// literals (both `%eth0` and the URL `%25eth0` spelling, whose scope
    /// id is literally `25eth0`) are literals; scoped IPv4 and leading-zero
    /// IPv4 are not.
    #[test]
    fn literal_host_recognises_scoped_literals() {
        let host = |h: &str| Endpoint::new(Scheme::Https, h, None, "/v1/chat/completions");
        assert_eq!(
            literal_host(&host("2001:4860:4860::8888%25eth0")),
            "2001:4860:4860::8888".parse().ok()
        );
        assert_eq!(literal_host(&host("fe80::1%eth0")), "fe80::1".parse().ok());
        assert_eq!(literal_host(&host("1.2.3.4%eth0")), None);
        assert_eq!(literal_host(&host("01.2.3.4")), None);
        assert_eq!(literal_host(&host("256.1.1.1")), None);
        assert_eq!(literal_host(&host("example.com")), None);
        assert_eq!(
            literal_host(&host("::ffff:1.2.3.4")),
            "::ffff:1.2.3.4".parse().ok()
        );
    }

    #[test]
    fn role_validation_matches_reference_rules() {
        let parse =
            |pairs: &[(&str, &str)]| Providers::parse(&env(pairs)).map_err(|e| e.to_string());
        let default = parse(&[]).unwrap();
        assert_eq!(default.primary.spec.url, DEFAULT_LOCAL_URL);
        assert_eq!(default.primary.model, "gemma4-12b");
        assert!(default.fallback.is_none());
        // Blank aliases fall through; BT_LOCAL_URL wins.
        let aliased = parse(&[
            ("BT_LOCAL_URL", ""),
            ("VLLM_URL", "http://v:1/v1/chat/completions"),
            ("OLLAMA_URL", "http://o:1/v1/chat/completions"),
        ])
        .unwrap();
        assert_eq!(aliased.primary.spec.url, "http://v:1/v1/chat/completions");
        assert!(parse(&[("LLM_PROVIDER", "LOCAL")]).is_ok());
        assert!(
            parse(&[("LLM_API_KEY", "k")])
                .unwrap_err()
                .contains("forbids")
        );
        assert!(
            parse(&[("LLM_PROVIDER", "openai")])
                .unwrap_err()
                .contains("requires an API key")
        );
        assert!(parse(&[("LLM_MODEL", " m")]).is_err());
        assert!(parse(&[("LLM_CUSTOM_ENDPOINT", "https://x/v1/chat/completions")]).is_err());
        let custom = parse(&[
            ("LLM_PROVIDER", "openai-compatible"),
            ("LLM_CUSTOM_API_KEY", " k "),
            (
                "LLM_CUSTOM_ENDPOINT",
                "https://api.example.test/v1/chat/completions",
            ),
        ])
        .unwrap();
        assert_eq!(
            custom.primary.spec.cache_namespace,
            format!(
                "openai-compatible:{}",
                &sha256_hex(b"https://api.example.test/v1/chat/completions")[..20]
            )
        );
        assert!(
            parse(&[
                ("LLM_PROVIDER", "openai-compatible"),
                ("LLM_CUSTOM_API_KEY", "k"),
                (
                    "LLM_CUSTOM_ENDPOINT",
                    "http://api.example.test/v1/chat/completions"
                )
            ])
            .is_err()
        );
        assert!(
            parse(&[("LLM_FALLBACK_PROVIDER", "local")])
                .unwrap_err()
                .contains("distinct")
        );
        let both = parse(&[
            ("LLM_FALLBACK_PROVIDER", "openai"),
            ("LLM_FALLBACK_API_KEY", "k"),
        ])
        .unwrap();
        assert_eq!(both.fallback.as_ref().unwrap().model, "gemma4-12b");
        assert_eq!(
            both.startup_warnings,
            vec![
                "LLM_FALLBACK_MODEL not set; reusing primary model 'gemma4-12b' for fallback \
                 provider 'openai' (this may be invalid for that provider)."
                    .to_owned()
            ]
        );
        assert!(default.startup_warnings.is_empty());
        assert_eq!(both.eligible(false).len(), 1);
        assert_eq!(both.eligible(true).len(), 2);
        assert!(parse(&[("LLM_PROVIDER", "unknown")]).is_err());
    }

    #[test]
    fn reasoning_filter_matches_reference_stream_rules() {
        let run = |deltas: &[&str]| {
            let mut filter = ReasoningFilter::new(1 << 20);
            let mut out = Vec::new();
            for d in deltas {
                if let Some(x) = filter.push((*d).to_owned())? {
                    out.push(x);
                }
            }
            if let Some(x) = filter.finish()? {
                out.push(x);
            }
            Ok::<_, ResponseError>(out)
        };
        assert_eq!(
            run(&[" <th", "ink>plan</th", "ink>\n Hola", " mundo"]).unwrap(),
            vec!["Hola", " mundo"]
        );
        assert_eq!(run(&["Ho", "la"]).unwrap(), vec!["Ho", "la"]);
        assert_eq!(run(&["<thi"]).unwrap(), vec!["<thi"]);
        assert_eq!(run(&["<think>never"]), Err(ResponseError::Invalid));
        assert_eq!(run(&["  "]).unwrap(), Vec::<String>::new());
    }

    #[test]
    fn stream_lines_and_retry_after_follow_reference_validation() {
        assert_eq!(
            parse_stream_line(b": comment", false),
            Ok(StreamEvent::Skip)
        );
        assert_eq!(
            parse_stream_line(b"data: [DONE]", false),
            Err(ResponseError::Incomplete)
        );
        assert_eq!(
            parse_stream_line(b"data:{\"choices\":[]}", false),
            Ok(StreamEvent::Skip)
        );
        assert_eq!(
            parse_stream_line(
                br#"data: {"choices":[{"delta":{"content":"x"},"finish_reason":null}]}"#,
                false
            ),
            Ok(StreamEvent::Delta {
                text: Some("x".into()),
                finished: false
            })
        );
        assert_eq!(
            parse_stream_line(br#"data: {"choices":[{"finish_reason":"stop"}]}"#, false),
            Ok(StreamEvent::Delta {
                text: None,
                finished: true
            })
        );
        assert_eq!(
            parse_stream_line(br#"data: {"choices":[{"finish_reason":null}]}"#, false),
            Err(ResponseError::Invalid)
        );
        assert_eq!(
            parse_stream_line(
                br#"data: {"choices":[{"delta":{},"finish_reason":"length"}]}"#,
                false
            ),
            Err(ResponseError::Incomplete)
        );
        assert_eq!(
            parse_stream_line(br#"data: {"error":{"m":1},"choices":[]}"#, false),
            Err(ResponseError::Invalid)
        );
        assert_eq!(
            parse_stream_line(br#"data: {"error":0,"choices":[]}"#, false),
            Ok(StreamEvent::Skip)
        );
        assert_eq!(retry_after_seconds(Some(" 45 ")), Some(30));
        assert_eq!(retry_after_seconds(Some("3")), Some(3));
        for bad in ["0", "1234567", "3, 4", "-1", "1.5", ""] {
            assert_eq!(retry_after_seconds(Some(bad)), None, "{bad}");
        }
    }

    fn text(s: &str) -> Value {
        Value::String(s.to_owned())
    }

    #[test]
    fn provider_text_validation_matches_reference_reasoning_rules() {
        // Vectors executed against translator._validate_provider_text.
        let check =
            |value: &str, user: &str| validate_provider_text(Some(&text(value)), user, 1 << 20);
        for empty_after in [
            "<think>x</think>",
            "<think>x</think>\n",
            "<think>x</think>   ",
        ] {
            assert_eq!(
                check(empty_after, "source"),
                Err(ResponseError::Invalid),
                "{empty_after:?}"
            );
        }
        assert_eq!(
            check("Escribió <think> en la pizarra.", "source").as_deref(),
            Ok("Escribió <think> en la pizarra.")
        );
        assert_eq!(
            check("  <think>x</think> Hola ", "source").as_deref(),
            Ok("Hola")
        );
        // A literal tag in the source disables reasoning removal.
        assert_eq!(
            check(
                "<think>Recuérdame.</think> Cerró.",
                "<think>Remember</think>"
            )
            .as_deref(),
            Ok("<think>Recuérdame.</think> Cerró.")
        );
        // Reasoning before a segment envelope is removed, then the envelope parses.
        let envelope = format!(
            r#"{{"protocol": "{}", "translations": [{{"id": "s0", "text": "Hola"}}]}}"#,
            crate::translate::SEGMENT_PROTOCOL
        );
        let output = check(
            &format!("<think>Two segments? One.</think>{envelope}"),
            "source",
        )
        .unwrap();
        assert_eq!(
            crate::translate::parse_segment_envelope(&output, &["s0".to_owned()], 1 << 20),
            Some(vec!["Hola".to_owned()])
        );
    }

    fn filter_run(cap: usize, deltas: &[String]) -> Result<Vec<String>, ResponseError> {
        let mut filter = ReasoningFilter::new(cap);
        let mut out = Vec::new();
        for delta in deltas {
            if let Some(x) = filter.push(delta.clone())? {
                out.push(x);
            }
        }
        if let Some(x) = filter.finish()? {
            out.push(x);
        }
        Ok(out)
    }

    #[test]
    fn reasoning_filter_boundaries_and_response_cap_match_reference() {
        // Vectors executed against translator._skip_leading_reasoning with
        // BT_MAX_UPSTREAM_RESPONSE_BYTES=128 (tests/python/test_reasoning_output.py).
        let owned =
            |deltas: &[&str]| -> Vec<String> { deltas.iter().map(|d| (*d).to_owned()).collect() };
        assert_eq!(
            filter_run(128, &owned(&["<", "b>La casa"])),
            Ok(vec!["<b>La casa".to_owned()])
        );
        // An exact opening tag is never streamed and is an error at end of stream.
        assert_eq!(
            filter_run(128, &owned(&["<think>"])),
            Err(ResponseError::Invalid)
        );
        assert_eq!(
            filter_run(128, &owned(&["<think>x</think>", "Hola"])),
            Ok(vec!["Hola".to_owned()])
        );
        assert_eq!(
            filter_run(128, &owned(&["<think>x</think>", " \n"])),
            Ok(vec![])
        );
        // Held whitespace counts against the cap (8 x 20 bytes > 128).
        let mut held = vec![" ".repeat(20); 8];
        held.push("<think>x</think>Hola".to_owned());
        assert_eq!(filter_run(128, &held), Err(ResponseError::TooLarge));
        // Reasoning closed in the delta that crosses the cap is still rejected.
        let crossing = vec![
            format!("<think>{}", "a".repeat(60)),
            format!("{}</think>Hola", "b".repeat(60)),
        ];
        assert_eq!(filter_run(128, &crossing), Err(ResponseError::TooLarge));
        // Reasoning is held only up to the cap.
        let long = vec![
            "<think>".to_owned(),
            "a".repeat(40),
            "b".repeat(40),
            "c".repeat(40),
            "d".repeat(40),
            "</think>Hola".to_owned(),
        ];
        assert_eq!(filter_run(128, &long), Err(ResponseError::TooLarge));
    }

    #[test]
    fn null_delta_with_stop_completes_the_stream_without_text() {
        // test_stream_provider.py::test_null_delta_stop_and_empty_output.
        assert_eq!(
            parse_stream_line(
                br#"data: {"choices":[{"delta":null,"finish_reason":"stop"}]}"#,
                false
            ),
            Ok(StreamEvent::Delta {
                text: None,
                finished: true
            })
        );
    }

    #[test]
    fn custom_ip_literals_must_be_public_at_configuration_time() {
        let custom = |url: &str| {
            provider_from_config(
                RoleInput {
                    name: CUSTOM_PROVIDER_ID,
                    model: "synthetic",
                    api_key: "",
                    custom_endpoint: url,
                    custom_api_key: "synthetic",
                },
                DEFAULT_LOCAL_URL,
            )
        };
        for host in ["127.0.0.1", "[::1]", "[fe80::1%eth0]", "[::ffff:10.0.0.1]"] {
            let url = format!("https://{host}/v1/chat/completions");
            let Err(error) = custom(&url) else {
                panic!("non-public literal accepted by the parser");
            };
            assert_eq!(
                ConfigError::from(error).to_string(),
                "LLM custom endpoint must resolve only to public addresses"
            );
        }
        for host in ["8.8.8.8", "[2001:4860:4860::8888]", "provider.example.test"] {
            let url = format!("https://{host}/v1/chat/completions");
            assert!(custom(&url).is_ok(), "{host}");
        }
    }

    #[test]
    fn named_and_custom_provider_identity_match_reference() {
        let named = |name: &str| {
            provider_from_config(
                RoleInput {
                    name,
                    model: "m",
                    api_key: "k",
                    custom_endpoint: "",
                    custom_api_key: "",
                },
                DEFAULT_LOCAL_URL,
            )
            .unwrap()
        };
        let gemini = named("gemini");
        assert_eq!(
            gemini.spec.url,
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        );
        assert_eq!(gemini.locality(), "remote");
        assert_eq!(gemini.spec.cache_namespace, "gemini");
        let custom = |endpoint: &str, key: &str| {
            provider_from_config(
                RoleInput {
                    name: CUSTOM_PROVIDER_ID,
                    model: "translation-model",
                    api_key: "",
                    custom_endpoint: endpoint,
                    custom_api_key: key,
                },
                DEFAULT_LOCAL_URL,
            )
        };
        let first = custom(
            "https://one.example.test/v1/chat/completions",
            "first-private-key",
        )
        .unwrap();
        let second = custom(
            "https://two.example.test/v1/chat/completions",
            "second-private-key",
        )
        .unwrap();
        assert_eq!(
            first.spec.url,
            "https://one.example.test/v1/chat/completions"
        );
        assert_eq!(first.api_key, "first-private-key");
        assert_eq!(first.locality(), "remote");
        assert_ne!(first.spec.cache_namespace, second.spec.cache_namespace);
        assert!(!first.spec.cache_namespace.contains(&first.spec.url));
        // test_custom_endpoint_requires_https_exact_path_and_dedicated_key.
        for (endpoint, key) in [
            ("http://remote.example.test/v1/chat/completions", "key"),
            ("https://remote.example.test/v1/chat/completions/", "key"),
            ("https://remote.example.test/v1/messages", "key"),
            ("https://remote.example.test/v1/chat/completions", ""),
        ] {
            assert!(custom(endpoint, key).is_err(), "{endpoint} key={key:?}");
        }
        // The environment-level path rejects an empty dedicated key too.
        assert!(
            Providers::parse(&env(&[
                ("LLM_PROVIDER", "openai-compatible"),
                ("LLM_CUSTOM_API_KEY", ""),
                (
                    "LLM_CUSTOM_ENDPOINT",
                    "https://one.example.test/v1/chat/completions"
                ),
            ]))
            .is_err()
        );
    }
}
