//! Translation orchestration (reference `translator.py`): bounded retries,
//! consent-filtered fallback, the process-wide upstream slot, prompts and
//! cache contracts, streaming, and grouped batch recovery.
// Signatures deliberately mirror the reference functions' explicit inputs.
#![allow(clippy::too_many_arguments)]
use crate::{
    budget::{BudgetExceeded, BudgetLimits, WorkBudget},
    persistence::{
        JsonProfile, contract_hash, glossary_prompt_block, normalized_glossary, python_json_object,
        python_strip,
    },
    provider::{
        CUSTOM_PROVIDER_ID, Protocol, Provider, Providers, ReasoningFilter, ResponseError,
        StreamEvent, TranslatorSettings, completion_request, literal_host, parse_completion,
        parse_stream_line, python_is_global, retry_after_seconds,
    },
    transport::{
        self, PostRequest, ResolveError, TransportError, UpstreamResponse, bounded_resolve, dedupe,
    },
};
use futures_util::future::BoxFuture;
use serde_json::{Value, json};
use std::{
    collections::HashSet,
    net::IpAddr,
    sync::{
        Arc, Mutex, OnceLock,
        atomic::{AtomicU64, Ordering},
    },
    time::{Duration, Instant},
};
use tokio::{sync::Semaphore, task::JoinSet};

pub const SEGMENT_PROTOCOL: &str = "cwa-translate-segments/v1";
pub const SINGLE_PROTOCOL: &str = "cwa-translate-single/v1";
const CONTRACT_VERSION: &str = "cwa-translate-contract/v3";
const THINK_OPEN: &str = "<think>";
const HEALTH_TTL: Duration = Duration::from_secs(15);
const HEALTH_MAX_TOKENS: u64 = 32;

fn prompts() -> &'static (String, String) {
    static PROMPTS: OnceLock<(String, String)> = OnceLock::new();
    PROMPTS.get_or_init(|| {
        let value: Value =
            serde_json::from_str(include_str!("prompts.json")).expect("pinned prompts");
        (
            value["system_prompt"]
                .as_str()
                .expect("system prompt")
                .to_owned(),
            value["batch_system_prompt"]
                .as_str()
                .expect("batch prompt")
                .to_owned(),
        )
    })
}
fn render(template: &str, source: &str, target: &str) -> String {
    template
        .replace("{source_lang}", source)
        .replace("{target_lang}", target)
}
pub fn system_prompt(source: &str, target: &str) -> String {
    render(&prompts().0, source, target)
}
pub fn batch_system_prompt(source: &str, target: &str) -> String {
    render(&prompts().1, source, target)
}

pub type Glossary = Vec<(String, String)>;

/// Python `str.isspace`-based strip, but owned.
fn strip(text: &str) -> &str {
    python_strip(text)
}

fn is_cjk(c: char) -> bool {
    matches!(c as u32, 0x3000..=0x303F | 0x3040..=0x30FF | 0x3400..=0x9FFF | 0xAC00..=0xD7AF
        | 0xF900..=0xFAFF | 0xFF66..=0xFF9F)
}

/// `_estimate_tokens`: ~3.5 chars/token Latin, ~1.5 for CJK.
pub fn estimate_tokens(text: &str) -> u64 {
    let (mut cjk, mut other) = (0u64, 0u64);
    for c in text.chars() {
        if is_cjk(c) { cjk += 1 } else { other += 1 }
    }
    ((cjk as f64 / 1.5 + other as f64 / 3.5) as u64).max(1)
}

/// The reference cache fingerprint of every prompt-side input.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Contract {
    pub prompt_hash: String,
    pub protocol: &'static str,
    pub context_hash: String,
}
impl Contract {
    pub fn segment_context(&self, ordinal: usize) -> String {
        if self.protocol == SEGMENT_PROTOCOL {
            contract_hash(&json!([self.context_hash, ordinal])).expect("hashable")
        } else {
            self.context_hash.clone()
        }
    }
}

/// One slot of a batch result plus cache provenance.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct BatchItem {
    pub text: String,
    pub provider: String,
    pub cacheable: bool,
    pub error_code: Option<&'static str>,
    pub retry_after: Option<u64>,
}
impl BatchItem {
    fn ok(text: String, provider: String, cacheable: bool) -> Self {
        Self {
            text,
            provider,
            cacheable,
            error_code: None,
            retry_after: None,
        }
    }
    fn failed(code: &'static str, retry_after: Option<u64>) -> Self {
        Self {
            text: format!("[TRANSLATION ERROR: {code}]"),
            provider: String::new(),
            cacheable: false,
            error_code: Some(code),
            retry_after,
        }
    }
}

#[derive(Default)]
pub struct CallStats {
    attempts: AtomicU64,
    successes: AtomicU64,
    rate_limited: AtomicU64,
    failures: AtomicU64,
}
impl CallStats {
    pub fn snapshot(&self) -> Value {
        json!({
            "attempts": self.attempts.load(Ordering::Relaxed),
            "successes": self.successes.load(Ordering::Relaxed),
            "rate_limited": self.rate_limited.load(Ordering::Relaxed),
            "failures": self.failures.load(Ordering::Relaxed),
        })
    }
    fn bump(counter: &AtomicU64) {
        counter.fetch_add(1, Ordering::Relaxed);
    }
}

pub const RECOVERY_NAMES: [&str; 5] = [
    "envelope_retry_groups",
    "envelope_retry_recovered_groups",
    "paragraph_fallback_groups",
    "paragraph_fallback_recovered_segments",
    "paragraph_fallback_failed_segments",
];
pub type RecoverySink = Arc<dyn Fn([u64; 5]) + Send + Sync>;

/// Per-request fixed-cardinality recovery counters with late publication.
#[derive(Default)]
pub struct RecoveryTracker {
    inner: Mutex<([u64; 5], Option<RecoverySink>)>,
}
impl RecoveryTracker {
    fn record(&self, index: usize) {
        let sink = {
            let mut inner = self.inner.lock().unwrap_or_else(|p| p.into_inner());
            inner.0[index] += 1;
            inner.1.clone()
        };
        if let Some(sink) = sink {
            let mut increments = [0; 5];
            increments[index] = 1;
            sink(increments);
        }
    }
    /// Publish current counts once, then every late increment.
    pub fn attach_and_flush(&self, sink: RecoverySink) {
        let pending = {
            let mut inner = self.inner.lock().unwrap_or_else(|p| p.into_inner());
            if inner.1.is_some() {
                return;
            }
            inner.1 = Some(sink.clone());
            inner.0
        };
        if pending.iter().any(|&n| n > 0) {
            sink(pending);
        }
    }
}

/// `ProviderUnavailableError` and the request-fatal budget.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum TranslateError {
    Budget(BudgetExceeded),
    Provider {
        code: &'static str,
        retry_after: Option<u64>,
    },
    Sink(SinkStop),
}
impl From<BudgetExceeded> for TranslateError {
    fn from(error: BudgetExceeded) -> Self {
        Self::Budget(error)
    }
}

/// Consumer-side stream termination (`stream_gen` exceptions or disconnect).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SinkStop {
    Deadline,
    TooLarge,
    Disconnected,
}

pub trait DeltaSink: Send {
    fn deliver<'a>(
        &'a mut self,
        delta: String,
        backend: &'a str,
    ) -> BoxFuture<'a, Result<(), SinkStop>>;
}

/// Sanitized provider failure retained for retry/fallback decisions.
#[derive(Clone, Debug, PartialEq, Eq)]
struct CallError {
    status: u16,
    retryable: bool,
    fallback: bool,
    retry_after: Option<u64>,
}
impl CallError {
    fn new(status: u16, retryable: bool, fallback: bool) -> Self {
        Self {
            status,
            retryable,
            fallback,
            retry_after: None,
        }
    }
}

fn transient(status: u16) -> bool {
    matches!(status, 408 | 500 | 502 | 503 | 504)
}

/// Require the entire answer set to stay on the operator-approved network.
fn approved_local(addresses: &[IpAddr], approved: Option<std::net::Ipv6Addr>) -> bool {
    !addresses.is_empty()
        && addresses.iter().all(|ip| match ip.to_canonical() {
            IpAddr::V4(v4) => v4.is_private() || v4.is_loopback(),
            IpAddr::V6(v6) => v6.is_loopback() || v6.is_unique_local() || Some(v6) == approved,
        })
}

/// Retry/fallback policy for an HTTP error status: `(retryable,
/// fallback_eligible, retry_after_seconds)`. A provider 429 is neither
/// retried nor sent to another (possibly paid) provider.
pub fn http_failure_policy(
    status: u16,
    retry_after_header: Option<&str>,
) -> (bool, bool, Option<u64>) {
    let retryable = transient(status);
    let retry_after = if status == 429 {
        retry_after_seconds(retry_after_header)
    } else {
        None
    };
    (retryable, retryable, retry_after)
}

