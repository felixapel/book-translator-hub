//! M3 ledger gap rows at the HTTP route boundary: fallback cache namespaces,
//! the server's total stream allowance, and request-fatal batch budgets.
//! The routes run on the real router over isolated M2 storage in a private
//! temporary root; providers are loopback servers with synthetic keys.
use super::*;
use crate::{
    config::{Config, Environment, M2Policy},
    epub::ExportLimits,
    provider::{Providers, TranslatorSettings},
    runtime::Peer,
    storage::{MetadataLimits, StoreOptions},
    storage_worker::{StorageHandle, StorageWorker},
};
use axum::{body::to_bytes, extract::ConnectInfo, http::Request};
use std::{
    future::Future,
    os::unix::fs::DirBuilderExt,
    path::PathBuf,
    sync::atomic::{AtomicBool, Ordering},
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
    task::{JoinHandle, JoinSet},
};
use tower::ServiceExt;

// ---------------------------------------------------------------------------
// Loopback provider server
// ---------------------------------------------------------------------------

enum Reply {
    Json(String),
    /// Read the request, then close without answering (a transport failure).
    Drop,
    /// Raw bytes written after the given delays; the socket then closes.
    Steps(Vec<(Duration, Vec<u8>)>),
}

struct Server {
    port: u16,
    log: Arc<Mutex<Vec<Value>>>,
    task: JoinHandle<()>,
}
impl Drop for Server {
    fn drop(&mut self) {
        self.task.abort();
    }
}
impl Server {
    fn requests(&self) -> Vec<Value> {
        self.log.lock().unwrap().clone()
    }
}

async fn read_request(socket: &mut tokio::net::TcpStream) -> String {
    let mut seen = Vec::new();
    let mut buf = [0u8; 8192];
    loop {
        let n = socket.read(&mut buf).await.unwrap_or(0);
        seen.extend_from_slice(&buf[..n]);
        let text = String::from_utf8_lossy(&seen).to_ascii_lowercase();
        if let Some(end) = text.find("\r\n\r\n") {
            let length = text[..end]
                .lines()
                .find_map(|l| l.strip_prefix("content-length: "))
                .and_then(|v| v.trim().parse::<usize>().ok())
                .unwrap_or(0);
            if seen.len() >= end + 4 + length {
                break;
            }
        }
        if n == 0 {
            break;
        }
    }
    String::from_utf8_lossy(&seen).into_owned()
}

async fn serve<F, Fut>(handler: F) -> Server
where
    F: Fn(Value) -> Fut + Send + Sync + 'static,
    Fut: Future<Output = Reply> + Send + 'static,
{
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let log = Arc::new(Mutex::new(Vec::new()));
    let handler = Arc::new(handler);
    let task = tokio::spawn({
        let log = log.clone();
        async move {
            let mut connections = JoinSet::new();
            while let Ok((mut socket, _)) = listener.accept().await {
                let (handler, log) = (handler.clone(), log.clone());
                connections.spawn(async move {
                    socket.set_nodelay(true).ok();
                    let request = read_request(&mut socket).await;
                    let start = request.find("\r\n\r\n").map_or(0, |i| i + 4);
                    let body = serde_json::from_str(&request[start..]).unwrap_or(Value::Null);
                    log.lock().unwrap().push(body.clone());
                    match handler(body).await {
                        Reply::Json(body) => {
                            let reply = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                                body.len()
                            );
                            let _ = socket.write_all(reply.as_bytes()).await;
                        }
                        Reply::Drop => {}
                        Reply::Steps(steps) => {
                            for (delay, bytes) in steps {
                                tokio::time::sleep(delay).await;
                                if socket.write_all(&bytes).await.is_err() {
                                    return;
                                }
                            }
                        }
                    }
                    let _ = socket.shutdown().await;
                });
            }
        }
    });
    Server { port, log, task }
}

fn openai(text: &str) -> Reply {
    Reply::Json(
        json!({"choices": [{"finish_reason": "stop", "message": {"content": text}}]}).to_string(),
    )
}
fn user_content(body: &Value) -> String {
    body["messages"][1]["content"]
        .as_str()
        .unwrap_or_default()
        .to_owned()
}
fn is_batch(body: &Value) -> bool {
    body["messages"][0]["content"]
        .as_str()
        .is_some_and(|system| system.contains(crate::translate::SEGMENT_PROTOCOL))
}
fn sse_head() -> Vec<u8> {
    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n".to_vec()
}
fn sse_event(delta: &str) -> Vec<u8> {
    format!(
        "data: {}\n\n",
        json!({"choices": [{"delta": {"content": delta}}]})
    )
    .into_bytes()
}
fn sse_finish() -> Vec<u8> {
    b"data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n".to_vec()
}
// ---------------------------------------------------------------------------
// Router fixture
// ---------------------------------------------------------------------------

const TOKEN: &str = "synthetic-test-token";

fn environment(pairs: &[(&str, &str)]) -> Environment {
    pairs
        .iter()
        .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
        .collect()
}

fn loopback(provider: &mut crate::provider::Provider, port: u16) {
    let path = provider.spec.endpoint.path.clone();
    provider.spec.endpoint = crate::transport::Endpoint::new(
        crate::transport::Scheme::Http,
        "127.0.0.1",
        Some(port),
        &path,
    );
}

