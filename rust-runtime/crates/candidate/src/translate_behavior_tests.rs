//! M3 ledger gap rows for translator-level behaviour (consent and fallback
//! namespaces, deadline and slot handling, stream cancellation, batch
//! recovery). Every test names the reference test whose assertions it
//! reproduces. Loopback sockets and synthetic credentials only.
use super::*;
use crate::config::Environment;
use serde_json::Value;
use std::{future::Future, sync::atomic::AtomicUsize};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
    task::JoinHandle,
};

// ---------------------------------------------------------------------------
// Loopback provider server
// ---------------------------------------------------------------------------

enum Reply {
    /// Complete JSON response.
    Json(u16, String),
    /// Read the request, then close without answering (a transport failure).
    Drop,
    /// Raw bytes written after the given delays; the socket then closes.
    Steps(Vec<(Duration, Vec<u8>)>),
}

struct Server {
    port: u16,
    log: Arc<Mutex<Vec<String>>>,
    task: JoinHandle<()>,
}
impl Drop for Server {
    fn drop(&mut self) {
        self.task.abort();
    }
}
impl Server {
    fn requests(&self) -> Vec<String> {
        self.log.lock().unwrap().clone()
    }
    fn bodies(&self) -> Vec<Value> {
        self.requests().iter().map(|r| body_of(r)).collect()
    }
}