/// Failure of one provider attempt before policy is applied.
enum Failure {
    Budget(BudgetExceeded),
    CustomConfig,
    /// `_CustomEndpointDNSFailure`, carrying the reference resolver message
    /// (`upstream DNS failed` / `upstream DNS timed out` /
    /// `upstream DNS capacity exhausted`).
    CustomDns(&'static str),
    Tls,
    /// `requests.RequestException`: status (0 for transport) and transient transport flag.
    Request {
        status: u16,
        transport: bool,
        retry_after: Option<u64>,
    },
    /// ValueError/KeyError/TypeError and response-size failures.
    Value,
}
impl From<BudgetExceeded> for Failure {
    fn from(error: BudgetExceeded) -> Self {
        Self::Budget(error)
    }
}
impl From<TransportError> for Failure {
    fn from(error: TransportError) -> Self {
        match error {
            TransportError::Budget(b) => Self::Budget(b),
            TransportError::Tls => Self::Tls,
            TransportError::Connect | TransportError::ReadTimeout => Self::Request {
                status: 0,
                transport: true,
                retry_after: None,
            },
            TransportError::Protocol
            | TransportError::InvalidUrl
            | TransportError::InvalidHeader
            | TransportError::UnrepresentableHeader => Self::Request {
                status: 0,
                transport: false,
                retry_after: None,
            },
            TransportError::LocationValue | TransportError::HeaderEncoding => Self::Value,
        }
    }
}
impl From<ResponseError> for Failure {
    fn from(_: ResponseError) -> Self {
        Self::Value
    }
}

type HealthSnapshot = (Instant, Vec<(String, Value)>);

pub struct Translator {
    pub settings: TranslatorSettings,
    pub providers: Providers,
    upstream: Arc<Semaphore>,
    custom_dns: Arc<Semaphore>,
    local_dns: Arc<Semaphore>,
    pub calls: CallStats,
    health: Mutex<Option<HealthSnapshot>>,
}

impl Translator {
    pub fn new(settings: TranslatorSettings, providers: Providers) -> Self {
        Self {
            // Python's semaphore has no ceiling; clamp to tokio's permit limit.
            upstream: Arc::new(Semaphore::new(
                settings.max_upstream_inflight.min(Semaphore::MAX_PERMITS),
            )),
            custom_dns: Arc::new(Semaphore::new(2)),
            local_dns: Arc::new(Semaphore::new(8)),
            settings,
            providers,
            calls: CallStats::default(),
            health: Mutex::new(None),
        }
    }

    pub fn budget(&self) -> WorkBudget {
        WorkBudget::new(BudgetLimits {
            max_attempts: self.settings.request_max_attempts,
            max_input_bytes: self.settings.request_max_input_bytes,
            max_output_tokens: self.settings.request_max_output_tokens,
            deadline: Duration::from_secs_f64(self.settings.request_deadline),
        })
    }

    /// Startup vetting of custom endpoints (unbounded budget, 5s DNS cap).
    pub async fn vet_custom_endpoints(&self) -> Result<(), &'static str> {
        for provider in [
            Some(&self.providers.primary),
            self.providers.fallback.as_ref(),
        ]
        .into_iter()
        .flatten()
        {
            if provider.name() == CUSTOM_PROVIDER_ID {
                // The reference distinguishes resolver failure
                // (`_CustomEndpointDNSFailure: upstream DNS failed`, raised
                // by `_bounded_getaddrinfo` around `ResolutionError`) from a
                // resolved-but-non-public endpoint (a configuration error).
                // Both abort startup at module import in the reference.
                self.vet_endpoint(provider, None)
                    .await
                    .map_err(|failure| match failure {
                        Failure::CustomDns(message) => message,
                        Failure::Budget(_) => "upstream DNS failed",
                        _ => "LLM custom endpoint must resolve only to public addresses",
                    })?;
            }
        }
        Ok(())
    }

    /// DNS may be unavailable at startup. Each attempt vets and pins its
    /// own complete answer set before opening a connection.
    pub async fn locality_warnings(&self) -> Vec<String> {
        let mut seen: Vec<&str> = Vec::new();
        let mut warnings = Vec::new();
        for p in [
            Some(&self.providers.primary),
            self.providers.fallback.as_ref(),
        ]
        .into_iter()
        .flatten()
        {
            if !p.spec.local || seen.contains(&p.spec.url.as_str()) {
                continue;
            }
            seen.push(&p.spec.url);
            if self.vet_endpoint(p, None).await.is_err() {
                warnings.push(
                    "BT_LOCAL_URL blocked until every address is approved for local translation"
                        .into(),
                );
            }
        }
        warnings
    }

    async fn vet_endpoint(
        &self,
        p: &Provider,
        budget: Option<&WorkBudget>,
    ) -> Result<Vec<IpAddr>, Failure> {
        let addresses = match literal_host(&p.spec.endpoint) {
            Some(ip) => vec![ip],
            None => bounded_resolve(
                &p.spec.endpoint.host,
                p.spec.endpoint.port,
                budget,
                if p.spec.local {
                    &self.local_dns
                } else {
                    &self.custom_dns
                },
            )
            .await
            .map_err(|e| match e {
                ResolveError::Budget(b) => Failure::Budget(b),
                _ if p.spec.local => Failure::CustomConfig,
                ResolveError::Failed => Failure::CustomDns("upstream DNS failed"),
                ResolveError::TimedOut => Failure::CustomDns("upstream DNS timed out"),
                ResolveError::Capacity => Failure::CustomDns("upstream DNS capacity exhausted"),
            })?,
        };
        let valid = if p.spec.local {
            approved_local(&addresses, self.providers.local_allowed_ipv6)
        } else {
            !addresses.is_empty() && addresses.iter().all(|a| python_is_global(*a))
        };
        if !valid {
            return Err(Failure::CustomConfig);
        }
        Ok(dedupe(&addresses))
    }

    pub fn output_cap(&self, text: &str, ceiling: u64) -> u64 {
        let floor = self.settings.output_token_floor;
        let budget = ((estimate_tokens(text) as f64 * self.settings.output_token_factor) as u64)
            .saturating_add(floor);
        ceiling.min(budget.max(floor).max(1))
    }

    async fn acquire_upstream(
        &self,
        budget: &WorkBudget,
    ) -> Result<tokio::sync::OwnedSemaphorePermit, BudgetExceeded> {
        budget.ensure_active()?;
        let remaining = budget.remaining();
        if remaining.is_zero() {
            return Err(BudgetExceeded("deadline"));
        }
        let wait = Duration::try_from_secs_f64(self.settings.upstream_queue_timeout)
            .unwrap_or(Duration::MAX)
            .min(remaining);
        match tokio::time::timeout(wait, self.upstream.clone().acquire_owned()).await {
            Ok(Ok(permit)) => Ok(permit),
            _ => Err(BudgetExceeded(if budget.remaining().is_zero() {
                "deadline"
            } else {
                "queue"
            })),
        }
    }

    async fn sleep_before_retry(
        budget: &WorkBudget,
        delay: f64,
        attempt: usize,
        max: usize,
    ) -> Result<(), BudgetExceeded> {
        if attempt + 1 >= max {
            return Ok(());
        }
        budget.ensure_active()?;
        let remaining = budget.remaining();
        if remaining.is_zero() {
            return Err(BudgetExceeded("deadline"));
        }
        tokio::time::sleep(Duration::from_secs_f64(delay).min(remaining)).await;
        budget.ensure_active()
    }

    async fn start_request(
        &self,
        p: &Provider,
        user: &str,
        system: &str,
        max_tokens: u64,
        stream: bool,
        timeout: Duration,
        budget: &WorkBudget,
        pinned: Option<&[IpAddr]>,
    ) -> Result<UpstreamResponse, Failure> {
        let wire = completion_request(p, user, system, max_tokens, stream);
        // The transport stages `prepare_url`, `prepare_headers`, the
        // cookie/adapter/pool derivation and the `putheader` encode in
        // reference order (see `transport::exchange`).
        let response = transport::post(PostRequest {
            endpoint: &p.spec.endpoint,
            headers: &wire.headers,
            body: wire.body,
            timeout,
            budget,
            pinned,
        })
        .await?;
        budget.ensure_active()?;
        if response.status >= 400 {
            let (_, _, retry_after) =
                http_failure_policy(response.status, response.header("retry-after").as_deref());
            return Err(Failure::Request {
                status: response.status,
                transport: false,
                retry_after,
            });
        }
        Ok(response)
    }

