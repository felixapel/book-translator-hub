//! M4 reader-session parity tests. Every expected value below comes from the
//! frozen Python reference (`reader_session.py` at ddcaa33, Python 3.11.15
//! with the frozen lock), run with the same synthetic inputs: subjects,
//! `Set-Cookie` strings, config messages, forwarded probe headers and the
//! authority-response outcome matrix. A fake `AuthorityClient` stands in for
//! the identity authority; nothing here touches the network.
use super::*;
use crate::auth::AuthorityResponse;
use axum::http::{HeaderName, HeaderValue};
use bytes::Bytes;
use futures_util::future::BoxFuture;
use std::{
    collections::VecDeque,
    fs,
    os::unix::fs::{DirBuilderExt, PermissionsExt},
    path::{Path, PathBuf},
    sync::atomic::{AtomicBool, AtomicUsize, Ordering},
};

const CONNECTOR: &str = "01234567-89ab-4cde-8123-0123456789ab";
const ORIGIN: &str = "https://books.example.test";
const KAVITA_BODY: &str = r#"{"id":7,"kavitaVersion":"0.9.0.2"}"#;
const TOKEN_A: &str = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";
const TOKEN_B: &str = "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB";

// Reference subjects (secret and tenant key both b"s" * 32 unless noted).
const KAVITA_7: &str =
    "reader-session:kavita:4f5962268f33328c93699b45ece1dd9b661e17eec18533e29e122a18ce3cd410";
const KAVITA_7_TENANT_T: &str =
    "reader-session:kavita:0b91e8b87b29b1e67b873a5498db6dfd250025886d048a3db889944ad79b540b";
const KAVITA_B_7: &str =
    "reader-session:kavita:c0219134c133e16caa0b92505c1a2298aa301fdb89f6b8294e90f3fcdad9be7a";
const KAVITA_PORT_80_7: &str =
    "reader-session:kavita:05e95b3c1b0b5d77c634e3cc54210e0070cf5c9d2d209009cee22f3cb70a714e";
const KAVITA_IPV6_7: &str =
    "reader-session:kavita:2ee715a09f4f43217ab8500828fc91c0c5e23dec81b09aa6a86c4c5ce5fa2bce";
const CWA_ONE_TWO: &str =
    "reader-session:cwa:fd049f215029d5f18556e698c58ef297cd92fdf215a0dd155a95e879c94f872d";
const CWA_THREE: &str =
    "reader-session:cwa:26559e8e846dc3a7ea3b986de45ded1e561d1f144b339e3506cbfba448121904";
const CWA_SECRET_REMEMBER: &str =
    "reader-session:cwa:c500219cdfba111a90ac97620d6fca594b2cdb282b7715269f3c35627a83f19e";
const CWA_USER_3: &str =
    "reader-session:cwa:a3af37731c7c1335aba9b672063d95f679bda532a7112fb507e50f898fb46940";
const CWA_USER_4: &str =
    "reader-session:cwa:e4636d1e0fc554f4a2f5d86d819b5819b9e7ef88b36e9d83820370a925b20a8b";
const CWA_PLAIN3_REMEMBER_OPAQUE: &str =
    "reader-session:cwa:5dd8be966b3bf72a16c5550f9c0caab55f4a2dfc2e7039eec2c3f25fc5e27911";
const TOKEN_DIGEST_A_SECRET_S: &str =
    "5fb7c800447465df337e82cc3fee26d998d2433dc7c5aba239b93169d50d0588";

// Flask-shaped cookies produced by the reference test helper `_signed_cookie`.
const COOKIE_FIRST: &str = "eyJfdXNlcl9pZCI6IjMiLCJfcmFuZG9tIjoicjEifQ.AAAA.signature-AAAA";
const COOKIE_ROTATED: &str = ".eJyrVoovLU4tis9MUbJSMlbSUYovSsxLyc8F8ooMgdzcxPTM5PjijNSctPjk_NK8kmIlq-raWgDzCxK4.AAAB.signature-AAAB";
const COOKIE_OTHER: &str = "eyJfdXNlcl9pZCI6IjQifQ.AAAA.signature-AAAA";
const COOKIE_PLAIN3: &str = "eyJfdXNlcl9pZCI6IjMifQ.ZZ0001.signature-ZZ0001";
const COOKIE_REMEMBER: &str = "eyJ1c2VyIjozLCJyYW5kb20iOiJyMSJ9.BBBB.signature-BBBB";
const COOKIE_REMEMBER_ZZ: &str = "eyJ1c2VyIjozLCJyYW5kb20iOiJyMSJ9.ZZ0001.signature-ZZ0001";

// ---------------------------------------------------------------------------
// Fake authority
// ---------------------------------------------------------------------------

#[derive(Clone)]
struct Call {
    endpoint: Endpoint,
    headers: Vec<(&'static str, String)>,
    timeout: Duration,
    deadline: Instant,
}
impl Call {
    fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(n, _)| *n == name)
            .map(|(_, v)| v.as_str())
    }
    fn cookie(&self) -> &str {
        self.header("cookie").expect("cookie credential")
    }
    fn wire(&self) -> Vec<(String, String)> {
        self.headers
            .iter()
            .map(|(n, v)| ((*n).to_owned(), v.clone()))
            .collect()
    }
}

fn wire(pairs: &[(&str, &str)]) -> Vec<(String, String)> {
    pairs
        .iter()
        .map(|(n, v)| ((*n).to_owned(), (*v).to_owned()))
        .collect()
}

enum Chunk {
    Data(Vec<u8>),
    Sleep(Duration),
    Fail,
}

struct Fake {
    status: u16,
    headers: Vec<(String, String)>,
    chunks: VecDeque<Chunk>,
    dropped: Arc<AtomicBool>,
}
impl Fake {
    fn new(status: u16, content_type: Option<&str>, body: &[u8]) -> Self {
        let mut headers = Vec::new();
        if let Some(content_type) = content_type {
            headers.push(("Content-Type".to_owned(), content_type.to_owned()));
        }
        headers.push(("Content-Length".to_owned(), body.len().to_string()));
        // The reference fake always sends an unrelated Set-Cookie.
        headers.push(("Set-Cookie".to_owned(), "must-not-be-forwarded=1".into()));
        Self {
            status,
            headers,
            chunks: VecDeque::from([Chunk::Data(body.to_vec())]),
            dropped: Arc::default(),
        }
    }
    fn json(body: &str) -> Self {
        Self::new(200, Some("application/json"), body.as_bytes())
    }
    fn status(status: u16) -> Self {
        Self::new(status, Some("application/json"), b"")
    }
    fn without(mut self, name: &str) -> Self {
        self.headers.retain(|(n, _)| !n.eq_ignore_ascii_case(name));
        self
    }
    fn with(mut self, name: &str, value: &str) -> Self {
        self.headers.retain(|(n, _)| !n.eq_ignore_ascii_case(name));
        self.headers.push((name.to_owned(), value.to_owned()));
        self
    }
    fn stream(mut self, chunks: Vec<Chunk>) -> Self {
        self.chunks = chunks.into();
        self
    }
}
impl Drop for Fake {
    fn drop(&mut self) {
        self.dropped.store(true, Ordering::SeqCst);
    }
}
impl AuthorityResponse for Fake {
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
            loop {
                match self.chunks.pop_front() {
                    None => return Ok(None),
                    Some(Chunk::Data(data)) => return Ok(Some(Bytes::from(data))),
                    Some(Chunk::Sleep(delay)) => tokio::time::sleep(delay).await,
                    Some(Chunk::Fail) => return Err(()),
                }
            }
        })
    }
}

enum Act {
    Fail,
    Respond(Fake),
    Late(Duration, Fake),
}

type Responder = Box<dyn Fn(usize, &Call) -> Act + Send + Sync>;

struct Script {
    calls: Mutex<Vec<Call>>,
    closed: Mutex<Vec<Arc<AtomicBool>>>,
    responder: Responder,
}
impl AuthorityClient for Script {
    fn get<'a>(
        &'a self,
        endpoint: &'a Endpoint,
        headers: Vec<(&'static str, String)>,
        timeout: Duration,
        deadline: Instant,
    ) -> BoxFuture<'a, Result<Box<dyn AuthorityResponse>, ()>> {
        let call = Call {
            endpoint: endpoint.clone(),
            headers,
            timeout,
            deadline,
        };
        let index = {
            let mut calls = lock(&self.calls);
            calls.push(call.clone());
            calls.len() - 1
        };
        let act = (self.responder)(index, &call);
        Box::pin(async move {
            let fake = match act {
                Act::Fail => return Err(()),
                Act::Respond(fake) => fake,
                Act::Late(delay, fake) => {
                    tokio::time::sleep(delay).await;
                    fake
                }
            };
            lock(&self.closed).push(fake.dropped.clone());
            Ok(Box::new(fake) as Box<dyn AuthorityResponse>)
        })
    }
}

// ---------------------------------------------------------------------------
// Broker rig
// ---------------------------------------------------------------------------

#[derive(Clone, Copy)]
enum Base {
    Kavita,
    Cwa,
}

fn env_with(base: Base, overrides: &[(&str, &str)]) -> Environment {
    let mut env = Environment::from([
        ("BT_READER_CONNECTOR_ID".to_owned(), CONNECTOR.to_owned()),
        ("BT_PUBLIC_ORIGIN".to_owned(), ORIGIN.to_owned()),
    ]);
    let (kind, url, version) = match base {
        Base::Kavita => ("kavita", "http://kavita:5000/api/Account", "0.9.0.2"),
        Base::Cwa => ("cwa", "http://calibre-web:8083/ajax/emailstat", "4.0.6"),
    };
    env.insert("BT_READER_TYPE".into(), kind.into());
    env.insert("BT_READER_AUTH_URL".into(), url.into());
    env.insert("BT_READER_VERSION".into(), version.into());
    for (name, value) in overrides {
        env.insert((*name).to_owned(), (*value).to_owned());
    }
    env
}

fn binding() -> Binding {
    Binding {
        remote_addr: "203.0.113.9".into(),
        user_agent: Some("Reader/1.0".into()),
    }
}
fn binding_with(address: &str, agent: Option<&str>) -> Binding {
    Binding {
        remote_addr: address.into(),
        user_agent: agent.map(str::to_owned),
    }
}

fn headers(pairs: &[(&str, &str)]) -> HeaderMap {
    let mut map = HeaderMap::new();
    for (name, value) in pairs {
        map.append(
            HeaderName::from_bytes(name.as_bytes()).unwrap(),
            HeaderValue::from_bytes(value.as_bytes()).unwrap(),
        );
    }
    map
}

fn letter_tokens() -> Box<dyn Fn() -> String + Send + Sync> {
    let next = AtomicUsize::new(0);
    Box::new(move || {
        let letter = char::from(b'A' + (next.fetch_add(1, Ordering::SeqCst) % 26) as u8);
        letter.to_string().repeat(43)
    })
}

fn kavita_ok(_: usize, _: &Call) -> Act {
    Act::Respond(Fake::json(KAVITA_BODY))
}
fn cwa_ok(_: usize, _: &Call) -> Act {
    Act::Respond(Fake::json("[]"))
}

struct Rig {
    broker: Broker,
    script: Arc<Script>,
}
impl Rig {
    fn build(
        base: Base,
        overrides: &[(&str, &str)],
        keys: ([u8; 32], [u8; 32]),
        responder: impl Fn(usize, &Call) -> Act + Send + Sync + 'static,
    ) -> Self {
        let settings = BrokerSettings::parse(&env_with(base, overrides)).unwrap();
        let script = Arc::new(Script {
            calls: Mutex::default(),
            closed: Mutex::default(),
            responder: Box::new(responder),
        });
        let mut broker = Broker::new(settings, keys.0, keys.1, script.clone());
        broker.token_factory = Some(letter_tokens());
        Self { broker, script }
    }
    fn with(
        base: Base,
        overrides: &[(&str, &str)],
        responder: impl Fn(usize, &Call) -> Act + Send + Sync + 'static,
    ) -> Self {
        Self::build(base, overrides, ([b's'; 32], [b's'; 32]), responder)
    }
    fn kavita(overrides: &[(&str, &str)]) -> Self {
        Self::with(Base::Kavita, overrides, kavita_ok)
    }
    fn cwa(overrides: &[(&str, &str)]) -> Self {
        Self::with(Base::Cwa, overrides, cwa_ok)
    }
    fn calls(&self) -> Vec<Call> {
        lock(&self.script.calls).clone()
    }
    fn call_count(&self) -> usize {
        lock(&self.script.calls).len()
    }
    fn cookies_sent(&self) -> Vec<String> {
        self.calls()
            .iter()
            .map(|call| call.cookie().to_owned())
            .collect()
    }
    async fn exchange(
        &self,
        pairs: &[(&str, &str)],
        binding: &Binding,
    ) -> Result<SessionIssue, BrokerError> {
        self.broker.exchange(&headers(pairs), binding).await
    }
    /// A kavita bearer exchange from the reference tests.
    async fn bearer(&self) -> SessionIssue {
        self.exchange(
            &[("origin", ORIGIN), ("authorization", "Bearer access-token")],
            &binding(),
        )
        .await
        .unwrap()
    }
    async fn cwa_cookie(&self, cookie: &str) -> Result<SessionIssue, BrokerError> {
        self.exchange(&[("origin", ORIGIN), ("cookie", cookie)], &binding())
            .await
    }
    fn authenticate(
        &self,
        pairs: &[(&str, &str)],
        binding: &Binding,
    ) -> Result<Subject, BrokerError> {
        self.broker.authenticate(&headers(pairs), binding)
    }
    fn subject_of(&self, cookie: &str) -> String {
        self.authenticate(&[("cookie", cookie)], &binding())
            .map(|s| s.as_str().to_owned())
            .unwrap_or_else(|e| panic!("session cookie rejected: {e:?}"))
    }
    fn revoke(&self, pairs: &[(&str, &str)], binding: &Binding) -> Result<(), BrokerError> {
        self.broker.revoke(&headers(pairs), binding)
    }
    fn expire(&self, token: &str) {
        let digest = self.broker.token_digest(token);
        lock(&self.broker.store)
            .records
            .get_mut(&digest)
            .expect("live session")
            .expires_at = Instant::now();
    }
    fn stored(&self) -> usize {
        lock(&self.broker.store).records.len()
    }
}

fn rejected<T>(result: Result<T, BrokerError>) -> BrokerError {
    match result {
        Ok(_) => panic!("expected a broker error"),
        Err(error) => error,
    }
}
fn token_of(issue: &SessionIssue) -> String {
    let pair = issue.set_cookie.split(';').next().unwrap();
    pair.split_once('=').unwrap().1.to_owned()
}