fn body_of(request: &str) -> Value {
    let start = request.find("\r\n\r\n").map_or(0, |i| i + 4);
    serde_json::from_str(&request[start..]).unwrap_or(Value::Null)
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

/// Serve every connection until dropped; `handler` receives the request body.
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
                    let body = body_of(&request);
                    log.lock().unwrap().push(request);
                    match handler(body).await {
                        Reply::Json(status, body) => {
                            let reply = format!(
                                "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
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
        200,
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
        .is_some_and(|system| system.contains(SEGMENT_PROTOCOL))
}

/// The answer a healthy provider gives to a segment envelope.
fn echo_envelope(body: &Value) -> Reply {
    let envelope: Value = serde_json::from_str(&user_content(body)).unwrap();
    let translations: Vec<Value> = envelope["segments"]
        .as_array()
        .unwrap()
        .iter()
        .map(|s| {
            json!({"id": s["id"], "text": format!("translated:{}", s["text"].as_str().unwrap())})
        })
        .collect();
    openai(&json!({"protocol": SEGMENT_PROTOCOL, "translations": translations}).to_string())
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

async fn closed_port() -> u16 {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    listener.local_addr().unwrap().port()
}

// ---------------------------------------------------------------------------
// Translator builders
// ---------------------------------------------------------------------------

fn environment(pairs: &[(&str, &str)]) -> Environment {
    pairs
        .iter()
        .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
        .collect()
}

fn loopback(provider: &mut Provider, port: u16) {
    let path = provider.spec.endpoint.path.clone();
    provider.spec.endpoint =
        transport::Endpoint::new(transport::Scheme::Http, "127.0.0.1", Some(port), &path);
}

/// Primary `local`, no fallback.
fn local_translator(primary: u16, extra: &[(&str, &str)]) -> Translator {
    let mut pairs = vec![
        ("LLM_PROVIDER", "local"),
        ("LLM_MODEL", "primary-model"),
        ("BT_LOCAL_URL", "http://127.0.0.1:1/v1/chat/completions"),
    ];
    pairs.extend_from_slice(extra);
    let env = environment(&pairs);
    let mut providers = Providers::parse(&env).unwrap();
    loopback(&mut providers.primary, primary);
    Translator::new(TranslatorSettings::parse(&env).unwrap(), providers)
}

/// Primary `local` plus a consent-gated `openai` fallback with its own
/// namespace (`openai`) and model, both redirected to loopback.
fn remote_fallback_translator(primary: u16, fallback: u16, extra: &[(&str, &str)]) -> Translator {
    let mut pairs = vec![
        ("LLM_PROVIDER", "local"),
        ("LLM_MODEL", "primary-model"),
        ("BT_LOCAL_URL", "http://127.0.0.1:1/v1/chat/completions"),
        ("LLM_FALLBACK_PROVIDER", "openai"),
        ("LLM_FALLBACK_MODEL", "fallback-model"),
        ("LLM_FALLBACK_API_KEY", "synthetic-fallback-key"),
    ];
    pairs.extend_from_slice(extra);
    let env = environment(&pairs);
    let mut providers = Providers::parse(&env).unwrap();
    loopback(&mut providers.primary, primary);
    loopback(providers.fallback.as_mut().unwrap(), fallback);
    Translator::new(TranslatorSettings::parse(&env).unwrap(), providers)
}

async fn assert_never_accepted(server: &Server) {
    tokio::time::sleep(Duration::from_millis(150)).await;
    assert!(server.requests().is_empty(), "{:?}", server.requests());
}

fn recovery_probe(tracker: &RecoveryTracker) -> Arc<Mutex<[u64; 5]>> {
    let totals = Arc::new(Mutex::new([0u64; 5]));
    let sink = totals.clone();
    tracker.attach_and_flush(Arc::new(move |increments| {
        let mut totals = sink.lock().unwrap();
        for (total, add) in totals.iter_mut().zip(increments) {
            *total += add;
        }
    }));
    totals
}

// ---------------------------------------------------------------------------
// B. Fallback namespace and consent
// ---------------------------------------------------------------------------

/// test_provider_budget.py::test_remote_fallback_requires_explicit_consent
/// and test_translation.py "single: cloud fallback blocked without consent" /
/// "fb-scope: fallback served the fresh translation" (provider and cache
/// namespace halves).
#[tokio::test]
async fn remote_fallback_needs_consent_and_reports_its_own_namespace() {
    // Without consent the paid fallback socket is never opened.
    let fallback = serve(|_| async { openai("traducido") }).await;
    let translator = remote_fallback_translator(closed_port().await, fallback.port, &[]);
    let budget = translator.budget();
    let result = translator
        .complete("private book text", "system", 1, 64, &budget, false)
        .await;
    assert!(matches!(
        result,
        Err(TranslateError::Provider {
            code: "provider_unavailable",
            ..
        })
    ));
    assert_eq!(budget.snapshot().0, 1, "only the primary was attempted");
    assert_never_accepted(&fallback).await;
    let names = |allow| {
        translator
            .providers
            .eligible(allow)
            .iter()
            .map(|p| (p.cache_identity(), p.model.clone()))
            .collect::<Vec<_>>()
    };
    assert_eq!(
        names(false),
        [(
            translator.providers.primary.cache_identity(),
            "primary-model".to_owned()
        )]
    );
    assert_eq!(
        names(true),
        [
            (
                translator.providers.primary.cache_identity(),
                "primary-model".to_owned()
            ),
            (
                translator
                    .providers
                    .fallback
                    .as_ref()
                    .unwrap()
                    .cache_identity(),
                "fallback-model".to_owned()
            )
        ]
    );

    // With consent the fallback answers, under its namespace and model.
    let fallback = serve(|_| async { openai("traducido") }).await;
    let translator = remote_fallback_translator(closed_port().await, fallback.port, &[]);
    let budget = translator.budget();
    let (text, namespace) = translator
        .complete("private book text", "system", 1, 64, &budget, true)
        .await
        .unwrap();
    assert_eq!(text, "traducido");
    assert_eq!(translator.providers.public_name(&namespace), "openai");
    assert_eq!(budget.snapshot().0, 2);
    assert_eq!(translator.providers.model_for("openai"), "fallback-model");
    assert_eq!(translator.providers.model_for("local"), "primary-model");
    let request = fallback.requests().remove(0).to_ascii_lowercase();
    assert!(request.contains("\r\nauthorization: bearer synthetic-fallback-key\r\n"));
    assert_eq!(fallback.bodies()[0]["model"], "fallback-model");
}

/// test_translation.py "attribution: fallback provider reported in batch
/// results" at the translator boundary: the item names the provider that
/// actually served it, and it is cacheable under that provider.
#[tokio::test]
async fn batch_items_are_attributed_to_the_serving_fallback() {
    let fallback =
        serve(|body| async move { openai(&format!("[FB] {}", user_content(&body))) }).await;
    let translator = Arc::new(remote_fallback_translator(
        closed_port().await,
        fallback.port,
        &[],
    ));
    let texts = Arc::new(vec!["attribution_test_para".to_owned()]);
    let tracker = Arc::new(RecoveryTracker::default());
    let results = translator
        .translate_batch(
            texts.clone(),
            translator.groups(&texts),
            Arc::from("English"),
            Arc::from("Spanish"),
            &translator.budget(),
            true,
            tracker,
            Arc::new(Vec::new()),
        )
        .await
        .unwrap();
    assert_eq!(results.len(), 1);
    assert_eq!(results[0].text, "[FB] attribution_test_para");
    assert_eq!(
        translator.providers.public_name(&results[0].provider),
        "openai"
    );
    assert_eq!(
        translator.providers.model_for(&results[0].provider),
        "fallback-model"
    );
    assert!(results[0].cacheable);
}

/// Primary and fallback on the SAME provider (`openai`) with distinct
/// models: the namespace alone cannot name the serving model (A2 H01).
fn same_provider_translator(primary: u16, fallback: u16, extra: &[(&str, &str)]) -> Translator {
    let mut pairs = vec![
        ("LLM_PROVIDER", "openai"),
        ("LLM_MODEL", "model-a"),
        ("LLM_API_KEY", "synthetic-primary-key"),
        ("LLM_FALLBACK_PROVIDER", "openai"),
        ("LLM_FALLBACK_MODEL", "model-b"),
        ("LLM_FALLBACK_API_KEY", "synthetic-fallback-key"),
    ];
    pairs.extend_from_slice(extra);
    let env = environment(&pairs);
    let mut providers = Providers::parse(&env).unwrap();
    loopback(&mut providers.primary, primary);
    loopback(providers.fallback.as_mut().unwrap(), fallback);
    Translator::new(TranslatorSettings::parse(&env).unwrap(), providers)
}

#[tokio::test]
async fn same_provider_fallback_model_is_exact_on_complete() {
    let fallback = serve(|_| async { openai("[model-b] texto") }).await;
    let translator = same_provider_translator(closed_port().await, fallback.port, &[]);
    let eligible = translator.providers.eligible(true);
    assert_eq!(eligible.len(), 2);
    assert_eq!(eligible[0].spec.cache_namespace, "openai");
    assert_eq!(eligible[1].spec.cache_namespace, "openai");
    assert_eq!(eligible[0].model, "model-a");
    assert_eq!(eligible[1].model, "model-b");

    let (text, provider) = translator
        .complete(
            "private book text",
            "system",
            1,
            64,
            &translator.budget(),
            true,
        )
        .await
        .unwrap();
    assert_eq!(text, "[model-b] texto");
    assert_eq!(translator.providers.model_for(&provider), "model-b");
    assert_eq!(fallback.bodies()[0]["model"], "model-b");
}

#[tokio::test]
async fn same_provider_fallback_model_is_exact_on_batch() {
    let fallback =
        serve(|body| async move { openai(&format!("[FB] {}", user_content(&body))) }).await;
    let translator = Arc::new(same_provider_translator(
        closed_port().await,
        fallback.port,
        &[],
    ));
    let texts = Arc::new(vec!["attribution_test_para".to_owned()]);
    let results = translator
        .translate_batch(
            texts.clone(),
            translator.groups(&texts),
            Arc::from("English"),
            Arc::from("Spanish"),
            &translator.budget(),
            true,
            Arc::new(RecoveryTracker::default()),
            Arc::new(Vec::new()),
        )
        .await
        .unwrap();
    assert_eq!(results[0].text, "[FB] attribution_test_para");
    assert!(results[0].cacheable);
    assert_eq!(
        translator.providers.model_for(&results[0].provider),
        "model-b"
    );
}

#[tokio::test]
async fn same_provider_fallback_model_is_exact_on_stream() {
    let fallback = serve(|_| async {
        let mut body = sse_head();
        body.extend(sse_event("[model-b] stream text"));
        body.extend(sse_finish());
        Reply::Steps(vec![(Duration::ZERO, body)])
    })
    .await;
    let translator = same_provider_translator(closed_port().await, fallback.port, &[]);
    let mut sink = Collect(Vec::new());
    translator
        .translate_stream(
            "stream book text",
            "English",
            "Spanish",
            &translator.budget(),
            true,
            &Vec::new(),
            &mut sink,
        )
        .await
        .unwrap();
    assert_eq!(sink.0.len(), 1);
    assert_eq!(sink.0[0].0, "[model-b] stream text");
    assert_eq!(translator.providers.model_for(&sink.0[0].1), "model-b");
}

/// test_provider_budget.py::test_individual_recovery_preserves_remote_fallback_consent
#[tokio::test]
async fn paragraph_recovery_honours_remote_fallback_consent() {
    async fn run(
        allow: bool,
        attempts: &str,
    ) -> (Vec<BatchItem>, (u64, u64, u64), usize, usize, Vec<String>) {
        let primary = serve(|body| async move {
            if is_batch(&body) {
                openai("not-json")
            } else {
                Reply::Drop
            }
        })
        .await;
        let fallback =
            serve(|body| async move { openai(&format!("cloud:{}", user_content(&body))) }).await;
        let translator = Arc::new(remote_fallback_translator(
            primary.port,
            fallback.port,
            &[
                ("BT_BATCH_SIZE", "2"),
                ("BT_REQUEST_MAX_ATTEMPTS", attempts),
            ],
        ));
        let texts = Arc::new(vec!["one".to_owned(), "two".to_owned()]);
        let budget = translator.budget();
        let results = translator
            .translate_batch(
                texts.clone(),
                vec![vec![0, 1]],
                Arc::from("English"),
                Arc::from("Spanish"),
                &budget,
                allow,
                Arc::new(RecoveryTracker::default()),
                Arc::new(Vec::new()),
            )
            .await
            .unwrap();
        let (primary_calls, fallback_calls) = (primary.requests().len(), fallback.requests().len());
        let models = results
            .iter()
            .map(|i| translator.providers.model_for(&i.provider).to_owned())
            .collect::<Vec<_>>();
        (
            results,
            budget.snapshot(),
            primary_calls,
            fallback_calls,
            models,
        )
    }

    let (denied, snapshot, primary, fallback, _) = run(false, "4").await;
    assert_eq!(
        denied.iter().map(|i| i.text.as_str()).collect::<Vec<_>>(),
        [
            "[TRANSLATION ERROR: provider_unavailable]",
            "[TRANSLATION ERROR: provider_unavailable]"
        ]
    );
    assert_eq!((primary, fallback), (4, 0));
    assert_eq!(snapshot.0, 4);

    let (allowed, snapshot, primary, fallback, models) = run(true, "6").await;
    assert_eq!(
        allowed
            .iter()
            .map(|i| (i.text.as_str(), i.cacheable))
            .collect::<Vec<_>>(),
        [("cloud:one", false), ("cloud:two", false)]
    );
    assert_eq!(models, ["fallback-model", "fallback-model"]);
    assert_eq!((primary, fallback), (4, 2));
    assert_eq!(snapshot.0, 6);
}

// ---------------------------------------------------------------------------
// A. Transport behaviour seen through the translator
// ---------------------------------------------------------------------------

/// test_provider_budget.py::test_retry_backoff_is_clamped_to_request_deadline:
/// a transient 503 with two retries and a 0.4 s request deadline. The 1 s
/// backoff is cut to the time left, the deadline then wins, and the second
/// attempt is never made.
#[tokio::test]
async fn retry_backoff_sleep_is_clamped_to_the_remaining_deadline() {
    let server = serve(|_| async { Reply::Json(503, "{}".into()) }).await;
    let translator = local_translator(server.port, &[("BT_REQUEST_DEADLINE_SECONDS", "0.4")]);
    let budget = translator.budget();
    let started = Instant::now();
    let result = translator
        .complete("hello", "system", 2, 64, &budget, false)
        .await;
    let elapsed = started.elapsed();
    assert_eq!(
        result,
        Err(TranslateError::Budget(BudgetExceeded("deadline")))
    );
    assert!(
        elapsed >= Duration::from_millis(350) && elapsed < Duration::from_millis(900),
        "{elapsed:?}"
    );
    assert_eq!(server.requests().len(), 1);
    assert_eq!(budget.snapshot().0, 1);
}

/// test_provider_budget.py::test_expired_budget_starts_no_provider_call
#[tokio::test]
async fn expired_budget_starts_no_provider_call() {
    let server = serve(|_| async { openai("never") }).await;
    let translator = local_translator(server.port, &[]);
    let budget = WorkBudget::starting_at(
        BudgetLimits {
            max_attempts: 20,
            max_input_bytes: 1_000_000,
            max_output_tokens: 1_000_000,
            deadline: Duration::from_millis(1),
        },
        Instant::now() - Duration::from_secs(1),
    );
    let result = translator
        .translate_text(
            "hello",
            "English",
            "Spanish",
            2,
            &budget,
            false,
            &Vec::new(),
        )
        .await;
    assert_eq!(
        result,
        Err(TranslateError::Budget(BudgetExceeded("deadline")))
    );
    assert_eq!(budget.snapshot(), (0, 0, 0));
    assert_eq!(translator.calls.snapshot()["attempts"], 0);
    assert_never_accepted(&server).await;
    assert_eq!(translator.upstream.available_permits(), 2);
}

/// test_provider_budget.py::test_deadline_covers_slow_response_headers_and_releases_slot,
/// ::test_deadline_closes_blocked_stream_and_releases_slot and
/// ::test_drip_stream_stops_at_absolute_deadline_and_releases_slot, with
/// `BT_MAX_UPSTREAM_INFLIGHT=1`: after each deadline the single upstream slot
/// is free again and a healthy exchange then succeeds on the same translator.
#[tokio::test]
async fn deadlines_in_headers_and_body_release_the_single_upstream_slot() {
    let head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}";
    let attempt = Arc::new(AtomicUsize::new(0));
    let server = serve({
        let attempt = attempt.clone();
        move |_| {
            let step = attempt.fetch_add(1, Ordering::SeqCst);
            async move {
                match step {
                    // Headers one byte every 20 ms.
                    0 => Reply::Steps(
                        head.iter()
                            .map(|b| (Duration::from_millis(20), vec![*b]))
                            .collect(),
                    ),
                    // 200 headers, one body byte, then a stall.
                    1 => Reply::Steps(vec![
                        (
                            Duration::ZERO,
                            b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{".to_vec(),
                        ),
                        (Duration::from_secs(5), Vec::new()),
                    ]),
                    // A body that drips inside the inactivity timeout.
                    2 => {
                        let mut steps = vec![(
                            Duration::ZERO,
                            b"HTTP/1.1 200 OK\r\nContent-Length: 60\r\n\r\n".to_vec(),
                        )];
                        steps.extend((0..60).map(|_| (Duration::from_millis(30), b"x".to_vec())));
                        Reply::Steps(steps)
                    }
                    _ => openai("hola"),
                }
            }
        }
    })
    .await;
    let translator = local_translator(
        server.port,
        &[
            ("BT_MAX_UPSTREAM_INFLIGHT", "1"),
            ("BT_UPSTREAM_QUEUE_TIMEOUT", "0.5"),
            ("BT_REQUEST_DEADLINE_SECONDS", "0.15"),
        ],
    );
    for case in ["slow headers", "stalled body", "dripped body"] {
        let budget = translator.budget();
        let started = Instant::now();
        let result = translator
            .complete("hello", "system", 1, 64, &budget, false)
            .await;
        assert_eq!(
            result,
            Err(TranslateError::Budget(BudgetExceeded("deadline"))),
            "{case}"
        );
        assert!(started.elapsed() < Duration::from_secs(1), "{case}");
        assert_eq!(translator.upstream.available_permits(), 1, "{case}");
        let slot = translator.acquire_upstream(&translator.budget()).await;
        assert!(slot.is_ok(), "{case}: slot is reusable");
    }
    // A fresh budget on the same translator and the same single slot works.
    let relaxed = WorkBudget::new(BudgetLimits {
        max_attempts: 5,
        max_input_bytes: 1 << 20,
        max_output_tokens: 1 << 20,
        deadline: Duration::from_secs(5),
    });
    let (text, _) = translator
        .complete("hello", "system", 1, 64, &relaxed, false)
        .await
        .unwrap();
    assert_eq!(text, "hola");
    assert_eq!(server.requests().len(), 4);
}

/// test_provider_budget.py::test_streaming_response_is_cut_off_before_json_materialization
/// with a body that has no Content-Length: a chunked 200 whose second chunk
/// crosses the 64 byte cap fails at once (the reference reads two chunks),
/// without waiting for the never-sent remainder, and no fallback exists.
#[tokio::test]
async fn chunked_body_without_content_length_over_the_cap_is_rejected_early() {
    let chunk = |bytes: &[u8]| {
        let mut out = format!("{:x}\r\n", bytes.len()).into_bytes();
        out.extend_from_slice(bytes);
        out.extend_from_slice(b"\r\n");
        out
    };
    let server = serve(move |_| async move {
        Reply::Steps(vec![
            (
                Duration::ZERO,
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n".to_vec(),
            ),
            (
                Duration::ZERO,
                chunk(&[b"{".as_slice(), &[b'x'; 40]].concat()),
            ),
            (Duration::ZERO, chunk(&[b'y'; 40])),
            (Duration::from_secs(10), chunk(&[b'z'; 40])),
        ])
    })
    .await;
    let translator = local_translator(server.port, &[("BT_MAX_UPSTREAM_RESPONSE_BYTES", "64")]);
    let budget = translator.budget();
    let started = Instant::now();
    let result = translator
        .translate_text(
            "hello",
            "English",
            "Spanish",
            1,
            &budget,
            false,
            &Vec::new(),
        )
        .await;
    assert_eq!(
        result,
        Err(TranslateError::Provider {
            code: "provider_unavailable",
            retry_after: None
        })
    );
    assert!(started.elapsed() < Duration::from_secs(3));
    assert_eq!(server.requests().len(), 1);
    assert_eq!(translator.calls.snapshot()["failures"], 1);
}

/// test_provider_configuration.py::test_hung_custom_dns_resolution_has_bounded_thread_capacity
/// (pool-size half) and test_provider_budget.py::test_default_global_upstream_limit_is_not_unbounded.
/// The hung-lookup half needs an injectable resolver and stays open.
#[tokio::test]
async fn resolver_and_upstream_pools_have_the_reference_sizes() {
    let translator = local_translator(1, &[]);
    assert_eq!(translator.custom_dns.available_permits(), 2);
    assert_eq!(translator.settings.max_upstream_inflight, 2);
    assert_eq!(translator.upstream.available_permits(), 2);
}

// ---------------------------------------------------------------------------
// C. Stream
// ---------------------------------------------------------------------------

struct CancelAfterFirst {
    budget: WorkBudget,
    delivered: Vec<(String, String)>,
}
impl DeltaSink for CancelAfterFirst {
    fn deliver<'a>(
        &'a mut self,
        delta: String,
        backend: &'a str,
    ) -> BoxFuture<'a, Result<(), SinkStop>> {
        self.delivered.push((delta, backend.to_owned()));
        self.budget.cancel("deadline");
        Box::pin(async { Ok(()) })
    }
}

struct Collect(Vec<(String, String)>);
impl DeltaSink for Collect {
    fn deliver<'a>(
        &'a mut self,
        delta: String,
        backend: &'a str,
    ) -> BoxFuture<'a, Result<(), SinkStop>> {
        self.0.push((delta, backend.to_owned()));
        Box::pin(async { Ok(()) })
    }
}