    async fn read_json(
        &self,
        mut response: UpstreamResponse,
        budget: &WorkBudget,
    ) -> Result<Value, Failure> {
        let cap = self.settings.max_upstream_response_bytes;
        let declared = response
            .header("content-length")
            .and_then(|v| python_strip(&v).parse::<u64>().ok())
            .unwrap_or(0);
        if declared > cap as u64 {
            return Err(Failure::Value);
        }
        let mut payload = Vec::new();
        loop {
            // One absolute deadline for provider reads: each wait is
            // bounded by the budget's remaining time, which only
            // shrinks, so drip-fed chunks cannot extend the call.
            let remaining = budget.remaining();
            if remaining.is_zero() {
                return Err(Failure::Budget(BudgetExceeded("deadline")));
            }
            let chunk = match tokio::time::timeout(remaining, response.chunk()).await {
                Ok(result) => result?,
                Err(_) => return Err(Failure::Budget(BudgetExceeded("deadline"))),
            };
            let Some(chunk) = chunk else { break };
            budget.ensure_active()?;
            if payload.len() + chunk.len() > cap {
                return Err(Failure::Value);
            }
            payload.extend_from_slice(&chunk);
        }
        budget.ensure_active()?;
        let text = std::str::from_utf8(&payload).map_err(|_| Failure::Value)?;
        let body = serde_json::from_str(text).map_err(|_| Failure::Value)?;
        budget.ensure_active()?;
        Ok(body)
    }

    async fn attempt(
        &self,
        p: &Provider,
        user: &str,
        system: &str,
        timeout: u64,
        max_tokens: u64,
        budget: &WorkBudget,
        recorded: &mut bool,
    ) -> Result<String, Failure> {
        budget.reserve_attempt(&format!("{user}{system}"), max_tokens)?;
        let pinned = if p.spec.local || p.name() == CUSTOM_PROVIDER_ID {
            Some(self.vet_endpoint(p, Some(budget)).await?)
        } else {
            None
        };
        let call_timeout = Duration::from_secs(timeout).min(budget.remaining());
        if call_timeout.is_zero() {
            return Err(Failure::Budget(BudgetExceeded("deadline")));
        }
        CallStats::bump(&self.calls.attempts);
        *recorded = true;
        let response = self
            .start_request(
                p,
                user,
                system,
                max_tokens,
                false,
                call_timeout,
                budget,
                pinned.as_deref(),
            )
            .await?;
        let body = self.read_json(response, budget).await?;
        Ok(parse_completion(
            p.spec.protocol,
            &body,
            user,
            self.settings.max_upstream_response_bytes,
        )?)
    }

    /// `_call_provider`: one provider with retry/backoff.
    async fn call_provider(
        &self,
        p: &Provider,
        user: &str,
        system: &str,
        max_retries: usize,
        timeout: u64,
        max_tokens: u64,
        budget: &WorkBudget,
    ) -> Result<String, Result<CallError, BudgetExceeded>> {
        let mut last: Option<CallError> = None;
        for attempt in 0..max_retries {
            let mut recorded = false;
            let outcome = match self.acquire_upstream(budget).await {
                Err(b) => return Err(Err(b)),
                Ok(permit) => {
                    let result = self
                        .attempt(p, user, system, timeout, max_tokens, budget, &mut recorded)
                        .await;
                    drop(permit);
                    result
                }
            };
            let failure = match outcome {
                Ok(text) => {
                    CallStats::bump(&self.calls.successes);
                    return Ok(text);
                }
                Err(failure) => failure,
            };
            let fail = || {
                if recorded {
                    CallStats::bump(&self.calls.failures);
                }
            };
            match failure {
                Failure::Budget(b) => {
                    if recorded {
                        crate::diag::log_provider_call(p.name(), 0, "budget_exceeded");
                    }
                    fail();
                    return Err(Err(b));
                }
                Failure::CustomConfig => return Err(Ok(CallError::new(0, false, false))),
                Failure::CustomDns(_) => {
                    last = Some(CallError::new(0, true, true));
                    Self::sleep_before_retry(budget, 0.5, attempt, max_retries)
                        .await
                        .map_err(Err)?;
                }
                Failure::Tls => {
                    if recorded {
                        crate::diag::log_provider_call(p.name(), 0, "tls_error");
                    }
                    fail();
                    return Err(Ok(CallError::new(0, false, false)));
                }
                Failure::Request {
                    status,
                    transport,
                    retry_after,
                } => {
                    let retryable = transient(status) || (status == 0 && transport);
                    if recorded {
                        if status == 429 {
                            CallStats::bump(&self.calls.rate_limited);
                        }
                        CallStats::bump(&self.calls.failures);
                        let error_type = if status == 429 {
                            "rate_limited"
                        } else if status != 0 {
                            "http_error"
                        } else if transport {
                            "transport_error"
                        } else {
                            "invalid_response"
                        };
                        crate::diag::log_provider_call(p.name(), status, error_type);
                    }
                    last = Some(CallError {
                        status,
                        retryable,
                        fallback: retryable,
                        retry_after: if status == 429 { retry_after } else { None },
                    });
                    if !retryable {
                        break;
                    }
                    let delay = if status != 0 { 1.0 } else { 0.5 };
                    Self::sleep_before_retry(budget, delay, attempt, max_retries)
                        .await
                        .map_err(Err)?;
                }
                Failure::Value => {
                    if recorded {
                        crate::diag::log_provider_call(p.name(), 0, "invalid_response");
                    }
                    fail();
                    return Err(Ok(CallError::new(0, false, true)));
                }
            }
        }
        Err(Ok(last.unwrap_or(CallError::new(0, false, false))))
    }

    fn unavailable(last: Option<&CallError>) -> TranslateError {
        let rate_limited = last.is_some_and(|e| e.status == 429);
        TranslateError::Provider {
            code: if rate_limited {
                "provider_rate_limited"
            } else {
                "provider_unavailable"
            },
            retry_after: if rate_limited {
                last.and_then(|e| e.retry_after)
            } else {
                None
            },
        }
    }

    /// `_complete`: primary, then a consent-eligible fallback.
    pub async fn complete(
        &self,
        user: &str,
        system: &str,
        max_retries: usize,
        max_tokens: u64,
        budget: &WorkBudget,
        allow_cloud_fallback: bool,
    ) -> Result<(String, String), TranslateError> {
        let mut last = None;
        for p in self.providers.eligible(allow_cloud_fallback) {
            match self
                .call_provider(
                    p,
                    user,
                    system,
                    max_retries,
                    self.settings.timeout,
                    max_tokens,
                    budget,
                )
                .await
            {
                Ok(text) => return Ok((text, p.cache_identity())),
                Err(Err(b)) => return Err(b.into()),
                Err(Ok(error)) => {
                    let stop = !error.fallback;
                    last = Some(error);
                    if stop {
                        break;
                    }
                }
            }
        }
        Err(Self::unavailable(last.as_ref()))
    }

    pub fn matching_glossary(&self, glossary: &Glossary, text: &str) -> Glossary {
        normalized_glossary(
            glossary,
            Some(text),
            self.settings.glossary_max_terms_in_prompt,
        )
        .unwrap_or_default()
    }

    fn with_glossary(&self, prompt: String, glossary: &Glossary) -> String {
        prompt
            + &glossary_prompt_block(glossary, self.settings.glossary_max_terms_in_prompt)
                .unwrap_or_default()
    }

    pub fn single_contract(&self, source: &str, target: &str, glossary: &Glossary) -> Contract {
        let prompt = self.with_glossary(system_prompt(source, target), glossary);
        Contract {
            prompt_hash: contract_hash(&json!([CONTRACT_VERSION, "single", prompt]))
                .expect("hashable"),
            protocol: SINGLE_PROTOCOL,
            context_hash: contract_hash(&json!([CONTRACT_VERSION, "no-context"]))
                .expect("hashable"),
        }
    }

    /// `_translate_text_operation`, used by every single-text path.
    pub async fn translate_text(
        &self,
        text: &str,
        source: &str,
        target: &str,
        max_retries: usize,
        budget: &WorkBudget,
        allow_cloud_fallback: bool,
        glossary: &Glossary,
    ) -> Result<(String, String), TranslateError> {
        budget.ensure_active()?;
        let system = self.with_glossary(
            system_prompt(source, target),
            &self.matching_glossary(glossary, text),
        );
        let cap = self.output_cap(text, self.settings.max_tokens);
        self.complete(
            text,
            &system,
            max_retries,
            cap,
            budget,
            allow_cloud_fallback,
        )
        .await
    }

