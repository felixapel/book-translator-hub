//! M4 ledger rows that need the real router: the operator credential of
//! `/cache/cleanup` and `/health/deep`, the browser-origin (CSRF) and CORS
//! rules of cookie modes, auth admission and rate-limit keys, the auth
//! outcome counters and the managed-reader policy binding.
//!
//! The reference rows are named per test. Everything is loopback: a scripted
//! identity authority (used through the production `HttpAuthority`), a
//! provider spy that counts connections, isolated M2 storage in a private
//! temporary root and synthetic credentials.
use super::*;
use crate::{
    config::{Config, Environment, M2Policy},
    epub::ExportLimits,
    persistence::{CacheScope, ScopeInput},
    provider::{Providers, TranslatorSettings},
    storage::{CacheEntry, MetadataLimits, StoreOptions},
    storage_worker::{StorageHandle, StorageWorker},
    translate::Translator,
};
use std::{
    os::unix::fs::{DirBuilderExt, PermissionsExt},
    path::PathBuf,
    sync::atomic::{AtomicUsize, Ordering},
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
    task::JoinHandle,
};
use tower::ServiceExt;

const SECRET: &str = "operator-secret-token";
const PUBLIC: &str = "https://books.example.test";
const BOOK: &str = "/glossary?book_id=book-1";

fn environment(pairs: &[(&str, &str)]) -> Environment {
    pairs
        .iter()
        .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
        .collect()
}

// ---------------------------------------------------------------------------
// Loopback servers
// ---------------------------------------------------------------------------

struct Server {
    port: u16,
    hits: Arc<AtomicUsize>,
    task: JoinHandle<()>,
}
impl Server {
    fn hits(&self) -> usize {
        self.hits.load(Ordering::SeqCst)
    }
}
impl Drop for Server {
    fn drop(&mut self) {
        self.task.abort();
    }
}