fn one_chunk_stream() -> Reply {
    let mut body = sse_head();
    body.extend(sse_event("Hola"));
    body.extend(sse_event(" mundo"));
    body.extend(sse_finish());
    Reply::Steps(vec![(Duration::ZERO, body)])
}

/// test_stream_provider.py::test_deadline_stops_events_buffered_in_one_chunk
/// and ::test_deadline_mid_stream_remains_request_fatal: all events arrive
/// in one chunk, the consumer cancels the budget after the first delta, and
/// the next buffered event is not delivered.
#[tokio::test]
async fn cancelling_the_budget_on_the_first_delivery_stops_buffered_events() {
    let server = serve(|_| async { one_chunk_stream() }).await;
    let translator = local_translator(server.port, &[]);
    let budget = translator.budget();
    let mut sink = CancelAfterFirst {
        budget: budget.clone(),
        delivered: Vec::new(),
    };
    let result = translator
        .translate_stream(
            "Hello world",
            "English",
            "Spanish",
            &budget,
            false,
            &Vec::new(),
            &mut sink,
        )
        .await;
    assert_eq!(
        result,
        Err(TranslateError::Budget(BudgetExceeded("deadline")))
    );
    assert_eq!(sink.delivered.len(), 1);
    assert_eq!(sink.delivered[0].0, "Hola");
    assert_eq!(
        translator.providers.public_name(&sink.delivered[0].1),
        "local"
    );
    assert_eq!(translator.upstream.available_permits(), 2);
    // Control: without the cancellation both deltas are delivered.
    let mut all = Collect(Vec::new());
    translator
        .translate_stream(
            "Hello world",
            "English",
            "Spanish",
            &translator.budget(),
            false,
            &Vec::new(),
            &mut all,
        )
        .await
        .unwrap();
    assert_eq!(
        all.0.iter().map(|(d, _)| d.as_str()).collect::<Vec<_>>(),
        ["Hola", " mundo"]
    );
}

