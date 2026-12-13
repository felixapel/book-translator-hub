//! M3 translation, policy, deep-health, stats and metrics routes over the
//! isolated M2 storage (reference `server.py` route handlers).
use crate::{
    budget::BudgetExceeded,
    config::Config,
    http::json_error,
    metrics::Metrics,
    persistence::{CacheScope, JsonProfile, ScopeInput, python_json_object, python_strip},
    storage::CacheEntry,
    storage_worker::StorageHandle,
    translate::{
        Contract, DeltaSink, Glossary, RecoveryTracker, SinkStop, TranslateError, Translator,
        estimate_tokens,
    },
};
use axum::{
    Json,
    body::{Body, Bytes},
    http::{HeaderValue, StatusCode, header},
    response::{IntoResponse, Response},
};
use futures_util::future::BoxFuture;
use serde_json::{Map, Value, json};
use std::{
    collections::HashMap,
    convert::Infallible,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};
use time::OffsetDateTime;
use tokio::sync::mpsc;
use uuid::Uuid;

const STATS_TTL: Duration = Duration::from_secs(5);

/// Carry the producer's start to the handler so neither side can reset
/// the delivery deadline when the response is handed to the HTTP server.
#[derive(Clone, Copy)]
pub(crate) struct StreamStart(pub Instant);

pub struct M3State {
    pub translator: Arc<Translator>,
    pub generation: String,
    stats: Mutex<Option<(Instant, Value)>>,
    /// Test-only override of the total stream allowance; `None` in production,
    /// where it is `request_deadline + 60 s` (`BT_STREAM_TOTAL_DEADLINE_SECONDS`).
    stream_total_override: Option<Duration>,
}

impl M3State {
    pub fn new(translator: Translator) -> Self {
        Self {
            translator: Arc::new(translator),
            generation: Uuid::new_v4().simple().to_string(),
            stats: Mutex::new(None),
            stream_total_override: None,
        }
    }
    /// `{primary, fallback, generation}` for consent binding and stale checks.
    pub fn policy(&self) -> Value {
        let providers = &self.translator.providers;
        json!({
            "primary": providers.primary.locality(),
            "fallback": providers.fallback.as_ref().map(|f| f.locality()),
            "generation": self.generation,
        })
    }
    pub(crate) fn invalidate_stats(&self) {
        *self.stats.lock().unwrap_or_else(|p| p.into_inner()) = None;
    }
    /// The one absolute allowance for a whole stream: provider work is
    /// bounded by the request budget, and every channel delivery
    /// (deltas and the terminal frame) plus the handler slot held by
    /// the body are bounded by this duration from the stream start.
    pub(crate) fn stream_total(&self) -> Duration {
        self.stream_total_override.unwrap_or_else(|| {
            Duration::try_from_secs_f64(self.translator.settings.request_deadline + 60.0)
                .unwrap_or(Duration::MAX)
        })
    }
}

pub struct Context<'a> {
    pub m3: &'a Arc<M3State>,
    pub storage: &'a StorageHandle,
    pub metrics: &'a Arc<Metrics>,
    pub config: &'a Config,
    pub id: Uuid,
    /// The authenticated opaque tenant of this request.
    pub tenant: &'a str,
}

fn elapsed_ms(start: Instant) -> u64 {
    start.elapsed().as_millis() as u64
}

fn work_budget_response(ctx: &Context<'_>, exceeded: &BudgetExceeded) -> Response {
    ctx.metrics.budget_exhausted(exceeded.0);
    let mut response = (
        StatusCode::SERVICE_UNAVAILABLE,
        Json(json!({"error": "work_budget_exhausted", "reason": exceeded.0, "request_id": ctx.id.to_string()})),
    )
        .into_response();
    if exceeded.0 == "queue" {
        let seconds = ctx
            .m3
            .translator
            .settings
            .upstream_queue_timeout
            .ceil()
            .max(1.0) as u64;
        response
            .headers_mut()
            .insert(header::RETRY_AFTER, HeaderValue::from(seconds));
    }
    response
}