/// `(status, content type, body)` for one request head (lower-cased).
type Answer = (u16, &'static str, String);

async fn serve(handler: impl Fn(&str) -> Answer + Send + Sync + 'static) -> Server {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let hits = Arc::new(AtomicUsize::new(0));
    let (counter, handler) = (hits.clone(), Arc::new(handler));
    let task = tokio::spawn(async move {
        while let Ok((mut socket, _)) = listener.accept().await {
            let (counter, handler) = (counter.clone(), handler.clone());
            tokio::spawn(async move {
                counter.fetch_add(1, Ordering::SeqCst);
                let mut seen = Vec::new();
                let mut buf = [0u8; 4096];
                loop {
                    let n = socket.read(&mut buf).await.unwrap_or(0);
                    seen.extend_from_slice(&buf[..n]);
                    if let Some(end) = seen.windows(4).position(|w| w == b"\r\n\r\n") {
                        let head = String::from_utf8_lossy(&seen[..end]).to_ascii_lowercase();
                        let length = head
                            .lines()
                            .find_map(|l| l.strip_prefix("content-length: "))
                            .and_then(|v| v.trim().parse::<usize>().ok())
                            .unwrap_or(0);
                        if seen.len() >= end + 4 + length {
                            break;
                        }
                    }
                    if n == 0 {
                        return;
                    }
                }
                let head = String::from_utf8_lossy(&seen).to_ascii_lowercase();
                if head.contains("slow") {
                    tokio::time::sleep(Duration::from_millis(500)).await;
                }
                let (status, content_type, body) = handler(&head);
                let reply = format!(
                    "HTTP/1.1 {status} X\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = socket.write_all(reply.as_bytes()).await;
                let _ = socket.shutdown().await;
            });
        }
    });
    Server { port, hits, task }
}

/// An identity authority: a cookie containing `down` is an outage, one
/// containing `good` is a CWA task list, everything else is a login page.
async fn authority() -> Server {
    serve(|head| {
        let cookie = head
            .lines()
            .find_map(|l| l.strip_prefix("cookie: "))
            .unwrap_or("");
        if cookie.contains("down") {
            (500, "application/json", "{}".into())
        } else if cookie.contains("good") {
            (200, "application/json", "[]".into())
        } else {
            (302, "text/html", String::new())
        }
    })
    .await
}

async fn provider() -> Server {
    serve(|_| {
        (
            200,
            "application/json",
            json!({"choices": [{"finish_reason": "stop", "message": {"content": "Hola"}}]})
                .to_string(),
        )
    })
    .await
}

// ---------------------------------------------------------------------------
// Router harness
// ---------------------------------------------------------------------------

struct Harness {
    app: Router,
    root: PathBuf,
    worker: StorageWorker,
    storage: StorageHandle,
    authority: Server,
    provider: Server,
}

type Reply = (StatusCode, HeaderMap, String);

impl Harness {
    async fn start(pairs: &[(&str, &str)]) -> Self {
        Self::build(pairs, None).await
    }
    /// `cleanup_root`: where the operator credential persists, when not the
    /// storage root itself.
    async fn build(pairs: &[(&str, &str)], cleanup_root: Option<PathBuf>) -> Self {
        let root = std::env::temp_dir().join(format!("bth-m4-http-{}", Uuid::new_v4()));
        std::fs::DirBuilder::new()
            .mode(0o700)
            .create(&root)
            .unwrap();
        let authority = authority().await;
        let provider = provider().await;
        let url = format!("http://127.0.0.1:{}/ajax/emailstat", authority.port);
        let mut all = vec![
            ("BT_CANDIDATE_AUTH", "isolated-m4"),
            ("BT_CWA_AUTH_URL", url.as_str()),
            ("BT_PUBLIC_ORIGIN", PUBLIC),
            ("BT_CWA_AUTH_TIMEOUT_SECONDS", "1"),
        ];
        all.extend_from_slice(pairs);
        let config = Config::parse(&environment(&all)).unwrap();
        let worker = StorageWorker::start(root.clone(), StoreOptions::default())
            .await
            .unwrap();
        let storage = worker.handle();
        let policy = M2Policy {
            store: StoreOptions::default(),
            metadata: MetadataLimits::default(),
            export: ExportLimits::default(),
        };
        let llm = environment(&[
            ("LLM_PROVIDER", "local"),
            ("LLM_MODEL", "primary-model"),
            ("BT_LOCAL_URL", "http://127.0.0.1:1/v1/chat/completions"),
        ]);
        let mut providers = Providers::parse(&llm).unwrap();
        let path = providers.primary.spec.endpoint.path.clone();
        providers.primary.spec.endpoint = crate::transport::Endpoint::new(
            crate::transport::Scheme::Http,
            "127.0.0.1",
            Some(provider.port),
            &path,
        );
        let translator = Translator::new(TranslatorSettings::parse(&llm).unwrap(), providers);
        let keys = AuthKeys {
            cwa_tenant: Some([b'k'; 32]),
            reader: None,
        };
        let app = router_with_auth(
            config,
            Some((policy, storage.clone())),
            Some(Arc::new(M3State::new(translator))),
            keys,
            Some(cleanup_root.unwrap_or_else(|| root.clone())),
        );
        Self {
            app,
            root,
            worker,
            storage,
            authority,
            provider,
        }
    }

    async fn finish(self) {
        drop(self.app);
        self.worker.shutdown().await.unwrap();
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn write_file_token(&self, token: &str) {
        let path = self.root.join("cleanup_token");
        std::fs::write(&path, token).unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600)).unwrap();
    }

    async fn send(
        &self,
        method: &str,
        path: &str,
        headers: &[(&str, &[u8])],
        body: Option<(&str, &[u8])>,
        peer: &str,
    ) -> Reply {
        let mut builder = Request::builder().method(method).uri(path);
        for (name, value) in headers {
            builder = builder.header(*name, HeaderValue::from_bytes(value).unwrap());
        }
        if let Some((content_type, _)) = body {
            builder = builder.header("content-type", content_type);
        }
        let mut request = builder
            .body(Body::from(
                body.map(|(_, b)| b.to_vec()).unwrap_or_default(),
            ))
            .unwrap();
        request
            .extensions_mut()
            .insert(ConnectInfo(Peer(format!("{peer}:40000").parse().unwrap())));
        let response = self.app.clone().oneshot(request).await.unwrap();
        let (parts, body) = response.into_parts();
        let bytes = to_bytes(body, 1 << 20).await.unwrap();
        (
            parts.status,
            parts.headers,
            String::from_utf8_lossy(&bytes).into_owned(),
        )
    }

    async fn get(&self, path: &str, headers: &[(&str, &[u8])]) -> Reply {
        self.send("GET", path, headers, None, "127.0.0.1").await
    }
    async fn post_json(&self, path: &str, headers: &[(&str, &[u8])], body: &str) -> Reply {
        self.send(
            "POST",
            path,
            headers,
            Some(("application/json", body.as_bytes())),
            "127.0.0.1",
        )
        .await
    }

    /// An entry cached 40 days ago, which `{"days": 30}` would delete.
    async fn age_entry(&self) {
        let scope = CacheScope::try_from(ScopeInput {
            tenant: "tenant".into(),
            book_id: "book".into(),
            chapter_id: "chapter".into(),
            context_hash: "context".into(),
            provider: "local".into(),
            model: "model".into(),
            prompt_hash: "prompt".into(),
            protocol_version: "cwa-translate-single/v1".into(),
        })
        .unwrap();
        let then = time::OffsetDateTime::now_utc() - time::Duration::days(40);
        self.storage
            .call(move |s| {
                s.put_many(
                    &[CacheEntry {
                        text: "old text",
                        source: "English",
                        target: "Spanish",
                        translation: "viejo",
                        scope: &scope,
                    }],
                    then,
                )
            })
            .await
            .unwrap();
    }
}

fn body_json(reply: &Reply) -> Value {
    serde_json::from_str(&reply.2).unwrap_or(Value::Null)
}
fn error_of(reply: &Reply) -> String {
    body_json(reply)["error"]
        .as_str()
        .unwrap_or_default()
        .to_owned()
}
fn header(reply: &Reply, name: &str) -> Option<String> {
    reply
        .1
        .get(name)
        .map(|v| String::from_utf8_lossy(v.as_bytes()).into_owned())
}

const DISABLED: [(&str, &str); 2] = [
    ("BT_AUTH_MODE", "disabled"),
    ("BT_ALLOW_INSECURE_AUTH", "true"),
];

fn cwa(extra: &[(&'static str, &'static str)]) -> Vec<(&'static str, &'static str)> {
    let mut pairs = vec![
        ("BT_AUTH_MODE", "cwa_session"),
        ("BT_ALLOWED_ORIGINS", PUBLIC),
        ("BT_API_TOKEN", SECRET),
    ];
    pairs.extend_from_slice(extra);
    pairs
}

async fn cleanup(h: &Harness, token: Option<&[u8]>, days: &str) -> Reply {
    let headers: Vec<(&str, &[u8])> = token.map(|t| ("x-bt-token", t)).into_iter().collect();
    h.post_json("/cache/cleanup", &headers, &format!("{{\"days\":{days}}}"))
        .await
}

fn with<'a>(base: &[(&'a str, &'a [u8])], extra: (&'a str, &'a [u8])) -> Vec<(&'a str, &'a [u8])> {
    let mut all = base.to_vec();
    all.push(extra);
    all
}

// ---------------------------------------------------------------------------
// test_hardening.py (H2), test_cleanup_token.py, test_error_privacy.py
// ---------------------------------------------------------------------------

/// test_hardening.py "/cache/cleanup: unauthenticated rejected with 401",
/// "...: authenticated call accepted (BT_API_TOKEN)", "...: wrong token
/// rejected with 401" (Path 1: `BT_API_TOKEN` is the only credential, run
/// like the reference with the request boundary disabled), and the
/// non-ASCII credential row of test_auth.py::TokenAuthenticationTests::
/// test_configured_token_must_be_an_ascii_header_value (`_token_matches`
/// returns false instead of raising).
#[tokio::test]
async fn cleanup_accepts_only_the_configured_api_token() {
    let mut pairs = DISABLED.to_vec();
    pairs.push(("BT_API_TOKEN", SECRET));
    let h = Harness::start(&pairs).await;
    let rejected = cleanup(&h, None, "1").await;
    assert_eq!(rejected.0, StatusCode::UNAUTHORIZED);
    assert_eq!(error_of(&rejected), "Unauthorized");
    assert!(body_json(&rejected)["request_id"].is_string());
    for wrong in [
        &b"wrong"[..],
        b"",
        b"operator-secret-token ",
        "operator-secret-t\u{f6}ken".as_bytes(),
        "snowman-\u{2603}".as_bytes(),
    ] {
        let reply = cleanup(&h, Some(wrong), "30").await;
        assert_eq!(reply.0, StatusCode::UNAUTHORIZED, "{wrong:?}");
        assert_eq!(error_of(&reply), "Unauthorized");
    }
    let accepted = cleanup(&h, Some(SECRET.as_bytes()), "30").await;
    assert_eq!(accepted.0, StatusCode::OK, "{}", accepted.2);
    assert_eq!(body_json(&accepted), json!({"deleted": 0, "days": 30}));
    // The token is no credential once configured: no file is ever written.
    assert!(!h.root.join("cleanup_token").exists());
    h.finish().await;
}