/// test_stream_provider.py::test_deadline_mid_stream_remains_request_fatal
/// against a real stall: one delta is delivered, the provider then goes
/// silent until the request deadline. The deadline (budget) outranks the
/// "provider_stream_interrupted" a plain truncation would give, and the
/// outcome is the same when the budget is cancelled before the truncation.
#[tokio::test]
async fn deadline_after_partial_output_stays_request_fatal() {
    let stalled = serve(|_| async {
        let mut first = sse_head();
        first.extend(sse_event("Hola"));
        Reply::Steps(vec![
            (Duration::ZERO, first),
            (Duration::from_secs(5), Vec::new()),
        ])
    })
    .await;
    let translator = local_translator(stalled.port, &[("BT_REQUEST_DEADLINE_SECONDS", "0.3")]);
    let budget = translator.budget();
    let mut sink = Collect(Vec::new());
    let started = Instant::now();
    let result = translator
        .translate_stream(
            "Hello world",
            "English",
            "Spanish",
            &budget,
            false,
            &Vec::new(),
            &mut sink,
        )
        .await;
    assert_eq!(
        result,
        Err(TranslateError::Budget(BudgetExceeded("deadline")))
    );
    assert_eq!(sink.0.len(), 1);
    assert_eq!(sink.0[0].0, "Hola");
    assert_eq!(translator.providers.public_name(&sink.0[0].1), "local");
    assert!(started.elapsed() < Duration::from_secs(2));
    assert_eq!(translator.upstream.available_permits(), 2);

    // A truncation (the stream ends without a finish) is "interrupted" while
    // the budget is live and request-fatal once the budget is spent.
    let truncated = serve(|_| async {
        let mut first = sse_head();
        first.extend(sse_event("Hola"));
        Reply::Steps(vec![(Duration::ZERO, first)])
    })
    .await;
    let translator = local_translator(truncated.port, &[]);
    let budget = translator.budget();
    let mut sink = Collect(Vec::new());
    let result = translator
        .translate_stream(
            "Hello world",
            "English",
            "Spanish",
            &budget,
            false,
            &Vec::new(),
            &mut sink,
        )
        .await;
    assert_eq!(
        result,
        Err(TranslateError::Provider {
            code: "provider_stream_interrupted",
            retry_after: None
        })
    );
    let budget = translator.budget();
    let mut cancelling = CancelAfterFirst {
        budget: budget.clone(),
        delivered: Vec::new(),
    };
    let result = translator
        .translate_stream(
            "Hello world",
            "English",
            "Spanish",
            &budget,
            false,
            &Vec::new(),
            &mut cancelling,
        )
        .await;
    assert_eq!(
        result,
        Err(TranslateError::Budget(BudgetExceeded("deadline")))
    );
    assert_eq!(cancelling.delivered.len(), 1);
}