/// Primary `local` (always) and an optional consent-gated `openai` fallback.
fn translator(primary: u16, fallback: Option<u16>, extra: &[(&str, &str)]) -> Translator {
    let mut pairs = vec![
        ("LLM_PROVIDER", "local"),
        ("LLM_MODEL", "primary-model"),
        ("BT_LOCAL_URL", "http://127.0.0.1:1/v1/chat/completions"),
    ];
    if fallback.is_some() {
        pairs.extend([
            ("LLM_FALLBACK_PROVIDER", "openai"),
            ("LLM_FALLBACK_MODEL", "fallback-model"),
            ("LLM_FALLBACK_API_KEY", "synthetic-fallback-key"),
        ]);
    }
    pairs.extend_from_slice(extra);
    let env = environment(&pairs);
    let mut providers = Providers::parse(&env).unwrap();
    loopback(&mut providers.primary, primary);
    if let (Some(port), Some(provider)) = (fallback, providers.fallback.as_mut()) {
        loopback(provider, port);
    }
    Translator::new(TranslatorSettings::parse(&env).unwrap(), providers)
}

struct Fixture {
    app: axum::Router,
    storage: StorageHandle,
    m3: Arc<M3State>,
    config: Config,
    worker: StorageWorker,
    root: PathBuf,
}

impl Fixture {
    async fn new(translator: Translator, stream_total: Option<Duration>) -> Self {
        Self::with_rate(translator, stream_total, 300).await
    }

    async fn with_rate(
        translator: Translator,
        stream_total: Option<Duration>,
        rate: usize,
    ) -> Self {
        let root = std::env::temp_dir().join(format!("bth-m3-route-{}", Uuid::new_v4()));
        std::fs::DirBuilder::new()
            .mode(0o700)
            .create(&root)
            .unwrap();
        let worker = StorageWorker::start(root.clone(), StoreOptions::default())
            .await
            .unwrap();
        let storage = worker.handle();
        let mut config = Config::parse(&environment(&[("BT_API_TOKEN", TOKEN)])).unwrap();
        config.api_rate = rate;
        let policy = M2Policy {
            store: StoreOptions::default(),
            metadata: MetadataLimits::default(),
            export: ExportLimits::default(),
        };
        let mut state = M3State::new(translator);
        state.stream_total_override = stream_total;
        let m3 = Arc::new(state);
        let app =
            crate::http::router_with_m3(config.clone(), policy, storage.clone(), Some(m3.clone()));
        Self {
            app,
            storage,
            m3,
            config,
            worker,
            root,
        }
    }

    async fn call(&self, method: &str, path: &str, body: Option<Value>) -> (StatusCode, String) {
        let mut builder = Request::builder()
            .method(method)
            .uri(path)
            .header("X-BT-Token", TOKEN);
        if body.is_some() {
            builder = builder.header("Content-Type", "application/json");
        }
        let mut request = builder
            .body(Body::from(body.map(|b| b.to_string()).unwrap_or_default()))
            .unwrap();
        request
            .extensions_mut()
            .insert(ConnectInfo(Peer("127.0.0.1:12345".parse().unwrap())));
        let response = self.app.clone().oneshot(request).await.unwrap();
        let status = response.status();
        let bytes = to_bytes(response.into_body(), 4 << 20).await.unwrap();
        (status, String::from_utf8(bytes.to_vec()).unwrap())
    }

    /// Like `call`, but returns the response without reading its body, so a
    /// test can hold a streaming body unread (a stalled client).
    async fn raw_call(
        &self,
        method: &str,
        path: &str,
        body: Option<Value>,
    ) -> axum::response::Response {
        let mut builder = Request::builder()
            .method(method)
            .uri(path)
            .header("X-BT-Token", TOKEN);
        if body.is_some() {
            builder = builder.header("Content-Type", "application/json");
        }
        let mut request = builder
            .body(Body::from(body.map(|b| b.to_string()).unwrap_or_default()))
            .unwrap();
        request
            .extensions_mut()
            .insert(ConnectInfo(Peer("127.0.0.1:12345".parse().unwrap())));
        self.app.clone().oneshot(request).await.unwrap()
    }

    async fn json(&self, method: &str, path: &str, body: Option<Value>) -> (StatusCode, Value) {
        let (status, text) = self.call(method, path, body).await;
        (status, serde_json::from_str(&text).unwrap_or(Value::Null))
    }

    /// The cached value for `text` under an explicit provider/model identity.
    async fn lookup(
        &self,
        text: &str,
        contract: &Contract,
        context: String,
        provider: &str,
        model: &str,
    ) -> Option<String> {
        let metrics = Arc::new(Metrics::default());
        let tenant = crate::persistence::Subject::token(TOKEN);
        let ctx = Context {
            m3: &self.m3,
            storage: &self.storage,
            metrics: &metrics,
            config: &self.config,
            id: Uuid::nil(),
            tenant: tenant.as_str(),
        };
        let providers = &self.m3.translator.providers;
        let identity = [Some(&providers.primary), providers.fallback.as_ref()]
            .into_iter()
            .flatten()
            .find(|p| p.spec.cache_namespace == provider && p.model == model)
            .map(|p| p.cache_identity())
            .unwrap_or_else(|| provider.to_owned());
        let scope = scope(
            &ctx, "unscoped", "unscoped", contract, context, &identity, model,
        )
        .expect("valid scope");
        let text = text.to_owned();
        self.storage
            .call(move |s| {
                s.get(
                    &text,
                    "English",
                    "Spanish",
                    &scope,
                    false,
                    OffsetDateTime::now_utc(),
                )
            })
            .await
            .unwrap()
    }