fn scope(
    ctx: &Context<'_>,
    book: &str,
    chapter: &str,
    contract: &Contract,
    context_hash: String,
    provider: &str,
    model: &str,
) -> Option<CacheScope> {
    CacheScope::try_from(ScopeInput {
        tenant: ctx.tenant.to_owned(),
        book_id: book.to_owned(),
        chapter_id: chapter.to_owned(),
        context_hash,
        provider: provider.to_owned(),
        model: model.to_owned(),
        prompt_hash: contract.prompt_hash.clone(),
        protocol_version: contract.protocol.to_owned(),
    })
    .ok()
}

/// Validated request fields shared by the translation routes.
struct Request {
    source: String,
    target: String,
    allow: bool,
    book: String,
    chapter: String,
}
fn fields(data: &Map<String, Value>) -> Request {
    let text = |name: &str, default: &str| {
        data.get(name)
            .and_then(Value::as_str)
            .map_or(default.to_owned(), |v| v.to_owned())
    };
    let scoped = |name: &str| python_strip(&text(name, "unscoped")).to_owned();
    Request {
        source: text("source_lang", "English"),
        target: text("target_lang", "Spanish"),
        allow: data
            .get("allow_cloud_fallback")
            .and_then(Value::as_bool)
            .unwrap_or(false),
        book: scoped("book_id"),
        chapter: scoped("chapter_id"),
    }
}

/// `_request_glossary`: stored terms, non-fatal on storage failure.
async fn request_glossary(ctx: &Context<'_>, book: &str) -> Glossary {
    let tenant = ctx.tenant.to_owned();
    let book = book.to_owned();
    ctx.storage
        .call(move |s| s.list_glossary(&tenant, &book))
        .await
        .map(|entries| entries.into_iter().map(|e| (e.source, e.target)).collect())
        .unwrap_or_default()
}

/// `_cache_lookup`: the single-text contract in provider failover order.
async fn cache_lookup(
    ctx: &Context<'_>,
    text: &str,
    r: &Request,
    glossary: &Glossary,
) -> Option<String> {
    let translator = &ctx.m3.translator;
    let contract = translator.single_contract(
        &r.source,
        &r.target,
        &translator.matching_glossary(glossary, text),
    );
    for p in translator.providers.eligible(r.allow) {
        let identity = p.cache_identity();
        let Some(scope) = scope(
            ctx,
            &r.book,
            &r.chapter,
            &contract,
            contract.context_hash.clone(),
            &identity,
            &p.model,
        ) else {
            continue;
        };
        let (text, source, target) = (text.to_owned(), r.source.clone(), r.target.clone());
        if let Ok(Some(hit)) = ctx
            .storage
            .call(move |s| {
                s.get(
                    &text,
                    &source,
                    &target,
                    &scope,
                    true,
                    OffsetDateTime::now_utc(),
                )
            })
            .await
        {
            return Some(hit);
        }
    }
    None
}

async fn cache_write(ctx: &Context<'_>, entries: Vec<(String, String, CacheScope)>, r: &Request) {
    if entries.is_empty() {
        return;
    }
    let (source, target) = (r.source.clone(), r.target.clone());
    let written = ctx
        .storage
        .call(move |s| {
            let rows: Vec<CacheEntry<'_>> = entries
                .iter()
                .map(|(text, translation, scope)| CacheEntry {
                    text,
                    source: &source,
                    target: &target,
                    translation,
                    scope,
                })
                .collect();
            s.put_many(&rows, OffsetDateTime::now_utc())
        })
        .await;
    if written.is_ok() {
        ctx.m3.invalidate_stats();
    }
}

fn provider_unavailable(ctx: &Context<'_>) -> Response {
    ctx.metrics.outcome("provider_unavailable");
    json_error(
        StatusCode::BAD_GATEWAY,
        "provider_unavailable",
        Some(ctx.id),
    )
}