/// test_provider_configuration.py::test_custom_dns_private_answer_is_terminal_without_fallback
/// on the stream path (test_stream_provider.py custom-endpoint rows): the
/// private custom endpoint is terminal and the local fallback, which would be
/// eligible without consent, is never contacted.
#[tokio::test]
async fn private_custom_endpoint_is_terminal_on_the_stream_path() {
    let fallback = serve(|_| async { one_chunk_stream() }).await;
    let local = format!("http://127.0.0.1:{}/v1/chat/completions", fallback.port);
    for endpoint in [
        "https://10.0.0.1/v1/chat/completions",
        "https://localhost/v1/chat/completions",
    ] {
        let env = environment(&[
            ("LLM_PROVIDER", "openai-compatible"),
            ("LLM_MODEL", "synthetic-model"),
            ("LLM_CUSTOM_API_KEY", "synthetic-custom-key"),
            ("LLM_CUSTOM_ENDPOINT", endpoint),
            ("LLM_FALLBACK_PROVIDER", "local"),
            ("LLM_FALLBACK_MODEL", "synthetic-fallback"),
            ("BT_LOCAL_URL", &local),
        ]);
        let translator = Translator::new(
            TranslatorSettings::parse(&env).unwrap(),
            Providers::parse(&env).unwrap(),
        );
        let budget = translator.budget();
        let mut sink = Collect(Vec::new());
        let result = translator
            .translate_stream(
                "Hello",
                "English",
                "Spanish",
                &budget,
                false,
                &Vec::new(),
                &mut sink,
            )
            .await;
        assert!(
            matches!(
                result,
                Err(TranslateError::Provider {
                    code: "provider_unavailable",
                    ..
                })
            ),
            "{endpoint}"
        );
        assert!(sink.0.is_empty(), "{endpoint}");
        // Unlike the non-stream path, the stream path records the provider
        // attempt (and, on failure, the failure) before the per-attempt DNS
        // vetting (translator.py:1882-1914 versus _call_provider).
        assert_eq!(budget.snapshot().0, 1, "{endpoint}");
        let calls = translator.calls.snapshot();
        assert_eq!(
            (calls["attempts"].clone(), calls["failures"].clone()),
            (json!(1), json!(1)),
            "{endpoint}"
        );
    }
    assert_never_accepted(&fallback).await;
}

/// test_stream_provider.py::test_non_streaming_provider_needs_only_one_upstream_slot:
/// one slot, a 0.2 s queue timeout, and a whole-completion provider must not
/// need a second slot (a double acquire would end as `queue`).
#[tokio::test]
async fn anthropic_whole_completion_needs_only_one_upstream_slot() {
    let server = serve(|_| async {
        Reply::Json(
            200,
            json!({"stop_reason": "end_turn", "content": [{"type": "text", "text": "La casa es roja."}]})
                .to_string(),
        )
    })
    .await;
    let env = environment(&[
        ("LLM_PROVIDER", "anthropic"),
        ("LLM_MODEL", "claude-test"),
        ("LLM_API_KEY", "synthetic-anthropic-key"),
        ("BT_MAX_UPSTREAM_INFLIGHT", "1"),
        ("BT_UPSTREAM_QUEUE_TIMEOUT", "0.2"),
    ]);
    let mut providers = Providers::parse(&env).unwrap();
    loopback(&mut providers.primary, server.port);
    let translator = Translator::new(TranslatorSettings::parse(&env).unwrap(), providers);
    assert_eq!(translator.upstream.available_permits(), 1);
    let budget = translator.budget();
    let mut sink = Collect(Vec::new());
    tokio::time::timeout(
        Duration::from_secs(5),
        translator.translate_stream(
            "The house is red.",
            "English",
            "Spanish",
            &budget,
            false,
            &Vec::new(),
            &mut sink,
        ),
    )
    .await
    .expect("no deadlock")
    .unwrap();
    let namespace = translator.providers.primary.cache_identity();
    assert_eq!(sink.0, [("La casa es roja.".to_owned(), namespace)]);
    assert_eq!(translator.upstream.available_permits(), 1);
}