    async fn single_lookup(&self, text: &str, provider: &str, model: &str) -> Option<String> {
        let contract = self
            .m3
            .translator
            .single_contract("English", "Spanish", &Vec::new());
        self.lookup(
            text,
            &contract,
            contract.context_hash.clone(),
            provider,
            model,
        )
        .await
    }

    async fn finish(self) {
        drop(self.app);
        self.worker.shutdown().await.unwrap();
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

// ---------------------------------------------------------------------------
// B. Fallback namespace and consent through the routes
// ---------------------------------------------------------------------------

/// test_translation.py "single: cloud fallback blocked without consent",
/// "fb-scope: ..." (fallback model key, not the primary key, hit after the
/// primary recovers for /translate and /translate/batch) and "attribution:
/// fallback provider reported in batch results"; test_provider_budget.py::
/// test_remote_fallback_requires_explicit_consent and
/// test_api_schema.py::test_explicit_cloud_fallback_consent_reaches_translation_boundary.
#[tokio::test]
async fn consent_gates_the_remote_fallback_and_its_result_is_cached_under_its_own_key() {
    let primary_down = Arc::new(AtomicBool::new(true));
    let primary = serve({
        let primary_down = primary_down.clone();
        move |body| {
            let down = primary_down.load(Ordering::SeqCst);
            async move {
                if down {
                    Reply::Drop
                } else {
                    openai(&format!("[local] {}", user_content(&body)))
                }
            }
        }
    })
    .await;
    let fallback =
        serve(|body| async move { openai(&format!("[FB] {}", user_content(&body))) }).await;
    let fixture = Fixture::new(translator(primary.port, Some(fallback.port), &[]), None).await;

    // Without consent: 502, and the remote fallback socket is never used.
    let (status, body) = fixture
        .json("POST", "/translate", Some(json!({"text": "fb_scope_para"})))
        .await;
    assert_eq!(status, StatusCode::BAD_GATEWAY);
    assert_eq!(body["error"], "provider_unavailable");
    assert!(fallback.requests().is_empty());
    let (_, body) = fixture
        .json(
            "POST",
            "/translate/batch",
            Some(json!({"paragraphs": ["fb_scope_para"]})),
        )
        .await;
    assert_eq!(
        body["translations"][0],
        "[TRANSLATION ERROR: provider_unavailable]"
    );
    assert!(
        fallback.requests().is_empty(),
        "batch must not export either"
    );

    // With consent: served by the fallback, attributed to it.
    let (status, body) = fixture
        .json(
            "POST",
            "/translate",
            Some(json!({"text": "fb_scope_para", "allow_cloud_fallback": true})),
        )
        .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["translated"], "[FB] fb_scope_para");
    assert_eq!(body["backend"], "openai");
    assert_eq!(body["cached"], false);
    assert_eq!(fallback.requests().len(), 1);
    assert_eq!(fallback.requests()[0]["model"], "fallback-model");

    // Cached under the fallback's key and not under the primary's.
    assert_eq!(
        fixture
            .single_lookup("fb_scope_para", "openai", "fallback-model")
            .await,
        Some("[FB] fb_scope_para".to_owned())
    );
    assert_eq!(
        fixture
            .single_lookup("fb_scope_para", "local", "primary-model")
            .await,
        None
    );

    // The primary recovers: /translate and /translate/batch both hit the
    // fallback-keyed entry without calling any provider again.
    primary_down.store(false, Ordering::SeqCst);
    let (primary_calls, fallback_calls) = (primary.requests().len(), fallback.requests().len());
    let (_, body) = fixture
        .json(
            "POST",
            "/translate",
            Some(json!({"text": "fb_scope_para", "allow_cloud_fallback": true})),
        )
        .await;
    assert_eq!(
        (&body["cached"], &body["translated"]),
        (&json!(true), &json!("[FB] fb_scope_para"))
    );
    let (_, body) = fixture
        .json(
            "POST",
            "/translate/batch",
            Some(json!({"paragraphs": ["fb_scope_para"], "allow_cloud_fallback": true})),
        )
        .await;
    assert_eq!(body["cached_count"], 1);
    assert_eq!(body["translations"][0], "[FB] fb_scope_para");
    assert_eq!(body["backends"][0], "cache");
    assert_eq!(
        (primary.requests().len(), fallback.requests().len()),
        (primary_calls, fallback_calls)
    );

    // Batch attribution: with the primary down again, a fresh paragraph is
    // reported as served by the fallback and cached under its key.
    primary_down.store(true, Ordering::SeqCst);
    let (_, body) = fixture
        .json(
            "POST",
            "/translate/batch",
            Some(json!({"paragraphs": ["attribution_test_para"], "allow_cloud_fallback": true})),
        )
        .await;
    assert_eq!(body["translations"][0], "[FB] attribution_test_para");
    assert_eq!(body["backends"][0], "openai");
    assert_eq!(body["cached"][0], false);
    assert_eq!(body["fresh_count"], 1);
    assert_eq!(
        fixture
            .single_lookup("attribution_test_para", "openai", "fallback-model")
            .await,
        Some("[FB] attribution_test_para".to_owned())
    );
    assert_eq!(
        fixture
            .single_lookup("attribution_test_para", "local", "primary-model")
            .await,
        None
    );
    fixture.finish().await;
}

// ---------------------------------------------------------------------------
// C. Stream deadline
// ---------------------------------------------------------------------------

fn sse_frames(text: &str) -> Vec<(Option<String>, Value)> {
    text.split("\n\n")
        .filter(|frame| !frame.is_empty())
        .map(|frame| {
            let mut event = None;
            let mut data = Value::Null;
            for line in frame.lines() {
                if let Some(name) = line.strip_prefix("event: ") {
                    event = Some(name.to_owned());
                } else if let Some(payload) = line.strip_prefix("data: ") {
                    data = serde_json::from_str(payload).unwrap();
                }
            }
            (event, data)
        })
        .collect()
}

fn assert_deadline_frame(frames: &[(Option<String>, Value)]) {
    let (event, data) = frames.last().expect("a terminal frame");
    assert_eq!(event.as_deref(), Some("error"));
    let mut keys: Vec<&str> = data
        .as_object()
        .unwrap()
        .keys()
        .map(String::as_str)
        .collect();
    keys.sort_unstable();
    assert_eq!(keys, ["error", "error_code", "request_id"]);
    assert_eq!(data["error"], "stream_deadline_exceeded");
    assert_eq!(data["error_code"], "stream_deadline_exceeded");
    assert!(Uuid::parse_str(data["request_id"].as_str().unwrap()).is_ok());
    assert!(
        frames
            .iter()
            .all(|(event, _)| event.as_deref() != Some("done")),
        "no done frame"
    );
}

/// test_stream_endpoint.py::test_stream_enforces_total_deadline_before_any_event
/// and test_error_privacy.py::test_stream_deadline_frame_exposes_only_the_stable_public_contract:
/// the allowance is spent before the first delta, so no delta is emitted,
/// the frame is exactly {error, error_code, request_id}, and nothing is cached.
/// (The allowance is shortened through `M3State::stream_total_override`; the
/// production value is `request_deadline + 60 s`.)
#[tokio::test]
async fn total_stream_deadline_before_any_event_emits_only_the_error_frame() {
    let provider = serve(|_| async {
        let mut body = sse_head();
        body.extend(sse_event("Uno"));
        body.extend(sse_event("Dos"));
        body.extend(sse_finish());
        Reply::Steps(vec![(Duration::ZERO, body)])
    })
    .await;
    let fixture = Fixture::new(translator(provider.port, None, &[]), Some(Duration::ZERO)).await;
    let (status, text) = fixture
        .call(
            "POST",
            "/translate/stream",
            Some(
                json!({"text": "Hello world", "source_lang": "English", "target_lang": "Spanish"}),
            ),
        )
        .await;
    assert_eq!(status, StatusCode::OK);
    let frames = sse_frames(&text);
    assert_eq!(frames.len(), 1, "{text}");
    assert_deadline_frame(&frames);
    assert!(!text.contains("Uno"));
    assert_eq!(
        fixture
            .single_lookup("Hello world", "local", "primary-model")
            .await,
        None
    );
    let (_, metrics) = fixture.json("GET", "/metrics", None).await;
    assert_eq!(metrics["outcomes"]["translation_failed"], 1);
    fixture.finish().await;
}

/// test_stream_endpoint.py::test_stream_stops_emitting_once_the_deadline_passes_mid_stream:
/// the first delta (inside the allowance) is delivered, the second arrives
/// after it and is not; the stream ends with the exact deadline frame.
#[tokio::test]
async fn total_stream_deadline_mid_stream_stops_emitting_and_caches_nothing() {
    let provider = serve(|_| async {
        let mut first = sse_head();
        first.extend(sse_event("Uno"));
        let mut rest = sse_event("Dos");
        rest.extend(sse_finish());
        Reply::Steps(vec![
            (Duration::ZERO, first),
            (Duration::from_millis(700), rest),
        ])
    })
    .await;
    let fixture = Fixture::new(
        translator(provider.port, None, &[]),
        Some(Duration::from_millis(350)),
    )
    .await;
    let (status, text) = fixture
        .call(
            "POST",
            "/translate/stream",
            Some(
                json!({"text": "Hello world", "source_lang": "English", "target_lang": "Spanish"}),
            ),
        )
        .await;
    assert_eq!(status, StatusCode::OK);
    let frames = sse_frames(&text);
    assert_eq!(frames.len(), 2, "{text}");
    assert_eq!(frames[0], (None, json!({"delta": "Uno", "cached": false})));
    assert_deadline_frame(&frames);
    assert!(!text.contains("Dos"));
    assert_eq!(
        fixture
            .single_lookup("Hello world", "local", "primary-model")
            .await,
        None
    );
    fixture.finish().await;
}

fn direct_sink(start: Instant, total: Duration, cap: usize) -> (StreamSink, mpsc::Receiver<Bytes>) {
    let (tx, rx) = mpsc::channel(8);
    (
        StreamSink {
            tx,
            start,
            total,
            cap,
            bytes: 0,
            full: String::new(),
            backend: "local".into(),
        },
        rx,
    )
}

/// `StreamSink` is the server-side clock and byte cap of the stream route
/// (server.py:1942-1958): the deadline is checked before every delta, the
/// cap on the running UTF-8 byte total, and a refused delta sends nothing.
#[tokio::test]
async fn stream_sink_enforces_the_deadline_and_byte_cap_before_sending() {
    let (mut sink, mut rx) = direct_sink(
        Instant::now() - Duration::from_secs(1),
        Duration::ZERO,
        1024,
    );
    assert_eq!(
        sink.deliver("Uno".into(), "local").await,
        Err(SinkStop::Deadline)
    );
    assert!(rx.try_recv().is_err());
    assert!(sink.full.is_empty());

    let (mut sink, mut rx) = direct_sink(Instant::now(), Duration::from_millis(120), 1024);
    assert_eq!(sink.deliver("Uno".into(), "local").await, Ok(()));
    tokio::time::sleep(Duration::from_millis(200)).await;
    assert_eq!(
        sink.deliver("Dos".into(), "local").await,
        Err(SinkStop::Deadline)
    );
    assert_eq!(sink.full, "Uno");
    assert!(rx.try_recv().is_ok());
    assert!(rx.try_recv().is_err(), "the late delta was not sent");

    // 4-byte cap: "Hola" fits exactly, a multi-byte character counts in bytes.
    let (mut sink, mut rx) = direct_sink(Instant::now(), Duration::from_secs(60), 4);
    assert_eq!(sink.deliver("Hola".into(), "local").await, Ok(()));
    assert_eq!(
        sink.deliver("é".into(), "local").await,
        Err(SinkStop::TooLarge)
    );
    assert!(rx.try_recv().is_ok());
    assert!(rx.try_recv().is_err());
}

// ---------------------------------------------------------------------------
// D. Batch recovery through the route
// ---------------------------------------------------------------------------

/// test_context_cache.py::test_mid_recovery_budget_exhaustion_writes_no_partial_cache
/// and test_provider_budget.py::test_segment_recovery_stops_before_call_over_budget
/// at the HTTP boundary: the attempt cap ends paragraph recovery after one
/// recovered paragraph; the request is a 503 `attempts` (not a partial 200),
/// nothing is cached, and the recovery counters up to the failure are flushed
/// into the metrics together with the budget reason.
#[tokio::test]
async fn attempt_budget_exhaustion_mid_recovery_is_503_with_no_cache_and_flushed_metrics() {
    let provider = serve(|body| async move {
        if is_batch(&body) {
            openai("not-json")
        } else {
            openai(&format!("translated:{}", user_content(&body)))
        }
    })
    .await;
    let fixture = Fixture::new(
        translator(
            provider.port,
            None,
            &[("BT_BATCH_SIZE", "3"), ("BT_REQUEST_MAX_ATTEMPTS", "3")],
        ),
        None,
    )
    .await;
    let (status, body) = fixture
        .json(
            "POST",
            "/translate/batch",
            Some(json!({"paragraphs": ["one", "two", "three"]})),
        )
        .await;
    assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(body["error"], "work_budget_exhausted");
    assert_eq!(body["reason"], "attempts");
    assert!(body.get("translations").is_none());
    let calls: Vec<String> = provider
        .requests()
        .iter()
        .map(|b| {
            if is_batch(b) {
                "batch".to_owned()
            } else {
                format!("single:{}", user_content(b))
            }
        })
        .collect();
    assert_eq!(calls, ["batch", "batch", "single:one"]);

    // No partial cache: neither the recovered paragraph nor any group row.
    let texts: Vec<String> = ["one", "two", "three"].map(str::to_owned).to_vec();
    let single = fixture
        .m3
        .translator
        .single_contract("English", "Spanish", &Vec::new());
    let group =
        fixture
            .m3
            .translator
            .batch_contract(&texts, &[0, 1, 2], "English", "Spanish", &Vec::new());
    for (ordinal, text) in texts.iter().enumerate() {
        assert_eq!(
            fixture
                .lookup(
                    text,
                    &single,
                    single.context_hash.clone(),
                    "local",
                    "primary-model"
                )
                .await,
            None,
            "{text}"
        );
        assert_eq!(
            fixture
                .lookup(
                    text,
                    &group,
                    group.segment_context(ordinal),
                    "local",
                    "primary-model"
                )
                .await,
            None,
            "{text}"
        );
    }

    let (_, metrics) = fixture.json("GET", "/metrics", None).await;
    assert_eq!(
        metrics["segment_recovery"],
        json!({
            "envelope_retry_groups": 1,
            "envelope_retry_recovered_groups": 0,
            "paragraph_fallback_groups": 1,
            "paragraph_fallback_recovered_segments": 1,
            "paragraph_fallback_failed_segments": 0,
        })
    );
    assert_eq!(metrics["work_budget_reasons"]["attempts"], 1);
    assert_eq!(metrics["errors"], 1);
    fixture.finish().await;
}

/// test_observability.py::test_cache_lookup_failure_fails_open_to_provider:
/// a failing cache read never fails the request; the provider still serves.
#[tokio::test]
async fn cache_lookup_failure_fails_open_to_the_provider() {
    let server = serve(|_| async { openai("traducido") }).await;
    let fixture = Fixture::new(translator(server.port, None, &[]), None).await;
    // Warm the store, then make every cache read fail (missing table).
    let (status, _) = fixture
        .json(
            "POST",
            "/translate",
            Some(json!({"text": "Warm", "source_lang": "English", "target_lang": "Spanish"})),
        )
        .await;
    assert_eq!(status, StatusCode::OK);
    {
        let conn = rusqlite::Connection::open(fixture.root.join("translations.db")).unwrap();
        conn.busy_timeout(Duration::from_secs(5)).unwrap();
        conn.execute_batch("ALTER TABLE translations_v2 RENAME TO broken_v2")
            .unwrap();
    }
    let (status, body) = fixture
        .json(
            "POST",
            "/translate",
            Some(json!({"text": "Warm", "source_lang": "English", "target_lang": "Spanish"})),
        )
        .await;
    // A working cache would answer this repeat with cached:true and no call.
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["translated"], "traducido");
    assert_eq!(body["cached"], false);
    assert_eq!(server.requests().len(), 2);
    fixture.finish().await;
}