/// test_hardening.py "/cache/cleanup: no BT_API_TOKEN, no header -> 401",
/// "...: no BT_API_TOKEN, file token works -> 200", "...: no BT_API_TOKEN,
/// wrong file token -> 401" (Path 2: the persisted credential; the file is
/// created by a "previous run" before the first request) and
/// test_error_privacy.py::test_anonymous_deep_health_is_rejected_before_probe
/// (the same credential guards `/health/deep` and no provider is called
/// without it).
#[tokio::test]
async fn the_persisted_credential_guards_cleanup_and_deep_health() {
    let h = Harness::start(&DISABLED).await;
    h.write_file_token("test-autogen-token-abc");
    let file_token: &[(&str, &[u8])] = &[("x-bt-token", b"test-autogen-token-abc")];
    let wrong: &[(&str, &[u8])] = &[("x-bt-token", b"wrong")];

    assert_eq!(
        h.post_json("/cache/cleanup", &[], "{\"days\":1}").await.0,
        StatusCode::UNAUTHORIZED
    );
    assert_eq!(
        h.post_json("/cache/cleanup", wrong, "{\"days\":1}").await.0,
        StatusCode::UNAUTHORIZED
    );
    let accepted = h
        .post_json("/cache/cleanup", file_token, "{\"days\":1}")
        .await;
    assert_eq!(
        (accepted.0, body_json(&accepted)),
        (StatusCode::OK, json!({"deleted": 0, "days": 1}))
    );

    // Deep health: anonymous and wrong tokens are refused before any probe.
    for headers in [&[][..], wrong] {
        let denied = h.get("/health/deep", headers).await;
        assert_eq!(denied.0, StatusCode::UNAUTHORIZED);
        assert_eq!(error_of(&denied), "Unauthorized");
    }
    tokio::time::sleep(Duration::from_millis(100)).await;
    assert_eq!(
        h.provider.hits(),
        0,
        "a provider was probed without credentials"
    );
    let allowed = h.get("/health/deep", file_token).await;
    assert_eq!(allowed.0, StatusCode::OK, "{}", allowed.2);
    assert!(
        h.provider.hits() >= 1,
        "the authorized probe reaches the provider"
    );
    h.finish().await;

    // With BT_API_TOKEN configured the request boundary itself refuses an
    // anonymous caller first, and still before any provider probe.
    let h = Harness::start(&[("BT_API_TOKEN", SECRET)]).await;
    let denied = h.get("/health/deep", &[]).await;
    assert_eq!(
        (denied.0, error_of(&denied)),
        (StatusCode::UNAUTHORIZED, "unauthorized".into())
    );
    tokio::time::sleep(Duration::from_millis(50)).await;
    assert_eq!(h.provider.hits(), 0);
    assert_eq!(
        h.get("/health/deep", &[("x-bt-token", SECRET.as_bytes())])
            .await
            .0,
        StatusCode::OK
    );
    h.finish().await;
}

/// test_cleanup_token.py::CleanupTokenTests::test_persistence_failure_is_fail_closed_and_stable
/// (endpoint half): an unavailable credential is a 503 with the reference's
/// error names for both guarded routes, never an open endpoint and never a
/// remembered failure.
#[tokio::test]
async fn an_unavailable_credential_fails_the_guarded_routes_closed_and_recovers() {
    let missing = std::env::temp_dir().join(format!("bth-m4-missing-{}", Uuid::new_v4()));
    let h = Harness::build(&DISABLED, Some(missing.clone())).await;
    let any: &[(&str, &[u8])] = &[("x-bt-token", b"any-value")];
    for _ in 0..2 {
        let cleanup = h.post_json("/cache/cleanup", any, "{\"days\":30}").await;
        assert_eq!(cleanup.0, StatusCode::SERVICE_UNAVAILABLE);
        assert_eq!(error_of(&cleanup), "cleanup_credential_unavailable");
        assert!(body_json(&cleanup)["request_id"].is_string());
        let deep = h.get("/health/deep", any).await;
        assert_eq!(deep.0, StatusCode::SERVICE_UNAVAILABLE);
        assert_eq!(error_of(&deep), "operator_credential_unavailable");
    }
    assert!(!missing.exists());
    // The volume comes back: the same router now persists one credential.
    std::fs::DirBuilder::new()
        .mode(0o700)
        .create(&missing)
        .unwrap();
    assert_eq!(
        h.post_json("/cache/cleanup", any, "{\"days\":30}").await.0,
        StatusCode::UNAUTHORIZED
    );
    let token = std::fs::read_to_string(missing.join("cleanup_token")).unwrap();
    let ok = h
        .post_json(
            "/cache/cleanup",
            &[("x-bt-token", token.as_bytes())],
            "{\"days\":30}",
        )
        .await;
    assert_eq!(ok.0, StatusCode::OK);
    let _ = std::fs::remove_dir_all(&missing);
    h.finish().await;
}

/// test_cleanup_token.py::CleanupTokenTests::{test_cleanup_rejects_non_object_json,
/// test_cleanup_rejects_malformed_json_without_deleting}: with a valid
/// credential, bodies that are not one JSON object are 400 and delete
/// nothing (an entry 40 days old survives until a valid request removes it).
#[tokio::test]
async fn cleanup_rejects_bad_bodies_without_deleting() {
    let mut pairs = DISABLED.to_vec();
    pairs.push(("BT_API_TOKEN", "operator-token"));
    let h = Harness::start(&pairs).await;
    h.age_entry().await;
    let auth: &[(&str, &[u8])] = &[("x-bt-token", b"operator-token")];
    let non_object = h
        .post_json("/cache/cleanup", auth, "[\"not\", \"an\", \"object\"]")
        .await;
    assert_eq!(non_object.0, StatusCode::BAD_REQUEST);
    assert_eq!(
        body_json(&non_object),
        json!({"error": "Request body must be a JSON object"})
    );
    let malformed = h.post_json("/cache/cleanup", auth, "{\"days\":").await;
    assert_eq!(malformed.0, StatusCode::BAD_REQUEST);
    assert!(body_json(&malformed)["error"].is_string());
    let wrong_type = h
        .send(
            "POST",
            "/cache/cleanup",
            auth,
            Some(("text/plain", b"{\"days\": 30}")),
            "127.0.0.1",
        )
        .await;
    assert_eq!(wrong_type.0, StatusCode::BAD_REQUEST);
    let kept = h.post_json("/cache/cleanup", auth, "{\"days\": 30}").await;
    assert_eq!(
        body_json(&kept),
        json!({"deleted": 1, "days": 30}),
        "nothing was deleted before"
    );
    h.finish().await;
}