    /// `translate_text_stream` with the consumer folded in as a sink.
    pub async fn translate_stream(
        &self,
        text: &str,
        source: &str,
        target: &str,
        budget: &WorkBudget,
        allow_cloud_fallback: bool,
        glossary: &Glossary,
        sink: &mut dyn DeltaSink,
    ) -> Result<(), TranslateError> {
        budget.ensure_active()?;
        let system = self.with_glossary(
            system_prompt(source, target),
            &self.matching_glossary(glossary, text),
        );
        let max_tokens = self.output_cap(text, self.settings.max_tokens);
        let mut last: Option<CallError> = None;
        for p in self.providers.eligible(allow_cloud_fallback) {
            if p.spec.protocol != Protocol::OpenAi {
                match self
                    .call_provider(
                        p,
                        text,
                        &system,
                        1,
                        self.settings.timeout,
                        max_tokens,
                        budget,
                    )
                    .await
                {
                    Ok(translated) => {
                        let identity = p.cache_identity();
                        sink.deliver(translated, &identity)
                            .await
                            .map_err(TranslateError::Sink)?;
                        return Ok(());
                    }
                    Err(Err(b)) => return Err(b.into()),
                    Err(Ok(error)) => {
                        let stop = !error.fallback;
                        last = Some(error);
                        if stop {
                            break;
                        }
                        continue;
                    }
                }
            }
            let mut recorded = false;
            let mut yielded = false;
            let permit = self.acquire_upstream(budget).await?;
            let result = self
                .stream_attempt(
                    p,
                    text,
                    &system,
                    max_tokens,
                    budget,
                    sink,
                    &mut recorded,
                    &mut yielded,
                )
                .await;
            drop(permit);
            match result {
                Ok(()) => {
                    CallStats::bump(&self.calls.successes);
                    return Ok(());
                }
                // GeneratorExit/consumer exceptions: no failure or success record.
                Err(StreamFailure::Sink(stop)) => return Err(TranslateError::Sink(stop)),
                Err(StreamFailure::Budget(b)) => {
                    if recorded {
                        CallStats::bump(&self.calls.failures);
                    }
                    return Err(b.into());
                }
                Err(StreamFailure::Other(failure)) => {
                    if recorded {
                        CallStats::bump(&self.calls.failures);
                    }
                    budget.ensure_active()?;
                    if yielded {
                        return Err(TranslateError::Provider {
                            code: "provider_stream_interrupted",
                            retry_after: None,
                        });
                    }
                    let error = match failure {
                        Failure::Tls | Failure::CustomConfig => CallError::new(0, false, false),
                        Failure::Request {
                            status,
                            transport,
                            retry_after,
                        } => {
                            let t = transient(status) || (status == 0 && transport);
                            if status == 429 {
                                CallStats::bump(&self.calls.rate_limited);
                            }
                            CallError {
                                status,
                                retryable: t,
                                fallback: t,
                                retry_after: if status == 429 { retry_after } else { None },
                            }
                        }
                        _ => CallError::new(0, false, true),
                    };
                    let stop = !error.fallback;
                    last = Some(error);
                    if stop {
                        break;
                    }
                }
            }
        }
        Err(Self::unavailable(last.as_ref()))
    }

    async fn stream_attempt(
        &self,
        p: &Provider,
        text: &str,
        system: &str,
        max_tokens: u64,
        budget: &WorkBudget,
        sink: &mut dyn DeltaSink,
        recorded: &mut bool,
        yielded: &mut bool,
    ) -> Result<(), StreamFailure> {
        budget
            .reserve_attempt(&format!("{text}{system}"), max_tokens)
            .map_err(StreamFailure::Budget)?;
        CallStats::bump(&self.calls.attempts);
        *recorded = true;
        let cap = self.settings.max_upstream_response_bytes;
        let pinned = if p.spec.local || p.name() == CUSTOM_PROVIDER_ID {
            Some(
                self.vet_endpoint(p, Some(budget))
                    .await
                    .map_err(StreamFailure::from)?,
            )
        } else {
            None
        };
        // The connect/header phase shares the budget's one absolute
        // deadline instead of getting a fresh per-call timeout.
        let timeout = Duration::from_secs(self.settings.timeout).min(budget.remaining());
        if timeout.is_zero() {
            return Err(StreamFailure::Budget(BudgetExceeded("deadline")));
        }
        let mut response = self
            .start_request(
                p,
                text,
                system,
                max_tokens,
                true,
                timeout,
                budget,
                pinned.as_deref(),
            )
            .await
            .map_err(StreamFailure::from)?;
        let mut filter = (!text.contains(THINK_OPEN)).then(|| ReasoningFilter::new(cap));
        let mut lines = LineSplitter::new(cap);
        let mut finished = false;
        let mut leading = String::new();
        let mut leading_bytes = 0usize;
        let mut ended = false;
        let mut done = false;
        loop {
            let line = match lines.next_line().map_err(StreamFailure::from)? {
                Some(line) => line,
                None if ended => break,
                None => {
                    // Bound each provider read by the budget's absolute
                    // remaining time; a stalled or drip-fed provider
                    // ends the attempt (and releases its upstream
                    // slot) at the deadline.
                    let remaining = budget.remaining();
                    if remaining.is_zero() {
                        return Err(StreamFailure::Budget(BudgetExceeded("deadline")));
                    }
                    let chunk = match tokio::time::timeout(remaining, response.chunk()).await {
                        Ok(result) => result.map_err(|e| StreamFailure::from(Failure::from(e)))?,
                        Err(_) => {
                            return Err(StreamFailure::Budget(BudgetExceeded("deadline")));
                        }
                    };
                    budget.ensure_active().map_err(StreamFailure::Budget)?;
                    match chunk {
                        Some(chunk) => {
                            lines.push(&chunk);
                            continue;
                        }
                        None => {
                            ended = true;
                            match lines.finish() {
                                Some(line) => line,
                                None => break,
                            }
                        }
                    }
                }
            };
            budget.ensure_active().map_err(StreamFailure::Budget)?;
            let delta = match parse_stream_line(&line, finished).map_err(StreamFailure::from)? {
                StreamEvent::Skip => continue,
                StreamEvent::Done => {
                    done = true;
                    break;
                }
                StreamEvent::Delta {
                    text,
                    finished: stop,
                } => {
                    finished = stop;
                    match text {
                        Some(text) => text,
                        None => continue,
                    }
                }
            };
            let filtered = match filter.as_mut() {
                Some(filter) => filter.push(delta).map_err(StreamFailure::from)?,
                None => Some(delta),
            };
            if let Some(delta) = filtered {
                self.emit(delta, p, sink, &mut leading, &mut leading_bytes, yielded)
                    .await?;
            }
        }
        // `[DONE]` returns directly; end of body runs the final budget check.
        if !done {
            budget.ensure_active().map_err(StreamFailure::Budget)?;
            if !finished {
                return Err(StreamFailure::from(ResponseError::Incomplete));
            }
        }
        if let Some(filter) = filter.as_mut()
            && let Some(delta) = filter.finish().map_err(StreamFailure::from)?
        {
            self.emit(delta, p, sink, &mut leading, &mut leading_bytes, yielded)
                .await?;
        }
        if !*yielded {
            return Err(StreamFailure::from(ResponseError::Invalid));
        }
        Ok(())
    }

    async fn emit(
        &self,
        delta: String,
        p: &Provider,
        sink: &mut dyn DeltaSink,
        leading: &mut String,
        leading_bytes: &mut usize,
        yielded: &mut bool,
    ) -> Result<(), StreamFailure> {
        if !*yielded && strip(&delta).is_empty() {
            *leading_bytes += delta.len();
            if *leading_bytes > self.settings.max_upstream_response_bytes {
                return Err(StreamFailure::from(ResponseError::TooLarge));
            }
            leading.push_str(&delta);
            return Ok(());
        }
        let delta = if leading.is_empty() {
            delta
        } else {
            std::mem::take(leading) + &delta
        };
        *yielded = true;
        let identity = p.cache_identity();
        sink.deliver(delta, &identity)
            .await
            .map_err(StreamFailure::Sink)
    }

    /// `translation_groups`: stable groups bounded by count and source tokens.
    pub fn groups(&self, texts: &[String]) -> Vec<Vec<usize>> {
        let size = self.settings.batch_size;
        let budget = self.settings.batch_source_token_budget;
        let work: Vec<usize> = texts
            .iter()
            .enumerate()
            .filter(|(_, t)| !strip(t).is_empty())
            .map(|(i, _)| i)
            .collect();
        if budget == 0 {
            return work.chunks(size).map(<[usize]>::to_vec).collect();
        }
        let mut groups = Vec::new();
        let mut current: Vec<usize> = Vec::new();
        let mut tokens = 0;
        for index in work {
            let paragraph = estimate_tokens(strip(&texts[index]));
            if !current.is_empty() && (current.len() >= size || tokens + paragraph > budget) {
                groups.push(std::mem::take(&mut current));
                tokens = 0;
            }
            current.push(index);
            tokens += paragraph;
        }
        if !current.is_empty() {
            groups.push(current);
        }
        groups
    }

    fn context_block(&self, texts: &[String], idxs: &[usize]) -> Option<String> {
        let window = self.settings.context_window;
        if window == 0 || idxs.is_empty() {
            return None;
        }
        let (first, last) = (idxs[0], idxs[idxs.len() - 1]);
        fn pick(range: &[String]) -> Vec<&str> {
            range
                .iter()
                .map(|t| strip(t))
                .filter(|t| !t.is_empty())
                .collect()
        }
        let before = pick(&texts[first.saturating_sub(window)..first]);
        let after = pick(
            &texts[(last + 1).min(texts.len())..(last + 1).saturating_add(window).min(texts.len())],
        );
        let mut sections = Vec::new();
        if !before.is_empty() {
            sections.push(format!("[CONTEXT BEFORE]\n{}", before.join("\n")));
        }
        if !after.is_empty() {
            sections.push(format!("[CONTEXT AFTER]\n{}", after.join("\n")));
        }
        if sections.is_empty() {
            return None;
        }
        Some(format!(
            "[CONTEXT] Surrounding story context — do NOT translate:\n{}",
            sections.join("\n\n")
        ))
    }