/// D7: the frozen reference-m3 scenarios pin a failed batch segment's
/// backend to `"unknown"` (scenarios `remote-fallback-requires-consent`,
/// `batch-envelope-retry-and-paragraph-recovery` and
/// `batch-token-budget-and-provider-failure` all assert
/// `backends: ["unknown", ...]` alongside `[TRANSLATION ERROR: ...]` and a
/// non-null error code). The `""` backends in
/// `batch-groups-cache-and-partial-hits` are the empty paragraph, not a
/// failure. The runtime must therefore keep reporting `"unknown"` here.
#[tokio::test]
async fn failed_batch_segment_reports_unknown_backend() {
    let provider = serve(|_| async { Reply::Drop }).await;
    let fixture = Fixture::new(translator(provider.port, None, &[]), None).await;
    let (status, body) = fixture
        .json(
            "POST",
            "/translate/batch",
            Some(json!({"paragraphs": ["doomed batch paragraph"]})),
        )
        .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        body["translations"][0],
        "[TRANSLATION ERROR: provider_unavailable]"
    );
    assert_eq!(body["backends"][0], "unknown");
    assert_eq!(body["error_codes"][0], "provider_unavailable");
    assert_eq!(body["cached"][0], false);
    fixture.finish().await;
}

#[tokio::test]
async fn shared_api_contract_checks_admission_and_json_types() {
    let cases: Vec<(String, Value, u16)> =
        serde_json::from_str(include_str!("../../../../tests/api-contract.json")).unwrap();
    let provider = serve(|_| async { Reply::Drop }).await;
    let fixture =
        Fixture::with_rate(translator(provider.port, None, &[]), None, cases.len() - 1).await;
    for (path, mut body, status) in cases {
        if body["text"] == "<oversized>" {
            body["text"] = json!("x".repeat(8001));
        }
        let (actual, reply) = fixture.json("POST", &path, Some(body)).await;
        assert_eq!(actual.as_u16(), status, "{path} {reply}");
        if status >= 400 {
            assert!(reply["error"].is_string());
        }
    }
    assert!(provider.requests().is_empty());
    fixture.finish().await;
}