// ---------------------------------------------------------------------------
// D. Batch recovery
// ---------------------------------------------------------------------------

async fn translate_batch_of(
    translator: &Arc<Translator>,
    texts: &[&str],
    groups: Vec<Vec<usize>>,
    budget: &WorkBudget,
    tracker: Arc<RecoveryTracker>,
) -> Result<Vec<BatchItem>, BudgetExceeded> {
    translator
        .translate_batch(
            Arc::new(texts.iter().map(|t| (*t).to_owned()).collect()),
            groups,
            Arc::from("English"),
            Arc::from("Spanish"),
            budget,
            false,
            tracker,
            Arc::new(Vec::new()),
        )
        .await
}

/// test_provider_budget.py::test_two_invalid_segments_fall_back_sequentially_within_budget
#[tokio::test]
async fn two_invalid_segments_fall_back_sequentially_within_budget() {
    let server = serve(|body| async move {
        if is_batch(&body) {
            openai("not-json")
        } else {
            openai(&format!("translated:{}", user_content(&body)))
        }
    })
    .await;
    let translator = Arc::new(local_translator(
        server.port,
        &[("BT_BATCH_SIZE", "3"), ("BT_REQUEST_MAX_ATTEMPTS", "5")],
    ));
    let budget = translator.budget();
    let tracker = Arc::new(RecoveryTracker::default());
    let recovery = recovery_probe(&tracker);
    let results = translate_batch_of(
        &translator,
        &["one", "two", "three"],
        vec![vec![0, 1, 2]],
        &budget,
        tracker,
    )
    .await
    .unwrap();
    let identity = translator.providers.primary.cache_identity();
    assert_eq!(
        results
            .iter()
            .map(|i| (i.text.as_str(), i.provider.as_str(), i.cacheable))
            .collect::<Vec<_>>(),
        [
            ("translated:one", identity.as_str(), false),
            ("translated:two", identity.as_str(), false),
            ("translated:three", identity.as_str(), false)
        ]
    );
    let order: Vec<String> = server
        .bodies()
        .iter()
        .map(|b| {
            if is_batch(b) {
                "batch".to_owned()
            } else {
                format!("single:{}", user_content(b))
            }
        })
        .collect();
    assert_eq!(
        order,
        ["batch", "batch", "single:one", "single:two", "single:three"]
    );
    assert_eq!(budget.snapshot().0, 5);
    assert_eq!(*recovery.lock().unwrap(), [1, 0, 1, 3, 0]);
}

/// test_provider_budget.py::test_segment_recovery_stops_before_call_over_budget
/// and test_context_cache.py::test_mid_recovery_budget_exhaustion_writes_no_partial_cache
/// (translator half): the attempt cap ends the request-fatal way during
/// envelope retry / paragraph recovery, and the recovery counters up to that
/// point are published.
#[tokio::test]
async fn attempt_budget_exhaustion_during_recovery_is_request_fatal() {
    for (attempts, expected_calls, recovery) in [
        // max 2: batch, batch, then paragraph recovery is refused.
        ("2", vec!["batch", "batch"], [1u64, 0, 1, 0, 0]),
        // max 3: one recovered paragraph, then the cap.
        ("3", vec!["batch", "batch", "single:one"], [1, 0, 1, 1, 0]),
    ] {
        let server = serve(|body| async move {
            if is_batch(&body) {
                openai("not-json")
            } else {
                openai(&format!("translated:{}", user_content(&body)))
            }
        })
        .await;
        let translator = Arc::new(local_translator(
            server.port,
            &[
                ("BT_BATCH_SIZE", "3"),
                ("BT_REQUEST_MAX_ATTEMPTS", attempts),
            ],
        ));
        let budget = translator.budget();
        let tracker = Arc::new(RecoveryTracker::default());
        let probe = recovery_probe(&tracker);
        let result = translate_batch_of(
            &translator,
            &["one", "two", "three"],
            vec![vec![0, 1, 2]],
            &budget,
            tracker,
        )
        .await;
        assert_eq!(result.err(), Some(BudgetExceeded("attempts")), "{attempts}");
        let calls: Vec<String> = server
            .bodies()
            .iter()
            .map(|b| {
                if is_batch(b) {
                    "batch".to_owned()
                } else {
                    format!("single:{}", user_content(b))
                }
            })
            .collect();
        assert_eq!(calls, expected_calls, "{attempts}");
        assert_eq!(budget.snapshot().0, attempts.parse::<u64>().unwrap());
        assert_eq!(*probe.lock().unwrap(), recovery, "{attempts}");
    }
}