    fn group_glossary(&self, glossary: &Glossary, texts: &[String], idxs: &[usize]) -> Glossary {
        if glossary.is_empty() {
            return Vec::new();
        }
        let window = self.settings.context_window;
        let first = idxs[0].saturating_sub(window);
        let last = (idxs[idxs.len() - 1] + 1)
            .saturating_add(window)
            .min(texts.len());
        let mut parts: Vec<&str> = texts[first..idxs[0]].iter().map(String::as_str).collect();
        parts.extend(idxs.iter().map(|&i| texts[i].as_str()));
        parts.extend(
            texts[(idxs[idxs.len() - 1] + 1).min(texts.len())..last]
                .iter()
                .map(String::as_str),
        );
        self.matching_glossary(glossary, &parts.join("\n"))
    }

    fn singleton(&self, idxs: &[usize]) -> bool {
        idxs.len() == 1 && self.settings.context_window == 0
    }

    pub fn batch_contract(
        &self,
        texts: &[String],
        idxs: &[usize],
        source: &str,
        target: &str,
        glossary: &Glossary,
    ) -> Contract {
        if self.singleton(idxs) {
            return self.single_contract(
                source,
                target,
                &self.matching_glossary(glossary, &texts[idxs[0]]),
            );
        }
        let prompt = self.with_glossary(
            batch_system_prompt(source, target),
            &self.group_glossary(glossary, texts, idxs),
        );
        let context = self.context_block(texts, idxs);
        let semantic = json!({
            "segments": idxs.iter().map(|&i| strip(&texts[i])).collect::<Vec<_>>(),
            "context": context.unwrap_or_default(),
            "context_window": self.settings.context_window,
        });
        Contract {
            prompt_hash: contract_hash(&json!([CONTRACT_VERSION, "batch", prompt]))
                .expect("hashable"),
            protocol: SEGMENT_PROTOCOL,
            context_hash: contract_hash(&json!([CONTRACT_VERSION, semantic])).expect("hashable"),
        }
    }

    async fn translate_group(
        &self,
        texts: &[String],
        idxs: &[usize],
        source: &str,
        target: &str,
        budget: &WorkBudget,
        allow: bool,
        tracker: &RecoveryTracker,
        glossary: &Glossary,
    ) -> Result<Vec<BatchItem>, TranslateError> {
        if self.singleton(idxs) {
            let (text, provider) = self
                .translate_text(&texts[idxs[0]], source, target, 1, budget, allow, glossary)
                .await?;
            return Ok(vec![BatchItem::ok(text, provider, true)]);
        }
        budget.ensure_active()?;
        let context = self.context_block(texts, idxs);
        let system = self.with_glossary(
            batch_system_prompt(source, target),
            &self.group_glossary(glossary, texts, idxs),
        );
        let mut used = HashSet::new();
        for envelope_attempt in 0..2 {
            let mut ids = Vec::with_capacity(idxs.len());
            while ids.len() < idxs.len() {
                let candidate = random_hex16();
                if used.insert(candidate.clone()) {
                    ids.push(candidate);
                }
            }
            let segments: Vec<Value> = ids
                .iter()
                .zip(idxs)
                .map(|(id, &i)| {
                    Value::Object(
                        [
                            ("id".to_owned(), json!(id)),
                            ("text".to_owned(), json!(texts[i])),
                        ]
                        .into_iter()
                        .collect(),
                    )
                })
                .collect();
            let mut pairs = vec![
                ("protocol".to_owned(), json!(SEGMENT_PROTOCOL)),
                ("segments".to_owned(), Value::Array(segments)),
            ];
            if let Some(context) = &context {
                pairs.push(("context".to_owned(), json!(context)));
            }
            let combined = python_json_object(&pairs, JsonProfile::CompactUtf8)
                .expect("integer-free envelope");
            let cap = self.output_cap(&combined, self.settings.batch_max_tokens);
            let (output, provider) = self
                .complete(&combined, &system, 1, cap, budget, allow)
                .await?;
            if let Some(parsed) =
                parse_segment_envelope(&output, &ids, self.settings.max_upstream_response_bytes)
            {
                if envelope_attempt == 1 {
                    tracker.record(1);
                }
                return Ok(parsed
                    .into_iter()
                    .map(|t| BatchItem::ok(t, provider.clone(), true))
                    .collect());
            }
            if envelope_attempt == 0 {
                tracker.record(0);
            }
        }
        tracker.record(2);
        let mut recovered = Vec::with_capacity(idxs.len());
        for &i in idxs {
            match self
                .translate_text(&texts[i], source, target, 1, budget, allow, glossary)
                .await
            {
                Ok((text, provider)) => {
                    recovered.push(BatchItem::ok(text, provider, false));
                    tracker.record(3);
                }
                Err(TranslateError::Budget(b)) => return Err(b.into()),
                Err(error) => {
                    let (code, retry_after) = match error {
                        TranslateError::Provider { code, retry_after } => (code, retry_after),
                        _ => ("translation_failed", None),
                    };
                    recovered.push(BatchItem::failed(code, retry_after));
                    tracker.record(4);
                }
            }
        }
        Ok(recovered)
    }

    /// `translate_batch_detailed` for server-selected groups.
    pub async fn translate_batch(
        self: &Arc<Self>,
        texts: Arc<Vec<String>>,
        groups: Vec<Vec<usize>>,
        source: Arc<str>,
        target: Arc<str>,
        budget: &WorkBudget,
        allow: bool,
        tracker: Arc<RecoveryTracker>,
        glossary: Arc<Glossary>,
    ) -> Result<Vec<BatchItem>, BudgetExceeded> {
        let mut results = vec![BatchItem::ok(String::new(), String::new(), false); texts.len()];
        let mut pending = groups.into_iter();
        let mut running = JoinSet::new();
        let window = self.settings.max_concurrent.max(1);
        loop {
            while running.len() < window {
                let Some(idxs) = pending.next() else { break };
                let (this, texts, source, target, budget, tracker, glossary) = (
                    self.clone(),
                    texts.clone(),
                    source.clone(),
                    target.clone(),
                    budget.clone(),
                    tracker.clone(),
                    glossary.clone(),
                );
                running.spawn(async move {
                    let outcome = async {
                        budget.ensure_active()?;
                        this.translate_group(
                            &texts, &idxs, &source, &target, &budget, allow, &tracker, &glossary,
                        )
                        .await
                    }
                    .await;
                    let items = match outcome {
                        Ok(items) => Ok(items),
                        Err(TranslateError::Budget(b)) => {
                            budget.cancel(b.0);
                            Err(b)
                        }
                        Err(TranslateError::Provider { code, retry_after }) => Ok(idxs
                            .iter()
                            .map(|_| BatchItem::failed(code, retry_after))
                            .collect()),
                        Err(TranslateError::Sink(_)) => Ok(idxs
                            .iter()
                            .map(|_| BatchItem::failed("translation_failed", None))
                            .collect()),
                    };
                    (idxs, items)
                });
            }
            let Some(joined) = running.join_next().await else {
                break;
            };
            let (idxs, items) =
                joined.unwrap_or_else(|_| (Vec::new(), Err(BudgetExceeded("cancelled"))));
            match items {
                Ok(items) => {
                    for (j, index) in idxs.into_iter().enumerate() {
                        results[index] = items.get(j).cloned().unwrap_or_else(|| BatchItem {
                            text: "[TRANSLATION ERROR: missing segment]".into(),
                            ..BatchItem::ok(String::new(), String::new(), false)
                        });
                    }
                }
                Err(exceeded) => {
                    // In-flight provider calls finish detached; the cancelled
                    // budget prevents any new provider work.
                    running.detach_all();
                    return Err(exceeded);
                }
            }
        }
        Ok(results)
    }

    /// `check_backend_health` with its 15-second process cache.
    pub async fn backend_health(&self) -> Result<Vec<(String, Value)>, BudgetExceeded> {
        // Unlocked probes like the reference module cache: concurrent misses
        // may each probe; only the snapshot access is serialized.
        if let Some((at, data)) = self
            .health
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .as_ref()
            && at.elapsed() < HEALTH_TTL
        {
            return Ok(data.clone());
        }
        let budget = self.budget();
        let now = Instant::now();
        let mut health = vec![(
            format!("{} (primary)", self.providers.primary.name()),
            self.probe(&self.providers.primary, &budget).await?,
        )];
        if let Some(fallback) = &self.providers.fallback {
            health.push((
                format!("{} (fallback)", fallback.name()),
                self.probe(fallback, &budget).await?,
            ));
        }
        *self.health.lock().unwrap_or_else(|p| p.into_inner()) = Some((now, health.clone()));
        Ok(health)
    }