// ---------------------------------------------------------------------------
// E. Stalled clients and saturated streams (H11)
// ---------------------------------------------------------------------------

/// A sink send to a full channel must fail at the stream deadline instead
/// of blocking the producer (and its upstream permit) forever.
#[tokio::test]
async fn stalled_sink_send_times_out_at_the_stream_deadline() {
    let (tx, mut rx) = mpsc::channel::<Bytes>(1);
    let mut sink = StreamSink {
        tx,
        start: Instant::now(),
        total: Duration::from_millis(200),
        cap: 1024,
        bytes: 0,
        full: String::new(),
        backend: "local".into(),
    };
    sink.deliver("Uno".into(), "local").await.unwrap();
    let started = Instant::now();
    let outcome =
        tokio::time::timeout(Duration::from_secs(2), sink.deliver("Dos".into(), "local")).await;
    assert_eq!(
        outcome,
        Ok(Err(SinkStop::Deadline)),
        "the blocked send must end at the deadline, not hang"
    );
    assert!(started.elapsed() < Duration::from_secs(2));
    assert!(rx.try_recv().is_ok(), "the first frame stays buffered");
    assert!(rx.try_recv().is_err(), "the refused delta was not sent");
}

/// H11: a client that holds the SSE body without reading stalls the
/// producer on a full channel. The producer and its single upstream slot
/// must be released at the stream deadline anyway, so a later stream on
/// the same single-slot translator completes while the first body is
/// still held unread.
#[tokio::test]
async fn stalled_stream_client_releases_the_upstream_slot_at_the_deadline() {
    let provider = serve(|_| async {
        let mut body = sse_head();
        for i in 0..10 {
            body.extend(sse_event(&format!("D{i} ")));
        }
        body.extend(sse_finish());
        Reply::Steps(vec![(Duration::ZERO, body)])
    })
    .await;
    let fixture = Fixture::new(
        translator(
            provider.port,
            None,
            &[
                ("BT_MAX_UPSTREAM_INFLIGHT", "1"),
                ("BT_UPSTREAM_QUEUE_TIMEOUT", "5"),
            ],
        ),
        Some(Duration::from_millis(900)),
    )
    .await;
    let first = fixture
        .raw_call(
            "POST",
            "/translate/stream",
            Some(json!({"text": "Hello world"})),
        )
        .await;
    assert_eq!(first.status(), StatusCode::OK);
    // Hold `first` unread: its producer fills the channel and stalls
    // until its 900 ms deadline
    // releases the slot, all while the body stays held.
    tokio::time::sleep(Duration::from_millis(1400)).await;
    let (status, text) = tokio::time::timeout(
        Duration::from_secs(6),
        fixture.call(
            "POST",
            "/translate/stream",
            Some(json!({"text": "Hello world"})),
        ),
    )
    .await
    .expect("the second stream must complete once the stalled deadline releases the slot");
    assert_eq!(status, StatusCode::OK);
    let frames = sse_frames(&text);
    assert_eq!(
        frames.last().map(|(event, _)| event.as_deref()),
        Some(Some("done")),
        "{text}"
    );
    // The held body now drains to its buffered frame and ends: the
    // producer is gone, so nothing more can arrive on it.
    let bytes = tokio::time::timeout(
        Duration::from_secs(2),
        axum::body::to_bytes(first.into_body(), 1 << 20),
    )
    .await
    .expect("the held body must end after the producer deadline");
    let frames = sse_frames(core::str::from_utf8(&bytes.unwrap()).unwrap());
    assert_eq!(frames.len(), 2, "{frames:?}");
    assert_eq!(frames[0], (None, json!({"delta": "D0 ", "cached": false})));
    assert_eq!(frames[1], (None, json!({"delta": "D1 ", "cached": false})));
    fixture.finish().await;
}