#[tokio::test]
async fn export_limits_require_auth_and_describe_the_active_policy() {
    let pairs = [("BT_API_TOKEN", SECRET), ("BT_MAX_CONTENT_LENGTH", "4096")];
    let mut h = Harness::start(&pairs).await;
    let config = Config::parse(&environment(&pairs)).unwrap();
    let policy = M2Policy {
        store: StoreOptions::default(),
        metadata: MetadataLimits::default(),
        export: ExportLimits {
            paragraphs: 7,
            paragraph_chars: 111,
            total_chars: 1234,
            title_chars: 33,
        },
    };
    h.app = router_with_m3(config, policy, h.storage.clone(), None);
    let route = "/export/limits";
    let auth = &[("x-bt-token", SECRET.as_bytes())];
    let denied = h.get(route, &[]).await;
    let allowed = h.get(route, auth).await;
    let head = h.send("HEAD", route, auth, None, "127.0.0.1").await;
    let post = h.post_json(route, auth, "{}").await;
    h.finish().await;
    assert_eq!(denied.0, StatusCode::UNAUTHORIZED);
    assert_eq!(allowed.0, StatusCode::OK);
    assert_eq!(allowed.1["cache-control"], "no-store");
    assert_eq!(
        body_json(&allowed),
        json!({
            "max_paragraphs": 7, "max_paragraph_chars": 111,
            "max_total_chars": 1234, "max_title_chars": 33, "max_content_bytes": 4096,
        })
    );
    assert_eq!(head.0, StatusCode::OK);
    assert!(head.2.is_empty());
    assert_eq!(post.0, StatusCode::METHOD_NOT_ALLOWED);
}

#[tokio::test]
async fn metadata_content_type_precedes_body_limit_except_cleanup() {
    let mut pairs = DISABLED.to_vec();
    pairs.extend([
        ("BT_API_TOKEN", "operator-token"),
        ("BT_MAX_CONTENT_LENGTH", "128"),
    ]);
    let h = Harness::start(&pairs).await;
    let auth: &[(&str, &[u8])] = &[("x-bt-token", b"operator-token")];
    let body = vec![b'x'; 256];
    for path in ["/glossary", "/feedback", "/export/epub", "/cache/cleanup"] {
        for ct in ["text/plain", "application/json"] {
            for declared in [false, true] {
                let mut headers = auth.to_vec();
                if declared {
                    headers.push(("content-length", b"256"));
                }
                let reply = h
                    .send("POST", path, &headers, Some((ct, &body)), "127.0.0.1")
                    .await;
                if ct == "text/plain" && path != "/cache/cleanup" {
                    assert_eq!(reply.0, StatusCode::BAD_REQUEST, "{path}");
                    assert_eq!(error_of(&reply), "Request body must be a JSON object");
                } else {
                    assert_eq!(reply.0, StatusCode::PAYLOAD_TOO_LARGE, "{path}");
                }
            }
        }
    }
    h.finish().await;
}