    async fn probe(&self, p: &Provider, budget: &WorkBudget) -> Result<Value, BudgetExceeded> {
        let start = Instant::now();
        match self
            .call_provider(
                p,
                "healthcheck",
                "Reply with OK only.",
                1,
                5,
                HEALTH_MAX_TOKENS,
                budget,
            )
            .await
        {
            Ok(_) => Ok(
                json!({"status": "ok", "latency_ms": start.elapsed().as_millis() as u64, "error": null}),
            ),
            Err(Err(b)) => Err(b),
            Err(Ok(_)) => {
                Ok(json!({"status": "error", "latency_ms": -1, "error": "provider_unavailable"}))
            }
        }
    }
}

enum StreamFailure {
    Budget(BudgetExceeded),
    Sink(SinkStop),
    Other(Failure),
}
impl From<Failure> for StreamFailure {
    fn from(failure: Failure) -> Self {
        match failure {
            Failure::Budget(b) => Self::Budget(b),
            other => Self::Other(other),
        }
    }
}
impl From<ResponseError> for StreamFailure {
    fn from(_: ResponseError) -> Self {
        Self::Other(Failure::Value)
    }
}

/// `_iter_sse_lines`: lazy newline framing with the per-line byte cap. Each
/// complete line is handed to the consumer before later lines are examined.
struct LineSplitter {
    pending: Vec<u8>,
    cap: usize,
}
impl LineSplitter {
    fn new(cap: usize) -> Self {
        Self {
            pending: Vec::new(),
            cap,
        }
    }
    fn push(&mut self, chunk: &[u8]) {
        self.pending.extend_from_slice(chunk);
    }
    /// The next complete line; `Ok(None)` when more input is needed.
    fn next_line(&mut self) -> Result<Option<Vec<u8>>, ResponseError> {
        match self.pending.iter().position(|&b| b == b'\n') {
            Some(newline) if newline > self.cap => Err(ResponseError::TooLarge),
            Some(newline) => {
                let mut line: Vec<u8> = self.pending.drain(..=newline).collect();
                line.pop();
                trim_cr(&mut line);
                Ok(Some(line))
            }
            None if self.pending.len() > self.cap => Err(ResponseError::TooLarge),
            None => Ok(None),
        }
    }
    fn finish(&mut self) -> Option<Vec<u8>> {
        if self.pending.is_empty() {
            return None;
        }
        let mut line = std::mem::take(&mut self.pending);
        trim_cr(&mut line);
        Some(line)
    }
}
fn trim_cr(line: &mut Vec<u8>) {
    while line.last() == Some(&b'\r') {
        line.pop();
    }
}

fn random_hex16() -> String {
    let mut bytes = [0u8; 16];
    getrandom::fill(&mut bytes).expect("operating system randomness");
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// Strict JSON object decoding that rejects duplicate keys at every depth.
fn no_duplicate_keys(value: &str) -> Option<Value> {
    use serde::de::{Deserialize, Deserializer, MapAccess, SeqAccess, Visitor};
    struct Strict(Value);
    impl<'de> Deserialize<'de> for Strict {
        fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
            struct V;
            impl<'de> Visitor<'de> for V {
                type Value = Strict;
                fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                    f.write_str("JSON")
                }
                fn visit_bool<E>(self, v: bool) -> Result<Strict, E> {
                    Ok(Strict(Value::Bool(v)))
                }
                fn visit_i64<E>(self, v: i64) -> Result<Strict, E> {
                    Ok(Strict(json!(v)))
                }
                fn visit_u64<E>(self, v: u64) -> Result<Strict, E> {
                    Ok(Strict(json!(v)))
                }
                fn visit_f64<E>(self, v: f64) -> Result<Strict, E> {
                    Ok(Strict(json!(v)))
                }
                fn visit_str<E>(self, v: &str) -> Result<Strict, E> {
                    Ok(Strict(Value::String(v.to_owned())))
                }
                fn visit_string<E>(self, v: String) -> Result<Strict, E> {
                    Ok(Strict(Value::String(v)))
                }
                fn visit_unit<E>(self) -> Result<Strict, E> {
                    Ok(Strict(Value::Null))
                }
                fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Strict, A::Error> {
                    let mut items = Vec::new();
                    while let Some(Strict(item)) = seq.next_element()? {
                        items.push(item);
                    }
                    Ok(Strict(Value::Array(items)))
                }
                fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Strict, A::Error> {
                    let mut object = serde_json::Map::new();
                    while let Some((key, Strict(value))) = map.next_entry::<String, Strict>()? {
                        if object.insert(key, value).is_some() {
                            return Err(serde::de::Error::custom("duplicate JSON key"));
                        }
                    }
                    Ok(Strict(Value::Object(object)))
                }
            }
            d.deserialize_any(V)
        }
    }
    serde_json::from_str::<Strict>(value).ok().map(|s| s.0)
}

/// `_parse_segment_envelope`: fail-closed mapping of a grouped response.
pub fn parse_segment_envelope(output: &str, ids: &[String], cap: usize) -> Option<Vec<String>> {
    if output.len() > cap {
        return None;
    }
    let body = no_duplicate_keys(output)?;
    if ids.iter().collect::<HashSet<_>>().len() != ids.len() {
        return None;
    }
    let object = body.as_object()?;
    if object.len() != 2 || object.get("protocol")?.as_str()? != SEGMENT_PROTOCOL {
        return None;
    }
    let translations = object.get("translations")?.as_array()?;
    if translations.len() != ids.len() {
        return None;
    }
    let mut parsed = Vec::with_capacity(ids.len());
    let mut bytes = 0;
    for (id, item) in ids.iter().zip(translations) {
        let item = item.as_object()?;
        if item.len() != 2 || item.get("id")?.as_str()? != id {
            return None;
        }
        let text = strip(item.get("text")?.as_str()?);
        if text.is_empty() {
            return None;
        }
        bytes += text.len();
        if bytes > cap {
            return None;
        }
        parsed.push(text.to_owned());
    }
    Some(parsed)
}