/// H11: handler capacity is bounded by the response body. Holding eight
/// SSE bodies unread must not retain all eight handler slots past the
/// stream deadline: `/ping` is served while the bodies are still held.
#[tokio::test]
async fn held_stream_bodies_release_handler_capacity_at_the_deadline() {
    let provider = serve(|_| async {
        let mut body = sse_head();
        body.extend(sse_event("Uno"));
        body.extend(sse_event("Dos"));
        body.extend(sse_event("Tres"));
        body.extend(sse_finish());
        Reply::Steps(vec![(Duration::ZERO, body)])
    })
    .await;
    let fixture = Fixture::new(
        translator(provider.port, None, &[]),
        Some(Duration::from_millis(300)),
    )
    .await;
    let mut held = Vec::new();
    for _ in 0..8 {
        let response = fixture
            .raw_call(
                "POST",
                "/translate/stream",
                Some(json!({"text": "Hello world"})),
            )
            .await;
        assert_eq!(response.status(), StatusCode::OK);
        held.push(response);
    }
    let (status, _) =
        tokio::time::timeout(Duration::from_secs(5), fixture.json("GET", "/ping", None))
            .await
            .expect("handler slots must be released at the deadline while bodies stay held");
    assert_eq!(status, StatusCode::OK);
    assert_eq!(held.len(), 8, "the bodies were never read or dropped");
    drop(held);
    fixture.finish().await;
}