pub async fn translate(ctx: Context<'_>, data: Map<String, Value>) -> Response {
    let r = fields(&data);
    let text = python_strip(data.get("text").and_then(Value::as_str).unwrap_or("")).to_owned();
    let translator = ctx.m3.translator.clone();
    let budget = translator.budget();
    let id = ctx.id.to_string();
    if text.is_empty() {
        ctx.metrics.record(0.0, 0, 1, false);
        return Json(json!({"translated": "", "cached": false, "elapsed_ms": 0, "request_id": id}))
            .into_response();
    }
    if r.source == r.target {
        ctx.metrics.record(0.0, 0, 0, false);
        return Json(json!({"translated": text, "cached": false, "skipped": "source==target", "elapsed_ms": 0, "request_id": id}))
            .into_response();
    }
    let glossary = translator.matching_glossary(&request_glossary(&ctx, &r.book).await, &text);
    if let Some(hit) = cache_lookup(&ctx, &text, &r, &glossary).await {
        ctx.metrics.record(0.0, 1, 0, false);
        ctx.m3.invalidate_stats();
        return Json(json!({"translated": hit, "cached": true, "elapsed_ms": 0, "request_id": id}))
            .into_response();
    }
    let start = Instant::now();
    let (translated, backend) = match translator
        .translate_text(&text, &r.source, &r.target, 2, &budget, r.allow, &glossary)
        .await
    {
        Ok(result) => result,
        Err(error) => {
            ctx.metrics.record(elapsed_ms(start) as f64, 0, 1, true);
            return match error {
                TranslateError::Budget(b) => work_budget_response(&ctx, &b),
                TranslateError::Provider { .. } => provider_unavailable(&ctx),
                TranslateError::Sink(_) => {
                    ctx.metrics.outcome("translation_failed");
                    json_error(
                        StatusCode::INTERNAL_SERVER_ERROR,
                        "translation_failed",
                        Some(ctx.id),
                    )
                }
            };
        }
    };
    let elapsed = elapsed_ms(start);
    ctx.metrics.record(elapsed as f64, 0, 1, false);
    let contract = translator.single_contract(&r.source, &r.target, &glossary);
    let model = translator.providers.model_for(&backend).to_owned();
    if let Some(scope) = scope(
        &ctx,
        &r.book,
        &r.chapter,
        &contract,
        contract.context_hash.clone(),
        &backend,
        &model,
    ) {
        cache_write(&ctx, vec![(text.clone(), translated.clone(), scope)], &r).await;
    }
    Json(json!({"translated": translated, "cached": false, "elapsed_ms": elapsed, "backend": translator.providers.public_name(&backend), "request_id": id}))
        .into_response()
}

/// One SSE frame with the reference `json.dumps` defaults.
fn frame(event: Option<&str>, pairs: Vec<(&str, Value)>) -> Bytes {
    let pairs: Vec<(String, Value)> = pairs.into_iter().map(|(k, v)| (k.to_owned(), v)).collect();
    let data =
        python_json_object(&pairs, JsonProfile::DefaultAscii).expect("integer-only SSE payload");
    Bytes::from(match event {
        Some(event) => format!("event: {event}\ndata: {data}\n\n"),
        None => format!("data: {data}\n\n"),
    })
}

fn sse(body: Body) -> Response {
    let mut response = Response::new(body);
    let headers = response.headers_mut();
    headers.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/event-stream; charset=utf-8"),
    );
    headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    headers.insert("X-Accel-Buffering", HeaderValue::from_static("no"));
    response
}

fn fixed_sse(start: Instant, frames: Vec<Bytes>) -> Response {
    let stream = futures_util::stream::iter(frames.into_iter().map(Ok::<_, Infallible>));
    let mut response = sse(Body::from_stream(stream));
    response.extensions_mut().insert(StreamStart(start));
    response
}

/// Aborts the producer when the response body is dropped (client gone).
struct AbortOnDrop(tokio::task::AbortHandle);
impl Drop for AbortOnDrop {
    fn drop(&mut self) {
        self.0.abort();
    }
}

