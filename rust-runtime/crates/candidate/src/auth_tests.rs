//! M4 ledger rows for `tests/python/test_auth.py` (frozen reference
//! ddcaa33): startup configuration, token, forwarded and `cwa_session`
//! authentication, stable tenants, probe selection, the proxy-trust binding
//! and the reader-session wiring.
//!
//! Expected values come from the frozen reference, not from this crate:
//! the configuration table and every subject below were recorded by running
//! `RequestAuthenticator.from_environment` / `.authenticate` from the
//! reference source under Python 3.11.15 with the synthetic inputs shown.
//! The authority is a fake `AuthorityClient` (the reference `http_get` seam)
//! or, for wire behaviour, a loopback socket. Only synthetic credentials.
use super::*;
use axum::http::HeaderValue;
use bytes::Bytes;
use std::{
    collections::VecDeque,
    sync::atomic::{AtomicUsize, Ordering},
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
};

const CWA: &str = "http://calibre-web:8083/ajax/emailstat";
const ORIGIN: &str = "https://books.example.test";
const KEY: [u8; 32] = [b'k'; 32];

// Synthetic itsdangerous-shaped cookies (the signature is opaque to the
// authenticator) and the subjects the reference derives from them under the
// tenant key `b"k" * 32` and `CWA`.
const SESSION3: &str = "eyJfdXNlcl9pZCI6IjMifQ.ZZ0001.signature";
const SESSION3_ROTATED: &str = "eyJfdXNlcl9pZCI6IjMiLCJfZnJlc2giOmZhbHNlfQ.ZZ0002.other-signature";
const REMEMBER3: &str = "eyJ1c2VyIjozLCJyYW5kb20iOiJyIn0.ZZ0001.signature";
const SESSION4: &str = "eyJfdXNlcl9pZCI6IjQifQ.ZZ0001.signature";
const USER3: &str = "cwa-user:53494d082e1b5f3be32aa3c31895d4d27a0809299950323daacfa313edd254bd";
const USER4: &str = "cwa-user:c8725ee6b136889ba61e25c8139b6ff18aa930bb657acc8f9afb3dc23f179811";
const USER3_KEY_J: &str =
    "cwa-user:6eaf595f31a30831b561b139caf67970e7d49c9da3b85cb8d1125aa9540d8f21";
const USER3_OTHER_URL: &str =
    "cwa-user:d9cef5642c952e527f871c458e779fc5b1084c57fdb254db0453925f10dfd0f5";
const FIXTURE_USER_COOKIE: &str = "eyJfdXNlcl9pZCI6ImZpeHR1cmUtdXNlciJ9.ZZ0001.signature";
const FIXTURE_USER: &str =
    "cwa-session:ef3668f69ffd15d31d91305ce2babea0e915223d374cb37cd9758f65f20da9ee";
const OPAQUE_ONE: &str =
    "cwa-session:ede3a23a07013999527e6e28afedc8a100014ec6feadec633d55601ecfc450b3";
const OPAQUE_SHARED: &str =
    "cwa-session:e1133107e71d64af5825683916a7e074c170604a97b4d5bc5e5f172a86cdf59e";
const SELECTED_PAIR: &str =
    "cwa-session:fe42648ebddbfcafe04c3db70de3f6dbade9585d887f59d4aa6594d6812509bc";
const SESSION3_PLUS_OPAQUE_REMEMBER: &str =
    "cwa-session:67bb90f99fb219bf59d18c394b2ee43c2d108e72fa6f79bd004eb8570ba81fee";
const QUOTED_SESSION3: &str =
    "cwa-session:2857186361fac31551801b7099a520dfbc445f11c814426780a064db8846cb6b";
const CUSTOM_NAME_COOKIE: &str = "eyJfdXNlcl9pZCI6IjMiLCJ1c2VyIjozfQ.ZZ0001.signature";
const CUSTOM_NAME: &str =
    "cwa-session:ce9ed2dec18d703bb0219e1b409fef71fa42f0eb85090bbca4c9ca780660a26a";
const TOKEN_SUBJECT: &str =
    "token:9dca666eb54730714630d1519264a7bf1eeaad00b8f2edc90d3ecbfad928d163";
const FORWARDED_SUBJECT: &str =
    "forwarded:5d948c5573e1d347ff925914610d481638347f79ef65a44a1ec29b05a24451c3";
const FORWARDED_CUSTOM: &str =
    "forwarded:cb141bfd70e57249cda614ee28f803f10ff521ef11a98b996bfed78814ebce27";

fn env(pairs: &[(&str, &str)]) -> Environment {
    pairs
        .iter()
        .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
        .collect()
}

// ---------------------------------------------------------------------------
// Fake authority (the reference `http_get` seam)
// ---------------------------------------------------------------------------

enum Step {
    Chunk(Vec<u8>),
    Sleep(Duration),
    Fail,
}

struct Reply {
    status: u16,
    headers: Vec<(String, String)>,
    steps: Vec<Step>,
    /// Time before the authority answers at all.
    before: Duration,
    /// The connection fails outright.
    fail: bool,
}
impl Reply {
    fn with(status: u16, content_type: &str, body: &[u8]) -> Self {
        Self {
            status,
            headers: vec![("content-type".into(), content_type.into())],
            steps: vec![Step::Chunk(body.to_vec())],
            before: Duration::ZERO,
            fail: false,
        }
    }
    fn json(body: &str) -> Self {
        Self::with(200, "application/json", body.as_bytes())
    }
    fn status(status: u16) -> Self {
        Self::with(status, "application/json", b"{}")
    }
    fn login_page() -> Self {
        Self::with(200, "text/html; charset=utf-8", b"<title>Login</title>")
    }
    fn header(mut self, name: &str, value: &str) -> Self {
        self.headers.push((name.to_owned(), value.to_owned()));
        self
    }
    fn steps(mut self, steps: Vec<Step>) -> Self {
        self.steps = steps;
        self
    }
    fn after(mut self, before: Duration) -> Self {
        self.before = before;
        self
    }
}

struct FakeResponse {
    status: u16,
    headers: Vec<(String, String)>,
    steps: VecDeque<Step>,
    dropped: Arc<AtomicUsize>,
    chunk_calls: Arc<AtomicUsize>,
}
impl Drop for FakeResponse {
    fn drop(&mut self) {
        self.dropped.fetch_add(1, Ordering::SeqCst);
    }
}
impl AuthorityResponse for FakeResponse {
    fn status(&self) -> u16 {
        self.status
    }
    fn header(&self, name: &str) -> Option<String> {
        self.headers
            .iter()
            .find(|(n, _)| n.eq_ignore_ascii_case(name))
            .map(|(_, v)| v.clone())
    }
    fn chunk(&mut self) -> BoxFuture<'_, Result<Option<Bytes>, ()>> {
        Box::pin(async move {
            self.chunk_calls.fetch_add(1, Ordering::SeqCst);
            loop {
                match self.steps.pop_front() {
                    None => return Ok(None),
                    Some(Step::Chunk(bytes)) => return Ok(Some(Bytes::from(bytes))),
                    Some(Step::Sleep(pause)) => tokio::time::sleep(pause).await,
                    Some(Step::Fail) => return Err(()),
                }
            }
        })
    }
}

#[derive(Clone, Debug)]
struct Probe {
    host: String,
    port: u16,
    path: String,
    headers: Vec<(String, String)>,
    timeout: Duration,
    started: Instant,
}
impl Probe {
    fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(n, _)| n == name)
            .map(|(_, v)| v.as_str())
    }
    fn cookie(&self) -> String {
        self.header("cookie").unwrap_or_default().to_owned()
    }
}

struct Fake {
    handler: Box<dyn Fn(&Probe) -> Reply + Send + Sync>,
    probes: Mutex<Vec<Probe>>,
    dropped: Arc<AtomicUsize>,
    chunk_calls: Arc<AtomicUsize>,
}
impl Fake {
    fn new(handler: impl Fn(&Probe) -> Reply + Send + Sync + 'static) -> Arc<Self> {
        Arc::new(Self {
            handler: Box::new(handler),
            probes: Mutex::new(Vec::new()),
            dropped: Arc::default(),
            chunk_calls: Arc::default(),
        })
    }
    fn ok() -> Arc<Self> {
        Self::new(|_| Reply::json("[]"))
    }
    fn probes(&self) -> Vec<Probe> {
        self.probes.lock().unwrap().clone()
    }
    fn cookies(&self) -> Vec<String> {
        self.probes().iter().map(Probe::cookie).collect()
    }
}
impl AuthorityClient for Fake {
    fn get<'a>(
        &'a self,
        endpoint: &'a Endpoint,
        headers: Vec<(&'static str, String)>,
        timeout: Duration,
        _deadline: Instant,
    ) -> BoxFuture<'a, Result<Box<dyn AuthorityResponse>, ()>> {
        let probe = Probe {
            host: endpoint.host.clone(),
            port: endpoint.port,
            path: endpoint.path.clone(),
            headers: headers
                .into_iter()
                .map(|(n, v)| (n.to_owned(), v))
                .collect(),
            timeout,
            started: Instant::now(),
        };
        self.probes.lock().unwrap().push(probe.clone());
        let reply = (self.handler)(&probe);
        let (dropped, chunk_calls) = (self.dropped.clone(), self.chunk_calls.clone());
        Box::pin(async move {
            tokio::time::sleep(reply.before).await;
            if reply.fail {
                return Err(());
            }
            Ok(Box::new(FakeResponse {
                status: reply.status,
                headers: reply.headers,
                steps: reply.steps.into(),
                dropped,
                chunk_calls,
            }) as Box<dyn AuthorityResponse>)
        })
    }
}

/// A CWA 4.0.6-style strong-session authority: the cookie is honoured only
/// for the exact login-time address and user agent.
fn strong(peer: &'static str, agent: &'static str) -> impl Fn(&Probe) -> Reply {
    move |probe| {
        if probe.header("x-forwarded-for") == Some(peer)
            && probe.header("user-agent") == Some(agent)
        {
            Reply::json("[{\"error\": null}]")
        } else {
            Reply::login_page()
        }
    }
}

fn cwa_settings(extra: &[(&str, &str)]) -> AuthSettings {
    let mut pairs = vec![
        ("BT_AUTH_MODE", "cwa_session"),
        ("BT_CWA_AUTH_URL", CWA),
        ("BT_PUBLIC_ORIGIN", ORIGIN),
        ("BT_CWA_AUTH_TIMEOUT_SECONDS", "0.5"),
        ("BT_CWA_AUTH_CACHE_TTL_SECONDS", "10"),
        ("BT_CWA_AUTH_CACHE_MAX_ENTRIES", "2"),
        ("BT_CWA_AUTH_MAX_INFLIGHT", "4"),
        ("BT_CWA_AUTH_MAX_RESPONSE_BYTES", "1024"),
    ];
    pairs.extend_from_slice(extra);
    AuthSettings::parse(&env(&pairs)).unwrap()
}

fn cwa_with(fake: &Arc<Fake>, extra: &[(&str, &str)]) -> Authenticator {
    Authenticator::new(
        &cwa_settings(extra),
        AuthKeys {
            cwa_tenant: Some(KEY),
            reader: None,
        },
        fake.clone(),
    )
}
fn cwa_auth(fake: &Arc<Fake>) -> Authenticator {
    cwa_with(fake, &[])
}

fn headers_of(pairs: &[(&str, &str)]) -> HeaderMap {
    let mut headers = HeaderMap::new();
    for (name, value) in pairs {
        headers.append(
            axum::http::HeaderName::from_bytes(name.as_bytes()).unwrap(),
            HeaderValue::from_bytes(value.as_bytes()).unwrap(),
        );
    }
    headers
}

fn binding(address: &str, agent: Option<&str>) -> Binding {
    Binding {
        remote_addr: address.to_owned(),
        user_agent: agent.map(str::to_owned),
    }
}
fn regression() -> Binding {
    binding("198.51.100.7", Some("Regression-Browser/1.0"))
}

type Decided = Result<(String, Vec<String>), AuthError>;

async fn decide(
    auth: &Authenticator,
    headers: &HeaderMap,
    peer: &str,
    binding: Option<&Binding>,
) -> Decided {
    auth.authenticate(headers, peer, binding)
        .await
        .map(|identity| (identity.subject.as_str().to_owned(), identity.roles.clone()))
}

/// The subject (or the outcome) for one Cookie header under one binding.
async fn session(
    auth: &Authenticator,
    cookie: &str,
    binding: &Binding,
) -> Result<String, AuthError> {
    decide(
        auth,
        &headers_of(&[("cookie", cookie)]),
        "127.0.0.1",
        Some(binding),
    )
    .await
    .map(|(subject, roles)| {
        assert!(roles.is_empty(), "cwa_session grants no roles");
        subject
    })
}

fn long(unit: &str, count: usize) -> String {
    unit.repeat(count)
}
fn long_list(unit: &str, count: usize) -> String {
    vec![unit; count].join(",")
}
fn cookie_names(count: usize) -> String {
    (0..count)
        .map(|i| format!("cookie-{i}"))
        .collect::<Vec<_>>()
        .join(",")
}
fn lit(value: &str) -> String {
    value.to_owned()
}

// ---------------------------------------------------------------------------
// AuthenticationConfigTests
// ---------------------------------------------------------------------------

/// Authority URLs the candidate refuses although the reference accepts them:
/// non-ASCII hosts (documented M4 adaptation: the candidate never resolves
/// IDNA) and IPv6 zone ids (an `IpAddr` cannot carry one; same fail-closed
/// startup as the zone-id proxy entry). Both fail at startup, never at
/// request time, and neither is reachable by a request.
const URL_ADAPTATIONS: &[&str] = &[
    "http://h\u{e9}/ajax/emailstat",
    "https://h\u{e9}:8083/ajax/emailstat",
    "http://\u{e9}.test/ajax/emailstat",
    "https://\u{e9}.test:8083/ajax/emailstat",
    "http://\u{2603}.test/ajax/emailstat",
    "https://\u{2603}.test:8083/ajax/emailstat",
    "http://[fe80::1%25eth0]/ajax/emailstat",
    "https://[fe80::1%25eth0]:8083/ajax/emailstat",
    "http://[fe80::1%eth0]/ajax/emailstat",
    "https://[fe80::1%eth0]:8083/ajax/emailstat",
];