/// H11 guard: a normally drained stream still completes with deltas and
/// the `done` frame, and caches its result.
#[tokio::test]
async fn normal_sse_stream_completes_with_done_frame() {
    let provider = serve(|_| async {
        let mut body = sse_head();
        body.extend(sse_event("Uno"));
        body.extend(sse_event("Dos"));
        body.extend(sse_finish());
        Reply::Steps(vec![(Duration::ZERO, body)])
    })
    .await;
    let fixture = Fixture::new(translator(provider.port, None, &[]), None).await;
    let (status, text) = fixture
        .call(
            "POST",
            "/translate/stream",
            Some(json!({"text": "Hello world"})),
        )
        .await;
    assert_eq!(status, StatusCode::OK);
    let frames = sse_frames(&text);
    assert_eq!(frames.len(), 3, "{text}");
    assert_eq!(frames[0], (None, json!({"delta": "Uno", "cached": false})));
    assert_eq!(frames[1], (None, json!({"delta": "Dos", "cached": false})));
    let (event, data) = &frames[2];
    assert_eq!(event.as_deref(), Some("done"));
    assert_eq!(data["translated"], "UnoDos");
    assert_eq!(data["backend"], "local");
    assert_eq!(
        fixture
            .single_lookup("Hello world", "local", "primary-model")
            .await,
        Some("UnoDos".to_owned())
    );
    fixture.finish().await;
}

/// H11: a provider that stalls mid-stream (headers and one delta sent,
/// then silence) ends the stream at the one absolute budget deadline
/// for provider reads, with the budget error frame and no cache write.
#[tokio::test]
async fn stalled_provider_mid_stream_ends_at_the_budget_deadline() {
    let provider = serve(|_| async {
        let mut first = sse_head();
        first.extend(sse_event("Uno"));
        Reply::Steps(vec![
            (Duration::ZERO, first),
            (Duration::from_secs(3600), Vec::new()),
        ])
    })
    .await;
    let fixture = Fixture::new(
        translator(
            provider.port,
            None,
            &[("BT_REQUEST_DEADLINE_SECONDS", "0.4")],
        ),
        None,
    )
    .await;
    let (status, text) = tokio::time::timeout(
        Duration::from_secs(5),
        fixture.call(
            "POST",
            "/translate/stream",
            Some(json!({"text": "Hello world"})),
        ),
    )
    .await
    .expect("a stalled provider must end the stream at the budget deadline");
    assert_eq!(status, StatusCode::OK);
    let frames = sse_frames(&text);
    assert_eq!(frames.len(), 2, "{text}");
    assert_eq!(frames[0], (None, json!({"delta": "Uno", "cached": false})));
    let (event, data) = &frames[1];
    assert_eq!(event.as_deref(), Some("error"));
    assert_eq!(data["error"], "work_budget_exhausted");
    assert_eq!(data["reason"], "deadline");
    assert_eq!(
        fixture
            .single_lookup("Hello world", "local", "primary-model")
            .await,
        None
    );
    fixture.finish().await;
}