struct StreamSink {
    tx: mpsc::Sender<Bytes>,
    start: Instant,
    total: Duration,
    cap: usize,
    bytes: usize,
    full: String,
    backend: String,
}
impl DeltaSink for StreamSink {
    fn deliver<'a>(
        &'a mut self,
        delta: String,
        backend: &'a str,
    ) -> BoxFuture<'a, Result<(), SinkStop>> {
        Box::pin(async move {
            if self.start.elapsed() > self.total {
                return Err(SinkStop::Deadline);
            }
            self.bytes += delta.len();
            if self.bytes > self.cap {
                return Err(SinkStop::TooLarge);
            }
            self.full.push_str(&delta);
            self.backend = backend.to_owned();
            let frame = frame(
                None,
                vec![("delta", json!(delta)), ("cached", json!(false))],
            );
            // Bounded delivery: a client that stops reading fills the
            // channel, and the send must end at the stream deadline so
            // the producer task and its upstream slot are released
            // instead of being retained by the stalled receiver.
            let remaining = self.total.saturating_sub(self.start.elapsed());
            if remaining.is_zero() {
                return Err(SinkStop::Deadline);
            }
            match tokio::time::timeout(remaining, self.tx.send(frame)).await {
                Ok(Ok(())) => Ok(()),
                Ok(Err(_)) => Err(SinkStop::Disconnected),
                Err(_) => Err(SinkStop::Deadline),
            }
        })
    }
}