// ---------------------------------------------------------------------------
// Configuration (BrokerSettings::parse against ReaderSessionBroker.__init__)
// ---------------------------------------------------------------------------

struct Expect {
    origin: &'static str,
    secure: bool,
    cookie: &'static str,
    ttl: u64,
    max_entries: usize,
    timeout: f64,
    max_response: usize,
}

type ConfigRow = (
    Base,
    &'static [(&'static str, &'static str)],
    Result<Expect, &'static str>,
);

/// Observed from the frozen reference: 271 environment variations of the
/// kavita and cwa baselines (keys are separate typed arrays in the
/// candidate, so only the environment-derived checks appear here).
const CONFIG_CASES: &[ConfigRow] = &[
    (
        Base::Kavita,
        &[("BT_READER_TYPE", "unknown")],
        Err("BT_READER_TYPE must be cwa or kavita"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_TYPE", "")],
        Err("BT_READER_TYPE must be cwa or kavita"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_TYPE", "CWA")],
        Err("BT_READER_TYPE must be cwa or kavita"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_VERSION", "0.9.9.9")],
        Err("Kavita reader version is not certified"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_VERSION", "")],
        Err("Kavita reader version is not certified"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_VERSION", "0.9.1.4")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_READER_VERSION", " 0.9.0.2")],
        Err("Kavita reader version is not certified"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_VERSION", "")],
        Err("BT_READER_VERSION is required"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_VERSION", "anything")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_READER_CONNECTOR_ID", "not-a-uuid")],
        Err("BT_READER_CONNECTOR_ID must be a canonical UUID"),
    ),
    (
        Base::Kavita,
        &[(
            "BT_READER_CONNECTOR_ID",
            "01234567-89AB-4CDE-8123-0123456789AB",
        )],
        Err("BT_READER_CONNECTOR_ID must be a canonical UUID"),
    ),
    (
        Base::Kavita,
        &[(
            "BT_READER_CONNECTOR_ID",
            "01234567-89ab-6cde-8123-0123456789ab",
        )],
        Err("BT_READER_CONNECTOR_ID must be a canonical UUID"),
    ),
    (
        Base::Kavita,
        &[(
            "BT_READER_CONNECTOR_ID",
            "01234567-89ab-4cde-c123-0123456789ab",
        )],
        Err("BT_READER_CONNECTOR_ID must be a canonical UUID"),
    ),
    (
        Base::Kavita,
        &[(
            "BT_READER_CONNECTOR_ID",
            "01234567-89ab-4cde-8123-0123456789ab\n",
        )],
        Err("BT_READER_CONNECTOR_ID must be a canonical UUID"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_CONNECTOR_ID", "")],
        Err("BT_READER_CONNECTOR_ID must be a canonical UUID"),
    ),
    (
        Base::Kavita,
        &[(
            "BT_READER_CONNECTOR_ID",
            "01234567-89ab-0cde-8123-0123456789ab",
        )],
        Err("BT_READER_CONNECTOR_ID must be a canonical UUID"),
    ),
    (
        Base::Kavita,
        &[(
            "BT_READER_CONNECTOR_ID",
            "01234567-89ab-1cde-9123-0123456789ab",
        )],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_TTL_SECONDS", "soon")],
        Err("BT_SESSION_TTL_SECONDS must be a positive integer"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_TTL_SECONDS", "301")],
        Err("BT_SESSION_TTL_SECONDS must not exceed 300"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_TTL_SECONDS", "300")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_TTL_SECONDS", "1")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 1,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_TTL_SECONDS", "0")],
        Err("BT_SESSION_TTL_SECONDS must be a positive integer"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_TTL_SECONDS", "-1")],
        Err("BT_SESSION_TTL_SECONDS must be a positive integer"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_TTL_SECONDS", " 5 ")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 5,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_TTL_SECONDS", "1_0")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 10,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_TTL_SECONDS", "+7")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 7,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_TTL_SECONDS", "5.0")],
        Err("BT_SESSION_TTL_SECONDS must be a positive integer"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_TTL_SECONDS", "٣")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 3,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_TTL_SECONDS", "")],
        Err("BT_SESSION_TTL_SECONDS must be a positive integer"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_MAX_ENTRIES", "many")],
        Err("BT_SESSION_MAX_ENTRIES must be a positive integer"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_MAX_ENTRIES", "0")],
        Err("BT_SESSION_MAX_ENTRIES must be a positive integer"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_MAX_ENTRIES", "2")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 2,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_MAX_ENTRIES", " 3 ")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 3,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_MAX_ENTRIES", "1_000")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 1000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_MAX_ENTRIES", "99999999999999999999999")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 18446744073709551615,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_MAX_ENTRIES", "-1")],
        Err("BT_SESSION_MAX_ENTRIES must be a positive integer"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_MAX_ENTRIES", "")],
        Err("BT_SESSION_MAX_ENTRIES must be a positive integer"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_TIMEOUT_SECONDS", "soon")],
        Err("BT_READER_AUTH_TIMEOUT_SECONDS must be finite and positive"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_TIMEOUT_SECONDS", "0")],
        Err("BT_READER_AUTH_TIMEOUT_SECONDS must be finite and positive"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_TIMEOUT_SECONDS", "0.5")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 0.5,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_TIMEOUT_SECONDS", "nan")],
        Err("BT_READER_AUTH_TIMEOUT_SECONDS must be finite and positive"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_TIMEOUT_SECONDS", "inf")],
        Err("BT_READER_AUTH_TIMEOUT_SECONDS must be finite and positive"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_TIMEOUT_SECONDS", "-1")],
        Err("BT_READER_AUTH_TIMEOUT_SECONDS must be finite and positive"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_TIMEOUT_SECONDS", "1e-3")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 0.001,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_TIMEOUT_SECONDS", " 2 ")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_TIMEOUT_SECONDS", "1_0")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 10.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_TIMEOUT_SECONDS", "1e400")],
        Err("BT_READER_AUTH_TIMEOUT_SECONDS must be finite and positive"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_TIMEOUT_SECONDS", "-inf")],
        Err("BT_READER_AUTH_TIMEOUT_SECONDS must be finite and positive"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_TIMEOUT_SECONDS", "")],
        Err("BT_READER_AUTH_TIMEOUT_SECONDS must be finite and positive"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_TIMEOUT_SECONDS", "٢")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_MAX_RESPONSE_BYTES", "big")],
        Err("BT_READER_AUTH_MAX_RESPONSE_BYTES must be a positive integer"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_MAX_RESPONSE_BYTES", "0")],
        Err("BT_READER_AUTH_MAX_RESPONSE_BYTES must be a positive integer"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_MAX_RESPONSE_BYTES", "64")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 64,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_MAX_RESPONSE_BYTES", " 8 ")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 8,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_MAX_RESPONSE_BYTES", "1_0")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 10,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_MAX_RESPONSE_BYTES", "-4")],
        Err("BT_READER_AUTH_MAX_RESPONSE_BYTES must be a positive integer"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_MAX_RESPONSE_BYTES", "")],
        Err("BT_READER_AUTH_MAX_RESPONSE_BYTES must be a positive integer"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_COOKIE_NAME", "bad name")],
        Err("BT_SESSION_COOKIE_NAME is invalid"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_COOKIE_NAME", "bt-kavita-session")],
        Err("BT_SESSION_COOKIE_NAME must match the public origin security boundary"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_COOKIE_NAME", "__Host-bt-kavita-session")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-kavita-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_COOKIE_NAME", "__Host-bt+session")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt+session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[(
            "BT_SESSION_COOKIE_NAME",
            "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
        )],
        Err("BT_SESSION_COOKIE_NAME must match the public origin security boundary"),
    ),
    (
        Base::Kavita,
        &[(
            "BT_SESSION_COOKIE_NAME",
            "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
        )],
        Err("BT_SESSION_COOKIE_NAME is invalid"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_COOKIE_NAME", "__Host-")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_COOKIE_NAME", "a=b")],
        Err("BT_SESSION_COOKIE_NAME is invalid"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_COOKIE_NAME", "a;b")],
        Err("BT_SESSION_COOKIE_NAME is invalid"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_COOKIE_NAME", "ünï")],
        Err("BT_SESSION_COOKIE_NAME is invalid"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_COOKIE_NAME", "__host-x")],
        Err("BT_SESSION_COOKIE_NAME must match the public origin security boundary"),
    ),
    (
        Base::Kavita,
        &[("BT_SESSION_COOKIE_NAME", "bt-session")],
        Err("BT_SESSION_COOKIE_NAME must match the public origin security boundary"),
    ),
    (
        Base::Kavita,
        &[
            ("BT_SESSION_COOKIE_NAME", "bt-session"),
            ("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8385"),
        ],
        Ok(Expect {
            origin: "http://127.0.0.1:8385",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[
            ("BT_SESSION_COOKIE_NAME", "custom"),
            ("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8385"),
        ],
        Ok(Expect {
            origin: "http://127.0.0.1:8385",
            secure: false,
            cookie: "custom",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[
            ("BT_SESSION_COOKIE_NAME", "__Host-bt-session"),
            ("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8385"),
        ],
        Err("BT_SESSION_COOKIE_NAME must match the public origin security boundary"),
    ),
    (
        Base::Kavita,
        &[
            ("BT_SESSION_COOKIE_NAME", "__Host-custom"),
            ("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8385"),
        ],
        Err("BT_SESSION_COOKIE_NAME must match the public origin security boundary"),
    ),
    (
        Base::Kavita,
        &[
            ("BT_SESSION_COOKIE_NAME", "bad name"),
            ("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8385"),
        ],
        Err("BT_SESSION_COOKIE_NAME is invalid"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://books.example.test")],
        Err("reader sessions require HTTPS outside loopback development"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8385")],
        Ok(Expect {
            origin: "http://127.0.0.1:8385",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://localhost")],
        Ok(Expect {
            origin: "http://localhost",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://LOCALHOST:8385")],
        Ok(Expect {
            origin: "http://localhost:8385",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://[::1]:8385")],
        Ok(Expect {
            origin: "http://[::1]:8385",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.2")],
        Ok(Expect {
            origin: "http://127.0.0.2",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://[::ffff:127.0.0.1]")],
        Ok(Expect {
            origin: "http://[::ffff:127.0.0.1]",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://0.0.0.0")],
        Err("reader sessions require HTTPS outside loopback development"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://localhost.")],
        Err("reader sessions require HTTPS outside loopback development"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://10.0.0.1")],
        Err("reader sessions require HTTPS outside loopback development"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://127.0.0.1")],
        Ok(Expect {
            origin: "https://127.0.0.1",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "HTTPS://BOOKS.Example.Test")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test/")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test//")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test:443")],
        Ok(Expect {
            origin: "https://books.example.test:443",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test:8443")],
        Ok(Expect {
            origin: "https://books.example.test:8443",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test:0443")],
        Err("BT_PUBLIC_ORIGIN must contain one exact authority"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test:")],
        Err("BT_PUBLIC_ORIGIN must contain one exact authority"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[2001:db8::7]")],
        Ok(Expect {
            origin: "https://[2001:db8::7]",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[2001:DB8::7]:8443")],
        Ok(Expect {
            origin: "https://[2001:db8::7]:8443",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://[::1]")],
        Ok(Expect {
            origin: "http://[::1]",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.1")],
        Err("reader sessions require HTTPS outside loopback development"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://2130706433")],
        Err("reader sessions require HTTPS outside loopback development"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test:99999")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test:65535")],
        Ok(Expect {
            origin: "https://books.example.test:65535",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test:0")],
        Ok(Expect {
            origin: "https://books.example.test:0",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://-bad.test")],
        Ok(Expect {
            origin: "https://-bad.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://a..b")],
        Ok(Expect {
            origin: "https://a..b",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books_example.test")],
        Ok(Expect {
            origin: "https://books_example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", " http://127.0.0.1:8385")],
        Err("BT_PUBLIC_ORIGIN must be one clean origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8385\n")],
        Err("BT_PUBLIC_ORIGIN must be one clean origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8385é")],
        Err("BT_PUBLIC_ORIGIN must be one clean origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://[::1:8385")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.1:notaport")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "ftp://127.0.0.1:8385")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "//127.0.0.1:8385")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8385/path")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8385?query=1")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.1:08385")],
        Err("BT_PUBLIC_ORIGIN must contain one exact authority"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8385#frag")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://user@127.0.0.1:8385")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://user:pw@127.0.0.1:8385")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8385/ ")],
        Err("BT_PUBLIC_ORIGIN must be one clean origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "books.example.test")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https:books.example.test")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test\t")],
        Err("BT_PUBLIC_ORIGIN must be one clean origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books .example.test")],
        Err("BT_PUBLIC_ORIGIN must be one clean origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test\u{7f}")],
        Err("BT_PUBLIC_ORIGIN must be one clean origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test\u{0}")],
        Err("BT_PUBLIC_ORIGIN must be one clean origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[books]")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://[::1]x")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test?")],
        Err("BT_PUBLIC_ORIGIN must contain one exact authority"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test#")],
        Err("BT_PUBLIC_ORIGIN must contain one exact authority"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test/path/")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "HTTPS://books.example.test")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test:8443/")],
        Ok(Expect {
            origin: "https://books.example.test:8443",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://Books.Example.Test:8443")],
        Ok(Expect {
            origin: "https://books.example.test:8443",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test:+443")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test:٤٤٣")],
        Err("BT_PUBLIC_ORIGIN must be one clean origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test:44 3")],
        Err("BT_PUBLIC_ORIGIN must be one clean origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8385\r")],
        Err("BT_PUBLIC_ORIGIN must be one clean origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[::1]:99999")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://xn--bcher-kva.example")],
        Ok(Expect {
            origin: "https://xn--bcher-kva.example",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://bücher.example")],
        Err("BT_PUBLIC_ORIGIN must be one clean origin"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://[::1:8083/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:bad/ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            " http://calibre-web:8083/ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://calibre-web:8083/wrong")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "ftp://calibre-web:8083/ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://user:pass@calibre-web:8083/ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:8083/ajax/emailstat/",
        )],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:8083/ajax/emailstat?x=1",
        )],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:8083/ajax/emailstat#f",
        )],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "HTTP://CALIBRE-WEB:08083/ajax/emailstat",
        )],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "https://calibre-web/ajax/emailstat")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http:///ajax/emailstat")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "//calibre-web/ajax/emailstat")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:99999/ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://calibre-web:-1/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:8083/ajax/emailstat ",
        )],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:8083/AJAX/emailstat",
        )],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://[2001:db8::7]:8083/ajax/emailstat",
        )],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://[2001:db8::7/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://[not-ip]/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://calibre-web:8083/api/Account")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://calibre-web:/ajax/emailstat")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://calibre-web:0/ajax/emailstat")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_URL", "http://kavita:5000/api/Account")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_URL", "http://kavita:5000/ajax/emailstat")],
        Err("BT_READER_AUTH_URL must target exact /api/Account"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_URL", "http://kavita:5000/api/account")],
        Err("BT_READER_AUTH_URL must target exact /api/Account"),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_URL", "http://kavita/api/Account")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_URL", "HTTP://KAVITA:05000/api/Account")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_URL", "http://[2001:db8::7]:80/api/Account")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_READER_AUTH_URL", "http://kavita:5000/api/Account/")],
        Err("BT_READER_AUTH_URL must target exact /api/Account"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://[::1]x:8083/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://x[::1]:8083/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://[::1]:8083/ajax/emailstat")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://[::ffff:127.0.0.1]:8083/ajax/emailstat",
        )],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://[127.0.0.1]:8083/ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://[]:8083/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://[::1]:8083:9/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://:8083/ajax/emailstat")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://@calibre/ajax/emailstat")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://user@/ajax/emailstat")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://[::1]@calibre/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:8083\\ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:８０８３/ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:80_83/ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:+8083/ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web: 8083/ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:65535/ajax/emailstat",
        )],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:65536/ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://CALIBRE-WEB/ajax/emailstat")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://calibre-web./ajax/emailstat")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://-/ajax/emailstat")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://127.0.0.1:8083/ajax/emailstat")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://localhost:8083/ajax/emailstat")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:8083/ajax/emailstat;p",
        )],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:8083/ajax/emailstat%2f",
        )],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:8083/ajax//emailstat",
        )],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:8083//ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "HtTp://calibre/ajax/emailstat")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http:calibre/ajax/emailstat")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http:/calibre/ajax/emailstat")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://calibre")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://calibre/")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[::1]x")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://x[::1]")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[::1]")],
        Ok(Expect {
            origin: "https://[::1]",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[::1]:8443")],
        Ok(Expect {
            origin: "https://[::1]:8443",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[::1]:")],
        Err("BT_PUBLIC_ORIGIN must contain one exact authority"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[127.0.0.1]")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[]")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://[::ffff:127.0.0.2]:8385")],
        Ok(Expect {
            origin: "http://[::ffff:127.0.0.2]:8385",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://[::ffff:10.0.0.1]")],
        Err("reader sessions require HTTPS outside loopback development"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://[::ffff:7f00:1]")],
        Ok(Expect {
            origin: "http://[::ffff:7f00:1]",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://[0:0:0:0:0:0:0:1]")],
        Ok(Expect {
            origin: "http://[0:0:0:0:0:0:0:1]",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://[::0001]")],
        Ok(Expect {
            origin: "http://[::0001]",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://[::1]:8385/")],
        Ok(Expect {
            origin: "http://[::1]:8385",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[2001:db8::7]:")],
        Err("BT_PUBLIC_ORIGIN must contain one exact authority"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://user@[::1]")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[::1]@books")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.1.")],
        Err("reader sessions require HTTPS outside loopback development"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.1:0")],
        Ok(Expect {
            origin: "http://127.0.0.1:0",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.1:00080")],
        Err("BT_PUBLIC_ORIGIN must contain one exact authority"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.255.255.255")],
        Ok(Expect {
            origin: "http://127.255.255.255",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://localhost:")],
        Err("BT_PUBLIC_ORIGIN must contain one exact authority"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://localhost:80/")],
        Ok(Expect {
            origin: "http://localhost:80",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://localhost./")],
        Err("reader sessions require HTTPS outside loopback development"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://LocalHost")],
        Ok(Expect {
            origin: "http://localhost",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.1:65536")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test:65536")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test ")],
        Err("BT_PUBLIC_ORIGIN must be one clean origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test ")],
        Err("BT_PUBLIC_ORIGIN must be one clean origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://é.test")],
        Err("BT_PUBLIC_ORIGIN must be one clean origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test\\")],
        Ok(Expect {
            origin: "https://books.example.test\\",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test/\\")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test:8443:9")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:8083:9/ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://a:b:c/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://::1/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://user:pw@calibre:8083:9/ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://u@calibre@x/ajax/emailstat")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:8083:/ajax/emailstat",
        )],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://:/ajax/emailstat")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://calibre::8083/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://[::1]:/ajax/emailstat")],
        Ok(Expect {
            origin: "https://books.example.test",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://[::1]:abc/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://u:p@[::1]:8083/ajax/emailstat")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://u@[::1]x:8083/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://[::1][::2]/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://[::1]]/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://[[::1]/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://calibre]/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://[calibre/ajax/emailstat")],
        Err("BT_READER_AUTH_URL is invalid"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://a:b:c")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://a::1")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test:8443:")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://::1")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[::1][::2]")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[::1]]")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[[::1]")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://u@[::1]")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://books.example.test:8443@x")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[::1]:8443:9")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[::1]/")],
        Ok(Expect {
            origin: "https://[::1]",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[::1]//")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://:8443")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://:")],
        Err("BT_PUBLIC_ORIGIN must be one http(s) origin"),
    ),
    // Formerly documented stricter candidate rejections; the candidate now
    // matches the reference `urlsplit` view (leading-C0 strip, tab/CR/LF
    // removal, IPv6 zones, vFuture hosts, unchecked reader hostnames).
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://[fe80::1%25eth0]")],
        Err("reader sessions require HTTPS outside loopback development"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[v1.x]")],
        Err("BT_PUBLIC_ORIGIN must contain one exact authority"),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "https://[::1%25eth0]")],
        Ok(Expect {
            origin: "https://[::1%25eth0]",
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://[::1%25eth0]:8385")],
        Ok(Expect {
            origin: "http://[::1%25eth0]:8385",
            secure: false,
            cookie: "bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://cal ibre/ajax/emailstat")],
        Ok(Expect {
            origin: ORIGIN,
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://a b/ajax/emailstat")],
        Ok(Expect {
            origin: ORIGIN,
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://[fe80::1%25eth0]:8083/ajax/emailstat",
        )],
        Ok(Expect {
            origin: ORIGIN,
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://[::1%eth0]:8083/ajax/emailstat",
        )],
        Ok(Expect {
            origin: ORIGIN,
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://[v1.x]:8083/ajax/emailstat")],
        Ok(Expect {
            origin: ORIGIN,
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://cal\nibre/ajax/emailstat")],
        Ok(Expect {
            origin: ORIGIN,
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "http://calibre\t/ajax/emailstat")],
        Ok(Expect {
            origin: ORIGIN,
            secure: true,
            cookie: "__Host-bt-session",
            ttl: 300,
            max_entries: 10000,
            timeout: 2.0,
            max_response: 262144,
        }),
    ),
    (
        Base::Cwa,
        &[(
            "BT_READER_AUTH_URL",
            "http://calibre-web:8083/ajax/emailstat\n",
        )],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
    (
        Base::Cwa,
        &[("BT_READER_AUTH_URL", "\thttp://calibre/ajax/emailstat")],
        Err("BT_READER_AUTH_URL must target exact /ajax/emailstat"),
    ),
];

#[test]
fn config_matrix_matches_the_frozen_reference_exactly() {
    let mut failures = Vec::new();
    for (base, overrides, expected) in CONFIG_CASES {
        let actual = BrokerSettings::parse(&env_with(*base, overrides));
        let matched = match (&actual, expected) {
            (Err(error), Err(message)) => error.to_string() == *message,
            (Ok(s), Ok(e)) => {
                s.public_origin == e.origin
                    && s.secure_cookie == e.secure
                    && s.cookie_name == e.cookie
                    && s.ttl_seconds == e.ttl
                    && s.max_entries == e.max_entries
                    && s.timeout == e.timeout
                    && s.max_response == e.max_response
            }
            _ => false,
        };
        if !matched {
            let shown = match &actual {
                Ok(s) => format!(
                    "Ok({}, {}, {})",
                    s.public_origin, s.cookie_name, s.ttl_seconds
                ),
                Err(e) => format!("Err({e})"),
            };
            failures.push(format!(
                "{overrides:?} -> {shown}, reference {}",
                match expected {
                    Ok(e) => format!("Ok({}, {}, {})", e.origin, e.cookie, e.ttl),
                    Err(m) => format!("Err({m})"),
                }
            ));
        }
    }
    assert!(
        failures.is_empty(),
        "{} of {} config cases differ:\n{}",
        failures.len(),
        CONFIG_CASES.len(),
        failures.join("\n")
    );
}

fn config_error(base: Base, overrides: &[(&str, &str)]) -> String {
    match BrokerSettings::parse(&env_with(base, overrides)) {
        Ok(_) => panic!("{overrides:?} unexpectedly validated"),
        Err(error) => error.to_string(),
    }
}

#[test]
fn secure_reader_cookie_name_must_keep_host_prefix() {
    let message = config_error(
        Base::Kavita,
        &[("BT_SESSION_COOKIE_NAME", "bt-kavita-session")],
    );
    assert_eq!(
        message,
        "BT_SESSION_COOKIE_NAME must match the public origin security boundary"
    );
}

#[test]
fn configuration_enforces_https_except_loopback_development() {
    assert_eq!(
        config_error(
            Base::Kavita,
            &[("BT_PUBLIC_ORIGIN", "http://books.example.test")]
        ),
        "reader sessions require HTTPS outside loopback development"
    );
    let local = BrokerSettings::parse(&env_with(
        Base::Kavita,
        &[("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8385")],
    ))
    .unwrap();
    assert_eq!(local.cookie_name, "bt-session");
    assert!(!local.secure_cookie);
    assert_eq!(local.public_origin, "http://127.0.0.1:8385");
}

#[test]
fn public_origin_rejects_dirty_ambiguous_or_non_http_authorities() {
    let cases = [
        ("one clean origin", " http://127.0.0.1:8385"),
        ("one clean origin", "http://127.0.0.1:8385\n"),
        ("one clean origin", "http://127.0.0.1:8385é"),
        ("one http(s) origin", "http://[::1:8385"),
        ("one http(s) origin", "http://127.0.0.1:notaport"),
        ("one http(s) origin", "ftp://127.0.0.1:8385"),
        ("one http(s) origin", "//127.0.0.1:8385"),
        ("one http(s) origin", "http://127.0.0.1:8385/path"),
        ("one http(s) origin", "http://127.0.0.1:8385?query=1"),
        ("one exact authority", "http://127.0.0.1:08385"),
    ];
    for (fragment, origin) in cases {
        let message = config_error(Base::Kavita, &[("BT_PUBLIC_ORIGIN", origin)]);
        assert!(message.contains(fragment), "{origin:?}: {message}");
    }
}

#[test]
fn reader_auth_url_must_target_the_exact_reader_endpoint() {
    let cases = [
        (
            "BT_READER_AUTH_URL is invalid",
            "http://[::1:8083/ajax/emailstat",
        ),
        (
            "BT_READER_AUTH_URL is invalid",
            "http://calibre-web:bad/ajax/emailstat",
        ),
        (
            "must target exact /ajax/emailstat",
            " http://calibre-web:8083/ajax/emailstat",
        ),
        (
            "must target exact /ajax/emailstat",
            "http://calibre-web:8083/wrong",
        ),
        (
            "must target exact /ajax/emailstat",
            "ftp://calibre-web:8083/ajax/emailstat",
        ),
        (
            "must target exact /ajax/emailstat",
            "http://user:pass@calibre-web:8083/ajax/emailstat",
        ),
    ];
    for (fragment, url) in cases {
        let message = config_error(Base::Cwa, &[("BT_READER_AUTH_URL", url)]);
        assert!(message.contains(fragment), "{url:?}: {message}");
    }
}

#[test]
fn broker_configuration_is_bounded_and_fail_closed() {
    let cases = [
        (
            Base::Kavita,
            "BT_READER_TYPE must be cwa or kavita",
            &[("BT_READER_TYPE", "unknown")],
        ),
        (
            Base::Kavita,
            "not certified",
            &[("BT_READER_VERSION", "0.9.9.9")],
        ),
        (
            Base::Cwa,
            "BT_READER_VERSION is required",
            &[("BT_READER_VERSION", "")],
        ),
        (
            Base::Kavita,
            "BT_READER_CONNECTOR_ID must be a canonical UUID",
            &[("BT_READER_CONNECTOR_ID", "not-a-uuid")],
        ),
        (
            Base::Kavita,
            "BT_SESSION_TTL_SECONDS must be a positive integer",
            &[("BT_SESSION_TTL_SECONDS", "soon")],
        ),
        (
            Base::Kavita,
            "must not exceed 300",
            &[("BT_SESSION_TTL_SECONDS", "301")],
        ),
        (
            Base::Kavita,
            "BT_SESSION_MAX_ENTRIES must be a positive integer",
            &[("BT_SESSION_MAX_ENTRIES", "many")],
        ),
        (
            Base::Kavita,
            "BT_READER_AUTH_TIMEOUT_SECONDS must be finite and positive",
            &[("BT_READER_AUTH_TIMEOUT_SECONDS", "soon")],
        ),
        (
            Base::Kavita,
            "BT_READER_AUTH_TIMEOUT_SECONDS must be finite and positive",
            &[("BT_READER_AUTH_TIMEOUT_SECONDS", "0")],
        ),
        (
            Base::Kavita,
            "BT_READER_AUTH_MAX_RESPONSE_BYTES must be a positive integer",
            &[("BT_READER_AUTH_MAX_RESPONSE_BYTES", "big")],
        ),
        (
            Base::Kavita,
            "BT_SESSION_COOKIE_NAME is invalid",
            &[("BT_SESSION_COOKIE_NAME", "bad name")],
        ),
    ];
    for (base, fragment, overrides) in cases {
        let message = config_error(base, overrides);
        assert!(message.contains(fragment), "{overrides:?}: {message}");
    }
}

// ---------------------------------------------------------------------------
// Cookie naming, issue and authenticate
// ---------------------------------------------------------------------------

#[tokio::test]
async fn reader_specific_cookie_name_is_used_for_issue_and_authentication() {
    let rig = Rig::kavita(&[("BT_SESSION_COOKIE_NAME", "__Host-bt-kavita-session")]);
    let issue = rig.bearer().await;
    assert_eq!(
        issue.set_cookie,
        format!(
            "__Host-bt-kavita-session={TOKEN_A}; Path=/; Max-Age=300; HttpOnly; SameSite=Strict; Secure"
        )
    );
    assert_eq!(
        rig.subject_of(&format!("__Host-bt-kavita-session={TOKEN_A}")),
        KAVITA_7
    );
    assert_eq!(
        rejected(rig.authenticate(
            &[("cookie", &format!("__Host-bt-session={TOKEN_A}"))],
            &binding()
        )),
        BrokerError::Rejected
    );
}

#[tokio::test]
async fn cookie_with_punctuation_survives_exchange_and_authentication() {
    let rig = Rig::kavita(&[("BT_SESSION_COOKIE_NAME", "__Host-bt+session")]);
    let issue = rig.bearer().await;
    let cookie = issue.set_cookie.split(';').next().unwrap().to_owned();
    assert_eq!(cookie, format!("__Host-bt+session={TOKEN_A}"));
    assert_eq!(
        issue.set_cookie,
        format!("{cookie}; Path=/; Max-Age=300; HttpOnly; SameSite=Strict; Secure")
    );
    assert_eq!(rig.subject_of(&cookie), KAVITA_7);
}

#[tokio::test]
async fn native_kavita_exchange_forwards_only_access_jwt() {
    for (version, body) in [
        ("0.9.0.2", KAVITA_BODY),
        ("0.9.1.4", r#"{"id":7,"kavitaVersion":"0.9.1.4"}"#),
        ("0.9.2.0", r#"{"id":7,"kavitaVersion":"0.9.2.0"}"#),
    ] {
        let rig = Rig::with(
            Base::Kavita,
            &[("BT_READER_VERSION", version)],
            move |_, _| Act::Respond(Fake::json(body)),
        );
        let issue = rig
            .exchange(
                &[
                    ("origin", ORIGIN),
                    ("authorization", "Bearer access-token"),
                    ("cookie", "__Host-bt-session=old-token"),
                ],
                &binding(),
            )
            .await
            .unwrap();
        assert_eq!(token_of(&issue), TOKEN_A);
        assert_eq!(
            issue.set_cookie,
            format!(
                "__Host-bt-session={TOKEN_A}; Path=/; Max-Age=300; HttpOnly; SameSite=Strict; Secure"
            )
        );
        assert_eq!(issue.expires_in, 300);
        let calls = rig.calls();
        assert_eq!(calls.len(), 1);
        assert_eq!(
            calls[0].endpoint,
            Endpoint::new(
                crate::transport::Scheme::Http,
                "kavita",
                Some(5000),
                "/api/Account"
            )
        );
        assert_eq!(
            calls[0].wire(),
            wire(&[
                ("accept", "application/json"),
                ("authorization", "Bearer access-token"),
                ("x-forwarded-for", "203.0.113.9"),
                ("user-agent", "Reader/1.0"),
            ])
        );
        assert_eq!(calls[0].timeout, Duration::from_secs(2));
        assert!(calls[0].deadline > Instant::now());
        assert!(
            !format!("{:?}", calls[0].wire())
                .to_lowercase()
                .contains("refresh")
        );
        if version == "0.9.0.2" {
            assert_eq!(
                rig.subject_of(&format!("__Host-bt-session={TOKEN_A}")),
                KAVITA_7
            );
        }
    }
}

#[tokio::test]
async fn kavita_oidc_requires_the_exact_configured_account_version() {
    for (version, body, matches) in [
        ("0.9.2.0", r#"{"id":7,"kavitaVersion":"0.9.2.0"}"#, true),
        ("0.9.2.0", r#"{"id":7,"kavitaVersion":"0.9.1.4"}"#, false),
        ("0.9.1.4", r#"{"id":7,"kavitaVersion":"0.9.2.0"}"#, false),
    ] {
        let rig = Rig::with(
            Base::Kavita,
            &[("BT_READER_VERSION", version)],
            move |_, _| Act::Respond(Fake::json(body)),
        );
        let proof = [("origin", ORIGIN), ("cookie", ".AspNetCore.Cookies=value")];
        let result = rig.exchange(&proof, &binding()).await;
        if matches {
            assert_eq!(token_of(&result.unwrap()), TOKEN_A);
        } else {
            assert_eq!(rejected(result), BrokerError::Rejected);
        }
        assert_eq!(rig.call_count(), 1);
    }
}

#[tokio::test]
async fn oidc_chunks_are_exact_bounded_and_never_mixed_with_jwt() {
    let cookie =
        ".AspNetCore.Cookies=chunks-2; .AspNetCore.CookiesC1=first; .AspNetCore.CookiesC2=second";
    let rig = Rig::kavita(&[]);
    rig.exchange(&[("origin", ORIGIN), ("cookie", cookie)], &binding())
        .await
        .unwrap();
    let call = &rig.calls()[0];
    assert_eq!(call.cookie(), cookie);
    assert_eq!(call.header("authorization"), None);
    for invalid in [
        format!("{cookie}; .AspNetCore.CookiesC3=extra"),
        ".AspNetCore.Cookies=chunks-2; .AspNetCore.CookiesC1=missing-two".to_owned(),
    ] {
        let fresh = Rig::kavita(&[]);
        assert_eq!(
            rejected(
                fresh
                    .exchange(&[("origin", ORIGIN), ("cookie", &invalid)], &binding())
                    .await
            ),
            BrokerError::Rejected,
            "{invalid}"
        );
        assert_eq!(fresh.call_count(), 0);
    }
    let fresh = Rig::kavita(&[]);
    assert_eq!(
        rejected(
            fresh
                .exchange(
                    &[
                        ("origin", ORIGIN),
                        ("authorization", "Bearer access-token"),
                        ("cookie", ".AspNetCore.Cookies=value"),
                    ],
                    &binding(),
                )
                .await
        ),
        BrokerError::Rejected
    );
    assert_eq!(fresh.call_count(), 0);
}

#[tokio::test]
async fn kavita_exchange_discards_unrelated_ambient_cookies() {
    let single = Rig::kavita(&[]);
    single
        .exchange(
            &[
                ("origin", ORIGIN),
                (
                    "cookie",
                    "theme=dark; .AspNetCore.Cookies=single; stale-plugin=value",
                ),
            ],
            &binding(),
        )
        .await
        .unwrap();
    assert_eq!(single.calls()[0].cookie(), ".AspNetCore.Cookies=single");

    let chunked = Rig::kavita(&[]);
    chunked
        .exchange(
            &[
                ("origin", ORIGIN),
                (
                    "cookie",
                    "theme=dark; .AspNetCore.Cookies=chunks-2; .AspNetCore.CookiesC1=first; \
                     .AspNetCore.CookiesC2=second; stale-plugin=value",
                ),
            ],
            &binding(),
        )
        .await
        .unwrap();
    assert_eq!(
        chunked.calls()[0].cookie(),
        ".AspNetCore.Cookies=chunks-2; .AspNetCore.CookiesC1=first; .AspNetCore.CookiesC2=second"
    );

    let native = Rig::kavita(&[]);
    native
        .exchange(
            &[
                ("origin", ORIGIN),
                ("authorization", "Bearer access-token"),
                ("cookie", "theme=dark; stale-plugin=value"),
            ],
            &binding(),
        )
        .await
        .unwrap();
    assert_eq!(
        native.calls()[0].wire(),
        wire(&[
            ("accept", "application/json"),
            ("authorization", "Bearer access-token"),
            ("x-forwarded-for", "203.0.113.9"),
            ("user-agent", "Reader/1.0"),
        ])
    );

    let rejecting = Rig::kavita(&[]);
    for pairs in [
        vec![
            ("origin", ORIGIN),
            ("cookie", "theme=dark; stale-plugin=value"),
        ],
        vec![
            ("origin", ORIGIN),
            ("authorization", "Bearer access-token"),
            ("cookie", ".AspNetCore.CookiesC1=orphan; theme=dark"),
        ],
    ] {
        assert_eq!(
            rejected(rejecting.exchange(&pairs, &binding()).await),
            BrokerError::Rejected,
            "{pairs:?}"
        );
    }
    assert_eq!(rejecting.call_count(), 0);
}

#[tokio::test]
async fn cwa_exchange_handles_ambient_cookies_with_trailing_semicolons_and_whitespace() {
    let rig = Rig::cwa(&[]);
    rig.cwa_cookie(
        "ambient_flag; empty=; theme=dark; session=\"session-secret\"; remember_token=remember; ",
    )
    .await
    .unwrap();
    assert_eq!(
        rig.calls().last().unwrap().cookie(),
        "session=session-secret; remember_token=remember"
    );
    assert_eq!(
        rig.subject_of(&format!("__Host-bt-session={TOKEN_A}")),
        CWA_SECRET_REMEMBER
    );
}

#[tokio::test]
async fn normal_requests_accept_only_bound_short_lived_plugin_cookie() {
    let rig = Rig::kavita(&[]);
    rig.bearer().await;
    let cookie = format!("__Host-bt-session={TOKEN_A}");
    let subject = rig.subject_of(&cookie);
    assert!(subject.starts_with("reader-session:kavita:"));
    assert_eq!(subject, KAVITA_7);
    for (pairs, binding) in [
        (
            vec![
                ("authorization", "Bearer leaked"),
                ("cookie", cookie.as_str()),
            ],
            binding(),
        ),
        (
            vec![("cookie", &format!("{cookie}; other=value"))],
            binding(),
        ),
        (
            vec![("cookie", cookie.as_str())],
            binding_with("203.0.113.10", Some("Reader/1.0")),
        ),
        (
            vec![("cookie", cookie.as_str())],
            binding_with("203.0.113.9", Some("Reader/1.1")),
        ),
        (
            vec![("cookie", cookie.as_str())],
            binding_with("203.0.113.9", None),
        ),
        (vec![], binding()),
        (vec![("cookie", "__Host-bt-session=short")], binding()),
    ] {
        assert_eq!(
            rejected(rig.authenticate(&pairs, &binding)),
            BrokerError::Rejected,
            "{pairs:?}"
        );
    }
    // Rejections never destroy the session; only expiry does.
    assert_eq!(rig.subject_of(&cookie), KAVITA_7);
    rig.expire(TOKEN_A);
    assert_eq!(
        rejected(rig.authenticate(&[("cookie", &cookie)], &binding())),
        BrokerError::Rejected
    );
    assert_eq!(rig.stored(), 0, "an expired session is evicted when seen");
}

#[tokio::test]
async fn rotation_revokes_old_token_and_delete_is_idempotent() {
    let rig = Rig::kavita(&[]);
    rig.bearer().await;
    let first = format!("__Host-bt-session={TOKEN_A}");
    let second_issue = rig
        .exchange(
            &[
                ("origin", ORIGIN),
                ("authorization", "Bearer access-token"),
                ("cookie", &first),
            ],
            &binding(),
        )
        .await
        .unwrap();
    assert_eq!(token_of(&second_issue), TOKEN_B);
    assert_eq!(
        rejected(rig.authenticate(&[("cookie", &first)], &binding())),
        BrokerError::Rejected
    );
    let second = format!("__Host-bt-session={TOKEN_B}");
    // A mismatched binding is no token-enumeration oracle and keeps the session.
    assert_eq!(
        rejected(rig.revoke(
            &[("cookie", &second)],
            &binding_with("203.0.113.10", Some("Reader/1.0"))
        )),
        BrokerError::Rejected
    );
    assert_eq!(rig.subject_of(&second), KAVITA_7);
    // A foreign cookie set is rejected; a malformed token is a silent no-op.
    assert_eq!(
        rejected(rig.revoke(&[("cookie", "theme=dark")], &binding())),
        BrokerError::Rejected
    );
    rig.revoke(&[("cookie", "__Host-bt-session=garbage")], &binding())
        .unwrap();
    assert_eq!(rig.subject_of(&second), KAVITA_7);
    rig.revoke(&[("cookie", &second)], &binding()).unwrap();
    rig.revoke(&[], &binding()).unwrap();
    assert_eq!(
        rejected(rig.authenticate(&[("cookie", &second)], &binding())),
        BrokerError::Rejected
    );
    assert_eq!(rig.stored(), 0);
}

#[tokio::test]
async fn exact_origin_version_and_response_shape_fail_closed() {
    for origin in [
        "",
        "null",
        "https://other.example.test",
        "https://books.example.test/",
        "https://BOOKS.example.test",
        "http://books.example.test",
    ] {
        let rig = Rig::kavita(&[]);
        assert_eq!(
            rejected(
                rig.exchange(
                    &[("origin", origin), ("authorization", "Bearer access-token")],
                    &binding()
                )
                .await
            ),
            BrokerError::Rejected,
            "{origin:?}"
        );
        assert_eq!(rig.call_count(), 0);
    }
    // No Origin header at all, and a cross-site or same-site fetch context.
    let rig = Rig::kavita(&[]);
    assert_eq!(
        rejected(
            rig.exchange(&[("authorization", "Bearer access-token")], &binding())
                .await
        ),
        BrokerError::Rejected
    );
    for site in ["cross-site", "same-site", "none", "Same-Origin"] {
        assert_eq!(
            rejected(
                rig.exchange(
                    &[
                        ("origin", ORIGIN),
                        ("sec-fetch-site", site),
                        ("authorization", "Bearer access-token"),
                    ],
                    &binding()
                )
                .await
            ),
            BrokerError::Rejected,
            "{site}"
        );
    }
    assert_eq!(rig.call_count(), 0);
    rig.exchange(
        &[
            ("origin", ORIGIN),
            ("sec-fetch-site", "same-origin"),
            ("authorization", "Bearer access-token"),
        ],
        &binding(),
    )
    .await
    .unwrap();

    let cases: [(Fake, BrokerError); 5] = [
        (
            Fake::json(r#"{"id":7,"kavitaVersion":"0.9.0.1"}"#),
            BrokerError::Rejected,
        ),
        (
            Fake::json(r#"{"id":0,"kavitaVersion":"0.9.0.2"}"#),
            BrokerError::Rejected,
        ),
        (Fake::json("not-json"), BrokerError::Rejected),
        (
            Fake::new(302, Some("application/json"), b"{}"),
            BrokerError::Rejected,
        ),
        (
            Fake::new(200, Some("application/json"), &vec![b'x'; 300_000]),
            BrokerError::Unavailable,
        ),
    ];
    for (fake, expected) in cases {
        let fake = Mutex::new(Some(fake));
        let rig = Rig::with(Base::Kavita, &[], move |_, _| {
            Act::Respond(lock(&fake).take().expect("one probe"))
        });
        assert_eq!(
            rejected(
                rig.exchange(
                    &[("origin", ORIGIN), ("authorization", "Bearer access-token")],
                    &binding()
                )
                .await
            ),
            expected
        );
        assert_eq!(rig.call_count(), 1);
    }
}

#[tokio::test]
async fn cwa_exchange_forwards_only_allowlisted_cookies() {
    let rig = Rig::cwa(&[]);
    let issue = rig
        .cwa_cookie("cf_clearance=cloudflare; remember_token=two; session=one")
        .await
        .unwrap();
    assert_eq!(token_of(&issue), TOKEN_A);
    assert_eq!(rig.cookies_sent(), ["session=one; remember_token=two"]);
    assert_eq!(
        rig.subject_of(&format!("__Host-bt-session={TOKEN_A}")),
        CWA_ONE_TWO
    );

    let before = rig.call_count();
    for pairs in [
        vec![("origin", ORIGIN), ("cookie", "cf_clearance=cloudflare")],
        vec![
            ("origin", ORIGIN),
            ("authorization", "Bearer leaked"),
            ("cookie", "session=one"),
        ],
        vec![
            ("origin", ORIGIN),
            ("cookie", "__Host-bt-kavita-session=foreign"),
        ],
        vec![("origin", ORIGIN)],
        vec![
            ("origin", ORIGIN),
            ("cookie", &format!("__Host-bt-session={TOKEN_A}")),
        ],
    ] {
        assert_eq!(
            rejected(rig.exchange(&pairs, &binding()).await),
            BrokerError::Rejected,
            "{pairs:?}"
        );
    }
    assert_eq!(rig.call_count(), before);

    let rotated = rig
        .cwa_cookie(&format!(
            "__Host-bt-session={TOKEN_A}; __Host-bt-kavita-session=foreign; session=three"
        ))
        .await
        .unwrap();
    assert_eq!(token_of(&rotated), TOKEN_B);
    assert_eq!(rig.calls()[1].cookie(), "session=three");
    assert_eq!(
        rig.subject_of(&format!("__Host-bt-session={TOKEN_B}")),
        CWA_THREE
    );
    assert_eq!(
        rejected(rig.authenticate(
            &[("cookie", &format!("__Host-bt-session={TOKEN_A}"))],
            &binding()
        )),
        BrokerError::Rejected
    );
}

// ---------------------------------------------------------------------------
// Request bindings and credential validation before the probe
// ---------------------------------------------------------------------------

#[tokio::test]
async fn hostile_request_bindings_fail_before_the_upstream_probe() {
    let hostile = [
        binding_with("", Some("Reader/1.0")),
        binding_with(" 203.0.113.9", Some("Reader/1.0")),
        binding_with("203.0.113.9, 198.51.100.7", Some("Reader/1.0")),
        binding_with("203.0.113.9%", Some("Reader/1.0")),
        binding_with("not-an-ip", Some("Reader/1.0")),
        binding_with("203.0.113.9", Some("Reader\rInjected")),
        binding_with("203.0.113.9", Some("Reader-☃")),
        binding_with("203.0.113.9", Some(&"A".repeat(4097))),
    ];
    let rig = Rig::kavita(&[]);
    for binding in &hostile {
        assert_eq!(
            rejected(
                rig.exchange(
                    &[("origin", ORIGIN), ("authorization", "Bearer access-token")],
                    binding
                )
                .await
            ),
            BrokerError::Rejected,
            "{binding:?}"
        );
    }
    assert_eq!(rig.call_count(), 0);
    // The same bindings never reach CWA's per-cookie probes either.
    let cwa = Rig::cwa(&[]);
    for binding in &hostile {
        assert_eq!(
            rejected(
                cwa.exchange(
                    &[
                        ("origin", ORIGIN),
                        ("cookie", &format!("session={COOKIE_PLAIN3}"))
                    ],
                    binding
                )
                .await
            ),
            BrokerError::Rejected,
            "{binding:?}"
        );
    }
    assert_eq!(cwa.call_count(), 0);
}

/// Addresses as the reference accepts, compresses and forwards them.
const ADDRESSES: &[(&str, Option<&str>)] = &[
    ("203.0.113.9", Some("203.0.113.9")),
    ("203.0.113.09", None),
    ("٢٠٣.0.113.9", None),
    ("1.2.3", None),
    ("::1%1", None),
    ("[::1]", None),
    ("2001:db8::7/64", None),
    ("1.2.3.4\u{a}", None),
    ("0x7f.1", None),
    ("2001:DB8:0:0:0:0:0:7", Some("2001:db8::7")),
    ("::ffff:203.0.113.9", Some("::ffff:203.0.113.9")),
    ("0:0:0:0:0:0:0:0", Some("::")),
    ("::ffff:c000:201", Some("::ffff:192.0.2.1")),
    ("1:0:0:2:0:0:0:3", Some("1:0:0:2::3")),
    ("fe80::1", Some("fe80::1")),
    ("::", Some("::")),
    ("::ffff:0:0", Some("::ffff:0.0.0.0")),
    ("64:ff9b::1.2.3.4", Some("64:ff9b::102:304")),
    ("2001:db8:0:1:1:1:1:1", Some("2001:db8:0:1:1:1:1:1")),
    ("1:0:0:0:2:0:0:3", Some("1::2:0:0:3")),
    ("1::2:0:0:3", Some("1::2:0:0:3")),
    (
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        None,
    ),
    (
        "1111111111111111111111111111111111111111111111111111111111111111",
        None,
    ),
    ("255.255.255.255", Some("255.255.255.255")),
    ("256.1.1.1", None),
    ("", None),
    (" ", None),
    ("1.2.3.4 ", None),
    ("\u{9}1.2.3.4", None),
    ("1.2.3.4,", None),
    ("::1,", None),
    ("::ffff:1.2.3.4", Some("::ffff:1.2.3.4")),
    ("::1.2.3.4", Some("::102:304")),
    ("2001:db8::1:0:0:1", Some("2001:db8::1:0:0:1")),
    (
        "2001:0db8:0000:0000:0000:ff00:0042:8329",
        Some("2001:db8::ff00:42:8329"),
    ),
    ("0:0:0:0:0:ffff:102:304", Some("::ffff:1.2.3.4")),
    ("FE80::1", Some("fe80::1")),
    ("::FFFF:C000:201", Some("::ffff:192.0.2.1")),
    ("1.2.3.4\u{0}", None),
    ("1.2.3.4\u{7f}", None),
];

#[tokio::test]
async fn binding_addresses_forward_the_reference_compressed_spelling() {
    let mut failures = Vec::new();
    for (address, expected) in ADDRESSES {
        let rig = Rig::kavita(&[]);
        let result = rig
            .exchange(
                &[("origin", ORIGIN), ("authorization", "Bearer t")],
                &binding_with(address, Some("Reader/1.0")),
            )
            .await;
        let actual = result
            .ok()
            .map(|_| rig.calls()[0].header("x-forwarded-for").unwrap().to_owned());
        if actual.as_deref() != *expected {
            failures.push(format!("{address:?}: {actual:?} != {expected:?}"));
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

#[tokio::test]
async fn user_agent_is_validated_latin1_and_forwarded_verbatim() {
    let ok = |agent: &str| agent.to_owned();
    for agent in [
        ok("Reader/\u{e9}\u{ff}"),
        ok("Reader\u{80}\u{9f}"),
        ok("Reader\u{85}"),
        ok("Reader "),
        "\u{ff}".repeat(4096),
        "A".repeat(4096),
        String::new(),
    ] {
        let rig = Rig::kavita(&[]);
        rig.exchange(
            &[("origin", ORIGIN), ("authorization", "Bearer t")],
            &binding_with("203.0.113.9", Some(&agent)),
        )
        .await
        .unwrap();
        assert_eq!(rig.calls()[0].header("user-agent"), Some(agent.as_str()));
        let cookie = format!("__Host-bt-session={TOKEN_A}");
        let same = binding_with("203.0.113.9", Some(&agent));
        assert_eq!(
            rig.authenticate(&[("cookie", &cookie)], &same)
                .unwrap()
                .as_str(),
            KAVITA_7,
            "{agent:?}"
        );
    }
    for agent in [
        "Reader\u{1f}".to_owned(),
        "Reader\u{7f}".to_owned(),
        "Reader\t".to_owned(),
        "Reader\n".to_owned(),
        "Reader\u{100}".to_owned(),
        "\u{ff}".repeat(4097),
        "A".repeat(4097),
    ] {
        let rig = Rig::kavita(&[]);
        assert_eq!(
            rejected(
                rig.exchange(
                    &[("origin", ORIGIN), ("authorization", "Bearer t")],
                    &binding_with("203.0.113.9", Some(&agent))
                )
                .await
            ),
            BrokerError::Rejected,
            "{agent:?}"
        );
        assert_eq!(rig.call_count(), 0);
    }
}

#[tokio::test]
async fn binding_without_a_user_agent_is_accepted_and_bound() {
    let rig = Rig::kavita(&[]);
    let none = binding_with("203.0.113.9", None);
    rig.exchange(
        &[("origin", ORIGIN), ("authorization", "Bearer access-token")],
        &none,
    )
    .await
    .unwrap();
    // An absent user agent stays absent on the wire, never synthesized.
    assert_eq!(
        rig.calls()[0].wire(),
        wire(&[
            ("accept", "application/json"),
            ("authorization", "Bearer access-token"),
            ("x-forwarded-for", "203.0.113.9"),
        ])
    );
    let cookie = format!("__Host-bt-session={TOKEN_A}");
    assert_eq!(
        rig.authenticate(&[("cookie", &cookie)], &none)
            .unwrap()
            .as_str(),
        KAVITA_7
    );
    assert_eq!(
        rejected(rig.authenticate(&[("cookie", &cookie)], &binding())),
        BrokerError::Rejected
    );
    // An empty user agent is a value, not an absent one.
    assert_eq!(
        rejected(rig.authenticate(
            &[("cookie", &cookie)],
            &binding_with("203.0.113.9", Some(""))
        )),
        BrokerError::Rejected
    );
}

#[tokio::test]
async fn bearer_and_chunked_credentials_are_validated_before_the_probe() {
    let rig = Rig::kavita(&[]);
    for authorization in [
        "Basic credentials",
        "Bearer  spaced",
        "Bearer ",
        "Bearer",
        "bearer lower",
        "Bearer two parts",
        "Bearer bad\u{e9}",
        "Bearer bad\ttab",
        format!("Bearer {}", "a".repeat(8186)).as_str(),
    ] {
        assert_eq!(
            rejected(
                rig.exchange(
                    &[("origin", ORIGIN), ("authorization", authorization)],
                    &binding()
                )
                .await
            ),
            BrokerError::Rejected,
            "{authorization:?}"
        );
    }
    for cookie in [
        ".AspNetCore.Cookies=chunks-17",
        ".AspNetCore.Cookies=plain; .AspNetCore.CookiesC1=orphan",
        ".AspNetCore.Cookies=chunks-01; .AspNetCore.CookiesC1=a",
        ".AspNetCore.Cookies=chunks-1",
        ".AspNetCore.CookiesC1=only",
    ] {
        assert_eq!(
            rejected(
                rig.exchange(&[("origin", ORIGIN), ("cookie", cookie)], &binding())
                    .await
            ),
            BrokerError::Rejected,
            "{cookie:?}"
        );
    }
    assert_eq!(rig.call_count(), 0);
    // `chunks-0` is not the chunk marker, so it is one plain OIDC cookie.
    rig.exchange(
        &[
            ("origin", ORIGIN),
            ("cookie", ".AspNetCore.Cookies=chunks-0"),
        ],
        &binding(),
    )
    .await
    .unwrap();
    assert_eq!(rig.calls()[0].cookie(), ".AspNetCore.Cookies=chunks-0");
    // The largest accepted bearer is 8192 characters in all; 16 chunks pass.
    rig.exchange(
        &[
            ("origin", ORIGIN),
            ("authorization", &format!("Bearer {}", "a".repeat(8185))),
        ],
        &binding(),
    )
    .await
    .unwrap();
    let sixteen: Vec<String> = std::iter::once(".AspNetCore.Cookies=chunks-16".to_owned())
        .chain((1..=16).map(|i| format!(".AspNetCore.CookiesC{i}=v{i}")))
        .collect();
    rig.exchange(
        &[("origin", ORIGIN), ("cookie", &sixteen.join("; "))],
        &binding(),
    )
    .await
    .unwrap();
    assert_eq!(rig.calls()[2].cookie(), sixteen.join("; "));
}

#[tokio::test]
async fn cookie_header_parsing_is_bounded_and_skips_hostile_entries() {
    for cookie in [
        "session=one\tx".to_owned(),
        format!("session={}", "a".repeat(16_400)),
    ] {
        let rig = Rig::cwa(&[]);
        assert_eq!(
            rejected(rig.cwa_cookie(&cookie).await),
            BrokerError::Rejected,
            "{:?}",
            &cookie[..cookie.len().min(24)]
        );
        assert_eq!(rig.call_count(), 0);
    }
    let rig = Rig::cwa(&[]);
    rig.cwa_cookie("bad name!=skipped; session=two; session=one")
        .await
        .unwrap();
    assert_eq!(rig.cookies_sent(), ["session=two"]);
    assert_eq!(rig.subject_of(&format!("__Host-bt-session={TOKEN_A}")), {
        // sha256("session=two") under the reference tenant key
        "reader-session:cwa:887afef05f4fa5a135434181f49f873401486e8db734f7f1b76443aa3fcc96f6"
    });
}

// ---------------------------------------------------------------------------
// Authority response handling
// ---------------------------------------------------------------------------

#[derive(Debug, PartialEq)]
enum Out {
    Ok(usize),
    Rejected,
    Unavailable,
}

type ResponseRow = (
    Base,
    u16,
    Option<&'static str>,
    Option<&'static str>,
    &'static [&'static [u8]],
    usize,
    Out,
);

const RESPONSE_SUBJECTS: &[&str] = &[
    "reader-session:kavita:4f5962268f33328c93699b45ece1dd9b661e17eec18533e29e122a18ce3cd410",
    "reader-session:kavita:f741fa41b141f8e051d970f9c37e3503a7e507fea2ac040aab9c93c39903aa48",
    "reader-session:kavita:0dc9c5bed64d489fd82636a283f114ad9a818943d3559b74bc4af941823b8d11",
    "reader-session:kavita:eee32771da5baff8a7f94526e610355f66687201e2a2c3a0b1efd79cd2d45848",
    "reader-session:kavita:d0eb13fc643ae26025903e33629b670442578e7221842393b4928cfac42e8c7f",
    "reader-session:cwa:262763b73d245bf58b91acf249da5f1054a1752fc3d7e8cfb7ff8c89453585dc",
];

/// 138 authority responses (status x media type x declared length x body
/// shape x limit) observed from the frozen reference.
const RESPONSE_CASES: &[ResponseRow] = &[
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        201,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        204,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        199,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        299,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        300,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        301,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        302,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        303,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        307,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        308,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        399,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        400,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        401,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        403,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        404,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        429,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        500,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        502,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        503,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json; charset=utf-8"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("APPLICATION/JSON"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some(" application/json "),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json;"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/jsonx"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("text/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json+x"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("text/html"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some(""),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        None,
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/ json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json , x"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some(""),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some(""),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some(" "),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some(" "),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("0"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("0"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("5"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("5"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("34"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("34"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some(" 34 "),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some(" 34 "),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("35"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("35"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("-1"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("-1"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("1_0"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("1_0"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("many"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("many"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("+34"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("+34"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("3.4"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("3.4"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("٣٤"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("٣٤"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("34	"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("34	"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("0x22"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("0x22"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("262145"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("262145"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("99999999999999999999"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("99999999999999999999"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        64,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        33,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("34"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        33,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        34,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("34"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        34,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        35,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        Some("34"),
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        35,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"k", b"avitaVersion\":\"0.9.0.2\"}"],
        34,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"k", b"avitaVersion\":\"0.9.0.2\"}"],
        33,
        Out::Unavailable,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"", b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}", b""],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b""],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b""],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b" "],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"not-json"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\""],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b" {\"id\":7,\"kavitaVersion\":\"0.9.0.2\"} "],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"\xef\xbb\xbf{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\",\"extra\":[1,2,{\"a\":null}]}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":8,\"id\":7,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"id\":8,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(1),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":0,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":-1,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7.0,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":1e2,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":\"7\",\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":true,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":null,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":[7],\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":9223372036854775807,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(2),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":9223372036854775808,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(3),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":18446744073709551615,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Ok(4),
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2 \"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":null}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":902}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.1.4\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"[]"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"[7]"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"null"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"7"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"\"x\""],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\",}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\"} x"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":07,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":-0,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7e0,\"kavitaVersion\":\"0.9.0.2\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{'id':7}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"\xff"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\",\"x\":\"\xff\"}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Kavita,
        200,
        Some("application/json"),
        None,
        &[b"{\"id\":7,\"kavitaVersion\":\"0.9.0.2\",\"x\":\"\xc3\xa9\"}"],
        262144,
        Out::Ok(0),
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b"[]"],
        262144,
        Out::Ok(5),
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b"[{}]"],
        262144,
        Out::Ok(5),
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b"[{\"a\":1},{}]"],
        262144,
        Out::Ok(5),
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b"[1]"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b"[[]]"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b"[null]"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b"{}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b"{\"authenticated\":true}"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b"null"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b"\"x\""],
        262144,
        Out::Rejected,
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b"7"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b""],
        262144,
        Out::Rejected,
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b"[{}] "],
        262144,
        Out::Ok(5),
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b" [] "],
        262144,
        Out::Ok(5),
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b"[{},1]"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b"[{\"a\":1},[]]"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Cwa,
        200,
        Some("application/json"),
        None,
        &[b"true"],
        262144,
        Out::Rejected,
    ),
    (
        Base::Cwa,
        302,
        Some("text/html"),
        None,
        &[],
        262144,
        Out::Rejected,
    ),
    (Base::Cwa, 401, None, None, &[], 262144, Out::Rejected),
    (
        Base::Cwa,
        200,
        Some("text/html"),
        None,
        &[b"[]"],
        262144,
        Out::Rejected,
    ),
];

#[tokio::test]
async fn authority_response_matrix_matches_the_frozen_reference() {
    let mut failures = Vec::new();
    for (index, (base, status, content_type, length, chunks, limit, expected)) in
        RESPONSE_CASES.iter().enumerate()
    {
        let limit_text = limit.to_string();
        let (status, content_type, length) = (*status, *content_type, *length);
        let chunks: Vec<Vec<u8>> = chunks.iter().map(|c| c.to_vec()).collect();
        let rig = Rig::with(
            *base,
            &[("BT_READER_AUTH_MAX_RESPONSE_BYTES", limit_text.as_str())],
            move |_, _| {
                let mut fake = Fake::new(status, content_type, b"");
                fake = fake.without("Content-Length");
                if let Some(length) = length {
                    fake = fake.with("Content-Length", length);
                }
                Act::Respond(fake.stream(chunks.iter().cloned().map(Chunk::Data).collect()))
            },
        );
        let pairs: Vec<(&str, &str)> = match base {
            Base::Kavita => vec![("origin", ORIGIN), ("authorization", "Bearer t")],
            Base::Cwa => vec![("origin", ORIGIN), ("cookie", "session=opaque")],
        };
        let result = rig.exchange(&pairs, &binding()).await;
        let actual = match result {
            Ok(issue) => Out::Ok(
                RESPONSE_SUBJECTS
                    .iter()
                    .position(|s| {
                        rig.authenticate(
                            &[("cookie", &format!("__Host-bt-session={}", token_of(&issue)))],
                            &binding(),
                        )
                        .unwrap()
                        .as_str()
                            == *s
                    })
                    .unwrap_or(usize::MAX),
            ),
            Err(BrokerError::Rejected) => Out::Rejected,
            Err(BrokerError::Unavailable) => Out::Unavailable,
        };
        if actual != *expected {
            failures.push(format!(
                "case {index}: {actual:?} != reference {expected:?}"
            ));
        }
        // The reference closes the response on every path.
        assert!(
            lock(&rig.script.closed)
                .iter()
                .all(|f| f.load(Ordering::SeqCst)),
            "case {index}: response left open"
        );
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

#[tokio::test]
async fn authority_response_body_is_validated_and_bounded() {
    let headers = [("origin", ORIGIN), ("authorization", "Bearer access-token")];
    // A non-JSON authority response proves nothing about credentials.
    let rig = Rig::with(Base::Kavita, &[], |_, _| {
        Act::Respond(Fake::new(200, Some("text/html"), b"<html>"))
    });
    assert_eq!(
        rejected(rig.exchange(&headers, &binding()).await),
        BrokerError::Rejected
    );
    // A non-integer Content-Length is an unavailable authority.
    let rig = Rig::with(Base::Kavita, &[], |_, _| {
        Act::Respond(Fake::json("{}").with("Content-Length", "many"))
    });
    assert_eq!(
        rejected(rig.exchange(&headers, &binding()).await),
        BrokerError::Unavailable
    );
    // No Content-Length at all still streams the bounded body.
    let rig = Rig::with(Base::Kavita, &[], |_, _| {
        Act::Respond(Fake::json(KAVITA_BODY).without("Content-Length"))
    });
    assert_eq!(
        token_of(&rig.exchange(&headers, &binding()).await.unwrap()),
        TOKEN_A
    );
    // Streaming past the deadline is cut off mid-body.
    let rig = Rig::with(
        Base::Kavita,
        &[("BT_READER_AUTH_TIMEOUT_SECONDS", "0.2")],
        |_, _| {
            Act::Respond(Fake::json(KAVITA_BODY).stream(vec![
                Chunk::Data(br#"{"id"#.to_vec()),
                Chunk::Sleep(Duration::from_millis(600)),
                Chunk::Data(br#": 7, "kavitaVersion": "0.9.0.2"}"#.to_vec()),
            ]))
        },
    );
    let started = Instant::now();
    assert_eq!(
        rejected(rig.exchange(&headers, &binding()).await),
        BrokerError::Unavailable
    );
    assert!(
        started.elapsed() < Duration::from_millis(500),
        "cut off at the deadline"
    );
    // A mid-stream transport failure is an unavailable authority, never a body.
    let rig = Rig::with(Base::Kavita, &[], |_, _| {
        Act::Respond(
            Fake::json(KAVITA_BODY).stream(vec![Chunk::Data(br#"{"id"#.to_vec()), Chunk::Fail]),
        )
    });
    assert_eq!(
        rejected(rig.exchange(&headers, &binding()).await),
        BrokerError::Unavailable
    );
}

#[tokio::test]
async fn authority_that_answers_after_the_deadline_is_unavailable() {
    let rig = Rig::with(
        Base::Kavita,
        &[("BT_READER_AUTH_TIMEOUT_SECONDS", "0.1")],
        |_, _| Act::Late(Duration::from_millis(500), Fake::json(KAVITA_BODY)),
    );
    let started = Instant::now();
    assert_eq!(
        rejected(
            rig.exchange(
                &[("origin", ORIGIN), ("authorization", "Bearer access-token")],
                &binding()
            )
            .await
        ),
        BrokerError::Unavailable
    );
    assert!(started.elapsed() < Duration::from_millis(400));
    assert_eq!(rig.call_count(), 1);
    let call = &rig.calls()[0];
    assert_eq!(call.timeout, Duration::from_millis(100));
    assert!(call.deadline <= Instant::now() + Duration::from_millis(100));
}

#[tokio::test]
async fn authority_payload_shape_is_the_identity_contract() {
    // CWA answers with a task list, never a bare object.
    let cwa = Rig::with(Base::Cwa, &[], |_, _| {
        Act::Respond(Fake::json(r#"{"authenticated": true}"#))
    });
    assert_eq!(
        rejected(cwa.cwa_cookie("session=opaque").await),
        BrokerError::Rejected
    );
    // Kavita answers with an account object, never a list.
    let kavita = Rig::with(Base::Kavita, &[], |_, _| Act::Respond(Fake::json("[7]")));
    assert_eq!(
        rejected(
            kavita
                .exchange(
                    &[("origin", ORIGIN), ("authorization", "Bearer access-token")],
                    &binding()
                )
                .await
        ),
        BrokerError::Rejected
    );
    // Only a list of objects (possibly empty) proves a CWA session.
    for (body, accepted) in [
        ("[]", true),
        ("[{}]", true),
        ("[{\"a\":1},{}]", true),
        ("[1]", false),
        ("[[]]", false),
        ("[null]", false),
    ] {
        let rig = Rig::with(Base::Cwa, &[], move |_, _| Act::Respond(Fake::json(body)));
        assert_eq!(
            rig.cwa_cookie("session=opaque").await.is_ok(),
            accepted,
            "{body}"
        );
    }
}

#[tokio::test]
async fn probe_failures_are_sanitized_as_unavailable() {
    let rig = Rig::with(Base::Kavita, &[], |_, _| Act::Fail);
    let error = rejected(
        rig.exchange(
            &[("origin", ORIGIN), ("authorization", "Bearer access-token")],
            &binding(),
        )
        .await,
    );
    assert_eq!(error, BrokerError::Unavailable);
    // The error carries no authority text, address or credential.
    assert_eq!(format!("{error:?}"), "Unavailable");
    assert_eq!(rig.stored(), 0);
}

#[tokio::test]
async fn response_is_released_on_every_probe_outcome_and_never_changes_it() {
    let outcomes: [(Fake, Option<BrokerError>); 6] = [
        (Fake::json(KAVITA_BODY), None),
        (Fake::status(401), Some(BrokerError::Rejected)),
        (Fake::status(503), Some(BrokerError::Unavailable)),
        (Fake::json("not-json"), Some(BrokerError::Rejected)),
        (
            Fake::json("{}").with("Content-Length", "x"),
            Some(BrokerError::Unavailable),
        ),
        (
            Fake::json(KAVITA_BODY).with("Content-Type", "text/plain"),
            Some(BrokerError::Rejected),
        ),
    ];
    for (fake, expected) in outcomes {
        let fake = Mutex::new(Some(fake));
        let rig = Rig::with(Base::Kavita, &[], move |_, _| {
            Act::Respond(lock(&fake).take().unwrap())
        });
        let result = rig
            .exchange(
                &[("origin", ORIGIN), ("authorization", "Bearer access-token")],
                &binding(),
            )
            .await;
        match expected {
            None => assert_eq!(token_of(&result.unwrap()), TOKEN_A),
            Some(error) => assert_eq!(rejected(result), error),
        }
        let closed = lock(&rig.script.closed);
        assert_eq!(closed.len(), 1);
        assert!(closed[0].load(Ordering::SeqCst), "response released");
    }
}

// ---------------------------------------------------------------------------
// Token contract, store bounds and the loopback development cookie
// ---------------------------------------------------------------------------

#[tokio::test]
async fn generated_session_token_must_match_the_wire_contract() {
    for token in [
        "short".to_owned(),
        "a".repeat(31),
        "a".repeat(129),
        format!("{}+", "a".repeat(40)),
        format!("{} ", "a".repeat(40)),
        format!("{}\u{e9}", "a".repeat(40)),
        String::new(),
    ] {
        let mut rig = Rig::kavita(&[]);
        let supplied = token.clone();
        rig.broker.token_factory = Some(Box::new(move || supplied.clone()));
        assert_eq!(
            rejected(
                rig.exchange(
                    &[("origin", ORIGIN), ("authorization", "Bearer access-token")],
                    &binding()
                )
                .await
            ),
            BrokerError::Unavailable,
            "{token:?}"
        );
        assert_eq!(rig.call_count(), 1, "the probe ran before the token check");
        assert_eq!(rig.stored(), 0);
    }
    for token in ["a".repeat(32), "a-_".repeat(42) + "ab", "Z".repeat(128)] {
        let mut rig = Rig::kavita(&[]);
        let supplied = token.clone();
        rig.broker.token_factory = Some(Box::new(move || supplied.clone()));
        let issue = rig.bearer().await;
        assert_eq!(token_of(&issue), token);
    }
}

#[test]
fn production_tokens_are_forty_three_url_safe_characters() {
    let mut seen = std::collections::BTreeSet::new();
    for _ in 0..8 {
        let token = token_urlsafe32();
        assert_eq!(token.len(), 43);
        assert!(valid_token(&token));
        assert!(seen.insert(token));
    }
}

#[tokio::test]
async fn session_store_evicts_expired_and_overflow_records() {
    let rig = Rig::kavita(&[]);
    rig.bearer().await;
    rig.expire(TOKEN_A);
    let second = rig.bearer().await;
    assert_eq!(token_of(&second), TOKEN_B);
    // The expired session is gone for good; the newest still works.
    assert_eq!(rig.stored(), 1);
    assert_eq!(
        rejected(rig.authenticate(
            &[("cookie", &format!("__Host-bt-session={TOKEN_A}"))],
            &binding()
        )),
        BrokerError::Rejected
    );
    assert_eq!(
        rig.subject_of(&format!("__Host-bt-session={TOKEN_B}")),
        KAVITA_7
    );

    let bounded = Rig::kavita(&[("BT_SESSION_MAX_ENTRIES", "2")]);
    bounded.bearer().await;
    bounded.bearer().await;
    bounded.bearer().await;
    assert_eq!(bounded.stored(), 2);
    assert_eq!(
        rejected(bounded.authenticate(
            &[("cookie", &format!("__Host-bt-session={TOKEN_A}"))],
            &binding()
        )),
        BrokerError::Rejected
    );
    let third = format!("__Host-bt-session={}", "C".repeat(43));
    assert_eq!(bounded.subject_of(&third), KAVITA_7);

    // Authentication refreshes recency: the least recently used goes first.
    let lru = Rig::kavita(&[("BT_SESSION_MAX_ENTRIES", "2")]);
    lru.bearer().await;
    lru.bearer().await;
    assert_eq!(
        lru.subject_of(&format!("__Host-bt-session={TOKEN_A}")),
        KAVITA_7
    );
    lru.bearer().await;
    assert_eq!(
        lru.subject_of(&format!("__Host-bt-session={TOKEN_A}")),
        KAVITA_7
    );
    assert_eq!(
        rejected(lru.authenticate(
            &[("cookie", &format!("__Host-bt-session={TOKEN_B}"))],
            &binding()
        )),
        BrokerError::Rejected
    );
}

#[tokio::test]
async fn loopback_development_cookie_contract() {
    let local = Rig::kavita(&[("BT_PUBLIC_ORIGIN", "http://127.0.0.1:8385")]);
    assert_eq!(local.broker.settings.cookie_name, "bt-session");
    let issue = local
        .exchange(
            &[
                ("origin", "http://127.0.0.1:8385"),
                ("authorization", "Bearer access-token"),
            ],
            &binding(),
        )
        .await
        .unwrap();
    assert_eq!(
        issue.set_cookie,
        format!("bt-session={TOKEN_A}; Path=/; Max-Age=300; HttpOnly; SameSite=Strict")
    );
    // clear_cookie mirrors the issue flags for logout.
    assert_eq!(
        local.broker.clear_cookie(),
        "bt-session=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
    );
    assert_eq!(
        Rig::kavita(&[]).broker.clear_cookie(),
        "__Host-bt-session=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict; Secure"
    );
    // A short lifetime shows up verbatim.
    let short = Rig::kavita(&[("BT_SESSION_TTL_SECONDS", "7")]);
    assert_eq!(
        short.bearer().await.set_cookie,
        format!(
            "__Host-bt-session={TOKEN_A}; Path=/; Max-Age=7; HttpOnly; SameSite=Strict; Secure"
        )
    );
    // Malformed tokens never authenticate.
    assert_eq!(
        rejected(local.authenticate(&[("cookie", "bt-session=short")], &binding())),
        BrokerError::Rejected
    );
    // A malformed revoke cookie is a silent no-op and destroys nothing.
    local
        .revoke(&[("cookie", "bt-session=garbage")], &binding())
        .unwrap();
    assert_eq!(local.subject_of(&format!("bt-session={TOKEN_A}")), KAVITA_7);
    // Revoking with a foreign cookie set is rejected outright.
    assert_eq!(
        rejected(local.revoke(&[("cookie", "theme=dark")], &binding())),
        BrokerError::Rejected
    );
}

// ---------------------------------------------------------------------------
// CWA stable identity
// ---------------------------------------------------------------------------

fn accepts_remember(_: usize, call: &Call) -> Act {
    if call.cookie().starts_with("remember_token=") {
        Act::Respond(Fake::json("[]"))
    } else {
        Act::Respond(Fake::status(401))
    }
}

#[tokio::test]
async fn rotated_session_cookies_of_one_user_share_one_tenant() {
    let rig = Rig::cwa(&[]);
    let mut subjects = Vec::new();
    for cookie in [
        format!("session={COOKIE_FIRST}"),
        format!("session={COOKIE_ROTATED}; remember_token=opaque"),
        format!("session={COOKIE_OTHER}"),
    ] {
        let issue = rig.cwa_cookie(&cookie).await.unwrap();
        subjects.push(rig.subject_of(&format!("__Host-bt-session={}", token_of(&issue))));
    }
    assert_eq!(subjects[0], subjects[1]);
    assert_ne!(subjects[0], subjects[2]);
    assert_eq!(subjects, [CWA_USER_3, CWA_USER_3, CWA_USER_4]);
    // The probe carries exactly the credential the user id was read from.
    assert_eq!(
        rig.cookies_sent(),
        [
            format!("session={COOKIE_FIRST}"),
            format!("session={COOKIE_ROTATED}"),
            format!("session={COOKIE_OTHER}"),
        ]
    );
}

#[tokio::test]
async fn rejected_session_falls_back_to_a_remember_token_only_probe() {
    let rig = Rig::with(Base::Cwa, &[], accepts_remember);
    let issue = rig
        .cwa_cookie(&format!(
            "session={COOKIE_FIRST}; remember_token={COOKIE_REMEMBER}"
        ))
        .await
        .unwrap();
    let via_remember = rig.subject_of(&format!("__Host-bt-session={}", token_of(&issue)));
    let other = Rig::cwa(&[]);
    let issue = other
        .cwa_cookie(&format!("session={COOKIE_FIRST}"))
        .await
        .unwrap();
    let via_session = other.subject_of(&format!("__Host-bt-session={}", token_of(&issue)));
    assert_eq!(
        rig.cookies_sent(),
        [
            format!("session={COOKIE_FIRST}"),
            format!("remember_token={COOKIE_REMEMBER}"),
        ]
    );
    assert_eq!(other.cookies_sent(), [format!("session={COOKIE_FIRST}")]);
    assert_eq!(via_remember, via_session);
    assert_eq!(via_remember, CWA_USER_3);
}

#[tokio::test]
async fn single_cookie_probes_keep_the_browser_binding() {
    let rig = Rig::cwa(&[]);
    rig.cwa_cookie(&format!("session={COOKIE_PLAIN3}"))
        .await
        .unwrap();
    let call = &rig.calls()[0];
    assert_eq!(call.header("x-forwarded-for"), Some("203.0.113.9"));
    assert_eq!(call.header("user-agent"), Some("Reader/1.0"));
    assert_eq!(call.header("accept"), Some("application/json"));
    assert_eq!(
        call.endpoint,
        Endpoint::new(
            crate::transport::Scheme::Http,
            "calibre-web",
            Some(8083),
            "/ajax/emailstat"
        )
    );
}

#[tokio::test]
async fn both_identifying_cookies_rejected_stops_after_two_probes() {
    let rig = Rig::with(Base::Cwa, &[], |_, _| {
        Act::Respond(Fake::new(302, Some("text/html"), b""))
    });
    assert_eq!(
        rejected(
            rig.cwa_cookie(&format!(
                "session={COOKIE_PLAIN3}; remember_token={COOKIE_REMEMBER_ZZ}"
            ))
            .await
        ),
        BrokerError::Rejected
    );
    assert_eq!(
        rig.cookies_sent(),
        [
            format!("session={COOKIE_PLAIN3}"),
            format!("remember_token={COOKIE_REMEMBER_ZZ}"),
        ]
    );
}

#[tokio::test]
async fn unavailable_authority_fails_closed_without_fallback() {
    let rig = Rig::with(Base::Cwa, &[], |_, _| Act::Respond(Fake::status(503)));
    assert_eq!(
        rejected(
            rig.cwa_cookie(&format!(
                "session={COOKIE_PLAIN3}; remember_token={COOKIE_REMEMBER_ZZ}"
            ))
            .await
        ),
        BrokerError::Unavailable
    );
    assert_eq!(rig.cookies_sent(), [format!("session={COOKIE_PLAIN3}")]);
}

fn b64url(data: &[u8]) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    let mut out = String::new();
    for chunk in data.chunks(3) {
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
fn zlib(data: &[u8]) -> Vec<u8> {
    use std::io::Write;
    let mut encoder = flate2::write::ZlibEncoder::new(Vec::new(), flate2::Compression::default());
    encoder.write_all(data).unwrap();
    encoder.finish().unwrap()
}

#[tokio::test]
async fn large_compressed_session_still_identifies_its_user() {
    let shelves: serde_json::Map<String, Value> = (0..400)
        .map(|i| (i.to_string(), serde_json::json!([i, "x".repeat(40)])))
        .collect();
    let payload = serde_json::to_vec(&serde_json::json!({
        "_user_id": "3",
        "magic_shelf_counts": shelves,
    }))
    .unwrap();
    let session = format!(".{}.ZZ0001.signature-ZZ0001", b64url(&zlib(&payload)));
    let rig = Rig::cwa(&[]);
    let big = rig.cwa_cookie(&format!("session={session}")).await.unwrap();
    let plain = rig
        .cwa_cookie(&format!("session={COOKIE_PLAIN3}"))
        .await
        .unwrap();
    let subject =
        |issue: &SessionIssue| rig.subject_of(&format!("__Host-bt-session={}", token_of(issue)));
    assert_eq!(subject(&big), subject(&plain));
    assert_eq!(subject(&big), CWA_USER_3);
}

#[tokio::test]
async fn rejected_identifying_cookies_never_fall_back_to_a_wider_probe() {
    let rig = Rig::with(Base::Cwa, &[], |_, _| Act::Respond(Fake::status(401)));
    assert_eq!(
        rejected(rig.cwa_cookie(&format!("session={COOKIE_PLAIN3}")).await),
        BrokerError::Rejected
    );
    assert_eq!(rig.cookies_sent(), [format!("session={COOKIE_PLAIN3}")]);
}

#[tokio::test]
async fn undecodable_cookie_still_gets_the_combined_legacy_probe() {
    let rig = Rig::with(Base::Cwa, &[], |_, call| {
        if call.cookie().contains("remember_token=") {
            Act::Respond(Fake::json("[]"))
        } else {
            Act::Respond(Fake::status(401))
        }
    });
    let issue = rig
        .cwa_cookie(&format!("session={COOKIE_PLAIN3}; remember_token=opaque"))
        .await
        .unwrap();
    assert_eq!(
        rig.cookies_sent(),
        [
            format!("session={COOKIE_PLAIN3}"),
            format!("session={COOKIE_PLAIN3}; remember_token=opaque"),
        ]
    );
    let subject = rig.subject_of(&format!("__Host-bt-session={}", token_of(&issue)));
    assert!(subject.starts_with("reader-session:cwa:"));
    assert_eq!(subject, CWA_PLAIN3_REMEMBER_OPAQUE);
}

#[tokio::test]
async fn malformed_or_hostile_payloads_are_not_identities() {
    let bomb = format!(
        ".{}.t.s",
        b64url(&zlib(
            &[b"[".as_slice(), &vec![b' '; 5_000_000], b"]"].concat()
        ))
    );
    let hostile = [
        bomb,
        "eyJfdXNlcl9pZCI6IjAifQ.ZZ0001.signature-ZZ0001".to_owned(),
        "eyJfdXNlcl9pZCI6IjN4In0.ZZ0001.signature-ZZ0001".to_owned(),
        "eyJfdXNlcl9pZCI6dHJ1ZX0.ZZ0001.signature-ZZ0001".to_owned(),
        "eyJfdXNlcl9pZCI6WyIzIl19.ZZ0001.signature-ZZ0001".to_owned(),
        "WyJfdXNlcl9pZCIsIjMiXQ.ZZ0001.signature-ZZ0001".to_owned(),
        "not-base64!.t.s".to_owned(),
    ];
    for value in hostile {
        let rig = Rig::cwa(&[]);
        rig.cwa_cookie(&format!("session={value}")).await.unwrap();
        // No user id was extracted, so only the legacy probe ran.
        assert_eq!(rig.cookies_sent(), [format!("session={value}")]);
    }
}

#[tokio::test]
async fn empty_compressed_cookie_payload_stays_opaque() {
    let rig = Rig::cwa(&[]);
    // "." marks a compressed cookie with an empty payload segment.
    rig.cwa_cookie("session=.").await.unwrap();
    assert_eq!(rig.cookies_sent(), ["session=."]);
    assert_eq!(
        rig.subject_of(&format!("__Host-bt-session={TOKEN_A}")),
        "reader-session:cwa:f31368a7ae04172614a60cc8584b243fc75f1c096c7973363f19dbea62146e1b"
    );
}

#[tokio::test]
async fn non_ascii_cwa_credentials_fail_closed_as_unavailable() {
    // `credential.encode("ascii")` raises after a successful probe.
    let rig = Rig::cwa(&[]);
    assert_eq!(
        rejected(rig.cwa_cookie("session=caf\u{e9}").await),
        BrokerError::Unavailable
    );
    assert_eq!(rig.call_count(), 1);
    assert_eq!(rig.stored(), 0);
}

#[tokio::test]
async fn kavita_account_id_must_be_a_positive_json_integer() {
    // Last duplicate key wins, as in Python's `json.loads`.
    for (body, subject) in [
        (
            r#"{"id":8,"id":7,"kavitaVersion":"0.9.0.2"}"#,
            Some(KAVITA_7),
        ),
        (r#"{"id":7,"id":0,"kavitaVersion":"0.9.0.2"}"#, None),
        (
            r#"{"kavitaVersion":"0.9.0.2","id":7,"extra":[1,{"a":null}]}"#,
            Some(KAVITA_7),
        ),
        (r#"{"id":7.0,"kavitaVersion":"0.9.0.2"}"#, None),
        (r#"{"id":true,"kavitaVersion":"0.9.0.2"}"#, None),
        (r#"{"id":"7","kavitaVersion":"0.9.0.2"}"#, None),
        (r#"{"id":-0,"kavitaVersion":"0.9.0.2"}"#, None),
        (r#"{"id":07,"kavitaVersion":"0.9.0.2"}"#, None),
    ] {
        let rig = Rig::with(Base::Kavita, &[], move |_, _| {
            Act::Respond(Fake::json(body))
        });
        match (rig.bearer_result().await, subject) {
            (Ok(issue), Some(subject)) => {
                assert_eq!(
                    rig.subject_of(&format!("__Host-bt-session={}", token_of(&issue))),
                    subject
                );
            }
            (Err(BrokerError::Rejected), None) => {}
            (other, expected) => panic!("{body}: {:?} vs {expected:?}", other.map(|_| ())),
        }
    }
}
impl Rig {
    async fn bearer_result(&self) -> Result<SessionIssue, BrokerError> {
        self.exchange(
            &[("origin", ORIGIN), ("authorization", "Bearer access-token")],
            &binding(),
        )
        .await
    }
}

// ---------------------------------------------------------------------------
// Endpoint-level broker behaviour
// ---------------------------------------------------------------------------

#[tokio::test]
async fn wrong_origin_never_reaches_the_authority() {
    let rig = Rig::kavita(&[]);
    for origin in ["https://evil.example.test", "", "null"] {
        assert_eq!(
            rejected(
                rig.exchange(
                    &[("origin", origin), ("authorization", "Bearer access-token")],
                    &binding()
                )
                .await
            ),
            BrokerError::Rejected
        );
    }
    assert_eq!(rig.call_count(), 0);
}

#[tokio::test]
async fn exchange_then_authentication_uses_only_broker_identity() {
    let rig = Rig::kavita(&[]);
    let issue = rig.bearer().await;
    assert_eq!(issue.expires_in, 300);
    assert!(issue.set_cookie.starts_with("__Host-bt-session="));
    for _ in 0..3 {
        assert_eq!(
            rig.subject_of(&format!("__Host-bt-session={TOKEN_A}")),
            KAVITA_7
        );
    }
    assert_eq!(
        rig.call_count(),
        1,
        "later requests never re-probe the reader"
    );
}

// ---------------------------------------------------------------------------
// Tenant identity at the broker
// ---------------------------------------------------------------------------

async fn subject_for(overrides: &[(&str, &str)]) -> String {
    let rig = Rig::kavita(overrides);
    rig.bearer().await;
    rig.subject_of(&format!("__Host-bt-session={TOKEN_A}"))
}

#[tokio::test]
async fn split_reinstall_with_a_new_connector_id_keeps_tenants() {
    let first = subject_for(&[]).await;
    let reinstalled = subject_for(&[(
        "BT_READER_CONNECTOR_ID",
        "fedcba98-7654-4321-8fed-cba987654321",
    )])
    .await;
    assert_eq!(first, KAVITA_7);
    assert_eq!(first, reinstalled);
}

#[tokio::test]
async fn retained_data_pointed_at_another_reader_gets_new_tenants() {
    let other = subject_for(&[("BT_READER_AUTH_URL", "http://kavita-b:5000/api/Account")]).await;
    assert_eq!(other, KAVITA_B_7);
    assert_ne!(other, KAVITA_7);
}

#[tokio::test]
async fn equivalent_authority_spellings_share_tenants() {
    for spelling in [
        "http://KAVITA:5000/api/Account",
        "HTTP://kavita:05000/api/Account",
    ] {
        assert_eq!(
            subject_for(&[("BT_READER_AUTH_URL", spelling)]).await,
            KAVITA_7,
            "{spelling}"
        );
    }
    let implicit = subject_for(&[("BT_READER_AUTH_URL", "http://kavita/api/Account")]).await;
    let explicit = subject_for(&[("BT_READER_AUTH_URL", "http://kavita:80/api/Account")]).await;
    assert_eq!(implicit, explicit);
    assert_eq!(implicit, KAVITA_PORT_80_7);
}

#[tokio::test]
async fn ipv6_authorities_keep_one_bracketed_tenant_identity() {
    let explicit =
        subject_for(&[("BT_READER_AUTH_URL", "http://[2001:db8::7]:80/api/Account")]).await;
    let implicit = subject_for(&[("BT_READER_AUTH_URL", "http://[2001:db8::7]/api/Account")]).await;
    assert_eq!(explicit, implicit);
    assert_eq!(explicit, KAVITA_IPV6_7);
}

fn scratch() -> PathBuf {
    let parent = fs::canonicalize(std::env::temp_dir()).unwrap();
    let path = parent.join(format!("bth-reader-keys-{}", uuid::Uuid::new_v4()));
    fs::DirBuilder::new().mode(0o700).create(&path).unwrap();
    path
}
struct Scratch(PathBuf);
impl Scratch {
    fn new() -> Self {
        Self(scratch())
    }
    fn path(&self) -> &Path {
        &self.0
    }
}
impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::set_permissions(&self.0, fs::Permissions::from_mode(0o700));
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn mode(path: &Path) -> u32 {
    fs::symlink_metadata(path).unwrap().permissions().mode() & 0o7777
}

#[tokio::test]
async fn session_tokens_still_use_the_ephemeral_session_key() {
    use crate::private_artifacts::load_reader_keys;
    let root = Scratch::new();
    let tenant_path = root.path().join("tenant_key");
    fs::write(&tenant_path, [b't'; 32]).unwrap();
    fs::set_permissions(&tenant_path, fs::Permissions::from_mode(0o600)).unwrap();
    let (session, tenant) = load_reader_keys(root.path(), false).unwrap();
    assert_eq!(tenant, [b't'; 32]);
    assert_ne!(session, [b't'; 32]);
    assert_eq!(
        fs::read(root.path().join("reader_session_key")).unwrap(),
        session
    );

    let settings = BrokerSettings::parse(&env_with(Base::Kavita, &[])).unwrap();
    let script = Arc::new(Script {
        calls: Mutex::default(),
        closed: Mutex::default(),
        responder: Box::new(kavita_ok),
    });
    let mut broker = Broker::new(settings, session, tenant, script);
    broker.token_factory = Some(letter_tokens());
    assert_eq!(broker.secret, session);
    assert_eq!(broker.tenant, tenant);
    let digest = broker.token_digest(TOKEN_A);
    assert_eq!(
        digest,
        hmac_sha256(&session, &[b"token", b"\0", TOKEN_A.as_bytes()])
    );
    assert_ne!(
        digest,
        hmac_sha256(&tenant, &[b"token", b"\0", TOKEN_A.as_bytes()])
    );
    // The reference digest for the all-`s` key, to pin the label layout.
    let reference = Broker::new(
        BrokerSettings::parse(&env_with(Base::Kavita, &[])).unwrap(),
        [b's'; 32],
        [b't'; 32],
        Arc::new(Script {
            calls: Mutex::default(),
            closed: Mutex::default(),
            responder: Box::new(kavita_ok),
        }),
    );
    let hex: String = reference
        .token_digest(TOKEN_A)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    assert_eq!(hex, TOKEN_DIGEST_A_SECRET_S);
    // Subjects use the tenant key, never the session key.
    let issue = broker
        .exchange(
            &headers(&[("origin", ORIGIN), ("authorization", "Bearer access-token")]),
            &binding(),
        )
        .await
        .unwrap();
    let cookie = format!("__Host-bt-session={}", token_of(&issue));
    let subject = broker
        .authenticate(&headers(&[("cookie", &cookie)]), &binding())
        .unwrap();
    let direct =
        Subject::reader_verified("kavita", "http://kavita:5000/api/Account", "7", &tenant).unwrap();
    assert_eq!(subject.as_str(), direct.as_str());
    let with_t = Rig::build(Base::Kavita, &[], ([b's'; 32], [b't'; 32]), kavita_ok);
    with_t.bearer().await;
    assert_eq!(
        with_t.subject_of(&format!("__Host-bt-session={TOKEN_A}")),
        KAVITA_7_TENANT_T
    );
}

// ---------------------------------------------------------------------------
// Durable key files
// ---------------------------------------------------------------------------

#[test]
fn persistent_session_key_is_private_stable_and_fail_closed() {
    use crate::private_artifacts::{KeyKind, load_or_create_key};
    let root = Scratch::new();
    let path = root.path().join("reader_session_key");
    let first = load_or_create_key(root.path(), KeyKind::ReaderSession, false).unwrap();
    let second = load_or_create_key(root.path(), KeyKind::ReaderSession, false).unwrap();
    assert_eq!(first, second);
    assert_eq!(mode(&path), 0o600);
    fs::set_permissions(&path, fs::Permissions::from_mode(0o644)).unwrap();
    assert!(load_or_create_key(root.path(), KeyKind::ReaderSession, false).is_err());
    // A rejected key is never repaired in place.
    assert_eq!(mode(&path), 0o644);
    assert_eq!(fs::read(&path).unwrap(), first);
}

#[test]
fn tenant_key_accepts_operator_group_read_but_nothing_wider() {
    use crate::private_artifacts::load_reader_keys;
    let root = Scratch::new();
    let (session, tenant) = load_reader_keys(root.path(), false).unwrap();
    let tenant_path = root.path().join("tenant_key");
    let session_path = root.path().join("reader_session_key");
    // Split data preparation re-modes retained files 0640 for manifests.
    fs::set_permissions(&tenant_path, fs::Permissions::from_mode(0o640)).unwrap();
    assert_eq!(
        load_reader_keys(root.path(), false).unwrap(),
        (session, tenant)
    );
    for wider in [0o644, 0o660, 0o602] {
        fs::set_permissions(&tenant_path, fs::Permissions::from_mode(wider)).unwrap();
        assert!(load_reader_keys(root.path(), false).is_err(), "{wider:o}");
    }
    // The session key itself still requires exactly 0600.
    fs::set_permissions(&tenant_path, fs::Permissions::from_mode(0o600)).unwrap();
    fs::set_permissions(&session_path, fs::Permissions::from_mode(0o640)).unwrap();
    assert!(load_reader_keys(root.path(), false).is_err());
}

#[test]
fn session_key_loading_rejects_symlinks_and_unwritable_parents() {
    use crate::private_artifacts::{KeyKind, load_or_create_key, load_reader_keys};
    let outside = Scratch::new();
    let real = outside.path().join("real-key");
    fs::write(&real, [b'k'; 32]).unwrap();
    fs::set_permissions(&real, fs::Permissions::from_mode(0o600)).unwrap();

    // A key file that is a symbolic link is never followed.
    let root = Scratch::new();
    std::os::unix::fs::symlink(&real, root.path().join("reader_session_key")).unwrap();
    assert!(load_or_create_key(root.path(), KeyKind::ReaderSession, false).is_err());
    assert!(load_reader_keys(root.path(), false).is_err());
    assert_eq!(fs::read(&real).unwrap(), [b'k'; 32]);
    assert_eq!(mode(&real), 0o600);

    // A tenant key that is a symbolic link is refused as well.
    let root = Scratch::new();
    std::os::unix::fs::symlink(&real, root.path().join("tenant_key")).unwrap();
    assert!(load_reader_keys(root.path(), false).is_err());

    // A hard-linked key (more than one name) is not one private owned file.
    let root = Scratch::new();
    let linked = root.path().join("reader_session_key");
    fs::hard_link(&real, &linked).unwrap();
    assert!(load_or_create_key(root.path(), KeyKind::ReaderSession, false).is_err());

    // A symbolic-link parent directory is never used as the key root.
    let real_dir = Scratch::new();
    let link_parent = Scratch::new();
    let linked_dir = link_parent.path().join("linked-dir");
    std::os::unix::fs::symlink(real_dir.path(), &linked_dir).unwrap();
    assert!(load_or_create_key(&linked_dir, KeyKind::ReaderSession, false).is_err());
    assert!(load_reader_keys(&linked_dir, false).is_err());
    assert_eq!(fs::read_dir(real_dir.path()).unwrap().count(), 0);

    // A regular file where the directory belongs makes the key unavailable.
    let blocker = outside.path().join("blocker");
    fs::write(&blocker, "regular file").unwrap();
    assert!(load_or_create_key(&blocker, KeyKind::ReaderSession, false).is_err());
    assert!(load_or_create_key(&blocker.join("key-root"), KeyKind::ReaderSession, false).is_err());
    assert_eq!(fs::read(&blocker).unwrap(), b"regular file");
}

#[test]
fn unsafe_tenant_key_fails_closed_without_rewriting_it() {
    use crate::private_artifacts::load_reader_keys;
    let root = Scratch::new();
    let tenant_path = root.path().join("tenant_key");
    fs::write(&tenant_path, b"short").unwrap();
    fs::set_permissions(&tenant_path, fs::Permissions::from_mode(0o600)).unwrap();
    assert!(load_reader_keys(root.path(), false).is_err());
    assert_eq!(fs::read(&tenant_path).unwrap(), b"short");
}

/// The reference accepts any positive JSON integer (`isinstance(id, int)`),
/// including ones beyond 64 bits, and raises a plain `ValueError` (so the
/// authority is unavailable) past its 4300-digit conversion limit.
#[tokio::test]
async fn kavita_account_id_beyond_u64_is_accepted_like_the_reference() {
    let rig = Rig::with(Base::Kavita, &[], |_, _| {
        Act::Respond(Fake::json(
            r#"{"id":18446744073709551616,"kavitaVersion":"0.9.0.2"}"#,
        ))
    });
    let issue = rig.bearer().await;
    assert_eq!(
        rig.subject_of(&format!("__Host-bt-session={}", token_of(&issue))),
        "reader-session:kavita:b5b1d996cdb9030b0883480da82f481f081b7aec876e5f3c560418da36b94733"
    );
}

/// Documented adaptation: `serde_json` rejects numbers beyond the f64 range
/// (about 309 digits) as malformed JSON, where Python accepts any integer up
/// to its 4300-digit conversion limit.
#[tokio::test]
async fn kavita_account_ids_beyond_the_f64_range_are_rejected() {
    for (digits, accepted) in [(300, true), (400, false)] {
        let body = format!(
            r#"{{"id":{},"kavitaVersion":"0.9.0.2"}}"#,
            "1".repeat(digits)
        );
        let rig = Rig::with(Base::Kavita, &[], move |_, _| {
            Act::Respond(Fake::json(&body))
        });
        let result = rig.bearer_result().await;
        if accepted {
            assert!(result.is_ok(), "{digits}");
        } else {
            assert!(matches!(result, Err(BrokerError::Rejected)), "{digits}");
        }
    }
}

/// Requests' `check_header_validity` refuses a value that starts with
/// Unicode whitespace before connecting (the reference's injected test
/// transport skips it): such a User-Agent is unavailable without a probe.
#[tokio::test]
async fn user_agents_requests_would_refuse_never_reach_the_authority() {
    for agent in [" Reader", "\u{a0}Reader", "\u{85}Reader"] {
        let rig = Rig::kavita(&[]);
        let outcome = rig
            .exchange(
                &[("origin", ORIGIN), ("authorization", "Bearer t")],
                &binding_with("203.0.113.9", Some(agent)),
            )
            .await;
        assert!(
            matches!(outcome, Err(BrokerError::Unavailable)),
            "{agent:?}"
        );
        assert!(rig.calls().is_empty(), "{agent:?}");
    }
}