#[tokio::test]
async fn stream_limit_interrupts_silent_provider_before_request_budget() {
    let provider = serve(|_| async {
        Reply::Steps(vec![
            (Duration::ZERO, sse_head()),
            (Duration::from_secs(30), vec![]),
        ])
    })
    .await;
    let fixture = Fixture::new(
        translator(
            provider.port,
            None,
            &[("BT_REQUEST_DEADLINE_SECONDS", "15")],
        ),
        Some(Duration::from_millis(150)),
    )
    .await;
    let (_, text) = tokio::time::timeout(
        Duration::from_secs(2),
        fixture.call(
            "POST",
            "/translate/stream",
            Some(json!({"text":"Hello world"})),
        ),
    )
    .await
    .expect("a pending read must respect the shorter stream limit");
    assert_deadline_frame(&sse_frames(&text));
    assert_eq!(
        fixture
            .single_lookup("Hello world", "local", "primary-model")
            .await,
        None
    );
    fixture.finish().await;
}

#[tokio::test]
async fn dropping_a_body_releases_the_single_provider_slot_before_deadline() {
    let provider = serve(|body| async move {
        if body.to_string().contains("Waiting") {
            return Reply::Steps(vec![
                (Duration::ZERO, sse_head()),
                (Duration::from_secs(30), vec![]),
            ]);
        }
        let mut reply = sse_head();
        reply.extend(sse_event("Done"));
        reply.extend(sse_finish());
        Reply::Steps(vec![(Duration::ZERO, reply)])
    })
    .await;
    let fixture = Fixture::new(
        translator(
            provider.port,
            None,
            &[
                ("BT_REQUEST_DEADLINE_SECONDS", "15"),
                ("BT_MAX_UPSTREAM_INFLIGHT", "1"),
                ("BT_UPSTREAM_QUEUE_TIMEOUT", "5"),
            ],
        ),
        None,
    )
    .await;
    let held = fixture
        .raw_call("POST", "/translate/stream", Some(json!({"text":"Waiting"})))
        .await;
    tokio::time::timeout(Duration::from_secs(2), async {
        while provider.requests().is_empty() {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    drop(held);
    let (_, text) = tokio::time::timeout(
        Duration::from_secs(2),
        fixture.call(
            "POST",
            "/translate/stream",
            Some(json!({"text":"Hello world"})),
        ),
    )
    .await
    .expect("disconnect must abort a pending provider read");
    let frames = sse_frames(&text);
    assert_eq!(frames.last().unwrap().0.as_deref(), Some("done"));
    assert_eq!(provider.requests().len(), 2);
    fixture.finish().await;
}

async fn hold_storage(storage: StorageHandle) -> std::sync::mpsc::Sender<()> {
    let (release, wait) = std::sync::mpsc::channel();
    let (ready, started) = tokio::sync::oneshot::channel();
    tokio::spawn(async move {
        storage
            .call(move |_| {
                let _ = ready.send(());
                let _ = wait.recv_timeout(Duration::from_secs(8));
                Ok(())
            })
            .await
            .unwrap();
    });
    started.await.unwrap();
    release
}

#[tokio::test]
async fn stream_storage_lookup_obeys_the_deadline() {
    let provider = serve(|_| async { Reply::Drop }).await;
    let fixture = Fixture::new(
        translator(provider.port, None, &[]),
        Some(Duration::from_millis(250)),
    )
    .await;
    let hold = hold_storage(fixture.storage.clone()).await;
    let response = tokio::time::timeout(
        Duration::from_secs(2),
        fixture.call(
            "POST",
            "/translate/stream",
            Some(json!({"text":"Hello world"})),
        ),
    )
    .await;
    drop(hold);
    assert_deadline_frame(&sse_frames(&response.expect("lookup held stream open").1));
    assert!(provider.requests().is_empty());
    fixture.finish().await;
}

#[tokio::test]
async fn stream_storage_write_cannot_hold_eof_and_accepted_writes_still_finish() {
    let arrived = Arc::new(tokio::sync::Notify::new());
    let resume = Arc::new(tokio::sync::Notify::new());
    let provider = serve({
        let (arrived, resume) = (arrived.clone(), resume.clone());
        move |_| {
            let (arrived, resume) = (arrived.clone(), resume.clone());
            async move {
                arrived.notify_one();
                resume.notified().await;
                let mut body = sse_head();
                body.extend(sse_event("Uno"));
                body.extend(sse_finish());
                Reply::Steps(vec![(Duration::ZERO, body)])
            }
        }
    })
    .await;
    let fixture = Fixture::new(
        translator(provider.port, None, &[]),
        Some(Duration::from_millis(500)),
    )
    .await;
    let response = fixture
        .raw_call(
            "POST",
            "/translate/stream",
            Some(json!({"text":"Hello world"})),
        )
        .await;
    tokio::time::timeout(Duration::from_secs(2), arrived.notified())
        .await
        .unwrap();
    let hold = hold_storage(fixture.storage.clone()).await;
    resume.notify_one();
    let bytes =
        tokio::time::timeout(Duration::from_secs(2), to_bytes(response.into_body(), 4096)).await;
    drop(hold);
    let text = String::from_utf8(bytes.expect("write held stream open").unwrap().to_vec()).unwrap();
    let frames = sse_frames(&text);
    assert_eq!(frames[0].1["delta"], "Uno");
    assert_eq!(frames[1].1["translated"], "Uno");
    assert_eq!(
        fixture
            .single_lookup("Hello world", "local", "primary-model")
            .await
            .as_deref(),
        Some("Uno")
    );
    fixture.finish().await;
}