pub async fn translate_stream(ctx: Context<'_>, data: Map<String, Value>) -> Response {
    let start = Instant::now();
    let r = fields(&data);
    let text = python_strip(data.get("text").and_then(Value::as_str).unwrap_or("")).to_owned();
    let id = ctx.id.to_string();
    if text.is_empty() {
        return fixed_sse(
            start,
            vec![
                frame(None, vec![("delta", json!("")), ("cached", json!(false))]),
                frame(
                    Some("done"),
                    vec![
                        ("translated", json!("")),
                        ("cached", json!(false)),
                        ("elapsed_ms", json!(0)),
                        ("request_id", json!(id)),
                    ],
                ),
            ],
        );
    }
    if r.source == r.target {
        return fixed_sse(
            start,
            vec![
                frame(None, vec![("delta", json!(text)), ("cached", json!(false))]),
                frame(
                    Some("done"),
                    vec![
                        ("translated", json!(text)),
                        ("cached", json!(false)),
                        ("skipped", json!("source==target")),
                        ("elapsed_ms", json!(0)),
                        ("request_id", json!(id)),
                    ],
                ),
            ],
        );
    }
    let translator = ctx.m3.translator.clone();
    let total = ctx.m3.stream_total();
    let lookup = async {
        let glossary = translator.matching_glossary(&request_glossary(&ctx, &r.book).await, &text);
        let hit = cache_lookup(&ctx, &text, &r, &glossary).await;
        (glossary, hit)
    };
    let Ok((glossary, hit)) =
        tokio::time::timeout(total.saturating_sub(start.elapsed()), lookup).await
    else {
        ctx.metrics.record(elapsed_ms(start) as f64, 0, 1, true);
        ctx.metrics.outcome("translation_failed");
        return fixed_sse(
            start,
            vec![frame(
                Some("error"),
                vec![
                    ("error", json!("stream_deadline_exceeded")),
                    ("error_code", json!("stream_deadline_exceeded")),
                    ("request_id", json!(id)),
                ],
            )],
        );
    };
    if let Some(hit) = hit {
        ctx.metrics.record(0.0, 1, 0, false);
        ctx.m3.invalidate_stats();
        return fixed_sse(
            start,
            vec![
                frame(None, vec![("delta", json!(hit)), ("cached", json!(true))]),
                frame(
                    Some("done"),
                    vec![
                        ("translated", json!(hit)),
                        ("cached", json!(true)),
                        ("elapsed_ms", json!(0)),
                        ("request_id", json!(id)),
                    ],
                ),
            ],
        );
    }
    let budget = translator.budget();
    // Two slots: a buffered delta plus headroom so the terminal frame
    // can land behind it for a draining client.
    let (tx, rx) = mpsc::channel::<Bytes>(2);
    let task_ctx = (
        ctx.m3.clone(),
        ctx.storage.clone(),
        ctx.metrics.clone(),
        ctx.config.clone(),
        ctx.tenant.to_owned(),
    );
    let task = tokio::spawn(async move {
        let (m3, storage, metrics, config, tenant) = task_ctx;
        let ctx = Context {
            m3: &m3,
            storage: &storage,
            metrics: &metrics,
            config: &config,
            id: Uuid::parse_str(&id).expect("own request id"),
            tenant: &tenant,
        };
        let settings = &m3.translator.settings;
        let mut sink = StreamSink {
            tx: tx.clone(),
            start,
            total,
            cap: settings.max_upstream_response_bytes,
            bytes: 0,
            full: String::new(),
            backend: "local".into(),
        };
        let remaining = sink.total.saturating_sub(start.elapsed());
        let outcome = match tokio::time::timeout(
            remaining,
            m3.translator.translate_stream(
                &text, &r.source, &r.target, &budget, r.allow, &glossary, &mut sink,
            ),
        )
        .await
        {
            Ok(result) if start.elapsed() < sink.total => result,
            _ => Err(TranslateError::Sink(SinkStop::Deadline)),
        };
        let elapsed = elapsed_ms(start);
        let error = |code: &str| {
            frame(
                Some("error"),
                vec![
                    ("error", json!(code)),
                    ("error_code", json!(code)),
                    ("request_id", json!(id)),
                ],
            )
        };
        let last = match outcome {
            Ok(()) => {
                let complete = python_strip(&sink.full).to_owned();
                if complete.is_empty() {
                    metrics.record(elapsed as f64, 0, 1, true);
                    metrics.outcome("invalid_provider_response");
                    error("invalid_provider_response")
                } else {
                    metrics.record(elapsed as f64, 0, 1, false);
                    let translator = &m3.translator;
                    let contract = translator.single_contract(&r.source, &r.target, &glossary);
                    let model = translator.providers.model_for(&sink.backend).to_owned();
                    if let Some(scope) = scope(
                        &ctx,
                        &r.book,
                        &r.chapter,
                        &contract,
                        contract.context_hash.clone(),
                        &sink.backend,
                        &model,
                    ) {
                        // Waiting for persistence is best effort. Dropping the
                        // receiver leaves an accepted SQLite transaction intact.
                        let write =
                            cache_write(&ctx, vec![(text.clone(), complete.clone(), scope)], &r);
                        let _ = tokio::time::timeout(total.saturating_sub(start.elapsed()), write)
                            .await;
                    }
                    frame(
                        Some("done"),
                        vec![
                            ("translated", json!(complete)),
                            ("cached", json!(false)),
                            (
                                "backend",
                                json!(translator.providers.public_name(&sink.backend)),
                            ),
                            ("elapsed_ms", json!(elapsed)),
                            ("request_id", json!(id)),
                        ],
                    )
                }
            }
            Err(TranslateError::Sink(SinkStop::Disconnected)) => return,
            Err(failure) => {
                metrics.record(elapsed as f64, 0, 1, true);
                match failure {
                    TranslateError::Budget(b) => {
                        metrics.budget_exhausted(b.0);
                        let mut pairs = vec![
                            ("error", json!("work_budget_exhausted")),
                            ("error_code", json!("work_budget_exhausted")),
                            ("reason", json!(b.0)),
                            ("request_id", json!(id)),
                        ];
                        if b.0 == "queue" {
                            pairs.push((
                                "retry_after_seconds",
                                json!(settings.upstream_queue_timeout.ceil().max(1.0) as u64),
                            ));
                        }
                        frame(Some("error"), pairs)
                    }
                    TranslateError::Provider { code, retry_after } => {
                        metrics.outcome("provider_unavailable");
                        let mut pairs = vec![
                            ("error", json!(code)),
                            ("error_code", json!(code)),
                            ("request_id", json!(id)),
                        ];
                        if let Some(seconds) = retry_after {
                            pairs.push(("retry_after_seconds", json!(seconds)));
                        }
                        frame(Some("error"), pairs)
                    }
                    TranslateError::Sink(SinkStop::TooLarge) => {
                        metrics.outcome("translation_failed");
                        error("response_too_large")
                    }
                    TranslateError::Sink(_) => {
                        metrics.outcome("translation_failed");
                        error("stream_deadline_exceeded")
                    }
                }
            }
        };
        // A ready receiver can still get the deadline error. A full
        // channel must never buy more time after the deadline.
        let remaining = sink.total.saturating_sub(start.elapsed());
        if remaining.is_zero() {
            let _ = tx.try_send(last);
        } else {
            let _ = tokio::time::timeout(remaining, tx.send(last)).await;
        }
    });
    let guard = AbortOnDrop(task.abort_handle());
    let stream = futures_util::stream::unfold((rx, guard), |(mut rx, guard)| async move {
        rx.recv()
            .await
            .map(|bytes| (Ok::<_, Infallible>(bytes), (rx, guard)))
    });
    let mut response = sse(Body::from_stream(stream));
    response.extensions_mut().insert(StreamStart(start));
    response
}