#[cfg(test)]
#[path = "translate_behavior_tests.rs"]
mod behavior_tests;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wire_url_failures_keep_the_reference_classes() {
        // `InvalidURL`/`InvalidSchema`/`InvalidHeader` are definitive
        // `RequestException`s, as is the candidate-only refusal of
        // header bytes hyper cannot represent (`UnrepresentableHeader`:
        // non-retryable and never fallback-eligible, so a local-only
        // request cannot fall back to a cloud provider); a plain
        // `ValueError` from the stdlib URL checks (`prepare_cookies`)
        // or the `putheader` latin-1 encode is definitive but
        // fallback-eligible.
        for error in [
            TransportError::InvalidUrl,
            TransportError::InvalidHeader,
            TransportError::UnrepresentableHeader,
        ] {
            assert!(matches!(
                Failure::from(error),
                Failure::Request {
                    status: 0,
                    transport: false,
                    retry_after: None,
                }
            ));
        }
        for error in [
            TransportError::LocationValue,
            TransportError::HeaderEncoding,
        ] {
            assert!(matches!(Failure::from(error), Failure::Value));
        }
    }

    #[test]
    fn segment_envelope_is_fail_closed() {
        let ids = vec!["a".to_owned(), "b".to_owned()];
        let good = r#"{"protocol":"cwa-translate-segments/v1","translations":[{"id":"a","text":" x "},{"id":"b","text":"y"}]}"#;
        assert_eq!(
            parse_segment_envelope(good, &ids, 1000),
            Some(vec!["x".into(), "y".into()])
        );
        for bad in [
            r#"{"protocol":"cwa-translate-segments/v1","translations":[{"id":"b","text":"x"},{"id":"a","text":"y"}]}"#,
            r#"{"protocol":"cwa-translate-segments/v1","translations":[{"id":"a","text":"x"}]}"#,
            r#"{"protocol":"cwa-translate-segments/v1","translations":[{"id":"a","text":"x"},{"id":"b","text":"  "}]}"#,
            r#"{"protocol":"cwa-translate-segments/v1","translations":[{"id":"a","text":"x","n":1},{"id":"b","text":"y"}]}"#,
            r#"{"protocol":"cwa-translate-segments/v1","protocol":"cwa-translate-segments/v1","translations":[]}"#,
            r#"{"protocol":"cwa-translate-segments/v1","translations":[{"id":"a","id":"a","text":"x"},{"id":"b","text":"y"}]}"#,
            r#"Here: {"protocol":"cwa-translate-segments/v1","translations":[]}"#,
            r#"{"protocol":"other","translations":[{"id":"a","text":"x"},{"id":"b","text":"y"}]}"#,
        ] {
            assert_eq!(parse_segment_envelope(bad, &ids, 1000), None, "{bad}");
        }
        // Reference vectors: trailing prose after valid JSON, an extra third
        // item, and a repeated id value (test_translation.py malformed set).
        let trailing = format!("{good}\ncommentary");
        let extra = r#"{"protocol":"cwa-translate-segments/v1","translations":[{"id":"a","text":"x"},{"id":"b","text":"y"},{"id":"c","text":"z"}]}"#;
        let repeated = r#"{"protocol":"cwa-translate-segments/v1","translations":[{"id":"a","text":"x"},{"id":"a","text":"poison"}]}"#;
        for bad in [trailing.as_str(), extra, repeated] {
            assert_eq!(parse_segment_envelope(bad, &ids, 1000), None, "{bad}");
        }
        // Marker-like ebook text is ordinary content and round-trips unchanged.
        let marker = r#"{"protocol":"cwa-translate-segments/v1","translations":[{"id":"a","text":"@@SEG 99@@ marker at the start"},{"id":"b","text":"x @@SEG 99@@ y @@SEG 99@@"}]}"#;
        assert_eq!(
            parse_segment_envelope(marker, &ids, 1000),
            Some(vec![
                "@@SEG 99@@ marker at the start".into(),
                "x @@SEG 99@@ y @@SEG 99@@".into()
            ])
        );
        assert_eq!(parse_segment_envelope(good, &ids, 1), None);
        assert_eq!(
            parse_segment_envelope(good, &["a".into(), "a".into()], 1000),
            None
        );
    }

    #[test]
    fn token_estimates_and_line_framing_match_reference() {
        assert_eq!(estimate_tokens(""), 1);
        assert_eq!(estimate_tokens("abcdefg"), 2);
        assert_eq!(estimate_tokens("漢字漢字"), 2);
        // The cap applies before trailing CRs are removed (newline index 9).
        let mut lines = LineSplitter::new(9);
        lines.push(b"data: x\r\r\n1234567890\nda");
        assert_eq!(lines.next_line(), Ok(Some(b"data: x".to_vec())));
        // The oversized second line is examined only after the first is consumed.
        assert_eq!(lines.next_line(), Err(ResponseError::TooLarge));
        let mut lines = LineSplitter::new(8);
        lines.push(b"da");
        assert_eq!(lines.next_line(), Ok(None));
        assert_eq!(lines.finish(), Some(b"da".to_vec()));
        let mut lines = LineSplitter::new(4);
        lines.push(b"12345");
        assert_eq!(lines.next_line(), Err(ResponseError::TooLarge));
    }

    #[tokio::test]
    async fn extreme_accepted_tunables_saturate_instead_of_panicking() {
        let env: crate::config::Environment = [
            ("LLM_PROVIDER", "local"),
            ("LLM_MODEL", "synthetic-model"),
            ("BT_LOCAL_URL", "http://127.0.0.1:1/v1/chat/completions"),
            ("BT_UPSTREAM_QUEUE_TIMEOUT", "1e20"),
            ("BT_CONTEXT_WINDOW", &usize::MAX.to_string()),
            ("BT_MAX_UPSTREAM_INFLIGHT", &usize::MAX.to_string()),
            ("BT_OUTPUT_TOKEN_FACTOR", "1e30"),
        ]
        .iter()
        .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
        .collect();
        let translator = Translator::new(
            TranslatorSettings::parse(&env).unwrap(),
            Providers::parse(&env).unwrap(),
        );
        assert_eq!(translator.output_cap("hello", 512), 512);
        let texts: Vec<String> = ["a", "b", "c"].map(str::to_owned).to_vec();
        assert!(translator.context_block(&texts, &[1]).is_some());
        let glossary = vec![("c".to_owned(), "C".to_owned())];
        assert_eq!(translator.group_glossary(&glossary, &texts, &[1]), glossary);
        let budget = translator.budget();
        assert!(translator.acquire_upstream(&budget).await.is_ok());
    }

    pub(super) fn custom_translator(endpoint: &str, fallback_url: &str) -> Translator {
        let mut env: crate::config::Environment = [
            ("LLM_PROVIDER", "openai-compatible"),
            ("LLM_MODEL", "synthetic-model"),
            ("LLM_CUSTOM_API_KEY", "synthetic-custom-key"),
            ("LLM_CUSTOM_ENDPOINT", endpoint),
            ("LLM_FALLBACK_PROVIDER", "local"),
            ("LLM_FALLBACK_MODEL", "synthetic-fallback"),
            ("BT_LOCAL_URL", fallback_url),
        ]
        .iter()
        .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
        .collect();
        let providers = match Providers::parse(&env) {
            Ok(valid) => valid,
            Err(error) => {
                assert_eq!(
                    error.to_string(),
                    "LLM custom endpoint must resolve only to public addresses"
                );
                // Exercise both later checks even for literals rejected by
                // configuration. Inject the address only in this test fixture.
                env.insert(
                    "LLM_CUSTOM_ENDPOINT".into(),
                    "https://provider.example.test/v1/chat/completions".into(),
                );
                let mut valid = Providers::parse(&env).unwrap();
                valid.primary.spec.endpoint =
                    crate::provider::custom_endpoint_shape(endpoint).unwrap();
                valid.primary.spec.url = endpoint.into();
                valid
            }
        };
        Translator::new(TranslatorSettings::parse(&env).unwrap(), providers)
    }

    #[tokio::test]
    async fn custom_endpoints_must_vet_to_public_addresses() {
        let local = "http://127.0.0.1:1/v1/chat/completions";
        // Literal hosts are checked without DNS; `localhost` resolves locally.
        for endpoint in [
            "https://10.0.0.1/v1/chat/completions",
            "https://[::1]:8443/v1/chat/completions",
            "https://localhost/v1/chat/completions",
        ] {
            assert!(
                custom_translator(endpoint, local)
                    .vet_custom_endpoints()
                    .await
                    .is_err(),
                "{endpoint}"
            );
        }
        assert!(
            custom_translator("https://8.8.8.8/v1/chat/completions", local)
                .vet_custom_endpoints()
                .await
                .is_ok()
        );
    }

    /// Startup vetting surfaces the reference's two distinct failures:
    /// a resolved non-public endpoint (configuration error) and a resolver
    /// failure (`_CustomEndpointDNSFailure: upstream DNS failed`).
    #[tokio::test]
    async fn startup_vetting_distinguishes_dns_failure_from_non_public() {
        let local = "http://127.0.0.1:1/v1/chat/completions";
        assert_eq!(
            custom_translator("https://10.0.0.1/v1/chat/completions", local)
                .vet_custom_endpoints()
                .await,
            Err("LLM custom endpoint must resolve only to public addresses")
        );
        // A ZWJ-only label fails IDNA2003 encoding before any DNS traffic.
        assert_eq!(
            custom_translator("https://\u{200D}.example/v1/chat/completions", local)
                .vet_custom_endpoints()
                .await,
            Err("upstream DNS failed")
        );
        // Scoped global literals vet by `is_global` without DNS: the scope
        // (including the literal `25eth0` of the `%25` form) is ignored.
        assert!(
            custom_translator(
                "https://[2001:4860:4860::8888%25eth0]/v1/chat/completions",
                local
            )
            .vet_custom_endpoints()
            .await
            .is_ok()
        );
        assert_eq!(
            custom_translator("https://[::1%25lo]/v1/chat/completions", local)
                .vet_custom_endpoints()
                .await,
            Err("LLM custom endpoint must resolve only to public addresses")
        );
    }

    #[tokio::test]
    async fn non_public_custom_resolution_is_fatal_and_skips_the_fallback() {
        // The local fallback would be eligible without consent; a custom
        // endpoint that vets to a private address must not fall through to it.
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let fallback = format!(
            "http://127.0.0.1:{}/v1/chat/completions",
            listener.local_addr().unwrap().port()
        );
        for endpoint in [
            "https://10.0.0.1/v1/chat/completions",
            "https://localhost/v1/chat/completions",
        ] {
            let translator = custom_translator(endpoint, &fallback);
            let budget = translator.budget();
            let result = translator
                .complete(
                    "Synthetic text.",
                    "Synthetic system.",
                    2,
                    64,
                    &budget,
                    false,
                )
                .await;
            assert!(
                matches!(result, Err(TranslateError::Provider { .. })),
                "{endpoint}"
            );
            // Reference order: the budget attempt is reserved before vetting,
            // the provider-call attempt is only recorded after vetting passes.
            assert_eq!(budget.snapshot().0, 1, "{endpoint}");
            assert_eq!(translator.calls.snapshot()["attempts"], 0, "{endpoint}");
        }
        let accepted = tokio::time::timeout(Duration::from_millis(200), listener.accept()).await;
        assert!(accepted.is_err(), "fallback provider was contacted");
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

    /// Loopback HTTP/1.1 server answering each request in order; returns
    /// the raw request heads and bodies it saw.
    async fn scripted(
        responses: Vec<(u16, &'static str)>,
    ) -> (u16, tokio::task::JoinHandle<Vec<String>>) {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let task = tokio::spawn(async move {
            let mut seen = Vec::new();
            for (status, body) in responses {
                let Ok(Ok((mut socket, _))) =
                    tokio::time::timeout(Duration::from_millis(500), listener.accept()).await
                else {
                    break;
                };
                let mut request = Vec::new();
                let mut buf = [0u8; 8192];
                loop {
                    let n = socket.read(&mut buf).await.unwrap();
                    request.extend_from_slice(&buf[..n]);
                    let text = String::from_utf8_lossy(&request).to_ascii_lowercase();
                    if let Some(end) = text.find("\r\n\r\n") {
                        let length = text[..end]
                            .lines()
                            .find_map(|l| l.strip_prefix("content-length: "))
                            .and_then(|v| v.trim().parse::<usize>().ok())
                            .unwrap_or(0);
                        if request.len() >= end + 4 + length || n == 0 {
                            break;
                        }
                    }
                    if n == 0 {
                        break;
                    }
                }
                seen.push(String::from_utf8_lossy(&request).into_owned());
                let reply = format!(
                    "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = socket.write_all(reply.as_bytes()).await;
            }
            seen
        });
        (port, task)
    }

    fn anthropic_on_loopback(port: u16) -> Translator {
        let env: crate::config::Environment = [
            ("LLM_PROVIDER", "anthropic"),
            ("LLM_MODEL", "synthetic-model"),
            ("LLM_API_KEY", "synthetic-anthropic-key"),
        ]
        .iter()
        .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
        .collect();
        let mut providers = Providers::parse(&env).unwrap();
        // Same adapter and protocol, redirected to a loopback test server.
        providers.primary.spec.endpoint = transport::Endpoint::new(
            transport::Scheme::Http,
            "127.0.0.1",
            Some(port),
            "/v1/messages",
        );
        Translator::new(TranslatorSettings::parse(&env).unwrap(), providers)
    }

    #[tokio::test]
    async fn anthropic_streams_as_one_whole_completion_without_retry() {
        let (port, server) = scripted(vec![(
            200,
            r#"{"content":[{"text":"  Texto sint\u00e9tico.  ","type":"text"}],"stop_reason":"end_turn"}"#,
        )])
        .await;
        let translator = anthropic_on_loopback(port);
        let budget = translator.budget();
        let mut sink = Collect(Vec::new());
        translator
            .translate_stream(
                "Synthetic input.",
                "English",
                "Spanish",
                &budget,
                false,
                &Vec::new(),
                &mut sink,
            )
            .await
            .unwrap();
        let namespace = translator.providers.primary.cache_identity();
        assert_eq!(sink.0, vec![("Texto sintético.".to_owned(), namespace)]);
        let seen = server.await.unwrap();
        assert_eq!(seen.len(), 1);
        let request = seen[0].to_ascii_lowercase();
        assert!(request.starts_with("post /v1/messages http/1.1\r\n"));
        assert!(request.contains("\r\nx-api-key: synthetic-anthropic-key\r\n"));
        assert!(request.contains("\r\nanthropic-version: 2023-06-01\r\n"));
        assert!(!request.contains("\"stream\""), "Anthropic is not streamed");

        // A transient failure is not retried on the stream path (one attempt).
        let (port, server) = scripted(vec![(503, "{}"), (503, "{}")]).await;
        let translator = anthropic_on_loopback(port);
        let budget = translator.budget();
        let mut sink = Collect(Vec::new());
        let result = translator
            .translate_stream(
                "Synthetic input.",
                "English",
                "Spanish",
                &budget,
                false,
                &Vec::new(),
                &mut sink,
            )
            .await;
        assert!(matches!(result, Err(TranslateError::Provider { .. })));
        assert!(sink.0.is_empty());
        assert_eq!(server.await.unwrap().len(), 1);
    }

    #[test]
    fn local_resolution_requires_every_address_to_be_approved() {
        let ip = |s: &str| s.parse::<IpAddr>().unwrap();
        let approved = "2a01:4f8::1".parse().unwrap();
        assert!(approved_local(
            &[
                ip("127.0.0.1"),
                ip("10.1.1.1"),
                ip("fd12::1"),
                ip("::1"),
                ip("::ffff:192.168.1.1"),
                ip("172.31.0.1")
            ],
            None
        ));
        assert!(approved_local(&[ip("2a01:4f8::1")], Some(approved)));
        assert!(!approved_local(&[], None));
        for other in [
            "8.8.8.8",
            "100.64.0.1",
            "169.254.169.254",
            "0.0.0.0",
            "::ffff:8.8.8.8",
            "2a01:4f8::2",
            "fe80::1",
            "ff00::1",
        ] {
            assert!(!approved_local(
                &[ip("192.168.0.1"), ip(other)],
                Some(approved)
            ));
        }
        for invalid in ["::1", "2a01:4f8::/32", "1.1.1.1", "2002::1", "invalid"] {
            let env = [("BT_LOCAL_ALLOWED_IPV6".to_owned(), invalid.to_owned())]
                .into_iter()
                .collect();
            assert!(Providers::parse(&env).is_err());
        }
    }

    #[tokio::test]
    async fn local_destination_is_pinned_before_post_and_stream() {
        let translator = locality_translator(&[
            (
                "BT_LOCAL_URL",
                "http://[2a01:4f8::1]:8000/v1/chat/completions",
            ),
            ("BT_LOCAL_ALLOWED_IPV6", "2a01:4f8::1"),
        ]);
        assert_eq!(
            translator
                .vet_endpoint(&translator.providers.primary, None)
                .await
                .ok()
                .unwrap(),
            vec!["2a01:4f8::1".parse::<IpAddr>().unwrap()]
        );
        let denied =
            locality_translator(&[("BT_LOCAL_URL", "http://8.8.8.8:8000/v1/chat/completions")]);
        assert!(matches!(
            denied.vet_endpoint(&denied.providers.primary, None).await,
            Err(Failure::CustomConfig)
        ));
        assert_eq!(denied.locality_warnings().await.len(), 1);
    }

    fn locality_translator(pairs: &[(&str, &str)]) -> Translator {
        let env: crate::config::Environment = pairs
            .iter()
            .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
            .collect();
        Translator::new(
            TranslatorSettings::parse(&env).unwrap(),
            Providers::parse(&env).unwrap(),
        )
    }

    #[tokio::test]
    async fn locality_warning_covers_the_local_fallback_role_only() {
        // A local fallback behind a remote primary is checked too.
        let translator = locality_translator(&[
            ("LLM_PROVIDER", "openai"),
            ("LLM_API_KEY", "synthetic-key"),
            ("LLM_MODEL", "synthetic-model"),
            ("LLM_FALLBACK_PROVIDER", "local"),
            ("LLM_FALLBACK_MODEL", "synthetic-fallback"),
            (
                "BT_LOCAL_URL",
                "http://[2606:4700:4700::1111]:8000/v1/chat/completions",
            ),
        ]);
        assert_eq!(translator.locality_warnings().await.len(), 1);
        assert!(matches!(
            translator
                .vet_endpoint(translator.providers.fallback.as_ref().unwrap(), None)
                .await,
            Err(Failure::CustomConfig)
        ));
        // Remote roles are never resolved or reported, even at a public address.
        let mut remote = locality_translator(&[
            ("LLM_PROVIDER", "openai"),
            ("LLM_API_KEY", "synthetic-key"),
            ("LLM_MODEL", "synthetic-model"),
            ("LLM_FALLBACK_PROVIDER", "local"),
            ("LLM_FALLBACK_MODEL", "synthetic-fallback"),
            ("BT_LOCAL_URL", "http://10.0.0.5:8000/v1/chat/completions"),
        ]);
        remote.providers.primary.spec.endpoint = transport::Endpoint::new(
            transport::Scheme::Https,
            "8.8.8.8",
            None,
            "/v1/chat/completions",
        );
        assert!(remote.locality_warnings().await.is_empty());
    }

    #[tokio::test]
    async fn unresolvable_local_host_is_blocked_even_when_resolver_is_saturated() {
        let translator = locality_translator(&[
            ("LLM_PROVIDER", "local"),
            ("LLM_MODEL", "synthetic-model"),
            (
                "BT_LOCAL_URL",
                "http://llm.example.test:8000/v1/chat/completions",
            ),
        ]);
        // With all bounded resolver slots busy the lookup cannot complete.
        let _held = translator
            .local_dns
            .clone()
            .acquire_many_owned(translator.local_dns.available_permits() as u32)
            .await
            .unwrap();
        assert_eq!(translator.local_dns.available_permits(), 0);
        let started = Instant::now();
        assert_eq!(translator.locality_warnings().await.len(), 1);
        assert!(matches!(
            translator
                .vet_endpoint(&translator.providers.primary, None)
                .await,
            Err(Failure::CustomConfig)
        ));
        assert!(started.elapsed() < Duration::from_secs(1));
    }
}