/// test_provider_budget.py::test_malformed_group_recovers_without_cancelling_healthy_sibling
/// (`BT_MAX_CONCURRENT=2`, five attempts). The first calls of both groups are
/// held at a barrier, so the groups provably overlap.
#[tokio::test]
async fn malformed_group_recovers_without_cancelling_a_healthy_sibling() {
    let barrier = Arc::new(tokio::sync::Barrier::new(2));
    let overlapped = Arc::new(AtomicUsize::new(0));
    let bad_batches = Arc::new(AtomicUsize::new(0));
    let server = serve({
        let (barrier, overlapped, bad_batches) =
            (barrier.clone(), overlapped.clone(), bad_batches.clone());
        move |body| {
            let (barrier, overlapped, bad_batches) =
                (barrier.clone(), overlapped.clone(), bad_batches.clone());
            async move {
                if !is_batch(&body) {
                    return openai(&format!("translated:{}", user_content(&body)));
                }
                let envelope: Value = serde_json::from_str(&user_content(&body)).unwrap();
                let first = envelope["segments"][0]["text"].as_str().unwrap().to_owned();
                let wait = if first == "bad-0" {
                    bad_batches.fetch_add(1, Ordering::SeqCst) == 0
                } else {
                    true
                };
                if wait
                    && tokio::time::timeout(Duration::from_secs(2), barrier.wait())
                        .await
                        .is_ok()
                {
                    overlapped.fetch_add(1, Ordering::SeqCst);
                }
                if first == "bad-0" {
                    openai("not-json")
                } else {
                    echo_envelope(&body)
                }
            }
        }
    })
    .await;
    let translator = Arc::new(local_translator(
        server.port,
        &[
            ("BT_BATCH_SIZE", "2"),
            ("BT_MAX_CONCURRENT", "2"),
            ("BT_MAX_UPSTREAM_INFLIGHT", "2"),
            ("BT_REQUEST_MAX_ATTEMPTS", "5"),
        ],
    ));
    let budget = translator.budget();
    let tracker = Arc::new(RecoveryTracker::default());
    let recovery = recovery_probe(&tracker);
    let results = translate_batch_of(
        &translator,
        &["bad-0", "bad-1", "good-0", "good-1"],
        vec![vec![0, 1], vec![2, 3]],
        &budget,
        tracker,
    )
    .await
    .unwrap();
    assert_eq!(
        overlapped.load(Ordering::SeqCst),
        2,
        "both first calls overlapped"
    );
    assert_eq!(
        results
            .iter()
            .map(|i| (i.text.as_str(), i.cacheable))
            .collect::<Vec<_>>(),
        [
            ("translated:bad-0", false),
            ("translated:bad-1", false),
            ("translated:good-0", true),
            ("translated:good-1", true)
        ]
    );
    let mut calls: Vec<String> = server
        .bodies()
        .iter()
        .map(|b| {
            if is_batch(b) {
                let envelope: Value = serde_json::from_str(&user_content(b)).unwrap();
                format!(
                    "batch:{}",
                    envelope["segments"][0]["text"].as_str().unwrap()
                )
            } else {
                format!("single:{}", user_content(b))
            }
        })
        .collect();
    calls.sort();
    assert_eq!(
        calls,
        [
            "batch:bad-0",
            "batch:bad-0",
            "batch:good-0",
            "single:bad-0",
            "single:bad-1"
        ]
    );
    assert_eq!(budget.snapshot().0, 5);
    assert_eq!(*recovery.lock().unwrap(), [1, 0, 1, 2, 0]);
}

// ---------------------------------------------------------------------------
// Ledger re-review closures
// ---------------------------------------------------------------------------

/// test_provider_budget.py::test_default_budget_serves_max_batch_via_consented_healthy_fallback:
/// the default work budget serves the largest browser batch (50 x 8000
/// characters, groups of 5) through a consented fallback while the primary
/// is down, one attempt per group on each provider.
#[tokio::test]
async fn default_budget_serves_max_batch_via_consented_healthy_fallback() {
    let fallback = serve(|body| async move {
        let envelope: Value = serde_json::from_str(&user_content(&body)).unwrap();
        let translations: Vec<Value> = envelope["segments"]
            .as_array()
            .unwrap()
            .iter()
            .map(|s| json!({"id": s["id"], "text": "translated"}))
            .collect();
        openai(&json!({"protocol": SEGMENT_PROTOCOL, "translations": translations}).to_string())
    })
    .await;
    let primary = closed_port().await;
    let translator = Arc::new(remote_fallback_translator(
        primary,
        fallback.port,
        &[("BT_BATCH_SIZE", "5"), ("BT_MAX_CONCURRENT", "2")],
    ));
    let texts: Vec<String> = (0..50)
        .map(|i| format!("{i:02}{}", "🙂".repeat(7998)))
        .collect();
    let groups = translator.groups(&texts);
    assert_eq!(groups.len(), 10);
    let budget = translator.budget();
    let results = translator
        .translate_batch(
            Arc::new(texts),
            groups,
            Arc::from("English"),
            Arc::from("Spanish"),
            &budget,
            true,
            Arc::new(RecoveryTracker::default()),
            Arc::new(Vec::new()),
        )
        .await
        .unwrap();
    assert_eq!(results.len(), 50);
    assert!(results.iter().all(|i| i.text == "translated"
        && translator.providers.public_name(&i.provider) == "openai"
        && translator.providers.model_for(&i.provider) == "fallback-model"));
    assert_eq!(fallback.requests().len(), 10);
    // Ten primary attempts (refused) plus ten fallback attempts.
    assert_eq!(budget.snapshot().0, 20);
    assert_eq!(translator.calls.snapshot()["attempts"], 20);
}

/// test_provider_budget.py::test_invalid_segment_retries_once_with_fresh_ids_and_shared_budget
#[tokio::test]
async fn invalid_segment_retries_once_with_fresh_ids_and_shared_budget() {
    let server = serve(|body| async move {
        // The first grouped call is answered with an invalid envelope.
        static CALLS: AtomicUsize = AtomicUsize::new(0);
        if CALLS.fetch_add(1, Ordering::SeqCst) == 0 {
            openai("not-json")
        } else {
            echo_envelope(&body)
        }
    })
    .await;
    let translator = Arc::new(local_translator(
        server.port,
        &[
            ("BT_BATCH_SIZE", "2"),
            ("BT_CONTEXT_WINDOW", "1"),
            ("BT_REQUEST_MAX_ATTEMPTS", "2"),
        ],
    ));
    let budget = translator.budget();
    let tracker = Arc::new(RecoveryTracker::default());
    let recovery = recovery_probe(&tracker);
    let results = translate_batch_of(
        &translator,
        &["before", "one", "two", "after"],
        vec![vec![1, 2]],
        &budget,
        tracker,
    )
    .await
    .unwrap();
    let identity = translator.providers.primary.cache_identity();
    assert_eq!(
        results[1..3]
            .iter()
            .map(|i| (i.text.as_str(), i.provider.as_str(), i.cacheable))
            .collect::<Vec<_>>(),
        [
            ("translated:one", identity.as_str(), true),
            ("translated:two", identity.as_str(), true)
        ]
    );
    let envelopes: Vec<Value> = server
        .bodies()
        .iter()
        .map(|b| serde_json::from_str(&user_content(b)).unwrap())
        .collect();
    assert_eq!(envelopes.len(), 2);
    let texts = |e: &Value| -> Vec<String> {
        e["segments"]
            .as_array()
            .unwrap()
            .iter()
            .map(|s| s["text"].as_str().unwrap().to_owned())
            .collect()
    };
    let ids = |e: &Value| -> Vec<String> {
        e["segments"]
            .as_array()
            .unwrap()
            .iter()
            .map(|s| s["id"].as_str().unwrap().to_owned())
            .collect()
    };
    assert_eq!(texts(&envelopes[0]), ["one", "two"]);
    assert_eq!(envelopes[0].get("context"), envelopes[1].get("context"));
    assert!(envelopes[0].get("context").is_some());
    let (first, second) = (ids(&envelopes[0]), ids(&envelopes[1]));
    assert!(first.iter().all(|id| !second.contains(id)));
    assert_eq!(budget.snapshot().0, 2);
    assert_eq!(*recovery.lock().unwrap(), [1, 1, 0, 0, 0]);
}