pub async fn translate_batch(ctx: Context<'_>, data: Map<String, Value>) -> Response {
    let r = fields(&data);
    let raw: Vec<String> = data
        .get("paragraphs")
        .and_then(Value::as_array)
        .map(|p| {
            p.iter()
                .filter_map(|v| v.as_str().map(str::to_owned))
                .collect()
        })
        .unwrap_or_default();
    let id = ctx.id.to_string();
    let translator = ctx.m3.translator.clone();
    let budget = translator.budget();
    if r.source == r.target {
        ctx.metrics.record(0.0, 0, 0, false);
        let n = raw.len();
        return Json(json!({
            "translations": raw, "backends": vec!["skipped"; n], "cached": vec![false; n],
            "error_codes": vec![Value::Null; n], "retry_after_seconds": vec![Value::Null; n],
            "cached_count": 0, "fresh_count": 0, "skipped": "source==target", "total_elapsed_ms": 0, "request_id": id,
        }))
        .into_response();
    }
    let paragraphs: Vec<String> = raw.iter().map(|p| python_strip(p).to_owned()).collect();
    let glossary = request_glossary(&ctx, &r.book).await;
    match translate_paragraphs(&ctx, Arc::new(paragraphs), &r, &budget, glossary).await {
        Ok(mut result) => {
            let cached = result["cached_count"].as_u64().unwrap_or(0);
            let fresh = result["fresh_count"].as_u64().unwrap_or(0);
            let elapsed = result["total_elapsed_ms"].as_u64().unwrap_or(0);
            ctx.metrics.record(elapsed as f64, cached, fresh, false);
            let failures = result["translations"]
                .as_array()
                .map(|t| {
                    t.iter()
                        .filter(|v| {
                            v.as_str()
                                .is_some_and(|s| s.starts_with("[TRANSLATION ERROR:"))
                        })
                        .count()
                })
                .unwrap_or(0);
            ctx.metrics.partial_failure(failures as u64);
            result["request_id"] = json!(id);
            Json(result).into_response()
        }
        Err(BatchFailure::Budget(b)) => {
            ctx.metrics.record(0.0, 0, 1, true);
            work_budget_response(&ctx, &b)
        }
        Err(BatchFailure::Storage) => {
            ctx.metrics.record(0.0, 0, 1, true);
            ctx.metrics.outcome("translation_failed");
            json_error(
                StatusCode::INTERNAL_SERVER_ERROR,
                "translation_failed",
                Some(ctx.id),
            )
        }
    }
}

enum BatchFailure {
    Budget(BudgetExceeded),
    Storage,
}