#[tokio::test]
async fn successful_glossary_mutations_refresh_stats_but_missing_delete_does_not() {
    let h = Harness::start(&DISABLED).await;
    let stats = || async {
        body_json(&h.get("/stats", &[]).await)["total_entries"]
            .as_u64()
            .unwrap()
    };
    let delete = || async {
        h.send(
            "DELETE",
            "/glossary",
            &[],
            Some(("application/json", br#"{"book_id":"book","source":"Elf"}"#)),
            "127.0.0.1",
        )
        .await
    };
    h.age_entry().await;
    assert_eq!(stats().await, 1);
    h.storage
        .call(|s| s.cleanup(30, time::OffsetDateTime::now_utc()))
        .await
        .unwrap();
    assert_eq!(delete().await.0, StatusCode::NOT_FOUND);
    assert_eq!(stats().await, 1);
    assert_eq!(
        h.post_json(
            "/glossary",
            &[],
            r#"{"book_id":"book","source":"Elf","target":"Elfo"}"#
        )
        .await
        .0,
        StatusCode::OK
    );
    assert_eq!(stats().await, 0);
    h.age_entry().await;
    assert_eq!(delete().await.0, StatusCode::OK);
    assert_eq!(stats().await, 1);
    h.finish().await;
}

#[tokio::test]
async fn head_keeps_the_length_of_the_get_representation() {
    let h = Harness::start(&DISABLED).await;
    for path in ["/ping", "/stats"] {
        let get = h.get(path, &[]).await;
        let head = h.send("HEAD", path, &[], None, "127.0.0.1").await;
        assert_eq!(head.0, get.0);
        assert!(head.2.is_empty());
        assert_eq!(
            header(&head, "content-length"),
            Some(get.2.len().to_string()),
            "{path}"
        );
    }
    h.finish().await;
}

// ---------------------------------------------------------------------------
// test_observability.py
// ---------------------------------------------------------------------------

async fn metrics(h: &Harness, token: &[u8], peer: &str) -> Value {
    let reply = h
        .send("GET", "/metrics", &[("x-bt-token", token)], None, peer)
        .await;
    assert_eq!(reply.0, StatusCode::OK, "{}", reply.2);
    body_json(&reply)
}

/// test_observability.py::ObservabilityContractTests::test_auth_rejection_and_auth_rate_limit_are_counted
/// (and test_auth.py::ServerAuthenticationIntegrationTests::test_authentication_attempts_have_a_separate_rate_limit:
/// the limited request never reaches the authenticator).
#[tokio::test]
async fn auth_rejection_and_auth_rate_limit_are_counted() {
    let h = Harness::start(&[
        ("BT_API_TOKEN", "observability-secret"),
        ("BT_AUTH_RATE_LIMIT_PER_MINUTE", "1"),
    ])
    .await;
    let first = h.send("GET", "/metrics", &[], None, "198.51.100.10").await;
    let second = h.send("GET", "/metrics", &[], None, "198.51.100.10").await;
    assert_eq!(
        (first.0, error_of(&first)),
        (StatusCode::UNAUTHORIZED, "unauthorized".into())
    );
    assert_eq!(
        (second.0, error_of(&second)),
        (StatusCode::TOO_MANY_REQUESTS, "rate_limited".into())
    );
    assert_eq!(body_json(&second)["scope"], "auth_admission");
    assert!(header(&second, "retry-after").is_some());
    let snapshot = metrics(&h, b"observability-secret", "198.51.100.11").await;
    assert_eq!(snapshot["http_responses"]["4xx"], 2);
    assert_eq!(snapshot["outcomes"]["auth_rejected"], 1);
    assert_eq!(snapshot["outcomes"]["auth_rate_limited"], 1);
    h.finish().await;

    // The limiter, not the credential, decides: a separate rate limit means
    // one rejected attempt neither blocks nor is billed to the next client
    // (test_rejected_proxy_client_cannot_exhaust_an_authenticated_subject).
    let h = Harness::start(&[
        ("BT_API_TOKEN", "integration-secret"),
        ("BT_AUTH_RATE_LIMIT_PER_MINUTE", "2"),
    ])
    .await;
    let rejected = h.send("GET", "/metrics", &[], None, "172.30.39.3").await;
    let accepted = h
        .send(
            "GET",
            "/metrics",
            &[("x-bt-token", b"integration-secret")],
            None,
            "172.30.39.3",
        )
        .await;
    assert_eq!(
        (rejected.0, accepted.0),
        (StatusCode::UNAUTHORIZED, StatusCode::OK)
    );
    h.finish().await;
}

/// test_observability.py::ObservabilityContractTests::test_auth_authority_outage_is_counted
/// and test_auth.py::ServerAuthenticationIntegrationTests::test_shallow_health_is_independent_of_auth_authority:
/// an authority outage is a sanitized 503 and a counted outcome, while the
/// shallow health routes neither authenticate nor touch the authority.
#[tokio::test]
async fn an_authority_outage_is_counted_and_never_leaks() {
    let h = Harness::start(&cwa(&[])).await;
    let down: &[(&str, &[u8])] = &[("cookie", b"session=down"), ("user-agent", b"agent")];
    let failed = h.send("GET", "/metrics", down, None, "198.51.100.12").await;
    assert_eq!(
        (failed.0, error_of(&failed)),
        (
            StatusCode::SERVICE_UNAVAILABLE,
            "authentication_unavailable".into()
        )
    );
    // The random request ID can itself contain "500"; only the rest of the
    // body must not leak the authority's status or details.
    let request_id = body_json(&failed)["request_id"]
        .as_str()
        .expect("request id")
        .to_owned();
    let leaked = failed.2.replace(&request_id, "");
    for secret in ["127.0.0.1", "session=down", "500", "emailstat", "private"] {
        assert!(!leaked.contains(secret), "{secret}: {}", failed.2);
    }
    assert_eq!(h.authority.hits(), 1);
    for path in ["/health", "/ping", "/ready"] {
        assert_eq!(h.get(path, down).await.0, StatusCode::OK, "{path}");
    }
    assert_eq!(
        h.authority.hits(),
        1,
        "shallow health never asks the authority"
    );
    let good: &[(&str, &[u8])] = &[("cookie", b"session=good"), ("user-agent", b"agent")];
    let reply = h
        .send(
            "GET",
            "/metrics",
            &with(good, ("x-bt-token", SECRET.as_bytes())),
            None,
            "198.51.100.13",
        )
        .await;
    assert_eq!(reply.0, StatusCode::OK, "{}", reply.2);
    let snapshot = body_json(&reply);
    assert_eq!(snapshot["http_responses"]["5xx"], 1);
    assert_eq!(snapshot["outcomes"]["auth_unavailable"], 1);
    h.finish().await;
}

// ---------------------------------------------------------------------------
// test_auth.py::ServerAuthenticationIntegrationTests
// ---------------------------------------------------------------------------

/// ::test_protected_route_rejects_before_translation_or_cache_work and
/// ::test_authenticated_subject_owns_cache_namespace. An unauthenticated
/// translation is refused before the provider is contacted; the tenant of a
/// cached translation is the authenticated subject, whatever `tenant` the
/// body claims (the same cache row answers a request that omits the field).
#[tokio::test]
async fn translation_is_unauthenticated_work_never_and_tenant_is_the_subject() {
    let h = Harness::start(&[("BT_API_TOKEN", "integration-secret")]).await;
    let refused = h
        .post_json("/translate", &[], "{\"text\": \"private text\"}")
        .await;
    assert_eq!(
        (refused.0, error_of(&refused)),
        (StatusCode::UNAUTHORIZED, "unauthorized".into())
    );
    tokio::time::sleep(Duration::from_millis(50)).await;
    assert_eq!(h.provider.hits(), 0);

    let auth: &[(&str, &[u8])] = &[("x-bt-token", b"integration-secret")];
    let spoof = "{\"text\":\"hello\",\"book_id\":\"book-1\",\"chapter_id\":\"chapter-2\",\"tenant\":\"client-spoof\"}";
    let first = h.post_json("/translate", auth, spoof).await;
    assert_eq!(first.0, StatusCode::OK, "{}", first.2);
    assert_eq!(body_json(&first)["cached"], false);
    let providers = h.provider.hits();
    assert!(providers >= 1);
    let honest = "{\"text\":\"hello\",\"book_id\":\"book-1\",\"chapter_id\":\"chapter-2\"}";
    let second = h.post_json("/translate", auth, honest).await;
    assert_eq!(body_json(&second)["cached"], true, "{}", second.2);
    assert_eq!(h.provider.hits(), providers);
    h.finish().await;
}

/// ::test_distinct_authenticated_subjects_behind_one_proxy_have_separate_budgets
/// (forwarded identities through one trusted proxy peer) and
/// ::test_auth_rate_limit_identity_map_is_bounded_fail_closed.
#[tokio::test]
async fn rate_limit_keys_follow_the_subject_and_the_identity_map_is_bounded() {
    let h = Harness::start(&[
        ("BT_AUTH_MODE", "forwarded"),
        ("BT_IDENTITY_TRUSTED_PROXIES", "127.0.0.1"),
        ("BT_RATE_LIMIT_PER_MINUTE", "1"),
    ])
    .await;
    let as_user = |name: &'static str| vec![("x-bt-subject", name.as_bytes())];
    let alice = h.get(BOOK, &as_user("alice")).await;
    let bob = h.get(BOOK, &as_user("bob")).await;
    let again = h.get(BOOK, &as_user("alice")).await;
    assert_eq!((alice.0, bob.0), (StatusCode::OK, StatusCode::OK));
    assert_eq!(
        (again.0, error_of(&again)),
        (StatusCode::TOO_MANY_REQUESTS, "rate_limited".into())
    );
    assert_eq!(body_json(&again)["scope"], "api_admission");
    h.finish().await;

    let h = Harness::start(&[
        ("BT_API_TOKEN", "integration-secret"),
        ("BT_RATE_LIMIT_MAX_CLIENTS", "1"),
    ])
    .await;
    let first = h.send("GET", "/metrics", &[], None, "198.51.100.10").await;
    let fresh = h.send("GET", "/metrics", &[], None, "198.51.100.11").await;
    assert_eq!(first.0, StatusCode::UNAUTHORIZED);
    assert_eq!(
        (fresh.0, error_of(&fresh)),
        (StatusCode::TOO_MANY_REQUESTS, "rate_limited".into())
    );
    h.finish().await;
}

/// ::test_authentication_attempts_have_a_separate_rate_limit (authority
/// half): a limited request is turned away before the authority is asked.
#[tokio::test]
async fn a_rate_limited_authentication_never_reaches_the_authority() {
    let h = Harness::start(&cwa(&[("BT_AUTH_RATE_LIMIT_PER_MINUTE", "1")])).await;
    let headers: &[(&str, &[u8])] = &[("cookie", b"session=expired"), ("user-agent", b"agent")];
    let first = h.send("GET", BOOK, headers, None, "198.51.100.9").await;
    let second = h.send("GET", BOOK, headers, None, "198.51.100.9").await;
    assert_eq!(
        (first.0, second.0),
        (StatusCode::UNAUTHORIZED, StatusCode::TOO_MANY_REQUESTS)
    );
    assert_eq!(error_of(&second), "rate_limited");
    assert_eq!(h.authority.hits(), 1);
    h.finish().await;
}

/// An abandoned request keeps its per-client authentication slot until its
/// authority probe ends, as the reference handler thread runs to completion.
#[tokio::test]
async fn an_abandoned_request_holds_its_authentication_slot_until_the_probe_ends() {
    let h = Harness::start(&cwa(&[("BT_AUTH_MAX_INFLIGHT_PER_CLIENT", "1")])).await;
    let first: &[(&str, &[u8])] = &[("cookie", b"session=slow-good-1"), ("user-agent", b"agent")];
    let second: &[(&str, &[u8])] = &[("cookie", b"session=slow-good-2"), ("user-agent", b"agent")];
    let abandoned = tokio::time::timeout(
        Duration::from_millis(150),
        h.send("GET", BOOK, first, None, "198.51.100.9"),
    )
    .await;
    assert!(abandoned.is_err(), "the probe must still be pending");
    let refused = h.send("GET", BOOK, second, None, "198.51.100.9").await;
    assert_eq!(refused.0, StatusCode::TOO_MANY_REQUESTS);
    assert_eq!(body_json(&refused)["scope"], "auth_admission");
    assert_eq!(h.authority.hits(), 1);
    tokio::time::sleep(Duration::from_millis(600)).await;
    let admitted = h.send("GET", BOOK, second, None, "198.51.100.9").await;
    assert_ne!(admitted.0, StatusCode::TOO_MANY_REQUESTS);
    assert_eq!(h.authority.hits(), 2);
    h.finish().await;
}

/// ::test_cookie_authenticated_writes_require_the_exact_public_origin,
/// ::test_cookie_authenticated_write_rejects_malformed_non_ascii_origin,
/// ::test_cookie_authenticated_delete_requires_the_exact_public_origin and
/// ::test_token_authenticated_write_keeps_non_browser_client_compatibility.
/// A refused origin never reaches the authority or a tenant, and is counted.
#[tokio::test]
async fn cookie_modes_need_the_exact_public_origin_for_unsafe_methods() {
    let h = Harness::start(&cwa(&[])).await;
    let cookie: &[(&str, &[u8])] = &[("cookie", b"session=good"), ("user-agent", b"agent")];
    let with_origin = |origin: &'static [u8]| with(cookie, ("origin", origin));
    // No Origin, a wrong one, a non-ASCII one (never a framework 500).
    for (label, headers) in [
        ("missing", cookie.to_vec()),
        ("wrong", with_origin(b"https://evil.example.test")),
        (
            "non-ascii",
            with_origin("https://books.example.t\u{e9}st".as_bytes()),
        ),
        ("latin-1", with_origin(b"https://books.example.t\xe9st")),
        (
            "trailing slash",
            with_origin(b"https://books.example.test/"),
        ),
        ("case", with_origin(b"HTTPS://BOOKS.EXAMPLE.TEST")),
    ] {
        let denied = h.post_json("/feedback", &headers, "{}").await;
        assert_eq!(
            (denied.0, error_of(&denied)),
            (StatusCode::FORBIDDEN, "forbidden".into()),
            "{label}"
        );
    }
    let denied_delete = h
        .send(
            "DELETE",
            "/glossary",
            &with_origin(b"https://evil.example.test"),
            Some(("application/json", b"{\"source\": \"term\"}")),
            "127.0.0.1",
        )
        .await;
    assert_eq!(denied_delete.0, StatusCode::FORBIDDEN);
    assert_eq!(
        h.authority.hits(),
        0,
        "no refused write reached the authority"
    );
    // The exact origin passes the boundary and the handler's own validation.
    let exact = h
        .post_json("/feedback", &with_origin(PUBLIC.as_bytes()), "{}")
        .await;
    assert_eq!(exact.0, StatusCode::BAD_REQUEST);
    assert_eq!(h.authority.hits(), 1);
    // Safe methods need no Origin.
    assert_eq!(h.get(BOOK, cookie).await.0, StatusCode::OK);
    let snapshot = {
        let reply = h
            .send(
                "GET",
                "/metrics",
                &with(cookie, ("x-bt-token", SECRET.as_bytes())),
                None,
                "127.0.0.1",
            )
            .await;
        body_json(&reply)
    };
    assert_eq!(snapshot["outcomes"]["csrf_rejected"], 7);
    h.finish().await;

    // Token clients are not browsers: no Origin is needed for a write.
    let h = Harness::start(&[("BT_API_TOKEN", "integration-secret")]).await;
    let written = h
        .post_json("/feedback", &[("x-bt-token", b"integration-secret")], "{}")
        .await;
    assert_eq!(written.0, StatusCode::BAD_REQUEST);
    h.finish().await;
}

/// ::test_cwa_cookie_cors_requires_an_exact_origin,
/// ::test_cookie_preflight_advertises_delete_only_for_an_exact_origin and
/// test_translation.py "cors: unknown private origin is not auto-granted"
/// (with "cors: allowlisted origin exposes Retry-After to JS" and "unknown
/// public origin rejected"): only a configured origin, spelled exactly, is
/// granted anything; credentials are granted only in cookie-session modes.
#[tokio::test]
async fn cors_grants_only_exact_configured_origins() {
    let allowlisted = "http://192.168.1.50:8083";
    let h = Harness::start(&[
        ("BT_AUTH_MODE", "cwa_session"),
        (
            "BT_ALLOWED_ORIGINS",
            "https://books.example.test,http://192.168.1.50:8083",
        ),
    ])
    .await;
    let origin = |value: &'static str| vec![("origin", value.as_bytes())];
    let exact = h.get("/ping", &origin(PUBLIC)).await;
    assert_eq!(
        header(&exact, "access-control-allow-origin").as_deref(),
        Some(PUBLIC)
    );
    assert_eq!(
        header(&exact, "access-control-allow-credentials").as_deref(),
        Some("true")
    );
    assert!(header(&exact, "vary").unwrap().contains("Origin"));
    let private = h.get("/ping", &origin(allowlisted)).await;
    assert_eq!(
        header(&private, "access-control-allow-origin").as_deref(),
        Some(allowlisted)
    );
    assert!(
        header(&private, "access-control-expose-headers")
            .unwrap()
            .contains("Retry-After")
    );
    for stranger in [
        "http://192.168.1.51:8083",
        "http://192.168.1.50:8084",
        "http://192.168.1.50",
        "https://evil.example.com",
        "http://localhost:8083",
        "null",
        "*",
    ] {
        let reply = h.get("/ping", &origin(stranger)).await;
        assert_eq!(
            header(&reply, "access-control-allow-origin"),
            None,
            "{stranger}"
        );
        assert_eq!(
            header(&reply, "access-control-allow-credentials"),
            None,
            "{stranger}"
        );
    }
    // The preflight advertises DELETE and credentials for the exact origin only.
    let preflight = |value: &'static str| {
        let h = &h;
        async move {
            h.send(
                "OPTIONS",
                "/glossary",
                &[
                    ("origin", value.as_bytes()),
                    ("access-control-request-method", b"DELETE"),
                ],
                None,
                "127.0.0.1",
            )
            .await
        }
    };
    let granted = preflight(PUBLIC).await;
    assert_eq!(granted.0, StatusCode::OK);
    assert!(
        header(&granted, "access-control-allow-methods")
            .unwrap()
            .contains("DELETE")
    );
    assert_eq!(
        header(&granted, "access-control-allow-credentials").as_deref(),
        Some("true")
    );
    assert!(header(&granted, "vary").unwrap().contains("Origin"));
    let refused = preflight("https://evil.example.test").await;
    assert_eq!(header(&refused, "access-control-allow-origin"), None);
    h.finish().await;

    // `forwarded` and `token` are not cookie-session modes: no credentials.
    for pairs in [
        vec![("BT_API_TOKEN", SECRET)],
        vec![
            ("BT_AUTH_MODE", "forwarded"),
            ("BT_IDENTITY_TRUSTED_PROXIES", "127.0.0.1"),
        ],
    ] {
        let mut pairs = pairs;
        pairs.push(("BT_ALLOWED_ORIGINS", PUBLIC));
        let h = Harness::start(&pairs).await;
        let reply = h.get("/ping", &origin(PUBLIC)).await;
        assert_eq!(
            header(&reply, "access-control-allow-origin").as_deref(),
            Some(PUBLIC)
        );
        assert_eq!(header(&reply, "access-control-allow-credentials"), None);
        h.finish().await;
    }
}

// ---------------------------------------------------------------------------
// test_api_schema.py::test_managed_reader_without_policy_binding_is_stale
// ---------------------------------------------------------------------------

/// test_api_schema.py::APISchemaTests::test_managed_reader_without_policy_binding_is_stale
/// (and test_translation.py's token-mode optional contract): a translation
/// request with no `provider_policy` is stale (409) in every managed browser
/// mode, and an ordinary request in `token` and `disabled`. Exercised at the
/// request validator for all five modes; the scenarios
/// `forwarded-identity-edge` step 17 and
/// `cwa-session-stable-tenants-and-probe-selection` step 17 observe the same
/// 409 end to end on the candidate binary.
#[tokio::test]
async fn managed_modes_without_a_policy_binding_are_stale() {
    let reader = [
        ("BT_AUTH_MODE", "reader_session"),
        ("BT_READER_TYPE", "cwa"),
        ("BT_READER_AUTH_URL", "http://127.0.0.1:9/ajax/emailstat"),
        ("BT_READER_VERSION", "4.0.6"),
        (
            "BT_READER_CONNECTOR_ID",
            "01234567-89ab-4cde-8123-0123456789ab",
        ),
        ("BT_PUBLIC_ORIGIN", PUBLIC),
    ];
    type ModeCase = (&'static str, Vec<(&'static str, &'static str)>, bool);
    let modes: Vec<ModeCase> = vec![
        ("token", vec![("BT_API_TOKEN", SECRET)], false),
        ("disabled", DISABLED.to_vec(), false),
        (
            "forwarded",
            vec![
                ("BT_AUTH_MODE", "forwarded"),
                ("BT_IDENTITY_TRUSTED_PROXIES", "127.0.0.1"),
                ("BT_PUBLIC_ORIGIN", PUBLIC),
            ],
            true,
        ),
        (
            "cwa_session",
            vec![
                ("BT_AUTH_MODE", "cwa_session"),
                ("BT_CWA_AUTH_URL", "http://127.0.0.1:9/ajax/emailstat"),
                ("BT_PUBLIC_ORIGIN", PUBLIC),
            ],
            true,
        ),
        ("reader_session", reader.to_vec(), true),
    ];
    for (name, pairs, stale) in modes {
        let mut pairs = pairs;
        pairs.push(("BT_CANDIDATE_AUTH", "isolated-m4"));
        let config = Config::parse(&environment(&pairs)).unwrap();
        assert_eq!(config.auth.mode.name(), name);
        for batch in [false, true] {
            let body = if batch {
                "{\"paragraphs\": [\"Hello\"]}"
            } else {
                "{\"text\": \"Hello\"}"
            };
            let request = Request::builder()
                .method("POST")
                .uri(if batch {
                    "/translate/batch"
                } else {
                    "/translate"
                })
                .header("content-type", "application/json")
                .body(Body::from(body))
                .unwrap();
            let outcome = validate_translation(request, &config, Uuid::nil(), batch, None).await;
            match (outcome, stale) {
                (Err(response), true) => {
                    assert_eq!(response.status(), StatusCode::CONFLICT, "{name} {batch}");
                    let bytes = to_bytes(response.into_body(), 4096).await.unwrap();
                    let body: Value = serde_json::from_slice(&bytes).unwrap();
                    assert_eq!(body["error"], "provider_policy_changed", "{name}");
                }
                (Ok(_), false) => {}
                (other, _) => panic!(
                    "{name} batch={batch}: {:?}",
                    other.map(|_| ()).map_err(|r| r.status())
                ),
            }
        }
    }
}

/// Regression (W1-C observability wiring): request logging must not drift
/// bodies or headers. Normal and query-bearing requests keep exact bodies,
/// header sets and a valid X-Request-ID; query secrets leak nowhere.
#[tokio::test]
async fn request_logging_preserves_normal_and_query_bearing_responses() {
    let h = Harness::start(&DISABLED).await;
    let others = |reply: &Reply| {
        let mut seen: Vec<(String, String)> = reply
            .1
            .iter()
            .filter(|(name, _)| name.as_str() != "x-request-id")
            .map(|(name, value)| {
                (
                    name.as_str().to_owned(),
                    String::from_utf8_lossy(value.as_bytes()).into_owned(),
                )
            })
            .collect();
        seen.sort();
        seen
    };
    let valid_id = |reply: &Reply| {
        let id = header(reply, "x-request-id").expect("x-request-id present");
        Uuid::parse_str(&id).unwrap();
        id
    };

    let plain = h.get("/ping", &[]).await;
    assert_eq!(plain.0, StatusCode::OK);
    assert_eq!(plain.2, "{\"status\":\"ok\"}");
    assert_eq!(
        header(&plain, "content-type"),
        Some("application/json".into())
    );
    valid_id(&plain);

    // The query string reaches routing untouched and leaks nowhere.
    let queried = h.get("/ping?book_id=book-1&token=query-secret", &[]).await;
    assert_eq!(queried.0, StatusCode::OK);
    assert_eq!(queried.2, plain.2);
    assert_eq!(others(&queried), others(&plain));
    assert!(!queried.2.contains("query-secret"));
    valid_id(&queried);

    // Book-scoped glossary read (BOOK carries ?book_id=...) completes.
    let glossary = h.get(BOOK, &[]).await;
    assert_eq!(glossary.0, StatusCode::OK, "{}", glossary.2);
    assert_eq!(
        header(&glossary, "content-type"),
        Some("application/json".into())
    );
    valid_id(&glossary);

    // Health bodies differ only in their per-request id, echoed in the header.
    let health = h.get("/health?book_id=book-1", &[]).await;
    assert_eq!(health.0, StatusCode::OK, "{}", health.2);
    let mut health_body = body_json(&health);
    assert_eq!(health_body["status"], "ok");
    assert_eq!(health_body["service"], "book-translator");
    assert_eq!(
        health_body["request_id"].as_str().map(str::to_owned),
        Some(valid_id(&health))
    );
    health_body["request_id"] = Value::Null;
    let bare = h.get("/health", &[]).await;
    let mut bare_body = body_json(&bare);
    bare_body["request_id"] = Value::Null;
    assert_eq!(health_body, bare_body);
    assert_eq!(others(&health), others(&bare));
    h.finish().await;
}

/// Regression (W1-C observability wiring): 401, 403 and 429 rejections
/// still complete with their exact error bodies and an X-Request-ID
/// matching the body request id.
#[tokio::test]
async fn request_logging_preserves_auth_rejections() {
    let assert_rejection = |reply: &Reply, status: StatusCode, error: &str| {
        assert_eq!(reply.0, status, "{}", reply.2);
        assert_eq!(error_of(reply), error);
        let id = header(reply, "x-request-id").expect("x-request-id present");
        Uuid::parse_str(&id).unwrap();
        assert_eq!(
            body_json(reply)["request_id"].as_str().map(str::to_owned),
            Some(id)
        );
    };

    // 401: token-configured boundary without the token (query-bearing).
    let h = Harness::start(&[("BT_API_TOKEN", "observability-secret")]).await;
    let rejected = h.get(BOOK, &[]).await;
    assert_rejection(&rejected, StatusCode::UNAUTHORIZED, "unauthorized");
    let allowed = h
        .get(BOOK, &[("x-bt-token", b"observability-secret")])
        .await;
    assert_eq!(allowed.0, StatusCode::OK, "{}", allowed.2);
    Uuid::parse_str(&header(&allowed, "x-request-id").unwrap()).unwrap();
    h.finish().await;

    // 403: cookie mode unsafe method without the public Origin.
    let h = Harness::start(&cwa(&[])).await;
    let cookie: &[(&str, &[u8])] = &[("cookie", b"session=good"), ("user-agent", b"agent")];
    let forbidden = h.post_json("/feedback", cookie, "{}").await;
    assert_rejection(&forbidden, StatusCode::FORBIDDEN, "forbidden");
    h.finish().await;

    // 429: second unauthenticated attempt from one peer is admission-limited.
    let h = Harness::start(&[
        ("BT_API_TOKEN", "observability-secret"),
        ("BT_AUTH_RATE_LIMIT_PER_MINUTE", "1"),
    ])
    .await;
    let peer = "198.51.100.10";
    let first = h.send("GET", "/metrics", &[], None, peer).await;
    assert_rejection(&first, StatusCode::UNAUTHORIZED, "unauthorized");
    let limited = h.send("GET", "/metrics", &[], None, peer).await;
    assert_rejection(&limited, StatusCode::TOO_MANY_REQUESTS, "rate_limited");
    assert_eq!(body_json(&limited)["scope"], "auth_admission");
    assert!(header(&limited, "retry-after").is_some());
    h.finish().await;
}

#[tokio::test]
async fn shared_readers_cannot_read_operator_snapshots() {
    let h = Harness::start(&[
        ("BT_AUTH_MODE", "forwarded"),
        ("BT_IDENTITY_TRUSTED_PROXIES", "127.0.0.1"),
        ("BT_API_TOKEN", SECRET),
    ])
    .await;
    for path in ["/stats", "/metrics"] {
        for user in ["tenant-a", "tenant-b"] {
            let denied = h.get(path, &[("x-bt-subject", user.as_bytes())]).await;
            assert_eq!(denied.0, StatusCode::UNAUTHORIZED);
            assert_eq!(denied.1["cache-control"], "no-store");
        }
        let allowed = h
            .get(
                path,
                &[
                    ("x-bt-subject", b"staff"),
                    ("x-bt-token", SECRET.as_bytes()),
                ],
            )
            .await;
        assert_eq!(allowed.0, StatusCode::OK);
        assert_eq!(allowed.1["cache-control"], "no-store");
    }
    h.finish().await;
}