/// test_stream_provider.py::test_literal_think_source_whitespace_only_output_is_a_failed_attempt
/// and test_reasoning_output.py::test_literal_tag_in_the_source_streams_unchanged:
/// with a literal tag in the source the reasoning filter is off, so
/// whitespace-only output still fails and tagged output streams verbatim.
#[tokio::test]
async fn literal_think_source_streams_without_the_reasoning_filter() {
    async fn run(
        source: &str,
        deltas: &'static [&'static str],
    ) -> (Result<(), TranslateError>, Vec<(String, String)>, Value) {
        let server = serve(move |_| async move {
            let mut body = Vec::new();
            for delta in deltas {
                body.extend(sse_event(delta));
            }
            body.extend(sse_finish());
            Reply::Steps(vec![(Duration::ZERO, sse_head()), (Duration::ZERO, body)])
        })
        .await;
        let translator = local_translator(server.port, &[]);
        let budget = translator.budget();
        let mut sink = Collect(Vec::new());
        let result = translator
            .translate_stream(
                source,
                "English",
                "Spanish",
                &budget,
                false,
                &Vec::new(),
                &mut sink,
            )
            .await;
        (result, sink.0, translator.calls.snapshot())
    }
    let (result, delivered, calls) = run("Literal <think> text", &[" ", "\t"]).await;
    assert!(
        matches!(result, Err(TranslateError::Provider { .. })),
        "{result:?}"
    );
    assert!(delivered.is_empty());
    assert_eq!(
        (calls["attempts"].clone(), calls["failures"].clone()),
        (json!(1), json!(1))
    );
    let (result, delivered, _) =
        run("Literal <think> text", &[" ", "<think>literal</think>"]).await;
    assert!(result.is_ok(), "{result:?}");
    assert_eq!(delivered.len(), 1);
    assert_eq!(delivered[0].0, " <think>literal</think>");
    assert!(delivered[0].1.starts_with("local#"), "{delivered:?}");
    let (result, delivered, _) = run(
        "<think>Remember me.</think> She closed the notebook.",
        &["<think>Recuérdame.</think>", " Cerró el cuaderno."],
    )
    .await;
    assert!(result.is_ok(), "{result:?}");
    assert_eq!(
        delivered
            .iter()
            .map(|(d, _)| d.as_str())
            .collect::<String>(),
        "<think>Recuérdame.</think> Cerró el cuaderno."
    );
}

/// test_provider_configuration.py::test_transient_custom_dns_failure_uses_local_fallback:
/// a custom endpoint whose DNS cannot complete (both custom resolver slots
/// busy) is retryable and fallback-eligible, so the local fallback serves.
#[tokio::test]
async fn transient_custom_dns_failure_uses_local_fallback() {
    let fallback = serve(|_| async { openai("desde el respaldo") }).await;
    let env = environment(&[
        ("LLM_PROVIDER", "openai-compatible"),
        ("LLM_MODEL", "primary-model"),
        ("LLM_CUSTOM_API_KEY", "synthetic-custom-key"),
        (
            "LLM_CUSTOM_ENDPOINT",
            "https://provider.example.test/v1/chat/completions",
        ),
        ("LLM_FALLBACK_PROVIDER", "local"),
        ("LLM_FALLBACK_MODEL", "fallback-model"),
        ("BT_LOCAL_URL", "http://127.0.0.1:1/v1/chat/completions"),
    ]);
    let mut providers = Providers::parse(&env).unwrap();
    loopback(providers.fallback.as_mut().unwrap(), fallback.port);
    let translator = Translator::new(TranslatorSettings::parse(&env).unwrap(), providers);
    let _held = translator
        .custom_dns
        .clone()
        .acquire_many_owned(translator.custom_dns.available_permits() as u32)
        .await
        .unwrap();
    let budget = translator.budget();
    let result = translator
        .complete(
            "Synthetic text.",
            "Synthetic system.",
            1,
            64,
            &budget,
            false,
        )
        .await;
    assert!(
        matches!(&result, Ok((text, backend)) if text == "desde el respaldo" && translator.providers.public_name(backend) == "local"),
        "{result:?}"
    );
    assert_eq!(fallback.requests().len(), 1);
}

/// Raw 429 reply, optionally carrying a Retry-After header. Written as raw
/// steps because the JSON reply shape has no header slot.
fn rate_limited(retry_after: Option<&str>) -> Reply {
    let header = retry_after.map_or_else(String::new, |v| format!("Retry-After: {v}\r\n"));
    let body = "{}";
    let raw = format!(
        "HTTP/1.1 429 Too Many Requests\r\n{header}Content-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    );
    Reply::Steps(vec![(Duration::ZERO, raw.into_bytes())])
}

/// test_provider_configuration.py::test_primary_rate_limit_* (W1-C parity):
/// a provider 429 is terminal under consent too — no retry, no fallback —
/// surfaced as provider_rate_limited with the sanitized Retry-After
/// (delta-seconds only, capped at 30).
#[tokio::test]
async fn primary_rate_limit_is_terminal_and_reports_sanitized_retry_after() {
    for (retry_after, expected) in [
        (Some("12"), Some(12)),
        (Some("120"), Some(30)),
        (Some("soon"), None),
        (None, None),
    ] {
        let primary = serve(move |_| async move { rate_limited(retry_after) }).await;
        let fallback = serve(|_| async { openai("traducido") }).await;
        let translator = remote_fallback_translator(primary.port, fallback.port, &[]);
        let budget = translator.budget();
        let result = translator
            .complete("private book text", "system", 3, 64, &budget, true)
            .await;
        assert_eq!(
            result,
            Err(TranslateError::Provider {
                code: "provider_rate_limited",
                retry_after: expected,
            }),
            "Retry-After: {retry_after:?}"
        );
        assert_eq!(primary.requests().len(), 1, "Retry-After: {retry_after:?}");
        assert_eq!(budget.snapshot().0, 1, "Retry-After: {retry_after:?}");
        assert_never_accepted(&fallback).await;
    }
}