enum Expect {
    Mode(&'static str),
    Error(&'static str),
}

/// test_auth.py::AuthenticationConfigTests::{test_default_mode_is_fail_closed_token_auth,
/// test_disabled_mode_must_be_explicit (startup half),
/// test_invalid_mode_and_cwa_url_are_rejected_at_startup,
/// test_startup_configuration_rejects_unsafe_or_malformed_values}.
///
/// Each row is `RequestAuthenticator.from_environment` observed in the
/// frozen reference: the exact message, or the accepted mode. Rows also pin
/// validation order (an earlier error outranks a later one) and the numeric
/// grammar (`int()`/`float()` underscores, signs, Unicode digits, padding).
/// `BT_PUBLIC_ORIGIN` is added to every row because the candidate reads the
/// `server.py` browser-origin setting in the same parse; it is checked last,
/// so it changes no earlier outcome. Python-constructor-only checks (a short
/// binary tenant key, a missing broker object) have no environment form:
/// the candidate loads keys from private files after validation and builds
/// the broker from its own settings (see the key and wiring tests).
#[test]
fn startup_messages_and_precedence_match_the_frozen_reference() {
    let cases = config_rows();
    let mut failures = Vec::new();
    for (name, pairs, expect) in cases {
        let mut source: Environment = pairs.into_iter().map(|(k, v)| (k.to_owned(), v)).collect();
        source.insert("BT_PUBLIC_ORIGIN".into(), ORIGIN.into());
        let parsed = AuthSettings::parse(&source);
        match (expect, parsed) {
            (Expect::Mode(mode), Ok(settings)) if settings.mode.name() == mode => {}
            (Expect::Error(message), Err(error)) if error.0 == message => {}
            (Expect::Mode(mode), other) => failures.push(format!(
                "{name}: expected mode {mode}, got {:?}",
                other.map(|s| s.mode.name())
            )),
            (Expect::Error(message), other) => failures.push(format!(
                "{name}: expected {message:?}, got {:?}",
                other.map(|s| s.mode.name()).map_err(|e| e.0)
            )),
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

/// Python 3.11 `ipaddress` accepts an IPv6 zone id (`fe80::1%eth0`) in a
/// trusted-proxy list and containment ignores the scope, so the candidate
/// accepts it too, dropping the scope `IpNet` cannot represent.
#[test]
fn ipv6_zone_id_proxy_entries_match_the_reference() {
    let result = AuthSettings::parse(&env(&[
        ("BT_API_TOKEN", "correct-horse"),
        ("BT_IDENTITY_TRUSTED_PROXIES", "fe80::1%eth0"),
    ]));
    assert!(result.is_ok());
    let network = python_ip_network("fe80::1%eth0/32").expect("scoped network");
    let peer: std::net::IpAddr = "fe80::2".parse().unwrap();
    assert!(network.contains(&peer));
    assert!(python_ip("fe80::1%eth0").is_some());
    assert!(python_ip("1.2.3.4%eth0").is_none());
}

/// test_auth.py::AuthenticationConfigTests::test_disabled_mode_must_be_explicit
/// (identity half): disabled mode yields the one anonymous tenant and no
/// roles, whatever the request carries.
#[tokio::test]
async fn disabled_mode_authenticates_the_legacy_anonymous_tenant() {
    let settings = AuthSettings::parse(&env(&[
        ("BT_AUTH_MODE", "disabled"),
        ("BT_ALLOW_INSECURE_AUTH", "true"),
    ]))
    .unwrap();
    let auth = Authenticator::new(&settings, AuthKeys::default(), Fake::ok());
    assert_eq!(auth.mode.name(), "disabled");
    for headers in [
        HeaderMap::new(),
        headers_of(&[("x-bt-token", "ignored"), ("cookie", "session=x")]),
    ] {
        assert_eq!(
            decide(&auth, &headers, "127.0.0.1", None).await,
            Ok(("legacy-anonymous".to_owned(), vec![]))
        );
    }
}

/// test_auth.py::AuthenticationConfigTests::test_cors_configuration_accepts_only_exact_origins
/// and the `server._configured_public_origin` rule: the accept/reject
/// decision for 30 origins is the reference's `_validate_cors_origin`.
/// `BT_ALLOWED_ORIGINS` reports its setting name only (M1 convention); the
/// public-origin message is the reference text.
#[test]
fn origin_grammar_matches_the_frozen_reference_validators() {
    let cases = ORIGIN_ROWS;
    let mut failures = Vec::new();
    for (origin, valid, public) in cases.iter() {
        let allowed = crate::config::Config::parse(&env(&[
            ("BT_API_TOKEN", "correct-horse"),
            ("BT_ALLOWED_ORIGINS", origin),
        ]));
        // `_configured_cors_origins` additionally refuses an empty list entry
        // and "*" before validating; an empty value means no origins at all.
        let expected_allowed = *valid && !origin.is_empty() || origin.is_empty();
        if allowed.is_ok() != expected_allowed {
            failures.push(format!("BT_ALLOWED_ORIGINS {origin:?}"));
        }
        let public_result = AuthSettings::parse(&env(&[
            ("BT_AUTH_MODE", "forwarded"),
            ("BT_IDENTITY_TRUSTED_PROXIES", "127.0.0.1"),
            ("BT_PUBLIC_ORIGIN", origin),
        ]));
        if public_result.is_ok() != *public {
            failures.push(format!("BT_PUBLIC_ORIGIN {origin:?}"));
        }
        if !public {
            assert_eq!(
                public_result.err().map(|e| e.0),
                Some("BT_PUBLIC_ORIGIN must be one exact http(s) origin in browser auth modes"),
                "{origin:?}"
            );
        }
    }
    // List grammar of `_configured_cors_origins`.
    for (list, ok) in [
        ("https://a.test,https://b.test:8443", true),
        ("https://a.test,*", false),
        ("https://a.test, https://b.test", false),
        ("https://a.test,,https://b.test", false),
        ("https://a.test,", false),
    ] {
        let result = crate::config::Config::parse(&env(&[
            ("BT_API_TOKEN", "correct-horse"),
            ("BT_ALLOWED_ORIGINS", list),
        ]));
        if result.is_ok() != ok {
            failures.push(format!("BT_ALLOWED_ORIGINS list {list:?}"));
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

/// The address helpers behind `BT_IDENTITY_TRUSTED_PROXIES`,
/// `BT_TRUSTED_PROXIES`, the forwarded-peer check and the CWA binding
/// (`ipaddress.ip_address`, `ip_network(strict=False)` and `.compressed`)
/// against 400+ inputs observed in the frozen reference under Python 3.11.15:
/// every hand-written edge case (leading zeros, padding, Unicode digits,
/// prefixes with leading zeros, dotted net/host masks, IPv4-in-IPv6, bad
/// grouping) plus seeded random valid and invalid strings. Inputs with an
/// IPv6 zone id are excluded (documented stricter startup, pinned above).
#[test]
fn address_parsing_matches_python_ipaddress() {
    let rows = IP_ROWS;
    let mut failures = Vec::new();
    for (text, address, network) in rows.iter() {
        let got_address = python_ip(text).map(python_compressed);
        if got_address.as_deref() != *address {
            failures.push(format!(
                "ip_address {text:?}: {got_address:?} != {address:?}"
            ));
        }
        let got_network = python_ip_network(text)
            .map(|n| format!("{}/{}", python_compressed(n.network()), n.prefix_len()));
        if got_network.as_deref() != *network {
            failures.push(format!(
                "ip_network {text:?}: {got_network:?} != {network:?}"
            ));
        }
        // The same grammar gates both proxy settings at startup
        // (`ip_network(item.strip(), strict=False)` per comma item).
        if *text != crate::persistence::python_strip(text) || text.is_empty() {
            continue;
        }
        let rate_limit = crate::config::Config::parse(&env(&[
            ("BT_API_TOKEN", "correct-horse"),
            ("BT_TRUSTED_PROXIES", text),
        ]));
        if rate_limit.is_ok() != network.is_some() {
            failures.push(format!(
                "BT_TRUSTED_PROXIES {text:?}: accepted={}",
                rate_limit.is_ok()
            ));
        }
        let identity = AuthSettings::parse(&env(&[
            ("BT_API_TOKEN", "correct-horse"),
            ("BT_IDENTITY_TRUSTED_PROXIES", text),
        ]));
        if identity.is_ok() != network.is_some() {
            failures.push(format!(
                "BT_IDENTITY_TRUSTED_PROXIES {text:?}: accepted={}",
                identity.is_ok()
            ));
        }
    }
    assert!(
        failures.is_empty(),
        "{} mismatches:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

/// `BT_CWA_AUTH_URL` validation (`_validate_http_url` and
/// `RequestAuthenticator.__init__`) against 143 URLs observed in the frozen
/// reference: host spellings, ports, schemes, path and query/fragment
/// variants, userinfo and bracketed hosts. Only the documented adaptations
/// may differ (see `URL_ADAPTATIONS`).
#[test]
fn authority_url_validation_matches_the_frozen_reference() {
    let rows = URL_ROWS;
    let mut failures = Vec::new();
    for (url, expected) in rows.iter() {
        let got = AuthSettings::parse(&env(&[
            ("BT_AUTH_MODE", "cwa_session"),
            ("BT_CWA_AUTH_URL", url),
            ("BT_PUBLIC_ORIGIN", ORIGIN),
        ]));
        let got = match got {
            Ok(_) => "ok".to_owned(),
            Err(error) => error.0.to_owned(),
        };
        if got != *expected && !URL_ADAPTATIONS.contains(url) {
            failures.push(format!(
                "{url:?}: candidate {got:?}, reference {expected:?}"
            ));
        }
    }
    assert!(
        failures.is_empty(),
        "{} mismatches:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

// ---------------------------------------------------------------------------
// TokenAuthenticationTests
// ---------------------------------------------------------------------------

fn token_auth() -> Authenticator {
    let settings = AuthSettings::parse(&env(&[("BT_API_TOKEN", "correct-horse")])).unwrap();
    Authenticator::new(&settings, AuthKeys::default(), Fake::ok())
}

/// test_auth.py::TokenAuthenticationTests::{test_missing_and_wrong_tokens_are_rejected,
/// test_token_identity_is_opaque, test_header_names_are_matched_case_insensitively}
/// and ::test_configured_token_must_be_an_ascii_header_value (the configured
/// half is a startup row above; the request half is here).
#[tokio::test]
async fn token_authentication_matches_the_frozen_reference() {
    let auth = token_auth();
    for headers in [
        HeaderMap::new(),
        headers_of(&[("x-bt-token", "wrong")]),
        headers_of(&[("x-bt-token", "snowman-\u{2603}")]),
        headers_of(&[("x-bt-token", "")]),
        headers_of(&[("x-bt-token", "correct-horse "), ("x-other", "x")]),
        // Repeated headers join with "," (Gunicorn), so two copies never match.
        headers_of(&[
            ("x-bt-token", "correct-horse"),
            ("x-bt-token", "correct-horse"),
        ]),
    ] {
        assert_eq!(
            decide(&auth, &headers, "127.0.0.1", None).await,
            Err(AuthError::Rejected)
        );
    }
    let expected: Decided = Ok((TOKEN_SUBJECT.to_owned(), vec!["operator".to_owned()]));
    for name in ["X-BT-Token", "x-bt-token", "X-Bt-TOKEN"] {
        assert_eq!(
            decide(
                &auth,
                &headers_of(&[(name, "correct-horse")]),
                "127.0.0.1",
                None
            )
            .await,
            expected,
            "{name}"
        );
    }
    assert!(!TOKEN_SUBJECT.contains("correct-horse"));
}

// ---------------------------------------------------------------------------
// ForwardedIdentityTests
// ---------------------------------------------------------------------------

fn forwarded_auth(extra: &[(&str, &str)]) -> Authenticator {
    let mut pairs = vec![
        ("BT_AUTH_MODE", "forwarded"),
        ("BT_IDENTITY_TRUSTED_PROXIES", "10.42.8.9/32,127.0.0.1/32"),
        ("BT_PUBLIC_ORIGIN", ORIGIN),
    ];
    pairs.extend_from_slice(extra);
    let settings = AuthSettings::parse(&env(&pairs)).unwrap();
    Authenticator::new(&settings, AuthKeys::default(), Fake::ok())
}

/// test_auth.py::ForwardedIdentityTests::{test_direct_client_cannot_forge_identity_headers,
/// test_trusted_proxy_sets_opaque_subject_and_bounded_roles,
/// test_configured_identity_header_is_used_and_roles_can_be_disabled,
/// test_forwarded_request_must_arrive_without_browser_cookies,
/// test_missing_or_malformed_subject_and_roles_are_rejected,
/// test_unparseable_peer_and_oversized_roles_header_are_rejected}.
/// (`..._requires_exact_single_peer_addresses` is a startup row above.)
#[tokio::test]
async fn forwarded_identity_matches_the_frozen_reference() {
    let auth = forwarded_auth(&[]);
    let both = &[
        ("x-bt-subject", "user@example.test"),
        ("x-bt-roles", "reader, admin"),
    ];
    // A direct client cannot forge identity headers.
    assert_eq!(
        decide(
            &auth,
            &headers_of(&[("x-bt-subject", "admin"), ("x-bt-roles", "admin")]),
            "192.168.1.77",
            None
        )
        .await,
        Err(AuthError::Rejected)
    );
    // Opaque subject, bounded role set (order-insensitive).
    let (subject, mut roles) = decide(&auth, &headers_of(both), "10.42.8.9", None)
        .await
        .unwrap();
    roles.sort();
    assert_eq!(
        (subject.as_str(), roles),
        (
            FORWARDED_SUBJECT,
            vec!["admin".to_owned(), "reader".to_owned()]
        )
    );
    assert!(!subject.contains("user@example.test"));

    // The configured header names are used and roles can be disabled.
    let custom = forwarded_auth(&[
        ("BT_IDENTITY_TRUSTED_PROXIES", "10.42.8.9/32"),
        ("BT_FORWARDED_SUBJECT_HEADER", "X-authentik-uid"),
        ("BT_FORWARDED_ROLES_HEADER", ""),
    ]);
    assert_eq!(
        decide(
            &custom,
            &headers_of(&[
                ("X-authentik-uid", "stable-user-id"),
                ("X-authentik-groups", "admin")
            ]),
            "10.42.8.9",
            None
        )
        .await,
        Ok((FORWARDED_CUSTOM.to_owned(), vec![]))
    );

    // Browser cookies at the identity edge fail; an empty Cookie header is
    // no cookie (`_header_value` is falsy).
    assert_eq!(
        decide(
            &auth,
            &headers_of(&[
                ("x-bt-subject", "user@example.test"),
                ("cookie", "authentik_session=must-be-stripped-at-edge"),
            ]),
            "10.42.8.9",
            None
        )
        .await,
        Err(AuthError::Rejected)
    );
    assert!(
        decide(
            &auth,
            &headers_of(&[("x-bt-subject", "user@example.test"), ("cookie", "")]),
            "10.42.8.9",
            None
        )
        .await
        .is_ok()
    );

    // Missing or malformed subject and roles. A newline cannot reach the
    // authenticator (the HTTP parser refuses it first); a tab and a DEL-class
    // control stand in for the reference's embedded line break.
    for headers in [
        HeaderMap::new(),
        headers_of(&[("x-bt-subject", "x\tspoof")]),
        headers_of(&[
            ("x-bt-subject", "user"),
            ("x-bt-roles", "reader,not a role"),
        ]),
        headers_of(&[("x-bt-subject", &long("s", 513))]),
        headers_of(&[
            ("x-bt-subject", "user"),
            ("x-bt-roles", &long_list("r", 33)),
        ]),
        headers_of(&[("x-bt-subject", "user"), ("x-bt-roles", "-lead")]),
        headers_of(&[("x-bt-subject", "user"), ("x-bt-roles", &long("r", 65))]),
    ] {
        assert_eq!(
            decide(&auth, &headers, "127.0.0.1", None).await,
            Err(AuthError::Rejected),
            "{headers:?}"
        );
    }
    // Bounds that stay inside the limits are accepted.
    for headers in [
        headers_of(&[("x-bt-subject", &long("s", 512))]),
        headers_of(&[
            ("x-bt-subject", "user"),
            ("x-bt-roles", &long_list("r", 32)),
        ]),
        headers_of(&[("x-bt-subject", "user"), ("x-bt-roles", &long("r", 64))]),
        headers_of(&[("x-bt-subject", "user"), ("x-bt-roles", "a_b.c:d@e/f+g-h")]),
    ] {
        assert!(
            decide(&auth, &headers, "127.0.0.1", None).await.is_ok(),
            "{headers:?}"
        );
    }

    // Unparseable or absent peer, and an oversized roles header.
    let subject_only = headers_of(&[("x-bt-subject", "user@example.test")]);
    for peer in ["not-an-ip", "", "10.42.8.9/32", "fe80::1%eth0"] {
        assert_eq!(
            decide(&auth, &subject_only, peer, None).await,
            Err(AuthError::Rejected),
            "{peer:?}"
        );
    }
    assert_eq!(
        decide(
            &auth,
            &headers_of(&[
                ("x-bt-subject", "user@example.test"),
                ("x-bt-roles", &long("r", 2049))
            ]),
            "10.42.8.9",
            None
        )
        .await,
        Err(AuthError::Rejected)
    );
}

// ---------------------------------------------------------------------------
// CWASessionAuthenticationTests
// ---------------------------------------------------------------------------

/// test_auth.py::CWASessionAuthenticationTests::{test_cwa_v406_strong_fixture_requires_address_and_user_agent,
/// test_authenticator_replays_the_strong_session_binding}. The Flask fixture
/// emulates CWA 4.0.6, which honours a session only for the login-time
/// address and user agent; the candidate equivalent is that the authority
/// receives exactly the binding it was given, nothing less.
#[tokio::test]
async fn the_strong_session_binding_is_replayed_to_the_authority() {
    let cookie = format!("session={FIXTURE_USER_COOKIE}");
    let fake = Fake::new(strong("198.51.100.7", "Regression-Browser/1.0"));
    let auth = cwa_auth(&fake);
    for (rejected, label) in [
        (binding("172.30.39.4", None), "no context"),
        (
            binding("172.30.39.4", Some("Regression-Browser/1.0")),
            "user agent only",
        ),
        (binding("198.51.100.7", None), "address only"),
        (
            binding("198.51.100.7", Some("Other-Browser/1.0")),
            "other agent",
        ),
        (
            binding("198.51.100.8", Some("Regression-Browser/1.0")),
            "other address",
        ),
    ] {
        assert_eq!(
            session(&auth, &cookie, &rejected).await,
            Err(AuthError::Rejected),
            "{label}"
        );
    }
    assert_eq!(
        session(&auth, &cookie, &regression()).await,
        Ok(FIXTURE_USER.to_owned())
    );
    // Each context was probed with its own headers.
    let probes = fake.probes();
    assert_eq!(probes.len(), 6);
    assert_eq!(probes[0].header("x-forwarded-for"), Some("172.30.39.4"));
    assert_eq!(probes[0].header("user-agent"), None);
    assert_eq!(probes[5].header("x-forwarded-for"), Some("198.51.100.7"));
    assert_eq!(
        probes[5].header("user-agent"),
        Some("Regression-Browser/1.0")
    );
}

/// test_auth.py::CWASessionAuthenticationTests::test_valid_session_forwards_only_selected_cookies_without_redirects
/// (header half): exactly the selected cookies in settings order, the accept,
/// forwarding and user-agent headers, the configured timeout, the exact
/// endpoint, a response released after use, and the reference subject.
/// The no-redirect half is `authority_redirects_are_not_followed_on_the_wire`.
#[tokio::test]
async fn a_valid_session_forwards_only_the_selected_cookies() {
    let fake = Fake::ok();
    let auth = cwa_auth(&fake);
    let result = session(
        &auth,
        "ignored=private; session=session-secret; remember_token=remember",
        &binding("172.18.0.4", Some("Test-Browser/1.0")),
    )
    .await
    .unwrap();
    assert_eq!(result, SELECTED_PAIR);
    assert!(!result.contains("session-secret"));
    let probes = fake.probes();
    assert_eq!(probes.len(), 1);
    let probe = &probes[0];
    assert_eq!(
        (
            probe.host.as_str(),
            probe.port,
            probe.path.as_str(),
            probe.timeout
        ),
        (
            "calibre-web",
            8083,
            "/ajax/emailstat",
            Duration::from_millis(500)
        )
    );
    assert_eq!(
        probe.headers,
        vec![
            ("accept".to_owned(), "application/json".to_owned()),
            (
                "cookie".to_owned(),
                "session=session-secret; remember_token=remember".to_owned()
            ),
            ("x-forwarded-for".to_owned(), "172.18.0.4".to_owned()),
            ("user-agent".to_owned(), "Test-Browser/1.0".to_owned()),
        ]
    );
    assert_eq!(fake.dropped.load(Ordering::SeqCst), 1, "response released");
}

/// test_auth.py::CWASessionAuthenticationTests::test_success_must_match_the_cwa_task_list_contract
/// plus the boundaries of the same contract (empty list, task objects,
/// media-type parameters and case).
#[tokio::test]
async fn success_must_match_the_cwa_task_list_contract() {
    let cases: Vec<(Reply, Result<(), AuthError>)> = vec![
        (
            Reply::json("{\"authenticated\": true}"),
            Err(AuthError::Rejected),
        ),
        (
            Reply::json("[\"not-a-task-object\"]"),
            Err(AuthError::Rejected),
        ),
        (Reply::json("not-json"), Err(AuthError::Rejected)),
        (
            Reply::with(200, "text/html", b"[]"),
            Err(AuthError::Rejected),
        ),
        (Reply::json("[{}, 1]"), Err(AuthError::Rejected)),
        (Reply::json("null"), Err(AuthError::Rejected)),
        (Reply::json(""), Err(AuthError::Rejected)),
        (Reply::with(200, "", b"[]"), Err(AuthError::Rejected)),
        (
            Reply::with(200, "application/jsonx", b"[]"),
            Err(AuthError::Rejected),
        ),
        (
            Reply::with(200, "application/problem+json", b"[]"),
            Err(AuthError::Rejected),
        ),
        (
            Reply::with(200, "application/json", b"\xff\xfe"),
            Err(AuthError::Rejected),
        ),
        (Reply::json("[]"), Ok(())),
        (Reply::json("[{}]"), Ok(())),
        (Reply::json("[{\"error\": null}, {}]"), Ok(())),
        (
            Reply::with(200, " Application/JSON ; charset=utf-8", b"[]"),
            Ok(()),
        ),
    ];
    for (index, (reply, expected)) in cases.into_iter().enumerate() {
        let reply = std::sync::Mutex::new(Some(reply));
        let fake = Fake::new(move |_| reply.lock().unwrap().take().unwrap());
        let auth = cwa_auth(&fake);
        let result = session(&auth, "session=wrong-endpoint", &regression()).await;
        assert_eq!(result.map(|_| ()), expected, "case {index}");
    }
}

/// test_auth.py::CWASessionAuthenticationTests::{test_success_body_is_bounded_before_json_parsing,
/// test_garbled_content_length_is_an_unavailable_authority}. A declared
/// oversize length fails before any body is read; a streamed body fails at
/// the cap; a body of exactly the cap is accepted; the length header follows
/// Python `int(text.strip(), 10)`.
#[tokio::test]
async fn response_bodies_are_bounded_before_json_parsing() {
    // Declared length above the cap: no body byte is requested.
    let fake = Fake::new(|_| Reply::json("[{}]").header("content-length", "2048"));
    let auth = cwa_auth(&fake);
    assert_eq!(
        session(&auth, "session=oversized", &regression()).await,
        Err(AuthError::Unavailable)
    );
    assert_eq!(fake.chunk_calls.load(Ordering::SeqCst), 0);
    assert_eq!(fake.dropped.load(Ordering::SeqCst), 1);

    // Streamed oversize ("[" + 1024 spaces + "]" is 1026 bytes > 1024).
    let oversized = format!("[{}]", " ".repeat(1024));
    let fake = Fake::new(move |_| Reply::json(&oversized));
    assert_eq!(
        session(
            &cwa_auth(&fake),
            "session=streamed-oversized",
            &regression()
        )
        .await,
        Err(AuthError::Unavailable)
    );
    assert_eq!(fake.dropped.load(Ordering::SeqCst), 1);

    // Exactly the cap is within bounds ("[" + 1022 spaces + "]" = 1024).
    let exact = format!("[{}]", " ".repeat(1022));
    let fake = Fake::new(move |_| Reply::json(&exact));
    assert!(
        session(&cwa_auth(&fake), "session=exact", &regression())
            .await
            .is_ok()
    );

    // The cap also applies across chunks.
    let fake = Fake::new(|_| {
        Reply::json("").steps(vec![
            Step::Chunk(b"[".to_vec()),
            Step::Chunk(vec![b' '; 1023]),
            Step::Chunk(b"]".to_vec()),
        ])
    });
    assert_eq!(
        session(&cwa_auth(&fake), "session=chunked", &regression()).await,
        Err(AuthError::Unavailable)
    );

    // Garbled declared lengths are an unavailable authority; `int()` accepts
    // padding, signs and underscores, and an empty header means "undeclared".
    for (declared, expected) in [
        ("many", Err(AuthError::Unavailable)),
        ("2x", Err(AuthError::Unavailable)),
        ("1.5", Err(AuthError::Unavailable)),
        ("0x10", Err(AuthError::Unavailable)),
        ("-1", Err(AuthError::Unavailable)),
        ("1025", Err(AuthError::Unavailable)),
        ("", Ok(())),
        ("  ", Ok(())),
        (" 2 ", Ok(())),
        ("+2", Ok(())),
        ("0_2", Ok(())),
        ("\u{662}", Ok(())),
    ] {
        let fake = Fake::new(move |_| Reply::json("[]").header("content-length", declared));
        let result = session(&cwa_auth(&fake), "session=garbled-length", &regression()).await;
        assert_eq!(result.map(|_| ()), expected, "{declared:?}");
        assert_eq!(fake.dropped.load(Ordering::SeqCst), 1, "{declared:?}");
    }
}

/// test_auth.py::CWASessionAuthenticationTests::{test_streamed_body_has_an_absolute_deadline,
/// test_slow_authority_response_exceeds_the_probe_deadline,
/// test_streamed_chunks_are_validated_until_the_stream_completes,
/// test_streaming_past_the_deadline_is_cut_off_after_the_last_chunk}.
#[tokio::test]
async fn the_probe_deadline_covers_headers_and_the_whole_stream() {
    // A drip that outlives the 10 ms budget.
    let fake = Fake::new(|_| {
        Reply::json("").steps(vec![
            Step::Chunk(b"[".to_vec()),
            Step::Sleep(Duration::from_millis(50)),
            Step::Chunk(b"]".to_vec()),
        ])
    });
    let auth = cwa_with(&fake, &[("BT_CWA_AUTH_TIMEOUT_SECONDS", "0.01")]);
    assert_eq!(
        session(&auth, "session=slow-drip", &regression()).await,
        Err(AuthError::Unavailable)
    );
    assert_eq!(fake.dropped.load(Ordering::SeqCst), 1);

    // A slow answer (900 ms against a 300 ms budget).
    let fake = Fake::new(|_| Reply::json("[]").after(Duration::from_millis(900)));
    let auth = cwa_with(&fake, &[("BT_CWA_AUTH_TIMEOUT_SECONDS", "0.3")]);
    let started = Instant::now();
    assert_eq!(
        session(&auth, "session=slow", &regression()).await,
        Err(AuthError::Unavailable)
    );
    assert!(started.elapsed() < Duration::from_millis(700));

    // Empty chunks are skipped; the stream is validated to its end.
    let fake = Fake::new(|_| {
        Reply::json("").steps(vec![
            Step::Chunk(b"[".to_vec()),
            Step::Chunk(Vec::new()),
            Step::Chunk(b"]".to_vec()),
        ])
    });
    assert!(
        session(&cwa_auth(&fake), "session=empty-chunk", &regression())
            .await
            .is_ok()
    );
    assert_eq!(fake.dropped.load(Ordering::SeqCst), 1);

    // The reference's non-bytes chunk is a type error here; the equivalent
    // observable is a transport failure mid-stream.
    let fake = Fake::new(|_| Reply::json("").steps(vec![Step::Chunk(b"[".to_vec()), Step::Fail]));
    assert_eq!(
        session(&cwa_auth(&fake), "session=text-chunk", &regression()).await,
        Err(AuthError::Unavailable)
    );
    assert_eq!(fake.dropped.load(Ordering::SeqCst), 1);

    // The last chunk completed the document, but the stream dangles past the
    // deadline: the verdict is unavailable, not accepted.
    let fake = Fake::new(|_| {
        Reply::json("").steps(vec![
            Step::Chunk(b"[]".to_vec()),
            Step::Sleep(Duration::from_millis(350)),
        ])
    });
    let auth = cwa_with(&fake, &[("BT_CWA_AUTH_TIMEOUT_SECONDS", "0.3")]);
    assert_eq!(
        session(&auth, "session=dangling-stream", &regression()).await,
        Err(AuthError::Unavailable)
    );
    assert_eq!(fake.dropped.load(Ordering::SeqCst), 1);
}

/// test_auth.py::CWASessionAuthenticationTests::{test_missing_cookie_and_login_redirect_are_unauthorized,
/// test_upstream_failures_are_sanitized_as_unavailable,
/// test_cookie_header_without_a_selected_cookie_is_rejected_before_the_probe}
/// with the full status map: 401/403/3xx reject, everything else but 200 is
/// an unavailable authority. `AuthError` carries no authority text.
#[tokio::test]
async fn statuses_and_failures_map_to_rejected_or_unavailable_without_detail() {
    let fake = Fake::new(|_| Reply::with(302, "text/html", b""));
    let auth = cwa_auth(&fake);
    for headers in [
        HeaderMap::new(),
        headers_of(&[("cookie", "unrelated=cookie")]),
        headers_of(&[("cookie", "session=")]),
    ] {
        assert_eq!(
            decide(&auth, &headers, "127.0.0.1", Some(&regression())).await,
            Err(AuthError::Rejected)
        );
    }
    assert!(fake.probes().is_empty(), "no selected cookie, no probe");
    assert_eq!(
        session(&auth, "session=expired", &regression()).await,
        Err(AuthError::Rejected)
    );

    for status in [301, 302, 303, 307, 308, 399, 401, 403] {
        let fake = Fake::new(move |_| Reply::status(status));
        assert_eq!(
            session(&cwa_auth(&fake), "session=x", &regression()).await,
            Err(AuthError::Rejected),
            "{status}"
        );
    }
    for status in [100, 201, 204, 400, 404, 429, 500, 502, 503] {
        let fake = Fake::new(move |_| Reply::status(status));
        assert_eq!(
            session(&cwa_auth(&fake), "session=x", &regression()).await,
            Err(AuthError::Unavailable),
            "{status}"
        );
    }
    // A failed connection (the reference's ConnectionError("private ...")).
    let mut failing = Reply::json("[]");
    failing.fail = true;
    let failing = std::sync::Mutex::new(Some(failing));
    let fake = Fake::new(move |_| {
        failing.lock().unwrap().take().unwrap_or_else(|| {
            let mut again = Reply::json("[]");
            again.fail = true;
            again
        })
    });
    let error = session(&cwa_auth(&fake), "session=secret", &regression())
        .await
        .unwrap_err();
    assert_eq!(error, AuthError::Unavailable);
    assert_eq!(format!("{error:?}"), "Unavailable");
}

/// test_auth.py::CWASessionAuthenticationTests::{test_validation_is_cached_but_distinct_sessions_stay_isolated,
/// test_expired_validation_decisions_require_a_fresh_probe}.
#[tokio::test]
async fn validation_is_cached_bounded_isolated_and_expires() {
    let fake = Fake::ok();
    let auth = cwa_auth(&fake);
    let first = session(&auth, "session=one", &regression()).await.unwrap();
    let repeat = session(&auth, "session=one", &regression()).await.unwrap();
    let second = session(&auth, "session=two", &regression()).await.unwrap();
    assert_eq!(
        (first.as_str(), second.as_str()),
        (
            OPAQUE_ONE,
            "cwa-session:976881b09ebf25fe9ca003cb2d2a279ab99cdf31953498702969618c61ba47aa"
        )
    );
    assert_eq!(first, repeat);
    assert_eq!(fake.probes().len(), 2);
    let entries = |auth: &Authenticator| {
        auth.cwa
            .as_ref()
            .unwrap()
            .cache
            .state
            .lock()
            .unwrap()
            .entries
            .len()
    };
    session(&auth, "session=three", &regression())
        .await
        .unwrap();
    assert_eq!(entries(&auth), 2, "least recently used entry evicted");
    // `one` was evicted: it needs a fresh probe, `three` does not.
    session(&auth, "session=three", &regression())
        .await
        .unwrap();
    assert_eq!(fake.probes().len(), 3);
    session(&auth, "session=one", &regression()).await.unwrap();
    assert_eq!(fake.probes().len(), 4);

    // Rejections are cached as decisions too, until the TTL passes.
    let fake = Fake::new(|_| Reply::status(401));
    let auth = cwa_with(&fake, &[("BT_CWA_AUTH_CACHE_TTL_SECONDS", "0.2")]);
    for _ in 0..3 {
        assert_eq!(
            session(&auth, "session=gone", &regression()).await,
            Err(AuthError::Rejected)
        );
    }
    assert_eq!(fake.probes().len(), 1);
    tokio::time::sleep(Duration::from_millis(260)).await;
    assert_eq!(
        session(&auth, "session=gone", &regression()).await,
        Err(AuthError::Rejected)
    );
    assert_eq!(
        fake.probes().len(),
        2,
        "an expired decision needs a fresh probe"
    );
    // Unavailable verdicts are never cached.
    let fake = Fake::new(|_| Reply::status(500));
    let auth = cwa_auth(&fake);
    for _ in 0..2 {
        assert_eq!(
            session(&auth, "session=down", &regression()).await,
            Err(AuthError::Unavailable)
        );
    }
    assert_eq!(fake.probes().len(), 2);

    // `_ValidationCache` itself: a zero TTL never retains, a retained
    // negative verdict is still a verdict, and the LRU cap is exact.
    let expired = ValidationCache::new(0.0, 4);
    expired.put("decision", true);
    assert_eq!(expired.get("decision"), None);
    assert_eq!(lock(&expired.state).entries.len(), 0);
    let retained = ValidationCache::new(60.0, 4);
    retained.put("decision", false);
    assert_eq!(retained.get("decision"), Some(false));
    assert_eq!(lock(&retained.state).entries.len(), 1);
    let lru = ValidationCache::new(60.0, 2);
    lru.put("a", true);
    lru.put("b", true);
    assert_eq!(lru.get("a"), Some(true)); // a is now most recent
    lru.put("c", true);
    assert_eq!(
        (lru.get("a"), lru.get("b"), lru.get("c")),
        (Some(true), None, Some(true))
    );
}

/// test_auth.py::CWASessionAuthenticationTests::test_validation_cache_is_scoped_to_the_strong_session_context:
/// a verdict for one address/user-agent never answers another context, in
/// either order, and the subject is the same wherever the cookie is valid.
#[tokio::test]
async fn the_validation_cache_is_scoped_to_the_strong_session_context() {
    let accepted = binding("198.51.100.7", Some("Browser-A/1.0"));
    for rejected in [
        binding("198.51.100.7", Some("Browser-B/1.0")),
        binding("198.51.100.8", Some("Browser-A/1.0")),
    ] {
        let fake = Fake::new(strong("198.51.100.7", "Browser-A/1.0"));
        let auth = cwa_auth(&fake);
        assert_eq!(
            session(&auth, "session=shared", &accepted).await,
            Ok(OPAQUE_SHARED.to_owned())
        );
        assert_eq!(
            session(&auth, "session=shared", &rejected).await,
            Err(AuthError::Rejected)
        );
        assert_eq!(fake.probes().len(), 2, "positive first");

        let fake = Fake::new(strong("198.51.100.7", "Browser-A/1.0"));
        let auth = cwa_auth(&fake);
        assert_eq!(
            session(&auth, "session=shared", &rejected).await,
            Err(AuthError::Rejected)
        );
        assert_eq!(
            session(&auth, "session=shared", &accepted).await,
            Ok(OPAQUE_SHARED.to_owned())
        );
        assert_eq!(fake.probes().len(), 2, "negative first");
    }
}

/// test_auth.py::CWASessionAuthenticationTests::test_concurrent_validation_is_coalesced
/// and ::test_singleflight_coalesces_only_identical_strong_session_contexts.
#[tokio::test]
async fn concurrent_validation_coalesces_only_identical_contexts() {
    let fake = Fake::new(|_| Reply::json("[]").after(Duration::from_millis(150)));
    let auth = cwa_auth(&fake);
    let context = regression();
    let results =
        futures_util::future::join_all((0..8).map(|_| session(&auth, "session=same", &context)))
            .await;
    assert_eq!(fake.probes().len(), 1, "eight followers share one probe");
    let subjects: Vec<_> = results.into_iter().map(|r| r.unwrap()).collect();
    assert!(subjects.windows(2).all(|pair| pair[0] == pair[1]));

    // Different address / user agent: separate flights, same subject.
    let fake = Fake::new(|_| Reply::json("[]").after(Duration::from_millis(300)));
    let auth = cwa_with(&fake, &[("BT_CWA_AUTH_TIMEOUT_SECONDS", "2")]);
    let (a, b) = (
        binding("198.51.100.7", Some("Browser-A/1.0")),
        binding("198.51.100.8", Some("Browser-B/1.0")),
    );
    let (first, second) = tokio::join!(
        session(&auth, "session=shared", &a),
        session(&auth, "session=shared", &b)
    );
    assert_eq!(
        (first, second),
        (Ok(OPAQUE_SHARED.to_owned()), Ok(OPAQUE_SHARED.to_owned()))
    );
    let probes = fake.probes();
    assert_eq!(probes.len(), 2);
    let gap = probes[1]
        .started
        .saturating_duration_since(probes[0].started);
    assert!(
        gap < Duration::from_millis(150),
        "both probes were in flight together: {gap:?}"
    );
}

/// test_auth.py::CWASessionAuthenticationTests::test_flight_layer_failures_surface_as_unavailable
/// (capacity half): a full flight table fails the request as unavailable
/// before any probe; the follower deadline is `timeout + 250 ms` and is
/// unreachable here because the leader's probe is itself bounded by `timeout`.
#[tokio::test]
async fn a_full_flight_table_surfaces_as_unavailable_without_a_probe() {
    let fake = Fake::new(|_| Reply::json("[]").after(Duration::from_millis(200)));
    let auth = cwa_with(&fake, &[("BT_CWA_AUTH_MAX_INFLIGHT", "1")]);
    let context = regression();
    let (first, second) = tokio::join!(
        session(&auth, "session=one", &context),
        session(&auth, "session=two", &context)
    );
    assert_eq!(first, Ok(OPAQUE_ONE.to_owned()));
    assert_eq!(second, Err(AuthError::Unavailable));
    assert_eq!(fake.probes().len(), 1, "the refused flight never probed");
    // The slot frees once the flight completes.
    assert!(session(&auth, "session=two", &context).await.is_ok());
}

/// test_auth.py::CWASessionAuthenticationTests::test_flight_layer_failures_surface_as_unavailable
/// (timeout half, at the flight table itself): a follower that outwaits its
/// own deadline is unavailable, the leader still completes and caches
/// nothing in the table (`result_ttl_seconds=0`), and the follower's probe
/// never runs.
#[tokio::test]
async fn a_follower_that_outwaits_its_deadline_is_unavailable_and_the_leader_completes() {
    let flights = Arc::new(Flights {
        max: 2,
        active: Mutex::new(HashMap::new()),
    });
    let ran = Arc::new(AtomicUsize::new(0));
    let probe =
        |value: bool, ran: Arc<AtomicUsize>| -> BoxFuture<'static, Result<bool, AuthError>> {
            Box::pin(async move {
                ran.fetch_add(1, Ordering::SeqCst);
                tokio::time::sleep(Duration::from_millis(300)).await;
                Ok(value)
            })
        };
    let leader = {
        let (flights, ran) = (flights.clone(), ran.clone());
        tokio::spawn(async move {
            flights
                .run("key", Duration::from_secs(2), probe(true, ran))
                .await
        })
    };
    tokio::time::sleep(Duration::from_millis(30)).await;
    let follower = flights
        .run("key", Duration::from_millis(50), probe(false, ran.clone()))
        .await;
    assert_eq!(follower, Err(AuthError::Unavailable));
    assert_eq!(leader.await.unwrap(), Ok(true));
    assert_eq!(ran.load(Ordering::SeqCst), 1, "only the leader probed");
    // Nothing is retained after completion: the next caller leads again.
    assert_eq!(
        flights
            .run("key", Duration::from_secs(2), probe(false, ran.clone()))
            .await,
        Ok(false)
    );
    assert_eq!(ran.load(Ordering::SeqCst), 2);
}

/// test_auth.py::CWASessionAuthenticationTests::test_invalid_strong_session_bindings_fail_before_the_probe
/// (+ the in-bounds counterparts). The user agent is latin-1 text.
#[tokio::test]
async fn invalid_strong_session_bindings_fail_before_the_probe() {
    let fake = Fake::ok();
    let auth = cwa_auth(&fake);
    let headers = headers_of(&[("cookie", "session=secret")]);
    let invalid = [
        None,
        Some(binding("198.51.100.7, 203.0.113.8", Some("Browser/1.0"))),
        Some(binding(" 198.51.100.7", Some("Browser/1.0"))),
        Some(binding("198.51.100.7 ", Some("Browser/1.0"))),
        Some(binding("not-an-ip", Some("Browser/1.0"))),
        Some(binding("", Some("Browser/1.0"))),
        Some(binding("fe80::1%eth0", Some("Browser/1.0"))),
        Some(binding(&long("1", 65), Some("Browser/1.0"))),
        Some(binding("198.51.100.7", Some("Browser\rInjected"))),
        Some(binding("198.51.100.7", Some("Browser\u{7f}"))),
        Some(binding("198.51.100.7", Some("Browser-\u{2603}"))),
        Some(binding("198.51.100.7", Some(&long("A", 4097)))),
    ];
    for invalid in &invalid {
        assert_eq!(
            decide(&auth, &headers, "127.0.0.1", invalid.as_ref()).await,
            Err(AuthError::Rejected),
            "{invalid:?}"
        );
    }
    assert!(fake.probes().is_empty());
    for valid in [
        binding("198.51.100.7", Some(&long("A", 4096))),
        binding("198.51.100.7", Some("Caf\u{e9}")),
        binding("2001:db8::7", None),
        binding("198.51.100.7", Some("")),
    ] {
        assert!(
            session(&auth, "session=secret", &valid).await.is_ok(),
            "{valid:?}"
        );
    }
}

/// test_auth.py::CWASessionAuthenticationTests::test_absent_user_agent_probe_sends_no_user_agent_header
/// (and the absent/empty distinction of ::test_absent_and_empty_user_agents_are_distinct_on_the_wire
/// at the authenticator: the same subject, different probes). The wire half
/// is `absent_and_empty_user_agents_differ_on_the_wire`.
#[tokio::test]
async fn an_absent_user_agent_is_not_sent_and_not_confused_with_an_empty_one() {
    let fake = Fake::ok();
    let auth = cwa_auth(&fake);
    let absent = session(&auth, "session=shared", &binding("198.51.100.7", None)).await;
    let empty = session(&auth, "session=shared", &binding("198.51.100.7", Some(""))).await;
    assert_eq!(
        (absent.as_deref(), empty.as_deref()),
        (Ok(OPAQUE_SHARED), Ok(OPAQUE_SHARED))
    );
    let probes = fake.probes();
    assert_eq!(probes.len(), 2, "distinct decision keys");
    assert_eq!(probes[0].header("user-agent"), None);
    assert_eq!(probes[1].header("user-agent"), Some(""));
}

// ---------------------------------------------------------------------------
// CWASessionStableTenantTests / CWASessionProbeSelectionTests
// ---------------------------------------------------------------------------

/// test_auth.py::CWASessionStableTenantTests::{test_rotated_real_flask_sessions_of_one_user_share_one_tenant,
/// test_identifying_cookie_is_probed_alone, test_opaque_cookies_keep_the_per_credential_tenant,
/// test_rejected_identifying_session_is_not_widened, test_tenant_key_scopes_and_persists_subjects,
/// test_cwa_url_scopes_the_subject}. The reference used real Flask sessions
/// re-signed by a CWA 4.0.6 fixture; the authenticator never verifies a
/// signature, so the synthetic cookies differ in payload, timestamp and
/// signature exactly as a rotation does.
#[tokio::test]
async fn stable_user_tenants_survive_session_rotation() {
    let fake = Fake::new(strong("198.51.100.7", "Regression-Browser/1.0"));
    let auth = cwa_auth(&fake);
    let first = session(&auth, &format!("session={SESSION3}"), &regression())
        .await
        .unwrap();
    let rotated = session(&auth, &format!("session={SESSION3_ROTATED}"), &regression())
        .await
        .unwrap();
    let other = session(&auth, &format!("session={SESSION4}"), &regression())
        .await
        .unwrap();
    assert_eq!(
        (first.as_str(), rotated.as_str(), other.as_str()),
        (USER3, USER3, USER4)
    );
    assert_ne!(
        first, "cwa-user:3",
        "the digest never embeds the raw user id"
    );
    assert!(first.starts_with("cwa-user:"));

    // An identifying cookie is probed alone, never with its opaque sibling.
    let fake = Fake::new(strong("198.51.100.7", "Regression-Browser/1.0"));
    let subject = session(
        &cwa_auth(&fake),
        &format!("session={SESSION3}; remember_token=opaque"),
        &regression(),
    )
    .await
    .unwrap();
    assert_eq!(subject, USER3);
    assert_eq!(fake.cookies(), vec![format!("session={SESSION3}")]);

    // A session that names no user keeps the per-credential tenant.
    let fake = Fake::new(strong("198.51.100.7", "Regression-Browser/1.0"));
    let legacy = format!("session={FIXTURE_USER_COOKIE}");
    assert_eq!(
        session(&cwa_auth(&fake), &legacy, &regression()).await,
        Ok(FIXTURE_USER.to_owned())
    );
    assert_eq!(fake.cookies(), vec![legacy]);

    // A rejected identifying session is not widened into a combined probe.
    let fake = Fake::new(strong("198.51.100.7", "Regression-Browser/1.0"));
    assert_eq!(
        session(
            &cwa_auth(&fake),
            &format!("session={SESSION3}"),
            &binding("198.51.100.7", Some("Other-Browser/1.0")),
        )
        .await,
        Err(AuthError::Rejected)
    );
    assert_eq!(fake.cookies(), vec![format!("session={SESSION3}")]);

    // The tenant key and the CWA URL scope the subject.
    let fake = Fake::new(strong("198.51.100.7", "Regression-Browser/1.0"));
    let cookie = format!("session={SESSION3}");
    let other_key = Authenticator::new(
        &cwa_settings(&[]),
        AuthKeys {
            cwa_tenant: Some([b'j'; 32]),
            reader: None,
        },
        fake.clone(),
    );
    assert_eq!(
        session(&other_key, &cookie, &regression()).await,
        Ok(USER3_KEY_J.to_owned())
    );
    let other_url = cwa_with(
        &fake,
        &[(
            "BT_CWA_AUTH_URL",
            "http://calibre-web-2:8083/ajax/emailstat",
        )],
    );
    assert_eq!(
        session(&other_url, &cookie, &regression()).await,
        Ok(USER3_OTHER_URL.to_owned())
    );
    assert_eq!(
        session(&cwa_auth(&fake), &cookie, &regression()).await,
        Ok(USER3.to_owned())
    );
}

/// Probe-selection helper: the authority accepts cookies by predicate.
fn selecting(accept: impl Fn(&str) -> bool + Send + Sync + 'static) -> Arc<Fake> {
    Fake::new(move |probe| {
        if accept(&probe.cookie()) {
            Reply::json("[{\"error\": null}]")
        } else {
            Reply::login_page()
        }
    })
}

/// test_auth.py::CWASessionProbeSelectionTests::{test_both_identifying_cookies_rejected_makes_no_combined_probe,
/// test_rejected_session_falls_back_to_the_remember_token_subject,
/// test_rejected_session_with_opaque_remember_uses_the_combined_probe,
/// test_quoted_cookie_values_stay_opaque, test_custom_cookie_names_are_never_identifying}.
/// Probe order is the configured cookie order, not the request order.
#[tokio::test]
async fn probe_selection_matches_the_frozen_reference() {
    let session_cookie = format!("session={SESSION3}");
    let remember = format!("remember_token={REMEMBER3}");

    // Both identifying cookies rejected: two single probes, no combined one.
    for header in [
        format!("{session_cookie}; {remember}"),
        format!("{remember}; {session_cookie}"),
    ] {
        let fake = selecting(|_| false);
        assert_eq!(
            session(&cwa_auth(&fake), &header, &regression()).await,
            Err(AuthError::Rejected)
        );
        assert_eq!(
            fake.cookies(),
            vec![session_cookie.clone(), remember.clone()]
        );
    }

    // A rejected session falls back to the remember token: the same user,
    // the same tenant as the session alone would have had.
    let accepted = remember.clone();
    let fake = selecting(move |cookie| cookie == accepted);
    let via_remember = session(
        &cwa_auth(&fake),
        &format!("{session_cookie}; {remember}"),
        &regression(),
    )
    .await
    .unwrap();
    assert_eq!(
        fake.cookies(),
        vec![session_cookie.clone(), remember.clone()]
    );
    let via_session = session(
        &cwa_auth(&selecting(|_| true)),
        &session_cookie,
        &regression(),
    )
    .await
    .unwrap();
    assert_eq!(
        (via_remember.as_str(), via_session.as_str()),
        (USER3, USER3)
    );

    // An opaque remember token means the combined probe is still needed.
    let combined = format!("{session_cookie}; remember_token=opaque");
    let wanted = combined.clone();
    let fake = selecting(move |cookie| cookie == wanted);
    assert_eq!(
        session(&cwa_auth(&fake), &combined, &regression()).await,
        Ok(SESSION3_PLUS_OPAQUE_REMEMBER.to_owned())
    );
    assert_eq!(fake.cookies(), vec![session_cookie.clone(), combined]);

    // Quoted values stay opaque (CWA reads them byte for byte unquoted).
    let quoted = format!("session=\"{SESSION3}\"");
    let fake = selecting(|_| true);
    assert_eq!(
        session(&cwa_auth(&fake), &quoted, &regression()).await,
        Ok(QUOTED_SESSION3.to_owned())
    );
    assert_eq!(fake.cookies(), vec![quoted]);

    // Custom cookie names are never identifying.
    let custom = format!("cwa_sid={CUSTOM_NAME_COOKIE}");
    let fake = selecting(|_| true);
    let auth = cwa_with(&fake, &[("BT_CWA_AUTH_COOKIE_NAMES", "cwa_sid")]);
    assert_eq!(
        session(&auth, &custom, &regression()).await,
        Ok(CUSTOM_NAME.to_owned())
    );
    assert_eq!(fake.cookies(), vec![custom]);
}

/// test_auth.py::CWASessionStableTenantTests::{test_environment_keeps_one_private_tenant_key_beside_the_cache,
/// test_invalid_configuration_writes_no_tenant_key,
/// test_unwritable_data_directory_fails_closed_without_a_tenant_key,
/// test_operator_group_access_creates_a_group_readable_key} for the library
/// path the worker uses (`load_or_create_key`). Candidate adaptation: the key
/// lives in the private data root (not beside `DB_PATH`), is created only
/// after the configuration validates (`runtime_m4_tests`), and never has an
/// operator-group mode (that library mode is exercised by `storage_contract`).
#[tokio::test]
async fn the_cwa_tenant_key_is_one_private_persistent_file() {
    use crate::private_artifacts::{KeyKind, load_or_create_key};
    use std::os::unix::fs::{DirBuilderExt, MetadataExt};
    let root = std::env::temp_dir().join(format!("bth-m4-key-{}", uuid::Uuid::new_v4()));
    std::fs::DirBuilder::new()
        .mode(0o700)
        .create(&root)
        .unwrap();
    let first = load_or_create_key(&root, KeyKind::CwaTenant, false).unwrap();
    let second = load_or_create_key(&root, KeyKind::CwaTenant, false).unwrap();
    assert_eq!(first, second);
    let meta = std::fs::metadata(root.join("cwa_tenant_key")).unwrap();
    assert_eq!(
        (meta.len(), meta.mode() & 0o7777, meta.nlink()),
        (32, 0o600, 1)
    );
    assert!(
        !root.join("tenant_key").exists(),
        "the reader tenant key is separate"
    );
    assert_eq!(std::fs::read_dir(&root).unwrap().count(), 1);

    // Two authenticators over the persisted key agree on the tenant.
    let fake = Fake::ok();
    let build = || {
        Authenticator::new(
            &cwa_settings(&[]),
            AuthKeys {
                cwa_tenant: Some(load_or_create_key(&root, KeyKind::CwaTenant, false).unwrap()),
                reader: None,
            },
            fake.clone(),
        )
    };
    let cookie = format!("session={SESSION3}");
    assert_eq!(
        session(&build(), &cookie, &regression()).await,
        session(&build(), &cookie, &regression()).await
    );

    // A key of any other size, or a loose mode, is refused (never repaired).
    for length in [0usize, 31, 33] {
        std::fs::write(root.join("cwa_tenant_key"), vec![7u8; length]).unwrap();
        std::fs::set_permissions(
            root.join("cwa_tenant_key"),
            std::os::unix::fs::PermissionsExt::from_mode(0o600),
        )
        .unwrap();
        assert!(
            load_or_create_key(&root, KeyKind::CwaTenant, false).is_err(),
            "{length}"
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// ReaderSessionModeTests (configuration wiring and the identity contract)
// ---------------------------------------------------------------------------

fn reader_env() -> Vec<(&'static str, &'static str)> {
    vec![
        ("BT_AUTH_MODE", "reader_session"),
        ("BT_READER_TYPE", "cwa"),
        ("BT_READER_AUTH_URL", CWA),
        ("BT_READER_VERSION", "4.0.6"),
        (
            "BT_READER_CONNECTOR_ID",
            "01234567-89ab-4cde-8123-0123456789ab",
        ),
        ("BT_PUBLIC_ORIGIN", ORIGIN),
    ]
}

/// test_auth.py::ReaderSessionModeTests::{test_environment_wires_a_real_broker_or_fails_closed_as_config,
/// test_broker_outcomes_map_to_opaque_identities_or_fail_closed}. The
/// environment builds a real broker or fails as configuration; an accepted
/// session yields an opaque `reader-session:cwa:` identity without roles,
/// every other request is rejected without detail. `Broker::authenticate`
/// has no unavailable outcome (nor has the reference's), so the stubbed
/// `BrokerUnavailable` mapping has no concrete trigger; the 503 reader paths
/// are the reader scenarios' exchange steps. Broker internals belong to the
/// reader-session tests.
#[tokio::test]
async fn reader_session_mode_wires_a_real_broker_and_maps_outcomes() {
    let settings = AuthSettings::parse(&env(&reader_env())).unwrap();
    assert_eq!(settings.mode.name(), "reader_session");
    assert!(settings.broker.is_some());
    assert!(settings.cwa.is_none());
    let mut unsupported = reader_env();
    unsupported.push(("BT_READER_TYPE", "unsupported"));
    let error = AuthSettings::parse(&env(&unsupported)).err().unwrap();
    assert!(error.0.contains("BT_READER_TYPE"), "{}", error.0);

    let fake = Fake::new(|_| Reply::json("[]"));
    let auth = Authenticator::new(
        &settings,
        AuthKeys {
            cwa_tenant: None,
            reader: Some(([1; 32], [2; 32])),
        },
        fake.clone(),
    );
    assert_eq!(auth.mode.name(), "reader_session");
    let context = regression();
    let exchange = headers_of(&[("origin", ORIGIN), ("cookie", "session=opaque-ok")]);
    let issued = auth
        .broker
        .as_ref()
        .unwrap()
        .exchange(&exchange, &context)
        .await
        .unwrap();
    let token = issued
        .set_cookie
        .strip_prefix("__Host-bt-session=")
        .and_then(|rest| rest.split(';').next())
        .unwrap()
        .to_owned();
    let (subject, roles) = decide(
        &auth,
        &headers_of(&[("cookie", &format!("__Host-bt-session={token}"))]),
        "127.0.0.1",
        Some(&context),
    )
    .await
    .unwrap();
    assert!(subject.starts_with("reader-session:cwa:"), "{subject}");
    assert!(roles.is_empty());
    for (headers, binding) in [
        (HeaderMap::new(), Some(&context)),
        (
            headers_of(&[("cookie", "__Host-bt-session=missing")]),
            Some(&context),
        ),
        (
            headers_of(&[("cookie", &format!("__Host-bt-session={token}"))]),
            None,
        ),
        (
            headers_of(&[
                ("cookie", &format!("__Host-bt-session={token}")),
                ("authorization", "Bearer x"),
            ]),
            Some(&context),
        ),
    ] {
        assert_eq!(
            decide(&auth, &headers, "127.0.0.1", binding).await,
            Err(AuthError::Rejected)
        );
    }
}

/// PARITY FIX (found by the address vectors above). The reader-session
/// exchange re-sends the binding's address as `X-Forwarded-For` in
/// `ipaddress` `.compressed` form (`_binding_parts`), unlike the legacy
/// `cwa_session` probe, which replays the validated text verbatim. The
/// reference interpreter prints an IPv4-mapped address with a dotted tail;
/// the candidate used hextets (`::ffff:102:304`).
#[tokio::test]
async fn the_reader_exchange_sends_the_compressed_binding_address() {
    for (address, expected) in [
        ("::ffff:1.2.3.4", "::ffff:1.2.3.4"),
        ("::FFFF:102:304", "::ffff:1.2.3.4"),
        ("2001:DB8:0:0:0:0:0:7", "2001:db8::7"),
        ("2001:db8:0:0:1:0:0:1", "2001:db8::1:0:0:1"),
        ("::", "::"),
        ("198.51.100.7", "198.51.100.7"),
    ] {
        let fake = Fake::new(|_| Reply::json("[]"));
        let settings = AuthSettings::parse(&env(&reader_env())).unwrap();
        let auth = Authenticator::new(
            &settings,
            AuthKeys {
                cwa_tenant: None,
                reader: Some(([1; 32], [2; 32])),
            },
            fake.clone(),
        );
        auth.broker
            .as_ref()
            .unwrap()
            .exchange(
                &headers_of(&[("origin", ORIGIN), ("cookie", "session=opaque-ok")]),
                &binding(address, Some("agent")),
            )
            .await
            .unwrap();
        let probes = fake.probes();
        assert_eq!(
            probes[0].header("x-forwarded-for"),
            Some(expected),
            "{address}"
        );
    }
}

// ---------------------------------------------------------------------------
// ServerAuthenticationIntegrationTests: proxy trust and the CWA binding
// ---------------------------------------------------------------------------

fn trust(networks: &[&str], host: &str, legacy: bool) -> ProxyTrust {
    let networks: Vec<String> = networks.iter().map(|n| (*n).to_owned()).collect();
    ProxyTrust::new(&networks, host, legacy)
}

/// test_auth.py::ServerAuthenticationIntegrationTests::test_managed_proxy_alias_is_the_only_dns_peer_allowed_to_supply_xff.
/// The managed alias is `localhost` (it resolves to 127.0.0.1 and ::1 only):
/// the last X-Forwarded-For hop counts for the alias peer and for no other.
#[tokio::test]
async fn only_the_managed_alias_peer_may_supply_the_client_hop() {
    let proxy = trust(&[], "localhost", false);
    let chain = headers_of(&[("x-forwarded-for", "203.0.113.9, 198.51.100.7")]);
    assert_eq!(proxy.client_ip("127.0.0.1", &chain).await, "198.51.100.7");
    assert_eq!(
        proxy
            .client_ip(
                "127.0.0.2",
                &headers_of(&[("x-forwarded-for", "198.51.100.8")])
            )
            .await,
        "127.0.0.2"
    );
    assert_eq!(
        proxy.client_ip("127.0.0.1", &HeaderMap::new()).await,
        "127.0.0.1"
    );
}

/// test_auth.py::ServerAuthenticationIntegrationTests::{test_cwa_session_binding_uses_the_managed_proxy_observed_peer,
/// test_cwa_session_binding_allows_an_exact_trusted_proxy_address,
/// test_cwa_session_direct_binding_rejects_spoofed_xff_and_legacy_trust,
/// test_cwa_session_rejects_a_broad_rate_limit_cidr_as_auth_authority,
/// test_cwa_session_direct_binding_uses_the_socket_peer_without_xff,
/// test_cwa_session_managed_proxy_path_fails_closed_without_clean_xff}.
#[tokio::test]
async fn the_cwa_binding_trusts_only_the_managed_alias_or_an_exact_peer() {
    let agent = [("user-agent", "Regression-Browser/1.0")];
    let with = |xff: Option<&str>| {
        let mut pairs = agent.to_vec();
        if let Some(xff) = xff {
            pairs.push(("x-forwarded-for", xff));
        }
        headers_of(&pairs)
    };
    // Managed alias: the observed client from X-Forwarded-For, plus the UA.
    let alias = trust(&[], "localhost", false);
    assert_eq!(
        alias
            .binding("127.0.0.1", &with(Some("198.51.100.7")))
            .await,
        Ok(binding("198.51.100.7", Some("Regression-Browser/1.0")))
    );
    // ...and it fails closed without one clean address.
    for xff in [
        None,
        Some("198.51.100.7, 203.0.113.8"),
        Some("not-an-ip"),
        Some(""),
        Some(" 198.51.100.7"),
    ] {
        assert_eq!(
            alias.binding("127.0.0.1", &with(xff)).await,
            Err(AuthError::Rejected),
            "{xff:?}"
        );
    }
    // Any other peer may not supply it.
    assert_eq!(
        alias
            .binding("127.0.0.2", &with(Some("198.51.100.7")))
            .await,
        Err(AuthError::Rejected)
    );
    // An exact /32 entry may supply it; the same entry demands it.
    let exact = trust(&["172.30.39.3/32"], "", false);
    assert_eq!(
        exact
            .binding("172.30.39.3", &with(Some("198.51.100.7")))
            .await
            .unwrap()
            .remote_addr,
        "198.51.100.7"
    );
    assert_eq!(
        exact.binding("172.30.39.3", &with(None)).await,
        Err(AuthError::Rejected)
    );
    // A broad rate-limit CIDR is never authentication authority.
    let broad = trust(&["172.30.0.0/16"], "", false);
    assert_eq!(
        broad
            .binding("172.30.39.3", &with(Some("198.51.100.7")))
            .await,
        Err(AuthError::Rejected)
    );
    //   ...but without X-Forwarded-For the socket peer is the context.
    assert_eq!(
        broad.binding("172.30.39.3", &with(None)).await,
        Ok(binding("172.30.39.3", Some("Regression-Browser/1.0")))
    );
    // Direct: no X-Forwarded-For means the socket peer; a spoofed one is
    // refused even under the legacy BT_TRUST_PROXY switch.
    let direct = trust(&[], "", true);
    assert_eq!(
        direct
            .binding(
                "198.51.100.55",
                &headers_of(&[("user-agent", "Direct-Browser/1.0")])
            )
            .await,
        Ok(binding("198.51.100.55", Some("Direct-Browser/1.0")))
    );
    assert_eq!(
        direct
            .binding(
                "198.51.100.55",
                &headers_of(&[("x-forwarded-for", "203.0.113.99")])
            )
            .await,
        Err(AuthError::Rejected)
    );
    // No user agent at all stays absent (not empty).
    assert_eq!(
        direct.binding("198.51.100.55", &HeaderMap::new()).await,
        Ok(binding("198.51.100.55", None))
    );
    // A malformed or scoped peer never becomes a binding.
    for peer in ["", "not-an-ip", "fe80::1%eth0", " 127.0.0.1"] {
        assert_eq!(
            direct.binding(peer, &HeaderMap::new()).await,
            Err(AuthError::Rejected),
            "{peer:?}"
        );
    }
    // The reference's `_client_ip`: legacy trust honours the last hop of any peer.
    assert_eq!(
        direct
            .client_ip(
                "198.51.100.55",
                &headers_of(&[("x-forwarded-for", "203.0.113.99")])
            )
            .await,
        "203.0.113.99"
    );
}

// ---------------------------------------------------------------------------
// Wire behaviour of the real authority client (loopback sockets)
// ---------------------------------------------------------------------------

/// A scripted loopback authority: connection `n` receives script `n` (the
/// last script repeats); every request head is recorded verbatim.
async fn wire(scripts: Vec<Vec<(Duration, Vec<u8>)>>) -> (u16, Arc<Mutex<Vec<String>>>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let seen = Arc::new(Mutex::new(Vec::new()));
    let log = seen.clone();
    tokio::spawn(async move {
        let mut index = 0;
        while let Ok((mut socket, _)) = listener.accept().await {
            let script = scripts[index.min(scripts.len() - 1)].clone();
            index += 1;
            let log = log.clone();
            tokio::spawn(async move {
                let mut head = Vec::new();
                let mut buf = [0u8; 2048];
                while !head.windows(4).any(|w| w == b"\r\n\r\n") {
                    match socket.read(&mut buf).await {
                        Ok(0) | Err(_) => break,
                        Ok(n) => head.extend_from_slice(&buf[..n]),
                    }
                }
                log.lock()
                    .unwrap()
                    .push(String::from_utf8_lossy(&head).into_owned());
                for (delay, bytes) in script {
                    tokio::time::sleep(delay).await;
                    if socket.write_all(&bytes).await.is_err() {
                        return;
                    }
                }
                let _ = socket.shutdown().await;
            });
        }
    });
    (port, seen)
}

fn http_json(body: &str) -> Vec<(Duration, Vec<u8>)> {
    vec![(
        Duration::ZERO,
        format!(
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        )
        .into_bytes(),
    )]
}

fn real_auth(port: u16, extra: &[(&str, &str)]) -> Authenticator {
    let url = format!("http://127.0.0.1:{port}/ajax/emailstat");
    let mut pairs = vec![
        ("BT_CWA_AUTH_URL", url.as_str()),
        ("BT_CWA_AUTH_TIMEOUT_SECONDS", "1"),
    ];
    pairs.extend_from_slice(extra);
    Authenticator::new(
        &cwa_settings(&pairs),
        AuthKeys {
            cwa_tenant: Some(KEY),
            reader: None,
        },
        Arc::new(HttpAuthority),
    )
}

fn header_lines(request: &str) -> Vec<String> {
    request
        .lines()
        .skip(1)
        .take_while(|l| !l.is_empty())
        .map(|l| l.to_ascii_lowercase())
        .collect()
}

/// test_auth.py::CWASessionAuthenticationTests::test_absent_and_empty_user_agents_are_distinct_on_the_wire
/// (scenario `cwa-session-stable-tenants-and-probe-selection` steps 12 and
/// 13 observe the same on the candidate binary) and
/// ::test_default_transport_ignores_environment_proxies_and_closes_session
/// (observable half): the request is origin-form with the endpoint's own
/// Host, so no proxy semantics exist; the transport reads no proxy
/// environment at all, and each probe uses a fresh connection.
#[tokio::test]
async fn absent_and_empty_user_agents_differ_on_the_wire() {
    let (port, seen) = wire(vec![http_json("[]")]).await;
    let auth = real_auth(port, &[]);
    let absent = session(&auth, "session=shared", &binding("198.51.100.7", None)).await;
    let empty = session(&auth, "session=shared", &binding("198.51.100.7", Some(""))).await;
    assert_eq!(
        (absent.as_deref(), empty.as_deref()),
        (Ok(OPAQUE_SHARED), Ok(OPAQUE_SHARED))
    );
    let requests = seen.lock().unwrap().clone();
    assert_eq!(requests.len(), 2, "one connection per probe");
    let first = header_lines(&requests[0]);
    let second = header_lines(&requests[1]);
    assert!(
        requests[0].starts_with("GET /ajax/emailstat HTTP/1.1\r\n"),
        "{requests:?}"
    );
    assert!(first.contains(&format!("host: 127.0.0.1:{port}")));
    assert!(first.contains(&"cookie: session=shared".to_owned()));
    assert!(first.contains(&"x-forwarded-for: 198.51.100.7".to_owned()));
    assert!(first.contains(&"accept: application/json".to_owned()));
    assert!(
        !first.iter().any(|l| l.starts_with("user-agent")),
        "{first:?}"
    );
    assert!(
        second.contains(&"user-agent:".to_owned()) || second.contains(&"user-agent: ".to_owned()),
        "{second:?}"
    );
}

/// test_auth.py::CWASessionAuthenticationTests::test_valid_session_forwards_only_selected_cookies_without_redirects
/// (`allow_redirects=False`): a login redirect is a rejection and the
/// `Location` target is never contacted, with the credential or without.
#[tokio::test]
async fn authority_redirects_are_not_followed_on_the_wire() {
    let (target, target_seen) = wire(vec![http_json("[]")]).await;
    let redirect = format!(
        "HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{target}/ajax/emailstat\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    );
    let (port, seen) = wire(vec![vec![(Duration::ZERO, redirect.into_bytes())]]).await;
    let auth = real_auth(port, &[]);
    assert_eq!(
        session(&auth, "session=expired", &regression()).await,
        Err(AuthError::Rejected)
    );
    tokio::time::sleep(Duration::from_millis(150)).await;
    assert_eq!(seen.lock().unwrap().len(), 1);
    assert!(
        target_seen.lock().unwrap().is_empty(),
        "the redirect target was contacted"
    );
}

/// test_auth.py::CWASessionAuthenticationTests::{test_authority_transport_applies_remaining_time_to_buffered_reads,
/// test_real_authority_clients_read_through_the_absolute_deadline}.
/// The Python `_DeadlineSocket` internals have no counterpart; the observable
/// contract is that the real client, for the legacy authenticator and for the
/// reader-session exchange alike, gives up at the absolute deadline even when
/// bytes keep arriving inside the inactivity window. (Provider-side
/// equivalents: `transport_behavior_tests`.)
#[tokio::test]
async fn the_real_authority_client_reads_through_the_absolute_deadline() {
    // Headers at once, then a body dripped far past the 300 ms budget.
    let mut script = vec![(
        Duration::ZERO,
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 400\r\n\r\n["
            .to_vec(),
    )];
    script.extend((0..80).map(|_| (Duration::from_millis(25), b" ".to_vec())));
    let (port, _) = wire(vec![script.clone()]).await;
    let auth = real_auth(port, &[("BT_CWA_AUTH_TIMEOUT_SECONDS", "0.3")]);
    let started = Instant::now();
    assert_eq!(
        session(&auth, "session=drip", &regression()).await,
        Err(AuthError::Unavailable)
    );
    assert!(
        started.elapsed() < Duration::from_millis(900),
        "{:?}",
        started.elapsed()
    );

    // Headers dripped one byte at a time.
    let head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n[]";
    let (port, _) = wire(vec![
        head.iter()
            .map(|b| (Duration::from_millis(15), vec![*b]))
            .collect(),
    ])
    .await;
    let auth = real_auth(port, &[("BT_CWA_AUTH_TIMEOUT_SECONDS", "0.3")]);
    let started = Instant::now();
    assert_eq!(
        session(&auth, "session=slow-headers", &regression()).await,
        Err(AuthError::Unavailable)
    );
    assert!(
        started.elapsed() < Duration::from_millis(900),
        "{:?}",
        started.elapsed()
    );

    // The reader-session exchange uses the same client and deadline.
    let (port, _) = wire(vec![script]).await;
    let url = format!("http://127.0.0.1:{port}/ajax/emailstat");
    let mut pairs = reader_env();
    pairs.push(("BT_READER_AUTH_URL", &url));
    pairs.push(("BT_READER_AUTH_TIMEOUT_SECONDS", "0.3"));
    let settings = AuthSettings::parse(&env(&pairs)).unwrap();
    let auth = Authenticator::new(
        &settings,
        AuthKeys {
            cwa_tenant: None,
            reader: Some(([1; 32], [2; 32])),
        },
        Arc::new(HttpAuthority),
    );
    let started = Instant::now();
    let outcome = auth
        .broker
        .as_ref()
        .unwrap()
        .exchange(
            &headers_of(&[("origin", ORIGIN), ("cookie", "session=drip")]),
            &regression(),
        )
        .await;
    assert_eq!(outcome.err(), Some(BrokerError::Unavailable));
    assert!(
        started.elapsed() < Duration::from_millis(900),
        "{:?}",
        started.elapsed()
    );
}

// ---------------------------------------------------------------------------
// Recorded reference tables (one row per line; not reformatted)
// ---------------------------------------------------------------------------

type Row = (&'static str, Vec<(&'static str, String)>, Expect);

/// `RequestAuthenticator.from_environment` outcomes (see the test above).
#[rustfmt::skip]
fn config_rows() -> Vec<Row> {
    vec![
        ("default mode is fail-closed token auth", vec![], Expect::Error("BT_API_TOKEN is required in token mode")),
        ("token mode empty token", vec![("BT_AUTH_MODE", lit("token")), ("BT_API_TOKEN", lit(""))], Expect::Error("BT_API_TOKEN is required in token mode")),
        ("disabled must be explicit", vec![("BT_AUTH_MODE", lit("disabled"))], Expect::Error("BT_AUTH_MODE=disabled requires BT_ALLOW_INSECURE_AUTH=true")),
        ("disabled explicit false", vec![("BT_AUTH_MODE", lit("disabled")), ("BT_ALLOW_INSECURE_AUTH", lit("no"))], Expect::Error("BT_AUTH_MODE=disabled requires BT_ALLOW_INSECURE_AUTH=true")),
        ("disabled explicit padded yes", vec![("BT_AUTH_MODE", lit(" Disabled ")), ("BT_ALLOW_INSECURE_AUTH", lit(" YES "))], Expect::Mode("disabled")),
        ("disabled explicit one", vec![("BT_AUTH_MODE", lit("disabled")), ("BT_ALLOW_INSECURE_AUTH", lit("1"))], Expect::Mode("disabled")),
        ("disabled outranks every later error", vec![("BT_AUTH_MODE", lit("disabled")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("x"))], Expect::Error("BT_AUTH_MODE=disabled requires BT_ALLOW_INSECURE_AUTH=true")),
        ("invalid mode", vec![("BT_AUTH_MODE", lit("magic"))], Expect::Error("BT_AUTH_MODE must be one of ['cwa_session', 'disabled', 'forwarded', 'reader_session', 'token']")),
        ("mode is case folded and stripped", vec![("BT_AUTH_MODE", lit("  TOKEN ")), ("BT_API_TOKEN", lit("correct-horse"))], Expect::Mode("token")),
        ("cwa file url", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("file:///etc/passwd"))], Expect::Error("BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint")),
        ("cwa bad port", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:bad/ajax/emailstat"))], Expect::Error("BT_CWA_AUTH_URL must be an http(s) URL")),
        ("cwa wrong path", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ping"))], Expect::Error("BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint")),
        ("cwa query", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat?public=1"))], Expect::Error("BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint")),
        ("cwa fragment", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat#x"))], Expect::Error("BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint")),
        ("cwa userinfo", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://user:pw@calibre-web:8083/ajax/emailstat"))], Expect::Error("BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint")),
        ("cwa trailing slash path", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat/"))], Expect::Error("BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint")),
        ("cwa uppercase scheme", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("HTTP://calibre-web:8083/ajax/emailstat"))], Expect::Mode("cwa_session")),
        ("cwa missing host", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http:///ajax/emailstat"))], Expect::Error("BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint")),
        ("cwa url missing", vec![("BT_AUTH_MODE", lit("cwa_session"))], Expect::Error("BT_CWA_AUTH_URL is required in cwa_session mode")),
        ("cwa url leading space", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit(" http://calibre-web:8083/ajax/emailstat"))], Expect::Error("BT_CWA_AUTH_URL must be a clean absolute URL")),
        ("cwa url trailing newline", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat\n"))], Expect::Error("BT_CWA_AUTH_URL must be a clean absolute URL")),
        ("cwa url embedded tab", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat\t"))], Expect::Error("BT_CWA_AUTH_URL must be a clean absolute URL")),
        ("cwa max response zero", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_CWA_AUTH_MAX_RESPONSE_BYTES", lit("0"))], Expect::Error("BT_CWA_AUTH_MAX_RESPONSE_BYTES must be a positive integer")),
        ("cwa max response word", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_CWA_AUTH_MAX_RESPONSE_BYTES", lit("many"))], Expect::Error("BT_CWA_AUTH_MAX_RESPONSE_BYTES must be a positive integer")),
        ("cwa unsafe operator token", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_API_TOKEN", lit("unsafe operator token"))], Expect::Error("BT_API_TOKEN must be a printable ASCII token without spaces")),
        ("cwa token with snowman", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_API_TOKEN", lit("snowman-\u{2603}"))], Expect::Error("BT_API_TOKEN must be a printable ASCII token without spaces")),
        ("token with newline", vec![("BT_API_TOKEN", lit("line\nbreak"))], Expect::Error("BT_API_TOKEN must be a printable ASCII token without spaces")),
        ("token too long", vec![("BT_API_TOKEN", long("a", 4097))], Expect::Error("BT_API_TOKEN must be a printable ASCII token without spaces")),
        ("token max length ok", vec![("BT_API_TOKEN", long("a", 4096))], Expect::Mode("token")),
        ("forwarded without proxies", vec![("BT_AUTH_MODE", lit("forwarded")), ("BT_IDENTITY_TRUSTED_PROXIES", lit(""))], Expect::Error("BT_IDENTITY_TRUSTED_PROXIES is required in forwarded mode")),
        ("forwarded wide v4", vec![("BT_AUTH_MODE", lit("forwarded")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("10.42.0.0/16"))], Expect::Error("BT_IDENTITY_TRUSTED_PROXIES must contain only exact /32 or /128 peers")),
        ("forwarded wide v6", vec![("BT_AUTH_MODE", lit("forwarded")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("2001:db8::/64"))], Expect::Error("BT_IDENTITY_TRUSTED_PROXIES must contain only exact /32 or /128 peers")),
        ("forwarded exact v4 ok", vec![("BT_AUTH_MODE", lit("forwarded")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("10.42.8.9/32, 127.0.0.1"))], Expect::Mode("forwarded")),
        ("forwarded host bits ok", vec![("BT_AUTH_MODE", lit("forwarded")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("10.42.8.9/255.255.255.255"))], Expect::Mode("forwarded")),
        ("forwarded exact v6 ok", vec![("BT_AUTH_MODE", lit("forwarded")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("::1/128"))], Expect::Mode("forwarded")),
        ("forwarded wide outranks bad subject header", vec![("BT_AUTH_MODE", lit("forwarded")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("10.0.0.0/8")), ("BT_FORWARDED_SUBJECT_HEADER", lit("Bad Header"))], Expect::Error("BT_IDENTITY_TRUSTED_PROXIES must contain only exact /32 or /128 peers")),
        ("timeout word", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("soon"))], Expect::Error("BT_CWA_AUTH_TIMEOUT_SECONDS must be a finite positive number")),
        ("timeout zero", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("0"))], Expect::Error("BT_CWA_AUTH_TIMEOUT_SECONDS must be a finite positive number")),
        ("timeout inf", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("inf"))], Expect::Error("BT_CWA_AUTH_TIMEOUT_SECONDS must be a finite positive number")),
        ("timeout nan", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("nan"))], Expect::Error("BT_CWA_AUTH_TIMEOUT_SECONDS must be a finite positive number")),
        ("timeout negative", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("-1"))], Expect::Error("BT_CWA_AUTH_TIMEOUT_SECONDS must be a finite positive number")),
        ("timeout overflow", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("1e999"))], Expect::Error("BT_CWA_AUTH_TIMEOUT_SECONDS must be a finite positive number")),
        ("timeout underscore ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("1_0.5"))], Expect::Mode("token")),
        ("timeout padded ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit(" 2.5 "))], Expect::Mode("token")),
        ("timeout exponent ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("1e-3"))], Expect::Mode("token")),
        ("ttl word", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_CACHE_TTL_SECONDS", lit("x"))], Expect::Error("BT_CWA_AUTH_CACHE_TTL_SECONDS must be a finite positive number")),
        ("ttl zero", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_CACHE_TTL_SECONDS", lit("0"))], Expect::Error("BT_CWA_AUTH_CACHE_TTL_SECONDS must be a finite positive number")),
        ("cache max zero", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_CACHE_MAX_ENTRIES", lit("0"))], Expect::Error("BT_CWA_AUTH_CACHE_MAX_ENTRIES must be a positive integer")),
        ("cache max negative", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_CACHE_MAX_ENTRIES", lit("-4"))], Expect::Error("BT_CWA_AUTH_CACHE_MAX_ENTRIES must be a positive integer")),
        ("cache max float", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_CACHE_MAX_ENTRIES", lit("1.5"))], Expect::Error("BT_CWA_AUTH_CACHE_MAX_ENTRIES must be a positive integer")),
        ("cache max underscore ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_CACHE_MAX_ENTRIES", lit("1_000"))], Expect::Mode("token")),
        ("cache max plus ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_CACHE_MAX_ENTRIES", lit("+7"))], Expect::Mode("token")),
        ("cache max arabic digits ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_CACHE_MAX_ENTRIES", lit("\u{661}\u{662}"))], Expect::Mode("token")),
        ("inflight zero", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_MAX_INFLIGHT", lit("0"))], Expect::Error("BT_CWA_AUTH_MAX_INFLIGHT must be a positive integer")),
        ("inflight word", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_MAX_INFLIGHT", lit("many"))], Expect::Error("BT_CWA_AUTH_MAX_INFLIGHT must be a positive integer")),
        ("response bytes negative", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_MAX_RESPONSE_BYTES", lit("-1"))], Expect::Error("BT_CWA_AUTH_MAX_RESPONSE_BYTES must be a positive integer")),
        ("timeout outranks missing cwa url", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("0"))], Expect::Error("BT_CWA_AUTH_TIMEOUT_SECONDS must be a finite positive number")),
        ("cache max outranks bad url", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("file:///x")), ("BT_CWA_AUTH_CACHE_MAX_ENTRIES", lit("0"))], Expect::Error("BT_CWA_AUTH_CACHE_MAX_ENTRIES must be a positive integer")),
        ("token outranks timeout", vec![("BT_API_TOKEN", lit("bad token")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("0"))], Expect::Error("BT_API_TOKEN must be a printable ASCII token without spaces")),
        ("missing token outranks timeout", vec![("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("0"))], Expect::Error("BT_API_TOKEN is required in token mode")),
        ("cookie names empty", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_CWA_AUTH_COOKIE_NAMES", lit(",, ,"))], Expect::Error("BT_CWA_AUTH_COOKIE_NAMES must contain 1-16 safe cookie names")),
        ("cookie names seventeen", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_CWA_AUTH_COOKIE_NAMES", cookie_names(17))], Expect::Error("BT_CWA_AUTH_COOKIE_NAMES must contain 1-16 safe cookie names")),
        ("cookie names sixteen ok", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_CWA_AUTH_COOKIE_NAMES", cookie_names(16))], Expect::Mode("cwa_session")),
        ("cookie names duplicates collapse", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_CWA_AUTH_COOKIE_NAMES", long_list("a", 40))], Expect::Mode("cwa_session")),
        ("cookie names bad character", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_CWA_AUTH_COOKIE_NAMES", lit("bad name!"))], Expect::Error("BT_CWA_AUTH_COOKIE_NAMES must contain 1-16 safe cookie names")),
        ("cookie names semicolon", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_CWA_AUTH_COOKIE_NAMES", lit("a;b"))], Expect::Error("BT_CWA_AUTH_COOKIE_NAMES must contain 1-16 safe cookie names")),
        ("cookie names too long", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_CWA_AUTH_COOKIE_NAMES", long("a", 65))], Expect::Error("BT_CWA_AUTH_COOKIE_NAMES must contain 1-16 safe cookie names")),
        ("cookie names max length ok", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_CWA_AUTH_COOKIE_NAMES", long("a", 64))], Expect::Mode("cwa_session")),
        ("cookie names dot dash underscore ok", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_CWA_AUTH_COOKIE_NAMES", lit("a.b-c_d"))], Expect::Mode("cwa_session")),
        ("cookie names unicode", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_CWA_AUTH_COOKIE_NAMES", lit("caf\u{e9}"))], Expect::Error("BT_CWA_AUTH_COOKIE_NAMES must contain 1-16 safe cookie names")),
        ("cookie names outranked by missing url", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_COOKIE_NAMES", lit("bad name!"))], Expect::Error("BT_CWA_AUTH_URL is required in cwa_session mode")),
        ("cookie names ignored outside cwa mode", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_COOKIE_NAMES", lit("bad name!"))], Expect::Mode("token")),
        ("identity proxies invalid", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("not-an-ip"))], Expect::Error("BT_IDENTITY_TRUSTED_PROXIES contains an invalid IP or CIDR")),
        ("identity proxies bad prefix", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("10.0.0.1/33"))], Expect::Error("BT_IDENTITY_TRUSTED_PROXIES contains an invalid IP or CIDR")),
        ("identity proxies leading zero", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("010.0.0.1"))], Expect::Error("BT_IDENTITY_TRUSTED_PROXIES contains an invalid IP or CIDR")),
        ("identity proxies valid list ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("10.0.0.0/8, ::1 ,"))], Expect::Mode("token")),
        ("identity proxies host bits non-strict ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("10.1.2.3/8"))], Expect::Mode("token")),
        ("identity proxies outrank bad header", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("nope")), ("BT_FORWARDED_SUBJECT_HEADER", lit("Bad Header"))], Expect::Error("BT_IDENTITY_TRUSTED_PROXIES contains an invalid IP or CIDR")),
        ("subject header bad", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_FORWARDED_SUBJECT_HEADER", lit("Bad Header"))], Expect::Error("BT_FORWARDED_SUBJECT_HEADER must be a bounded HTTP header name")),
        ("subject header empty", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_FORWARDED_SUBJECT_HEADER", lit(""))], Expect::Error("BT_FORWARDED_SUBJECT_HEADER must be a bounded HTTP header name")),
        ("subject header leading dash", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_FORWARDED_SUBJECT_HEADER", lit("-Subject"))], Expect::Error("BT_FORWARDED_SUBJECT_HEADER must be a bounded HTTP header name")),
        ("subject header sixty five", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_FORWARDED_SUBJECT_HEADER", long("a", 65))], Expect::Error("BT_FORWARDED_SUBJECT_HEADER must be a bounded HTTP header name")),
        ("subject header sixty four ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_FORWARDED_SUBJECT_HEADER", long("a", 64))], Expect::Mode("token")),
        ("subject header underscore", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_FORWARDED_SUBJECT_HEADER", lit("X_Subject"))], Expect::Error("BT_FORWARDED_SUBJECT_HEADER must be a bounded HTTP header name")),
        ("roles header bad", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_FORWARDED_ROLES_HEADER", lit("Bad Header"))], Expect::Error("BT_FORWARDED_ROLES_HEADER must be empty or a bounded HTTP header name")),
        ("roles header empty ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_FORWARDED_ROLES_HEADER", lit(""))], Expect::Mode("token")),
        ("subject header outranks roles header", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_FORWARDED_SUBJECT_HEADER", lit("Bad Header")), ("BT_FORWARDED_ROLES_HEADER", lit("Bad Header"))], Expect::Error("BT_FORWARDED_SUBJECT_HEADER must be a bounded HTTP header name")),
        ("mode empty", vec![("BT_AUTH_MODE", lit("")), ("BT_API_TOKEN", lit("correct-horse"))], Expect::Error("BT_AUTH_MODE must be one of ['cwa_session', 'disabled', 'forwarded', 'reader_session', 'token']")),
        ("mode blank", vec![("BT_AUTH_MODE", lit("   ")), ("BT_API_TOKEN", lit("correct-horse"))], Expect::Error("BT_AUTH_MODE must be one of ['cwa_session', 'disabled', 'forwarded', 'reader_session', 'token']")),
        ("mode newline padded ok", vec![("BT_AUTH_MODE", lit("Token\n")), ("BT_API_TOKEN", lit("correct-horse"))], Expect::Mode("token")),
        ("mode unicode space padded ok", vec![("BT_AUTH_MODE", lit("\u{a0}token\u{3000}")), ("BT_API_TOKEN", lit("correct-horse"))], Expect::Mode("token")),
        ("mode fullwidth", vec![("BT_AUTH_MODE", lit("\u{ff54}oken")), ("BT_API_TOKEN", lit("correct-horse"))], Expect::Error("BT_AUTH_MODE must be one of ['cwa_session', 'disabled', 'forwarded', 'reader_session', 'token']")),
        ("token blank", vec![("BT_API_TOKEN", lit(" "))], Expect::Error("BT_API_TOKEN must be a printable ASCII token without spaces")),
        ("token blank in disabled mode", vec![("BT_AUTH_MODE", lit("disabled")), ("BT_ALLOW_INSECURE_AUTH", lit("true")), ("BT_API_TOKEN", lit(" "))], Expect::Error("BT_API_TOKEN must be a printable ASCII token without spaces")),
        ("token unsafe in disabled mode", vec![("BT_AUTH_MODE", lit("disabled")), ("BT_ALLOW_INSECURE_AUTH", lit("true")), ("BT_API_TOKEN", lit("a b"))], Expect::Error("BT_API_TOKEN must be a printable ASCII token without spaces")),
        ("timeout empty", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit(""))], Expect::Error("BT_CWA_AUTH_TIMEOUT_SECONDS must be a finite positive number")),
        ("timeout tiny ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("5e-324"))], Expect::Mode("token")),
        ("timeout infinity word", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("Infinity"))], Expect::Error("BT_CWA_AUTH_TIMEOUT_SECONDS must be a finite positive number")),
        ("timeout hex", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("0x10"))], Expect::Error("BT_CWA_AUTH_TIMEOUT_SECONDS must be a finite positive number")),
        ("timeout trailing dot ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("2."))], Expect::Mode("token")),
        ("timeout leading dot ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit(".5"))], Expect::Mode("token")),
        ("timeout fullwidth digit ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_TIMEOUT_SECONDS", lit("\u{ff12}"))], Expect::Mode("token")),
        ("cache max empty", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_CACHE_MAX_ENTRIES", lit(""))], Expect::Error("BT_CWA_AUTH_CACHE_MAX_ENTRIES must be a positive integer")),
        ("cache max huge ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_CACHE_MAX_ENTRIES", lit("9999999999999999999999999999999999999999"))], Expect::Mode("token")),
        ("cache max padded ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_CACHE_MAX_ENTRIES", lit(" 3\n"))], Expect::Mode("token")),
        ("cache max double underscore", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_CACHE_MAX_ENTRIES", lit("1__0"))], Expect::Error("BT_CWA_AUTH_CACHE_MAX_ENTRIES must be a positive integer")),
        ("cache max trailing underscore", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_CWA_AUTH_CACHE_MAX_ENTRIES", lit("10_"))], Expect::Error("BT_CWA_AUTH_CACHE_MAX_ENTRIES must be a positive integer")),
        ("insecure flag word", vec![("BT_AUTH_MODE", lit("disabled")), ("BT_ALLOW_INSECURE_AUTH", lit("on"))], Expect::Error("BT_AUTH_MODE=disabled requires BT_ALLOW_INSECURE_AUTH=true")),
        ("insecure flag TRUE ok", vec![("BT_AUTH_MODE", lit("disabled")), ("BT_ALLOW_INSECURE_AUTH", lit("TRUE"))], Expect::Mode("disabled")),
        ("insecure flag unicode space ok", vec![("BT_AUTH_MODE", lit("disabled")), ("BT_ALLOW_INSECURE_AUTH", lit("\u{a0}true"))], Expect::Mode("disabled")),
        ("cookie names padded ok", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_CWA_AUTH_COOKIE_NAMES", lit(" a , b "))], Expect::Mode("cwa_session")),
        ("cookie names semicolon-padded", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_CWA_AUTH_COOKIE_NAMES", lit("a ;"))], Expect::Error("BT_CWA_AUTH_COOKIE_NAMES must contain 1-16 safe cookie names")),
        ("cookie names equals", vec![("BT_AUTH_MODE", lit("cwa_session")), ("BT_CWA_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_CWA_AUTH_COOKIE_NAMES", lit("a=b"))], Expect::Error("BT_CWA_AUTH_COOKIE_NAMES must contain 1-16 safe cookie names")),
        ("identity proxies mask ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("10.0.0.1/255.255.0.0"))], Expect::Mode("token")),
        ("identity proxies hostmask ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("10.0.0.1/0.0.255.255"))], Expect::Mode("token")),
        ("identity proxies bad mask", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("10.0.0.1/255.0.255.0"))], Expect::Error("BT_IDENTITY_TRUSTED_PROXIES contains an invalid IP or CIDR")),
        ("identity proxies v6 mask rejected", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("::1/255.0.0.0"))], Expect::Error("BT_IDENTITY_TRUSTED_PROXIES contains an invalid IP or CIDR")),
        ("identity proxies empty member ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_IDENTITY_TRUSTED_PROXIES", lit(", ,10.0.0.1,,"))], Expect::Mode("token")),
        ("forwarded exact mask 32", vec![("BT_AUTH_MODE", lit("forwarded")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("10.0.0.1/255.255.255.255"))], Expect::Mode("forwarded")),
        ("forwarded zero hostmask", vec![("BT_AUTH_MODE", lit("forwarded")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("10.0.0.1/0.0.0.0"))], Expect::Error("BT_IDENTITY_TRUSTED_PROXIES must contain only exact /32 or /128 peers")),
        ("forwarded mixed exact and broad", vec![("BT_AUTH_MODE", lit("forwarded")), ("BT_IDENTITY_TRUSTED_PROXIES", lit("10.0.0.1,10.0.0.0/24"))], Expect::Error("BT_IDENTITY_TRUSTED_PROXIES must contain only exact /32 or /128 peers")),
        ("subject header space padded", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_FORWARDED_SUBJECT_HEADER", lit(" X-BT-Subject"))], Expect::Error("BT_FORWARDED_SUBJECT_HEADER must be a bounded HTTP header name")),
        ("subject header unicode", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_FORWARDED_SUBJECT_HEADER", lit("X-Caf\u{e9}"))], Expect::Error("BT_FORWARDED_SUBJECT_HEADER must be a bounded HTTP header name")),
        ("roles header lowercase ok", vec![("BT_API_TOKEN", lit("correct-horse")), ("BT_FORWARDED_ROLES_HEADER", lit("x-roles"))], Expect::Mode("token")),
        ("reader session ok", vec![("BT_AUTH_MODE", lit("reader_session")), ("BT_READER_TYPE", lit("cwa")), ("BT_READER_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_READER_VERSION", lit("4.0.6")), ("BT_READER_CONNECTOR_ID", lit("01234567-89ab-4cde-8123-0123456789ab")), ("BT_PUBLIC_ORIGIN", lit("https://books.example.test"))], Expect::Mode("reader_session")),
        ("reader session unsupported type", vec![("BT_AUTH_MODE", lit("reader_session")), ("BT_READER_TYPE", lit("unsupported")), ("BT_READER_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_READER_VERSION", lit("4.0.6")), ("BT_READER_CONNECTOR_ID", lit("01234567-89ab-4cde-8123-0123456789ab")), ("BT_PUBLIC_ORIGIN", lit("https://books.example.test"))], Expect::Error("BT_READER_TYPE must be cwa or kavita")),
        ("reader session missing type", vec![("BT_AUTH_MODE", lit("reader_session")), ("BT_READER_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_READER_VERSION", lit("4.0.6")), ("BT_READER_CONNECTOR_ID", lit("01234567-89ab-4cde-8123-0123456789ab")), ("BT_PUBLIC_ORIGIN", lit("https://books.example.test"))], Expect::Error("BT_READER_TYPE must be cwa or kavita")),
        ("reader session outranks invalid token", vec![("BT_AUTH_MODE", lit("reader_session")), ("BT_READER_TYPE", lit("cwa")), ("BT_READER_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_READER_VERSION", lit("4.0.6")), ("BT_READER_CONNECTOR_ID", lit("01234567-89ab-4cde-8123-0123456789ab")), ("BT_PUBLIC_ORIGIN", lit("https://books.example.test")), ("BT_API_TOKEN", lit("bad token"))], Expect::Error("BT_API_TOKEN must be a printable ASCII token without spaces")),
        ("reader session needs no api token", vec![("BT_AUTH_MODE", lit("reader_session")), ("BT_READER_TYPE", lit("cwa")), ("BT_READER_AUTH_URL", lit("http://calibre-web:8083/ajax/emailstat")), ("BT_READER_VERSION", lit("4.0.6")), ("BT_READER_CONNECTOR_ID", lit("01234567-89ab-4cde-8123-0123456789ab")), ("BT_PUBLIC_ORIGIN", lit("https://books.example.test"))], Expect::Mode("reader_session")),
    ]
}

/// `(input, ipaddress.ip_address(...).compressed, ip_network(..., strict=False))`.
#[rustfmt::skip]
const IP_ROWS: &[(&str, Option<&str>, Option<&str>)] = &[
    ("127.0.0.1", Some("127.0.0.1"), Some("127.0.0.1/32")),
    ("0.0.0.0", Some("0.0.0.0"), Some("0.0.0.0/32")),
    ("255.255.255.255", Some("255.255.255.255"), Some("255.255.255.255/32")),
    ("256.0.0.1", None, None),
    ("1.2.3", None, None),
    ("1.2.3.4.5", None, None),
    ("01.2.3.4", None, None),
    ("1.2.3.04", None, None),
    ("1.2.3.4 ", None, None),
    (" 1.2.3.4", None, None),
    ("1.2.3.4\u{a}", None, None),
    ("", None, None),
    ("::", Some("::"), Some("::/128")),
    ("::1", Some("::1"), Some("::1/128")),
    ("::ffff:1.2.3.4", Some("::ffff:1.2.3.4"), Some("::ffff:1.2.3.4/128")),
    ("::FFFF:102:304", Some("::ffff:1.2.3.4"), Some("::ffff:1.2.3.4/128")),
    ("2001:db8::7", Some("2001:db8::7"), Some("2001:db8::7/128")),
    ("2001:DB8:0:0:0:0:0:7", Some("2001:db8::7"), Some("2001:db8::7/128")),
    ("2001:db8:0:0:1:0:0:1", Some("2001:db8::1:0:0:1"), Some("2001:db8::1:0:0:1/128")),
    ("2001:db8::1:0:0:1", Some("2001:db8::1:0:0:1"), Some("2001:db8::1:0:0:1/128")),
    ("1:0:0:2:0:0:0:3", Some("1:0:0:2::3"), Some("1:0:0:2::3/128")),
    ("1::", Some("1::"), Some("1::/128")),
    ("::1:2", Some("::1:2"), Some("::1:2/128")),
    ("1:2:3:4:5:6:7:8", Some("1:2:3:4:5:6:7:8"), Some("1:2:3:4:5:6:7:8/128")),
    ("1:2:3:4:5:6:7:8:9", None, None),
    ("1:2:3:4:5:6:1.2.3.4", Some("1:2:3:4:5:6:102:304"), Some("1:2:3:4:5:6:102:304/128")),
    ("1::1.2.3.4", Some("1::102:304"), Some("1::102:304/128")),
    (":::", None, None),
    ("1:::2", None, None),
    ("12345::", None, None),
    ("g::1", None, None),
    ("::1.2.3", None, None),
    ("1.2.3.4/24", None, Some("1.2.3.0/24")),
    ("[::1]", None, None),
    ("0:0:0:0:0:0:0:1", Some("::1"), Some("::1/128")),
    ("0000::0001", Some("::1"), Some("::1/128")),
    ("::0.0.0.1", Some("::1"), Some("::1/128")),
    ("1.2.3.\u{664}", None, None),
    ("\u{661}.2.3.4", None, None),
    ("1.2.3.4\u{a0}", None, None),
    ("+1.2.3.4", None, None),
    ("1_0.0.0.1", None, None),
    ("0x1.2.3.4", None, None),
    ("10.0.0.1/8", None, Some("10.0.0.0/8")),
    ("10.0.0.1/32", None, Some("10.0.0.1/32")),
    ("10.0.0.1/33", None, None),
    ("10.0.0.1/0", None, Some("0.0.0.0/0")),
    ("10.0.0.1/00", None, Some("0.0.0.0/0")),
    ("10.0.0.1/008", None, Some("10.0.0.0/8")),
    ("10.0.0.1/0008", None, Some("10.0.0.0/8")),
    ("10.0.0.1/+8", None, None),
    ("10.0.0.1/-8", None, None),
    ("10.0.0.1/ 8", None, None),
    ("10.0.0.1/8 ", None, None),
    ("10.0.0.1/", None, None),
    ("10.0.0.1//8", None, None),
    ("10.0.0.1/255.0.0.0", None, Some("10.0.0.0/8")),
    ("10.0.0.1/0.255.255.255", None, Some("10.0.0.0/8")),
    ("10.0.0.1/255.255.255.255", None, Some("10.0.0.1/32")),
    ("10.0.0.1/0.0.0.0", None, Some("0.0.0.0/0")),
    ("10.0.0.1/0.0.0.1", None, Some("10.0.0.0/31")),
    ("10.0.0.1/255.0.255.0", None, None),
    ("10.0.0.1/255.255.255.254", None, Some("10.0.0.0/31")),
    ("10.0.0.1/0.0.0.255", None, Some("10.0.0.0/24")),
    ("10.0.0.1/255.255.0.0", None, Some("10.0.0.0/16")),
    ("10.0.0.1/::", None, None),
    ("10.0.0.1/1.2.3", None, None),
    ("10.0.0.1/256.0.0.0", None, None),
    ("10.0.0.1/01.0.0.0", None, None),
    ("2001:db8::7/64", None, Some("2001:db8::/64")),
    ("2001:db8::7/128", None, Some("2001:db8::7/128")),
    ("2001:db8::7/129", None, None),
    ("2001:db8::7/0", None, Some("::/0")),
    ("2001:db8::7/000064", None, Some("2001:db8::/64")),
    ("2001:db8::7/255.255.0.0", None, None),
    ("2001:db8::7/ffff::", None, None),
    ("::/0", None, Some("::/0")),
    ("::1/128", None, Some("::1/128")),
    ("::ffff:1.2.3.4/120", None, Some("::ffff:1.2.3.0/120")),
    ("1.2.3.4/\u{668}", None, None),
    ("172.30.0.0/16", None, Some("172.30.0.0/16")),
    ("172.30.39.3/32", None, Some("172.30.39.3/32")),
    ("0.0.0.0/0", None, Some("0.0.0.0/0")),
    ("1.2.3.4/1_0", None, None),
    ("1.2.3.4/0x8", None, None),
    ("1.2.3.4/8.0", None, None),
    ("1.2.3.4/\u{661}\u{662}", None, None),
    ("10.1.2.3/8", None, Some("10.0.0.0/8")),
    ("10.1.2.3/255.0.0.0", None, Some("10.0.0.0/8")),
    ("10.1.2.3/0.255.255.255", None, Some("10.0.0.0/8")),
    ("C::eCE", Some("c::ece"), Some("c::ece/128")),
    ("DB::", Some("db::"), Some("db::/128")),
    ("D::3", Some("d::3"), Some("d::3/128")),
    ("b::", Some("b::"), Some("b::/128")),
    ("D::d", Some("d::d"), Some("d::d/128")),
    ("24:4::", Some("24:4::"), Some("24:4::/128")),
    ("2:0::33", Some("2::33"), Some("2::33/128")),
    ("C9::E", Some("c9::e"), Some("c9::e/128")),
    ("90ca:eDC::B", Some("90ca:edc::b"), Some("90ca:edc::b/128")),
    ("579::", Some("579::"), Some("579::/128")),
    ("ecC:EADd::9255", Some("ecc:eadd::9255"), Some("ecc:eadd::9255/128")),
    ("b73f::CEa", Some("b73f::cea"), Some("b73f::cea/128")),
    ("d::9:d:B29:cC24", Some("d::9:d:b29:cc24"), Some("d::9:d:b29:cc24/128")),
    ("::Be6", Some("::be6"), Some("::be6/128")),
    ("cF::dB:2", Some("cf::db:2"), Some("cf::db:2/128")),
    ("f57::2", Some("f57::2"), Some("f57::2/128")),
    ("::E", Some("::e"), Some("::e/128")),
    ("DcE:f24c::F", Some("dce:f24c::f"), Some("dce:f24c::f/128")),
    ("5::59", Some("5::59"), Some("5::59/128")),
    ("Dd:60::FA", Some("dd:60::fa"), Some("dd:60::fa/128")),
    ("::ddf", Some("::ddf"), Some("::ddf/128")),
    ("be::0", Some("be::"), Some("be::/128")),
    ("9::CF", Some("9::cf"), Some("9::cf/128")),
    ("DbD::E", Some("dbd::e"), Some("dbd::e/128")),
    ("429::2", Some("429::2"), Some("429::2/128")),
    ("5::bc2:2", Some("5::bc2:2"), Some("5::bc2:2/128")),
    ("4Fb::fE6d", Some("4fb::fe6d"), Some("4fb::fe6d/128")),
    ("::b3", Some("::b3"), Some("::b3/128")),
    ("::/4", None, Some("::/4")),
    ("b::e9e", Some("b::e9e"), Some("b::e9e/128")),
    ("1::1/24", None, Some("1::/24")),
    ("f32F::a", Some("f32f::a"), Some("f32f::a/128")),
    ("D6:e::", Some("d6:e::"), Some("d6:e::/128")),
    ("A::", Some("a::"), Some("a::/128")),
    ("::afF", Some("::aff"), Some("::aff/128")),
    ("34Ba::A:E0DE", Some("34ba::a:e0de"), Some("34ba::a:e0de/128")),
    ("A::8c", Some("a::8c"), Some("a::8c/128")),
    ("b::EF", Some("b::ef"), Some("b::ef/128")),
    ("6c::99E", Some("6c::99e"), Some("6c::99e/128")),
    ("128.10.192.192/255.255.255.0", None, Some("128.10.192.0/24")),
    ("128.127.127.1/255.255.255.0", None, Some("128.127.127.0/24")),
    ("127.10.9.10/0.0.255.255", None, Some("127.10.0.0/16")),
    ("127.192.255.192/255.0.0.0", None, Some("127.0.0.0/8")),
    ("255.10.127.0/0.0.0.1", None, Some("255.10.127.0/31")),
    ("192.192.192.127/255.0.0.0", None, Some("192.0.0.0/8")),
    ("128.127.0.127/32", None, Some("128.127.0.127/32")),
    ("0.10.10.9", Some("0.10.10.9"), Some("0.10.10.9/32")),
    ("127.192.128.128/32", None, Some("127.192.128.128/32")),
    ("127.255.0.10/8", None, Some("127.0.0.0/8")),
    ("1.255.9.255/0.0.255.255", None, Some("1.255.0.0/16")),
    ("0.127.9.1", Some("0.127.9.1"), Some("0.127.9.1/32")),
    ("127.10.127.192/16", None, Some("127.10.0.0/16")),
    ("10.127.9.192/0.0.0.1", None, Some("10.127.9.192/31")),
    ("10.128.0.10/255.255.255.0", None, Some("10.128.0.0/24")),
    ("9.127.0.255/255.0.0.0", None, Some("9.0.0.0/8")),
    ("1.255.9.10/24", None, Some("1.255.9.0/24")),
    ("128.128.9.1/24", None, Some("128.128.9.0/24")),
    ("9.192.0.9/32", None, Some("9.192.0.9/32")),
    ("0.0.192.0/0.0.255.255", None, Some("0.0.0.0/16")),
    ("192.0.10.127/24", None, Some("192.0.10.0/24")),
    ("255.10.255.128/00", None, Some("0.0.0.0/0")),
    ("127.10.1.10/8", None, Some("127.0.0.0/8")),
    ("128.0.255.192/16", None, Some("128.0.0.0/16")),
    ("128.9.0.128", Some("128.9.0.128"), Some("128.9.0.128/32")),
    ("10.127.255.0/32", None, Some("10.127.255.0/32")),
    ("1.255.255.1/16", None, Some("1.255.0.0/16")),
    ("128.128.127.10/16", None, Some("128.128.0.0/16")),
    ("1.10.10.0/0.0.255.255", None, Some("1.10.0.0/16")),
    ("127.192.9.192", Some("127.192.9.192"), Some("127.192.9.192/32")),
    ("255.128.192.10/8", None, Some("255.0.0.0/8")),
    ("255.255.255.0/24", None, Some("255.255.255.0/24")),
    ("127.0.255.9/00", None, Some("0.0.0.0/0")),
    ("128.0.128.0/32", None, Some("128.0.128.0/32")),
    ("127.1.255.255/16", None, Some("127.1.0.0/16")),
    ("0.127.255.255/16", None, Some("0.127.0.0/16")),
    ("1.1.1.1/16", None, Some("1.1.0.0/16")),
    ("10.9.0.1/16", None, Some("10.9.0.0/16")),
    ("9.255.192.0/255.255.255.0", None, Some("9.255.192.0/24")),
    ("1.10.9.1/00", None, Some("0.0.0.0/0")),
    ("1.128.1.1/16", None, Some("1.128.0.0/16")),
    ("10.128.1.10/00", None, Some("0.0.0.0/0")),
    ("192.255.255.1/24", None, Some("192.255.255.0/24")),
    ("255.1.10.128/0.0.0.1", None, Some("255.1.10.128/31")),
    ("127.9.192.1/24", None, Some("127.9.192.0/24")),
    ("9.9.0.1/24", None, Some("9.9.0.0/24")),
    ("192.9.1.128", Some("192.9.1.128"), Some("192.9.1.128/32")),
    ("1.192.0.1/32", None, Some("1.192.0.1/32")),
    ("10.128.1.192/255.0.0.0", None, Some("10.0.0.0/8")),
    ("128.192.10.0/8", None, Some("128.0.0.0/8")),
    ("192.192.127.192/32", None, Some("192.192.127.192/32")),
    ("9.9.10.10/00", None, Some("0.0.0.0/0")),
    ("0.0.0.1/32", None, Some("0.0.0.1/32")),
    ("128.0.127.0/255.0.0.0", None, Some("128.0.0.0/8")),
    ("10.128.255.127/255.255.255.0", None, Some("10.128.255.0/24")),
    ("192.127.10.192/24", None, Some("192.127.10.0/24")),
    ("255.255.192.0", Some("255.255.192.0"), Some("255.255.192.0/32")),
    ("255.255.0.255/0.0.255.255", None, Some("255.255.0.0/16")),
    ("1.127.127.128", Some("1.127.127.128"), Some("1.127.127.128/32")),
    ("192.128.128.192/255.0.0.0", None, Some("192.0.0.0/8")),
    ("127.10.1.128/0.0.0.1", None, Some("127.10.1.128/31")),
    ("128.192.9.10/32", None, Some("128.192.9.10/32")),
    ("0.0.192.255/0.0.255.255", None, Some("0.0.0.0/16")),
    ("128.128.0.192/24", None, Some("128.128.0.0/24")),
    ("255.255.128.0/16", None, Some("255.255.0.0/16")),
    ("0.255.127.1/255.255.255.0", None, Some("0.255.127.0/24")),
    ("1.10.128.0/0.0.0.1", None, Some("1.10.128.0/31")),
    ("127.127.10.192/255.255.255.0", None, Some("127.127.10.0/24")),
    ("127.10.128.9/0.0.0.1", None, Some("127.10.128.8/31")),
    ("10.10.127.128/0.0.0.1", None, Some("10.10.127.128/31")),
    ("10.9.128.255/255.0.0.0", None, Some("10.0.0.0/8")),
    ("9.128.1.1/00", None, Some("0.0.0.0/0")),
    ("9.127.255.192/16", None, Some("9.127.0.0/16")),
    ("10.9.192.10/24", None, Some("10.9.192.0/24")),
    ("127.9.0.1/16", None, Some("127.9.0.0/16")),
    ("255.127.127.1/255.255.255.0", None, Some("255.127.127.0/24")),
    ("255.9.127.10/0.0.255.255", None, Some("255.9.0.0/16")),
    ("0.127.192.255/8", None, Some("0.0.0.0/8")),
    ("10.10.192.10/32", None, Some("10.10.192.10/32")),
    ("0.9.1.127/0.0.0.1", None, Some("0.9.1.126/31")),
    ("1.0.9.128/32", None, Some("1.0.9.128/32")),
    ("0.128.128.128/00", None, Some("0.0.0.0/0")),
    ("0.128.10.255/16", None, Some("0.128.0.0/16")),
    ("127.9.255.1/16", None, Some("127.9.0.0/16")),
    ("255.192.127.255/255.0.0.0", None, Some("255.0.0.0/8")),
    ("127.10.255.9/0.0.0.1", None, Some("127.10.255.8/31")),
    ("192.192.0.0/255.0.0.0", None, Some("192.0.0.0/8")),
    ("128.128.128.9/0.0.0.1", None, Some("128.128.128.8/31")),
    ("192.128.255.128/24", None, Some("192.128.255.0/24")),
    ("10.128.192.9/32", None, Some("10.128.192.9/32")),
    ("10.128.127.127/255.255.255.0", None, Some("10.128.127.0/24")),
    ("127.192.0.9/255.0.0.0", None, Some("127.0.0.0/8")),
    ("255.127.0.9/24", None, Some("255.127.0.0/24")),
    ("127.127.192.0/255.0.0.0", None, Some("127.0.0.0/8")),
    ("128.255.255.0/255.255.255.0", None, Some("128.255.255.0/24")),
    ("1.192.1.1/16", None, Some("1.192.0.0/16")),
    ("0.192.128.9/16", None, Some("0.192.0.0/16")),
    ("192.127.10.128/16", None, Some("192.127.0.0/16")),
    ("128.128.255.192/255.255.255.0", None, Some("128.128.255.0/24")),
    ("9.255.10.128/255.255.255.0", None, Some("9.255.10.0/24")),
    ("10.1.128.0/00", None, Some("0.0.0.0/0")),
    ("255.192.1.0/255.255.255.0", None, Some("255.192.1.0/24")),
    ("192.9.1.10/16", None, Some("192.9.0.0/16")),
    ("127.0.128.9/00", None, Some("0.0.0.0/0")),
    ("128.9.9.0/255.0.0.0", None, Some("128.0.0.0/8")),
    ("9.192.9.192", Some("9.192.9.192"), Some("9.192.9.192/32")),
    ("0.192.255.1/24", None, Some("0.192.255.0/24")),
    ("1.128.127.0/8", None, Some("1.0.0.0/8")),
    ("127.255.1.128/255.255.255.0", None, Some("127.255.1.0/24")),
    ("192.0.128.128/0.0.255.255", None, Some("192.0.0.0/16")),
    ("192.10.0.192", Some("192.10.0.192"), Some("192.10.0.192/32")),
    ("192.9.128.0/0.0.0.1", None, Some("192.9.128.0/31")),
    ("9.127.192.128/0.0.0.1", None, Some("9.127.192.128/31")),
    ("127.1.9.127/16", None, Some("127.1.0.0/16")),
    ("10.0.255.0/8", None, Some("10.0.0.0/8")),
    ("192.9.10.1/255.0.0.0", None, Some("192.0.0.0/8")),
    ("127.255.255.10/255.255.255.0", None, Some("127.255.255.0/24")),
    ("127.1.128.255/16", None, Some("127.1.0.0/16")),
    ("0.255.255.128/00", None, Some("0.0.0.0/0")),
    ("255.10.128.192", Some("255.10.128.192"), Some("255.10.128.192/32")),
    ("ffff::ffff:ffff/0", None, Some("::/0")),
    ("1::a:0:1", Some("1::a:0:1"), Some("1::a:0:1/128")),
    ("0:ffff:ffff:1:db8:db8:0:a/0", None, Some("::/0")),
    ("ffff:db8::/0", None, Some("::/0")),
    ("0:0:0::/64", None, Some("::/64")),
    ("::0", Some("::"), Some("::/128")),
    ("::a:0:0", Some("::a:0:0"), Some("::a:0:0/128")),
    ("::0/64", None, Some("::/64")),
    ("0:1:0::1:ffff/0", None, Some("::/0")),
    ("0:1::a/64", None, Some("0:1::/64")),
    ("::0:0:1:0/128", None, Some("::1:0/128")),
    ("a:0:0:db8:ffff:0:0:0", Some("a:0:0:db8:ffff::"), Some("a:0:0:db8:ffff::/128")),
    ("0::/0", None, Some("::/0")),
    ("1:a:0::db8/64", None, Some("1:a::/64")),
    ("0:0:ffff:a:ffff:a:0:0/64", None, Some("0:0:ffff:a::/64")),
    ("::ffff:a:db8:0:0", Some("::ffff:a:db8:0:0"), Some("::ffff:a:db8:0:0/128")),
    ("db8::0:0:a/128", None, Some("db8::a/128")),
    ("1::/0", None, Some("::/0")),
    ("0:0::", Some("::"), Some("::/128")),
    ("0::/128", None, Some("::/128")),
    ("::1:1:a:0/128", None, Some("::1:1:a:0/128")),
    ("0:0::/0", None, Some("::/0")),
    ("ffff:0:0:a:0:1:0:a/64", None, Some("ffff:0:0:a::/64")),
    ("0:a:ffff:0::db8", Some("0:a:ffff::db8"), Some("0:a:ffff::db8/128")),
    ("ffff:0:a:db8::0/64", None, Some("ffff:0:a:db8::/64")),
    ("::db8:0/64", None, Some("::/64")),
    ("db8::0/64", None, Some("db8::/64")),
    ("0:a::db8:0/0", None, Some("::/0")),
    ("::a:a:0/128", None, Some("::a:a:0/128")),
    ("0:ffff:db8::/128", None, Some("0:ffff:db8::/128")),
    ("db8::", Some("db8::"), Some("db8::/128")),
    ("a:db8::0/64", None, Some("a:db8::/64")),
    ("ffff::/128", None, Some("ffff::/128")),
    ("0:a::0:0:0:a:1/0", None, Some("::/0")),
    ("db8::ffff", Some("db8::ffff"), Some("db8::ffff/128")),
    ("::ffff:1:a:ffff:a:0/128", None, Some("::ffff:1:a:ffff:a:0/128")),
    ("0:a::0:a/128", None, Some("0:a::a/128")),
    ("0::ffff:0:0:a:db8/64", None, Some("0:0:0:ffff::/64")),
    ("a::0:0:0:a/0", None, Some("::/0")),
    ("ffff:0:a::1/64", None, Some("ffff:0:a::/64")),
    ("0:0:0::1:1:a:a", Some("::1:1:a:a"), Some("::1:1:a:a/128")),
    ("0:db8:0:0:0:0:0::/64", None, Some("0:db8::/64")),
    ("::ffff:0:ffff/0", None, Some("::/0")),
    ("0::ffff/64", None, Some("::/64")),
    ("::0:db8", Some("::db8"), Some("::db8/128")),
    ("db8:0:0:ffff::ffff/64", None, Some("db8:0:0:ffff::/64")),
    ("1::ffff:0/64", None, Some("1::/64")),
    ("0:a:0::ffff/64", None, Some("0:a::/64")),
    ("db8::0/128", None, Some("db8::/128")),
    ("db8::0:db8:ffff:a:ffff/0", None, Some("::/0")),
    ("0:a:1:db8::ffff", Some("0:a:1:db8::ffff"), Some("0:a:1:db8::ffff/128")),
    ("::0:1/128", None, Some("::1/128")),
    ("0:ffff:0:0:a:0::", Some("0:ffff:0:0:a::"), Some("0:ffff:0:0:a::/128")),
    ("::a:0/0", None, Some("::/0")),
    ("1:0:ffff::db8/0", None, Some("::/0")),
    ("::a", Some("::a"), Some("::a/128")),
    ("a::/64", None, Some("a::/64")),
    ("F:32559a255/1", None, None),
    ("128.0.10.300/255.0.255.0", None, None),
    ("10000:a::db8:ffff:0/ffff::", None, None),
    ("249/c/fC06", None, None),
    ("2c8c", None, None),
    ("1CC:B9", None, None),
    ("0C6Ad0255:1Ee", None, None),
    ("::db8:ffff:0:a:a:db8:db8/ffff::", None, None),
    ("05./3D6e", None, None),
    ("79", None, None),
    ("0.256.9.1/33", None, None),
    ("d7c:c", None, None),
    ("1:a::10000:0:10000/0", None, None),
    ("9::b2Db/F25534255:255", None, None),
    ("2410CeB", None, None),
    ("D8e6/2", None, None),
    ("/A591e/FCFe8", None, None),
    ("/B9f/F80B:.1", None, None),
    ("f24A6/0:e", None, None),
    ("128.127.1.300/32", None, None),
    ("ffff:1:0::ffff:ffff:10000/128", None, None),
    ("db8::0:10000:a:0:1:0:0/64", None, None),
    ("0:0::/ffff::", None, None),
    ("2558f", None, None),
    ("cC", None, None),
    ("0:10000:ffff:10000:ffff/129", None, None),
    ("3d:3/", None, None),
    ("9.300.0.1/255.0.0.0", None, None),
    ("677225525510c6/A255A", None, None),
    ("9.50:431E", None, None),
    ("74", None, None),
    ("a2255:2e/aC:F4", None, None),
    ("4de:CA", None, None),
    ("9.300.256.9/00", None, None),
    ("1/9", None, None),
    ("aF6ff/A9", None, None),
    ("ffff:db8/64", None, None),
    ("C9aF24CF3", None, None),
    ("BFa//9::2::B0C", None, None),
    ("db8:0:1:0:0", None, None),
    ("A5f3", None, None),
    ("fbDce4f", None, None),
    ("1/A424", None, None),
    ("b3CFC", None, None),
    ("42a69eBF77", None, None),
    ("10.1.10.300/33", None, None),
    ("a624a", None, None),
    ("08/2", None, None),
    ("4e/B816/9", None, None),
    ("1.1.0.256/33", None, None),
    ("c/", None, None),
    (":/024/::0fDb834a", None, None),
    ("d8238A5D71/255", None, None),
    ("b21A6f4", None, None),
    ("ab/5be", None, None),
    ("127.300.300.10/255.255.255.0", None, None),
    ("256.0.256.1/0.0.0.1", None, None),
    ("ac", None, None),
    ("21bccf2E6be/a", None, None),
    ("300.127.256.1/32", None, None),
    ("10000:db8:db8:ffff:a/128", None, None),
    ("9E24a.D24/01/", None, None),
    ("7b5/0Ca", None, None),
    ("ffff:1:ffff:0:0:ffff:db8/129", None, None),
    ("2D825Bf7D/::", None, None),
    ("db8:ffff:a:0:0:10000:a:0:10000/129", None, None),
    ("243a/24", None, None),
    ("59:::/f4d7a:D", None, None),
    ("0.128.300.192", None, None),
    ("c93E24", None, None),
    ("A/e::E2557E379", None, None),
    ("54b", None, None),
    ("300.300.256.127/24", None, None),
    ("d87B:f0255", None, None),
    ("/eaCF/", None, None),
    ("B797", None, None),
    ("0.255.256.255", None, None),
    ("2C24", None, None),
    ("93:1c1cb5", None, None),
    ("1a9ae82558/.", None, None),
    ("1:a:0:0:db8:0/64", None, None),
    ("0:1:1:ffff:ffff/ffff::", None, None),
    ("048A79255", None, None),
    ("24f06aF07d", None, None),
    ("192.0.255.300/8", None, None),
    ("f32556", None, None),
    ("Add24d/4C", None, None),
    ("1::7b24255467fACB::", None, None),
    ("0::10000:a:a:db8:0:db8/64", None, None),
    ("0:0:ffff:ffff/129", None, None),
    ("256.127.0.128", None, None),
    ("0:db8::0:1:ffff:0:0:db8/ffff::", None, None),
    ("35", None, None),
    ("/eF2F2Db21//58", None, None),
    ("/f3::f64f24:0", None, None),
    ("300.300.9.255/32", None, None),
    ("6E://16e68FC", None, None),
    ("aa9CCB", None, None),
    ("0:0::10000/64", None, None),
    ("::58::", None, None),
    ("/98c52.:255", None, None),
    ("d82/B24Ec96//", None, None),
    ("8a", None, None),
    ("a::a/129", None, None),
    ("D53A", None, None),
    ("AFf245c458", None, None),
    ("ac::/2d3.d", None, None),
    ("3/::Aa7/310/049", None, None),
    ("::10000/ffff::", None, None),
    ("255.256.256.10/ ", None, None),
    ("128.192.1.192/ ", None, None),
    ("127.1.256.300/16", None, None),
    ("B5/255", None, None),
    ("255.256.0.128/255.255.255.0", None, None),
    ("2554e1d8e17cc6", None, None),
    ("240b24DAb5", None, None),
    ("::/6f/.f6/:::a", None, None),
    ("7bED255/", None, None),
];

/// `(url, outcome)` of `RequestAuthenticator.from_environment` for a
/// `cwa_session` configuration with `BT_CWA_AUTH_URL=url`.
#[rustfmt::skip]
const URL_ROWS: &[(&str, &str)] = &[
    ("http://calibre-web/ajax/emailstat", "ok"),
    ("https://calibre-web:8083/ajax/emailstat", "ok"),
    ("http://CALIBRE-Web/ajax/emailstat", "ok"),
    ("https://CALIBRE-Web:8083/ajax/emailstat", "ok"),
    ("http://calibre-web./ajax/emailstat", "ok"),
    ("https://calibre-web.:8083/ajax/emailstat", "ok"),
    ("http://127.0.0.1/ajax/emailstat", "ok"),
    ("https://127.0.0.1:8083/ajax/emailstat", "ok"),
    ("http://10.0.0.1/ajax/emailstat", "ok"),
    ("https://10.0.0.1:8083/ajax/emailstat", "ok"),
    ("http://01.2.3.4/ajax/emailstat", "ok"),
    ("https://01.2.3.4:8083/ajax/emailstat", "ok"),
    ("http://[::1]/ajax/emailstat", "ok"),
    ("https://[::1]:8083/ajax/emailstat", "ok"),
    ("http://[::ffff:1.2.3.4]/ajax/emailstat", "ok"),
    ("https://[::ffff:1.2.3.4]:8083/ajax/emailstat", "ok"),
    ("http://[2001:DB8::7]/ajax/emailstat", "ok"),
    ("https://[2001:DB8::7]:8083/ajax/emailstat", "ok"),
    ("http://[::1/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("https://[::1:8083/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("http://::1]/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("https://::1]:8083/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("http://[example]/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("https://[example]:8083/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("http://[1.2.3.4]/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("https://[1.2.3.4]:8083/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("http://a_b/ajax/emailstat", "ok"),
    ("https://a_b:8083/ajax/emailstat", "ok"),
    ("http://a b/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("https://a b:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://a%20b/ajax/emailstat", "ok"),
    ("https://a%20b:8083/ajax/emailstat", "ok"),
    ("http://a@b/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("https://a@b:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://u:p@h/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("https://u:p@h:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://u@h/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("https://u@h:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://:80/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("https://:80:8083/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("http:///ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("https://:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http:// /ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("https:// :8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://h\u{e9}/ajax/emailstat", "ok"),
    ("https://h\u{e9}:8083/ajax/emailstat", "ok"),
    ("http://\u{e9}.test/ajax/emailstat", "ok"),
    ("https://\u{e9}.test:8083/ajax/emailstat", "ok"),
    ("http://xn--9ca.test/ajax/emailstat", "ok"),
    ("https://xn--9ca.test:8083/ajax/emailstat", "ok"),
    ("http://h\\x/ajax/emailstat", "ok"),
    ("https://h\\x:8083/ajax/emailstat", "ok"),
    ("http://h\\/ajax/emailstat", "ok"),
    ("https://h\\:8083/ajax/emailstat", "ok"),
    ("http://a;b/ajax/emailstat", "ok"),
    ("https://a;b:8083/ajax/emailstat", "ok"),
    ("http://a,b/ajax/emailstat", "ok"),
    ("https://a,b:8083/ajax/emailstat", "ok"),
    ("http://1.2.3.4.5/ajax/emailstat", "ok"),
    ("https://1.2.3.4.5:8083/ajax/emailstat", "ok"),
    ("http://256.1.1.1/ajax/emailstat", "ok"),
    ("https://256.1.1.1:8083/ajax/emailstat", "ok"),
    ("http://[fe80::1%25eth0]/ajax/emailstat", "ok"),
    ("https://[fe80::1%25eth0]:8083/ajax/emailstat", "ok"),
    ("http://[fe80::1%eth0]/ajax/emailstat", "ok"),
    ("https://[fe80::1%eth0]:8083/ajax/emailstat", "ok"),
    ("http://a\u{a0}b/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("https://a\u{a0}b:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://\u{2603}.test/ajax/emailstat", "ok"),
    ("https://\u{2603}.test:8083/ajax/emailstat", "ok"),
    ("http://LOCALHOST/ajax/emailstat", "ok"),
    ("https://LOCALHOST:8083/ajax/emailstat", "ok"),
    ("http://a-/ajax/emailstat", "ok"),
    ("https://a-:8083/ajax/emailstat", "ok"),
    ("http://-a/ajax/emailstat", "ok"),
    ("https://-a:8083/ajax/emailstat", "ok"),
    ("http://a..b/ajax/emailstat", "ok"),
    ("https://a..b:8083/ajax/emailstat", "ok"),
    ("http://h?x/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("https://h?x:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://h#x/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("https://h#x:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:80/ajax/emailstat", "ok"),
    ("http://calibre-web:8083/ajax/emailstat", "ok"),
    ("http://calibre-web:0/ajax/emailstat", "ok"),
    ("http://calibre-web:65535/ajax/emailstat", "ok"),
    ("http://calibre-web:65536/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("http://calibre-web:99999/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("http://calibre-web:-1/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("http://calibre-web:+80/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("http://calibre-web:080/ajax/emailstat", "ok"),
    ("http://calibre-web:/ajax/emailstat", "ok"),
    ("http://calibre-web:bad/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("http://calibre-web:8 3/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("http://calibre-web:\u{668}\u{660}/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("http://calibre-web:80:80/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("http://calibre-web:1_0/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("HTTP://calibre-web:8083/ajax/emailstat", "ok"),
    ("Https://calibre-web:8083/ajax/emailstat", "ok"),
    ("ftp://calibre-web:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("file://calibre-web:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("ws://calibre-web:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("://calibre-web:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http+x://calibre-web:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("h ttp://calibre-web:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083/", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083/ajax", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083/ajax/emailstat/", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083/ajax/emailstat//", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083//ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083/AJAX/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083/ajax/emailstat;x", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083/ajax/emailstat?", "ok"),
    ("http://calibre-web:8083/ajax/emailstat#", "ok"),
    ("http://calibre-web:8083/ajax/emailstat?a=1", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083/ajax/emailstat#a", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083/ajax/emailstat%20", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083/ajax/%65mailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083/ajax/emailstat\\", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083/./ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083/x/../ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083/ajax/emailstat/.", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web:8083/ajax/emailstat ", "BT_CWA_AUTH_URL must be a clean absolute URL"),
    ("http://calibre-web:8083 /ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("calibre-web:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("//calibre-web:8083/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http:calibre-web/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http:/calibre-web/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://\t/ajax/emailstat", "BT_CWA_AUTH_URL must be a clean absolute URL"),
    ("http://calibre-web\t:8083/ajax/emailstat", "BT_CWA_AUTH_URL must be a clean absolute URL"),
    ("http://cali\nbre-web/ajax/emailstat", "BT_CWA_AUTH_URL must be a clean absolute URL"),
    ("http://calibre-web/ajax/emailstat\r", "BT_CWA_AUTH_URL must be a clean absolute URL"),
    ("http://[::1]:8083/ajax/emailstat", "ok"),
    ("http://[::1]:/ajax/emailstat", "ok"),
    ("http://[::1]x/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("http://calibre-web:8083:/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
    ("http://a:b@calibre-web/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://@calibre-web/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://:@calibre-web/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://calibre-web@/ajax/emailstat", "BT_CWA_AUTH_URL must target the exact /ajax/emailstat http(s) endpoint"),
    ("http://[::1]@x/ajax/emailstat", "BT_CWA_AUTH_URL must be an http(s) URL"),
];

/// `(origin, _validate_cors_origin accepts, _configured_public_origin accepts)`.
#[rustfmt::skip]
const ORIGIN_ROWS: &[(&str, bool, bool)] = &[
    ("https://books.example.test:8443", true, true),
    ("http://localhost", true, true),
    ("https://books.example.test", true, true),
    ("http://[::1]:8083", true, true),
    ("HTTPS://BOOKS.EXAMPLE.TEST", true, true),
    ("*", false, false),
    ("https://books.example.test/path", false, false),
    ("https://books.example.test/", false, false),
    ("https://user@books.example.test", false, false),
    ("https://u:p@books.example.test", false, false),
    ("https://books.example.test?query=1", false, false),
    ("https://books.example.test#f", false, false),
    ("https://books.example.test:bad", false, false),
    ("https://books.example.test:99999", false, false),
    ("https://books.example.test:0", true, true),
    ("ftp://books.example.test", false, false),
    ("books.example.test", false, false),
    ("", false, false),
    (" https://books.example.test", false, false),
    ("https://books.example.test ", false, false),
    ("https://books.example.test\u{a}", false, false),
    ("https://books.example.t\u{e9}st", true, true),
    ("https://books.example.test:", true, true),
    ("http://", false, false),
    ("https:///", false, false),
    ("https://a b.example.test", false, false),
    ("http://[::1", false, false),
    ("http://[example]:80", false, false),
    ("http://192.168.1.50:8083", true, true),
    ("https://books.example.test:08443", true, true),
    ("null", false, false),
];

/// Requests decodes a gzip/deflate body (failing as unavailable when it is
/// not valid); the candidate never asks for a coding, so any coded body is
/// unavailable instead of being read raw. Identity is read as usual.
#[tokio::test]
async fn coded_authority_bodies_fail_closed() {
    for (coding, accepted) in [
        ("gzip", false),
        ("deflate", false),
        ("br", false),
        ("x-unknown", false),
        ("identity", true),
        (" Identity ", true),
        ("", true),
    ] {
        let fake = Fake::new(move |_| Reply::json("[]").header("content-encoding", coding));
        let outcome = session(&cwa_auth(&fake), "session=coded", &regression()).await;
        assert_eq!(outcome.is_ok(), accepted, "{coding:?}");
        if !accepted {
            assert_eq!(outcome, Err(AuthError::Unavailable), "{coding:?}");
        }
    }
}

/// Requests rejects a header value that starts with Unicode whitespace
/// before connecting, so such a User-Agent is unavailable without a probe.
#[tokio::test]
async fn user_agents_requests_would_refuse_never_reach_the_authority() {
    for (agent, sent) in [
        ("\u{a0}Browser", false),
        ("\u{85}Browser", false),
        ("Browser\u{a0}", true),
        ("", true),
    ] {
        let fake = Fake::ok();
        let outcome = session(
            &cwa_auth(&fake),
            "session=agent",
            &binding("198.51.100.7", Some(agent)),
        )
        .await;
        assert_eq!(fake.probes().len(), usize::from(sent), "{agent:?}");
        if !sent {
            assert_eq!(outcome, Err(AuthError::Unavailable), "{agent:?}");
        }
    }
}

#[test]
fn positive_int_and_float_match_bare_python_at_the_callers() {
    // Bare `int(str(value), 10)` / `float(value)`: separators reject, huge
    // positives saturate into `usize`, and errors keep the Python sentence.
    let err = "BT_SESSION_MAX_ENTRIES must be a positive integer";
    assert_eq!(positive_int(&"9".repeat(42), err).unwrap(), usize::MAX);
    assert_eq!(positive_int("\u{1c}5", err).unwrap_err().to_string(), err);
    assert_eq!(
        positive_int(&format!("-{}", "9".repeat(42)), err)
            .unwrap_err()
            .to_string(),
        err
    );
    let ferr = "BT_CWA_AUTH_TIMEOUT_SECONDS must be a finite positive number";
    assert_eq!(finite_positive("1.5", ferr).unwrap(), 1.5);
    assert_eq!(
        finite_positive("\u{1f}1.5", ferr).unwrap_err().to_string(),
        ferr
    );
    // `float()` parses these, but the reference requires a finite positive.
    for raw in ["inf", "-inf", "nan", "1e400", "0", "-1.5"] {
        assert_eq!(
            finite_positive(raw, ferr).unwrap_err().to_string(),
            ferr,
            "{raw}"
        );
    }
    // Content-Length is stripped first in the reference, then `int()`.
    assert_eq!(content_length("42"), Some(42));
    assert_eq!(content_length(&"9".repeat(42)), Some(i128::MAX));
    assert_eq!(
        content_length(&format!("-{}", "9".repeat(42))),
        Some(-i128::MAX)
    );
}