type MemoKey = (String, String, String, String, String, &'static str);

/// `_translate_paragraphs`: atomic group cache hits, then grouped translation.
async fn translate_paragraphs(
    ctx: &Context<'_>,
    paragraphs: Arc<Vec<String>>,
    r: &Request,
    budget: &crate::budget::WorkBudget,
    glossary: Glossary,
) -> Result<Value, BatchFailure> {
    let n = paragraphs.len();
    let mut translations = vec![String::new(); n];
    let mut backends = vec![String::new(); n];
    let mut cached = vec![false; n];
    let mut error_codes: Vec<Option<&'static str>> = vec![None; n];
    let mut retry_after: Vec<Option<u64>> = vec![None; n];
    let (mut cached_count, mut fresh_count) = (0u64, 0u64);
    let start = Instant::now();
    let translator = ctx.m3.translator.clone();
    let groups = translator.groups(&paragraphs);
    ctx.metrics.batch_plan(
        &groups
            .iter()
            .map(|g| {
                (
                    g.len(),
                    g.iter()
                        .map(|&i| estimate_tokens(python_strip(&paragraphs[i])))
                        .sum(),
                )
            })
            .collect::<Vec<_>>(),
    );
    let contracts: Vec<Contract> = groups
        .iter()
        .map(|g| translator.batch_contract(&paragraphs, g, &r.source, &r.target, &glossary))
        .collect();
    let mut memo: HashMap<MemoKey, (Option<String>, CacheScope)> = HashMap::new();
    let mut missing = Vec::new();
    for (group, contract) in groups.iter().zip(&contracts) {
        let mut accepted = None;
        for p in translator.providers.eligible(r.allow) {
            let identity = p.cache_identity();
            let mut items = Vec::new();
            for (ordinal, &index) in group.iter().enumerate() {
                let context = contract.segment_context(ordinal);
                let Some(scope) = scope(
                    ctx,
                    &r.book,
                    &r.chapter,
                    contract,
                    context.clone(),
                    &identity,
                    &p.model,
                ) else {
                    return Err(BatchFailure::Storage);
                };
                let key = (
                    paragraphs[index].clone(),
                    identity.clone(),
                    p.model.clone(),
                    context,
                    contract.prompt_hash.clone(),
                    contract.protocol,
                );
                items.push((index, scope, key));
            }
            let unseen: Vec<(String, CacheScope, MemoKey)> = items
                .iter()
                .filter(|(_, _, key)| !memo.contains_key(key))
                .map(|(index, scope, key)| (paragraphs[*index].clone(), scope.clone(), key.clone()))
                .collect();
            if !unseen.is_empty() {
                let (source, target) = (r.source.clone(), r.target.clone());
                let probes: Vec<(String, CacheScope)> = unseen
                    .iter()
                    .map(|(t, s, _)| (t.clone(), s.clone()))
                    .collect();
                let hits = ctx
                    .storage
                    .call(move |s| {
                        let refs: Vec<(&str, &str, &str, &CacheScope)> = probes
                            .iter()
                            .map(|(t, sc)| (t.as_str(), source.as_str(), target.as_str(), sc))
                            .collect();
                        s.get_many(&refs, false, OffsetDateTime::now_utc())
                    })
                    .await
                    .map_err(|_| BatchFailure::Storage)?;
                for ((_, scope, key), hit) in unseen.into_iter().zip(hits) {
                    memo.insert(key, (hit, scope));
                }
            }
            let candidate: Option<Vec<(usize, String, CacheScope)>> = items
                .iter()
                .map(|(index, _, key)| {
                    memo[key]
                        .0
                        .clone()
                        .map(|hit| (*index, hit, memo[key].1.clone()))
                })
                .collect();
            if let Some(candidate) = candidate.filter(|c| !c.is_empty()) {
                accepted = Some(candidate);
                break;
            }
        }
        let Some(accepted) = accepted else {
            missing.push(group.clone());
            continue;
        };
        for (index, hit, scope) in accepted {
            translations[index] = hit;
            backends[index] = "cache".into();
            cached[index] = true;
            cached_count += 1;
            let (text, source, target) = (
                paragraphs[index].clone(),
                r.source.clone(),
                r.target.clone(),
            );
            ctx.storage
                .call(move |s| {
                    s.record_hit(&text, &source, &target, &scope, OffsetDateTime::now_utc())
                })
                .await
                .map_err(|_| BatchFailure::Storage)?;
        }
    }
    if !missing.is_empty() {
        let tracker = Arc::new(RecoveryTracker::default());
        let metrics = ctx.metrics.clone();
        let result = translator
            .translate_batch(
                paragraphs.clone(),
                missing.clone(),
                Arc::from(r.source.as_str()),
                Arc::from(r.target.as_str()),
                budget,
                r.allow,
                tracker.clone(),
                Arc::new(glossary.clone()),
            )
            .await;
        tracker.attach_and_flush(Arc::new(move |increments| metrics.recovery(increments)));
        let results = result.map_err(BatchFailure::Budget)?;
        let mut writes = Vec::new();
        for group in &missing {
            let contract = &contracts[groups
                .iter()
                .position(|g| g == group)
                .expect("missing group is planned")];
            for (ordinal, &index) in group.iter().enumerate() {
                let item = &results[index];
                translations[index] = item.text.clone();
                backends[index] = if item.provider.is_empty() {
                    "unknown".into()
                } else {
                    translator.providers.public_name(&item.provider)
                };
                error_codes[index] = item.error_code;
                retry_after[index] = item.retry_after;
                if item.text.starts_with("[TRANSLATION ERROR:") {
                    continue;
                }
                fresh_count += 1;
                if !item.cacheable {
                    continue;
                }
                let model = translator.providers.model_for(&item.provider).to_owned();
                if let Some(scope) = scope(
                    ctx,
                    &r.book,
                    &r.chapter,
                    contract,
                    contract.segment_context(ordinal),
                    &item.provider,
                    &model,
                ) {
                    writes.push((paragraphs[index].clone(), item.text.clone(), scope));
                }
            }
        }
        cache_write(ctx, writes, r).await;
    }
    if cached_count > 0 {
        ctx.m3.invalidate_stats();
    }
    Ok(json!({
        "translations": translations,
        "backends": backends,
        "cached": cached,
        "error_codes": error_codes,
        "retry_after_seconds": retry_after,
        "cached_count": cached_count,
        "fresh_count": fresh_count,
        "total_elapsed_ms": elapsed_ms(start),
    }))
}

pub fn provider_policy(ctx: &Context<'_>) -> Response {
    let mut response = Json(ctx.m3.policy()).into_response();
    response
        .headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    response
}

pub async fn deep_health(ctx: Context<'_>) -> Response {
    match ctx.m3.translator.backend_health().await {
        Err(b) => work_budget_response(&ctx, &b),
        Ok(health) => {
            let ok = !health.is_empty() && health.iter().all(|(_, b)| b["status"] == "ok");
            Json(json!({
                "status": if ok { "ok" } else { "degraded" },
                "service": "book-translator",
                "version": crate::http::CANDIDATE_VERSION,
                "backends": Value::Object(health.into_iter().collect()),
                "request_id": ctx.id.to_string(),
            }))
            .into_response()
        }
    }
}

pub async fn stats(ctx: Context<'_>) -> Response {
    if let Some((at, payload)) = ctx
        .m3
        .stats
        .lock()
        .unwrap_or_else(|p| p.into_inner())
        .as_ref()
        && at.elapsed() < STATS_TTL
    {
        return Json(payload.clone()).into_response();
    }
    match ctx
        .storage
        .call(|s| s.stats(OffsetDateTime::now_utc()))
        .await
    {
        Ok(stats) => {
            let payload = serde_json::to_value(stats).unwrap_or(Value::Null);
            *ctx.m3.stats.lock().unwrap_or_else(|p| p.into_inner()) =
                Some((Instant::now(), payload.clone()));
            Json(payload).into_response()
        }
        Err(_) => {
            ctx.metrics.outcome("internal_error");
            json_error(
                StatusCode::INTERNAL_SERVER_ERROR,
                "internal_error",
                Some(ctx.id),
            )
        }
    }
}

pub fn metrics(ctx: &Context<'_>) -> Response {
    Json(ctx.metrics.snapshot(Some(&ctx.m3.translator.calls))).into_response()
}

#[cfg(test)]
#[path = "m3_http_behavior_tests.rs"]
mod behavior_tests;
