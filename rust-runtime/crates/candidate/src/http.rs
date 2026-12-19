//! Candidate-only HTTP shell. M2 storage, M3 translation and M4 reader
//! authentication are explicit synthetic opt-ins.
use crate::{
    admission::Admission,
    auth::{
        AuthError, AuthKeys, Authenticator, HttpAuthority, Identity, Mode, ProxyTrust, wsgi_header,
    },
    cleanup_token::CleanupCredential,
    config::{Config, M2Policy, py_trim},
    m3_http::{self, M3State},
    metrics::Metrics,
    persistence::Subject,
    runtime::Peer,
    storage_worker::StorageHandle,
};
use axum::{
    Json, Router,
    body::{Body, HttpBody, to_bytes},
    extract::{ConnectInfo, Request, State},
    http::{HeaderMap, HeaderValue, Method, StatusCode, header},
    middleware::{self, Next},
    response::{IntoResponse, Response},
};
use futures_util::Stream;
use serde_json::{Map, Value, json, value::RawValue};
use std::{
    collections::BTreeMap,
    error::Error,
    pin::Pin,
    sync::{Arc, OnceLock},
    task::{Context, Poll},
    time::{Duration, Instant},
};
use tokio::sync::Semaphore;
use uuid::Uuid;

pub const CANDIDATE_VERSION: &str = concat!("rust-candidate-", env!("CARGO_PKG_VERSION"));

struct AppState {
    config: Config,
    auth: Authenticator,
    proxy: ProxyTrust,
    cleanup: CleanupCredential,
    admission: Admission,
    handlers: Arc<Semaphore>,
    m2: Option<(M2Policy, StorageHandle)>,
    metrics: Arc<Metrics>,
    m3: Option<Arc<M3State>>,
}

#[derive(Clone)]
struct RequestContext {
    id: Uuid,
    /// The authenticated, opaque tenant (absent only for public routes,
    /// preflight and the reader-session exchange).
    subject: Option<Subject>,
    peer: Option<String>,
}

pub(crate) fn json_error(
    status: StatusCode,
    error: impl Into<String>,
    id: Option<Uuid>,
) -> Response {
    let mut body = json!({"error": error.into()});
    if let Some(id) = id {
        body["request_id"] = json!(id.to_string());
    }
    (status, Json(body)).into_response()
}

fn limited(scope: &'static str, retry_after: usize, id: Uuid) -> Response {
    let body = json!({"error": "rate_limited", "retry_after": retry_after,
        "retry_safe": true, "scope": scope, "request_id": id.to_string()});
    let mut response = (StatusCode::TOO_MANY_REQUESTS, Json(body)).into_response();
    if let Ok(value) = HeaderValue::from_str(&retry_after.to_string()) {
        response.headers_mut().insert(header::RETRY_AFTER, value);
    }
    response
}

fn public(path: &str) -> bool {
    matches!(path, "/ping" | "/health" | "/ready")
}
fn api_exempt(path: &str) -> bool {
    public(path) || matches!(path, "/stats" | "/metrics")
}

fn single_header<'a>(headers: &'a HeaderMap, name: &'static str) -> Option<&'a HeaderValue> {
    let mut values = headers.get_all(name).iter();
    let first = values.next()?;
    if values.next().is_some() {
        None
    } else {
        Some(first)
    }
}

fn common_headers(
    response: &mut Response,
    id: Uuid,
    allowed_origin: Option<HeaderValue>,
    credentials: bool,
) {
    let headers = response.headers_mut();
    headers.insert(
        "X-Request-ID",
        HeaderValue::from_str(&id.to_string()).expect("UUID is ASCII"),
    );
    if let Some(origin) = allowed_origin {
        headers.insert(header::ACCESS_CONTROL_ALLOW_ORIGIN, origin);
        headers.insert(
            header::ACCESS_CONTROL_ALLOW_HEADERS,
            HeaderValue::from_static("Content-Type, X-BT-Token"),
        );
        headers.insert(
            header::ACCESS_CONTROL_ALLOW_METHODS,
            HeaderValue::from_static("GET, POST, DELETE, OPTIONS"),
        );
        headers.insert(
            header::ACCESS_CONTROL_EXPOSE_HEADERS,
            HeaderValue::from_static("X-Request-ID, Retry-After"),
        );
        headers.insert(header::VARY, HeaderValue::from_static("Origin"));
        if credentials {
            headers.insert(
                header::ACCESS_CONTROL_ALLOW_CREDENTIALS,
                HeaderValue::from_static("true"),
            );
        }
    }
}

/// Signals handler-permit release when a streaming body finishes or is
/// dropped (client disconnect). Dropping the sender — explicitly on
/// end-of-stream, or with the stream itself — resolves the releaser.
struct HandlerPermitStream<S> {
    inner: S,
    release: Option<tokio::sync::oneshot::Sender<()>>,
}

impl<S: Stream + Unpin> Stream for HandlerPermitStream<S> {
    type Item = S::Item;
    fn poll_next(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        match Pin::new(&mut self.inner).poll_next(cx) {
            Poll::Ready(None) => {
                self.release.take();
                Poll::Ready(None)
            }
            other => other,
        }
    }
}

async fn middleware_entry(
    State(state): State<Arc<AppState>>,
    mut request: Request,
    next: Next,
) -> Response {
    let started = Instant::now();
    let id = Uuid::new_v4();
    let origin = single_header(request.headers(), "origin")
        .filter(|v| {
            v.to_str()
                .is_ok_and(|text| state.config.allowed_origins.contains(text))
        })
        .cloned();
    let credentials = state.auth.mode.cookie_session();
    // Bounded active handlers. Wait for a slot rather than adding a
    // candidate-specific admission status or exempting health.
    let Ok(permit) = state.handlers.clone().acquire_owned().await else {
        let mut response = json_error(
            StatusCode::INTERNAL_SERVER_ERROR,
            "internal_error",
            Some(id),
        );
        common_headers(&mut response, id, origin, credentials);
        return response;
    };
    let path = request.uri().path().to_owned();
    let method = request.method().clone();
    let method_string = method.as_str().to_owned();
    let preflight = method == Method::OPTIONS;
    let peer = request
        .extensions()
        .get::<ConnectInfo<Peer>>()
        .map(|x| x.0.0.ip().to_string());
    let mode = state.auth.mode;
    let internal = || {
        json_error(
            StatusCode::INTERNAL_SERVER_ERROR,
            "internal_error",
            Some(id),
        )
    };
    let mut rejection = None;
    // Cookie-backed browser modes require the exact configured public
    // Origin before any unsafe operation reaches an authority or a tenant.
    if matches!(
        method,
        Method::POST | Method::PUT | Method::PATCH | Method::DELETE
    ) && mode.browser()
        && wsgi_header(request.headers(), "origin").unwrap_or_default()
            != state.config.auth.public_origin
    {
        state.metrics.outcome("csrf_rejected");
        rejection = Some(json_error(StatusCode::FORBIDDEN, "forbidden", Some(id)));
    }
    let session_exchange =
        mode == Mode::ReaderSession && path == "/session" && method == Method::POST;
    let protected = !preflight && !public(&path) && !session_exchange;
    let mut subject = None;
    let mut rate_key = None;
    if rejection.is_none() && protected {
        match &peer {
            None => rejection = Some(internal()),
            Some(peer) => {
                // Admit by the spoof-resistant observed client before any
                // external authority sees the credential.
                let client = state.proxy.client_ip(peer, request.headers()).await;
                match state.admission.auth_slot(&client) {
                    None => {
                        state.metrics.outcome("auth_rate_limited");
                        rejection = Some(limited("auth_admission", state.config.retry_after, id));
                    }
                    Some(reservation) => {
                        // As the reference handler thread, authentication runs
                        // to completion and holds the client's in-flight slot
                        // even if this request is abandoned.
                        let task_state = Arc::clone(&state);
                        let (task_peer, headers) = (peer.clone(), request.headers().clone());
                        let outcome = tokio::spawn(async move {
                            let outcome =
                                authenticate_request(&task_state, &task_peer, &headers).await;
                            drop(reservation);
                            outcome
                        })
                        .await
                        .unwrap_or(Err(AuthError::Unavailable));
                        match outcome {
                            Ok(identity) => {
                                rate_key =
                                    Some(if identity.subject == Subject::legacy_anonymous() {
                                        format!(
                                            "authenticated:legacy-anonymous:{}",
                                            state.proxy.client_ip(peer, request.headers()).await
                                        )
                                    } else {
                                        format!("authenticated:{}", identity.subject.as_str())
                                    });
                                subject = Some(identity.subject);
                            }
                            Err(AuthError::Rejected) => {
                                state.metrics.outcome("auth_rejected");
                                rejection = Some(json_error(
                                    StatusCode::UNAUTHORIZED,
                                    "unauthorized",
                                    Some(id),
                                ));
                            }
                            Err(AuthError::Unavailable) => {
                                state.metrics.outcome("auth_unavailable");
                                rejection = Some(json_error(
                                    StatusCode::SERVICE_UNAVAILABLE,
                                    "authentication_unavailable",
                                    Some(id),
                                ));
                            }
                        }
                    }
                }
            }
        }
    }
    if rejection.is_none() && !preflight && !api_exempt(&path) {
        let key = match (rate_key, &peer) {
            (Some(key), _) => Some(key),
            (None, Some(peer)) => Some(state.proxy.client_ip(peer, request.headers()).await),
            (None, None) => None,
        };
        rejection = match key {
            Some(key) if state.admission.api_slot(&key) => None,
            Some(_) => {
                state.metrics.outcome("api_rate_limited");
                Some(limited("api_admission", state.config.retry_after, id))
            }
            None => Some(internal()),
        };
    }
    let head = method == Method::HEAD;
    request
        .extensions_mut()
        .insert(RequestContext { id, subject, peer });
    let mut response = match rejection {
        Some(response) => response,
        None => next.run(request).await,
    };
    common_headers(&mut response, id, origin, credentials);
    if !public(&path) {
        response
            .headers_mut()
            .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    }
    state.metrics.http_response(response.status().as_u16());
    if head {
        if !response.headers().contains_key(header::CONTENT_LENGTH)
            && let Some(length) = response.body().size_hint().exact()
        {
            response
                .headers_mut()
                .insert(header::CONTENT_LENGTH, HeaderValue::from(length));
        }
        *response.body_mut() = Body::empty();
    } else if response
        .headers()
        .get(header::CONTENT_TYPE)
        .is_some_and(|v| v.as_bytes().starts_with(b"text/event-stream"))
    {
        // A streaming response occupies its handler slot until the body
        // ends or the client disconnects, as a reference gthread worker
        // does — but never past the one stream deadline. The permit
        // moves to a bounded releaser task: it is dropped when the body
        // signals completion/disconnect, or when the deadline passes,
        // so a body held without reads cannot retain the slot forever.
        let body = std::mem::take(response.body_mut());
        let bound = state
            .m3
            .as_ref()
            .map(|m3| m3.stream_total())
            .unwrap_or_else(|| {
                Duration::try_from_secs_f64(state.config.request_deadline + 60.0)
                    .unwrap_or(Duration::MAX)
            });
        let stream_start = response
            .extensions()
            .get::<m3_http::StreamStart>()
            .map_or_else(Instant::now, |value| value.0);
        let (release_tx, release_rx) = tokio::sync::oneshot::channel::<()>();
        tokio::spawn(async move {
            let _permit = permit;
            let _ = tokio::time::timeout(bound.saturating_sub(stream_start.elapsed()), release_rx)
                .await;
        });
        let stream = HandlerPermitStream {
            inner: body.into_data_stream(),
            release: Some(release_tx),
        };
        *response.body_mut() = Body::from_stream(stream);
    }
    crate::diag::log_request(
        id,
        match method_string.as_str() {
            "GET" | "HEAD" | "POST" | "PUT" | "PATCH" | "DELETE" | "OPTIONS" => {
                method_string.as_str()
            }
            _ => "OTHER",
        },
        if route_methods(&path).is_some() {
            &path
        } else {
            "<unmatched>"
        },
        response.status().as_u16(),
        started.elapsed().as_millis(),
    );
    response
}

/// The CWA-style binding (cookie modes), then the selected authority.
async fn authenticate_request(
    state: &AppState,
    peer: &str,
    headers: &HeaderMap,
) -> Result<Identity, AuthError> {
    let binding = if state.auth.mode.cookie_session() {
        Some(state.proxy.binding(peer, headers).await?)
    } else {
        None
    };
    state
        .auth
        .authenticate(headers, peer, binding.as_ref())
        .await
}

/// `_token_matches` against the operator credential (`BT_API_TOKEN`, else
/// the persisted cleanup token).
fn operator_credential(
    state: &AppState,
    headers: &HeaderMap,
    id: Uuid,
    unavailable: &'static str,
) -> Result<(), Response> {
    let expected = state
        .cleanup
        .get()
        .map_err(|_| json_error(StatusCode::SERVICE_UNAVAILABLE, unavailable, Some(id)))?;
    let provided = wsgi_header(headers, "x-bt-token").unwrap_or_default();
    let matches = !provided.is_empty()
        && !expected.is_empty()
        && provided.chars().count() <= 4096
        && expected.chars().count() <= 4096
        && provided.is_ascii()
        && crate::auth::constant_eq(provided.as_bytes(), expected.as_bytes());
    if matches {
        Ok(())
    } else {
        Err(json_error(
            StatusCode::UNAUTHORIZED,
            "Unauthorized",
            Some(id),
        ))
    }
}

/// `POST, DELETE /session` (reader_session mode).
async fn session(
    state: &AppState,
    broker: &crate::reader_session::Broker,
    request: Request,
    context: &RequestContext,
) -> Response {
    let id = context.id;
    let Some(peer) = context.peer.clone() else {
        return json_error(
            StatusCode::INTERNAL_SERVER_ERROR,
            "internal_error",
            Some(id),
        );
    };
    let headers = request.headers().clone();
    let unauthorized = || json_error(StatusCode::UNAUTHORIZED, "unauthorized", Some(id));
    let Ok(binding) = state.proxy.binding(&peer, &headers).await else {
        return unauthorized();
    };
    let no_store = |mut response: Response, cookie: &str| {
        let headers = response.headers_mut();
        if let Ok(value) = HeaderValue::from_str(cookie) {
            headers.insert(header::SET_COOKIE, value);
        }
        headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
        response
    };
    if request.method() == Method::DELETE {
        return match broker.revoke(&headers, &binding) {
            Err(_) => unauthorized(),
            Ok(()) => no_store(
                Json(json!({"status": "revoked", "request_id": id.to_string()})).into_response(),
                &broker.clear_cookie(),
            ),
        };
    }
    // The credential travels in Authorization or Cookie; a body would only
    // widen the sensitive parser surface.
    let declared = headers
        .get(header::CONTENT_LENGTH)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.trim().parse::<u64>().ok());
    if declared.is_some_and(|n| n != 0) {
        return json_error(StatusCode::BAD_REQUEST, "bad_request", Some(id));
    }
    match to_bytes(request.into_body(), state.config.max_content_length).await {
        Ok(body) if body.is_empty() => {}
        Ok(_) => return json_error(StatusCode::BAD_REQUEST, "bad_request", Some(id)),
        Err(_) => return body_limit(&state.config, id),
    }
    let client = state.proxy.client_ip(&peer, &headers).await;
    let Some(reservation) = state.admission.auth_slot(&client) else {
        return limited("auth_admission", state.config.retry_after, id);
    };
    let result = broker.exchange(&headers, &binding).await;
    drop(reservation);
    match result {
        Err(crate::reader_session::BrokerError::Rejected) => unauthorized(),
        Err(crate::reader_session::BrokerError::Unavailable) => json_error(
            StatusCode::SERVICE_UNAVAILABLE,
            "authentication_unavailable",
            Some(id),
        ),
        Ok(issue) => {
            let mut response = no_store(
                Json(json!({
                    "status": "ok",
                    "expires_in": issue.expires_in,
                    "reader_type": broker.settings.reader_type,
                    "reader_version": broker.settings.reader_version,
                    "request_id": id.to_string(),
                }))
                .into_response(),
                &issue.set_cookie,
            );
            response
                .headers_mut()
                .insert(header::PRAGMA, HeaderValue::from_static("no-cache"));
            response
        }
    }
}

fn route_methods(path: &str) -> Option<&'static [&'static str]> {
    match path {
        "/ping" | "/health" | "/ready" | "/health/deep" | "/provider-policy" | "/stats"
        | "/metrics" | "/feedback/summary" | "/export/limits" => Some(&["GET", "HEAD", "OPTIONS"]),
        "/translate" | "/translate/batch" | "/translate/stream" | "/export/epub" | "/feedback"
        | "/cache/cleanup" => Some(&["POST", "OPTIONS"]),
        "/glossary" => Some(&["GET", "HEAD", "POST", "DELETE", "OPTIONS"]),
        "/session" => Some(&["POST", "DELETE", "OPTIONS"]),
        _ => None,
    }
}

fn health(path: &str, id: Uuid) -> Response {
    let body = if path == "/ping" {
        json!({"status": "ok"})
    } else {
        json!({"status": "ok", "service": "book-translator", "version": CANDIDATE_VERSION,
            "request_id": id.to_string()})
    };
    Json(body).into_response()
}

fn unavailable(id: Uuid) -> Response {
    json_error(
        StatusCode::NOT_IMPLEMENTED,
        "candidate_not_implemented",
        Some(id),
    )
}

async fn dispatch(State(state): State<Arc<AppState>>, request: Request) -> Response {
    let Some(context) = request.extensions().get::<RequestContext>().cloned() else {
        return json_error(StatusCode::INTERNAL_SERVER_ERROR, "internal_error", None);
    };
    let path = request.uri().path().to_owned();
    let path = path.as_str();
    let Some(methods) = route_methods(path) else {
        return json_error(StatusCode::NOT_FOUND, "not_found", Some(context.id));
    };
    if !methods.contains(&request.method().as_str()) {
        return json_error(
            StatusCode::METHOD_NOT_ALLOWED,
            "method_not_allowed",
            Some(context.id),
        );
    }
    if request.method() == Method::OPTIONS {
        return (
            StatusCode::OK,
            [
                (header::CONTENT_TYPE, "text/html; charset=utf-8"),
                (header::ALLOW, &methods.join(", ")),
            ],
            "",
        )
            .into_response();
    }
    if public(path) {
        return health(path, context.id);
    }
    if path == "/session" {
        return match &state.auth.broker {
            Some(broker) => session(&state, broker, request, &context).await,
            // Only reader_session mode has a session broker.
            None => json_error(StatusCode::NOT_FOUND, "not_found", Some(context.id)),
        };
    }
    let Some(subject) = context.subject.clone() else {
        return json_error(StatusCode::UNAUTHORIZED, "unauthorized", Some(context.id));
    };
    let tenant = subject.as_str();
    if matches!(
        path,
        "/translate" | "/translate/batch" | "/translate/stream"
    ) {
        let batch = path == "/translate/batch";
        let policy = state.m3.as_ref().map(|m3| m3.policy());
        let data =
            match validate_translation(request, &state.config, context.id, batch, policy.as_ref())
                .await
            {
                Ok(data) => data,
                Err(response) => return response,
            };
        let (Some(m3), Some((_, storage))) = (&state.m3, &state.m2) else {
            return unavailable(context.id);
        };
        let ctx = m3_http::Context {
            m3,
            storage,
            metrics: &state.metrics,
            config: &state.config,
            id: context.id,
            tenant,
        };
        return match path {
            "/translate" => m3_http::translate(ctx, data).await,
            "/translate/stream" => m3_http::translate_stream(ctx, data).await,
            _ => m3_http::translate_batch(ctx, data).await,
        };
    }
    if let (Some(m3), Some((_, storage))) = (&state.m3, &state.m2)
        && matches!(
            path,
            "/provider-policy" | "/health/deep" | "/stats" | "/metrics"
        )
    {
        if (path == "/health/deep"
            || (state.auth.mode.browser() && matches!(path, "/stats" | "/metrics")))
            && let Err(response) = operator_credential(
                &state,
                request.headers(),
                context.id,
                "operator_credential_unavailable",
            )
        {
            return response;
        }
        let ctx = m3_http::Context {
            m3,
            storage,
            metrics: &state.metrics,
            config: &state.config,
            id: context.id,
            tenant,
        };
        return match path {
            "/provider-policy" => m3_http::provider_policy(&ctx),
            "/health/deep" => m3_http::deep_health(ctx).await,
            "/stats" => m3_http::stats(ctx).await,
            _ => m3_http::metrics(&ctx),
        };
    }
    if let Some((policy, storage)) = &state.m2
        && matches!(
            path,
            "/export/epub"
                | "/export/limits"
                | "/glossary"
                | "/feedback"
                | "/feedback/summary"
                | "/cache/cleanup"
        )
    {
        if path == "/cache/cleanup"
            && let Err(response) = operator_credential(
                &state,
                request.headers(),
                context.id,
                "cleanup_credential_unavailable",
            )
        {
            return response;
        }
        let invalidates_stats = path == "/cache/cleanup"
            || (path == "/glossary" && matches!(*request.method(), Method::POST | Method::DELETE));
        let response =
            crate::m2_http::dispatch(request, &state.config, *policy, storage, context.id, tenant)
                .await;
        if invalidates_stats
            && response.status().is_success()
            && let Some(m3) = &state.m3
        {
            m3.invalidate_stats();
        }
        return response;
    }
    unavailable(context.id)
}

fn language_list() -> &'static Vec<String> {
    static LANGUAGES: OnceLock<Vec<String>> = OnceLock::new();
    LANGUAGES.get_or_init(|| {
        serde_json::from_str(include_str!("languages.json")).expect("pinned language list")
    })
}

pub(crate) fn validate_languages(data: &Map<String, Value>) -> Result<(), String> {
    let source = data
        .get("source_lang")
        .map_or(Some("English"), Value::as_str);
    let target = data
        .get("target_lang")
        .map_or(Some("Spanish"), Value::as_str);
    let (Some(source), Some(target)) = (source, target) else {
        return Err("'source_lang' and 'target_lang' must be strings".into());
    };
    let langs = language_list();
    let mut invalid = vec![];
    if !langs.iter().any(|lang| lang == source) {
        invalid.push(format!("source_lang '{source}'"));
    }
    if !langs.iter().any(|lang| lang == target) {
        invalid.push(format!("target_lang '{target}'"));
    }
    if invalid.is_empty() {
        return Ok(());
    }
    let supported = langs
        .iter()
        .map(|lang| format!("'{lang}'"))
        .collect::<Vec<_>>()
        .join(", ");
    Err(format!(
        "Invalid language(s): {}. Valid: [{}]",
        invalid.join(", "),
        supported
    ))
}

pub(crate) fn validate_scope(data: &Map<String, Value>, max_chars: usize) -> Result<(), String> {
    for field in ["book_id", "chapter_id"] {
        let raw = data.get(field).map_or(Some("unscoped"), Value::as_str);
        let Some(value) = raw.map(py_trim).filter(|s| !s.is_empty()) else {
            return Err(format!("'{field}' must be a non-empty string"));
        };
        if value.chars().count() > max_chars {
            return Err(format!("'{field}' exceeds the {max_chars}-character limit"));
        }
        if value.chars().any(|c| (c as u32) < 32 || c == '\u{7f}') {
            return Err(format!("'{field}' contains control characters"));
        }
    }
    Ok(())
}

pub(crate) fn body_limit(config: &Config, id: Uuid) -> Response {
    json_error(
        StatusCode::PAYLOAD_TOO_LARGE,
        format!(
            "Request body exceeds the {}-byte limit",
            config.max_content_length
        ),
        Some(id),
    )
}

// serde_json's strict string decoder rejects lone UTF-16 surrogates before
// field validation. RawValue can retain a syntactically valid JSON value
// without decoding its strings. Use it only for diagnostics after strict
// parsing fails; never pass invalid text to application work.
fn invalid_unicode_diagnostic(
    bytes: &[u8],
    batch: bool,
    config: &Config,
) -> Option<(StatusCode, String)> {
    let object: BTreeMap<String, Box<RawValue>> = serde_json::from_slice(bytes).ok()?;
    if batch {
        let paragraphs: Vec<Box<RawValue>> =
            serde_json::from_str(object.get("paragraphs")?.get()).ok()?;
        if paragraphs.len() > config.max_batch_paragraphs {
            return Some((
                StatusCode::PAYLOAD_TOO_LARGE,
                format!(
                    "Too many paragraphs ({}); max {} per request",
                    paragraphs.len(),
                    config.max_batch_paragraphs
                ),
            ));
        }
        if paragraphs.iter().any(|p| !p.get().starts_with('"')) {
            return Some((
                StatusCode::BAD_REQUEST,
                "All 'paragraphs' entries must be strings".to_owned(),
            ));
        }
        paragraphs
            .iter()
            .position(|p| serde_json::from_str::<String>(p.get()).is_err())
            .map(|index| {
                (
                    StatusCode::BAD_REQUEST,
                    format!("Paragraph {index} contains invalid Unicode"),
                )
            })
    } else {
        let text = object.get("text")?.get();
        (text.starts_with('"') && serde_json::from_str::<String>(text).is_err()).then(|| {
            (
                StatusCode::BAD_REQUEST,
                "'text' contains invalid Unicode".to_owned(),
            )
        })
    }
}

async fn validate_translation(
    request: Request,
    config: &Config,
    id: Uuid,
    batch: bool,
    current_policy: Option<&Value>,
) -> Result<Map<String, Value>, Response> {
    let bad = |message| Err(json_error(StatusCode::BAD_REQUEST, message, None));
    let content_type = request
        .headers()
        .get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.split(';').next())
        .map(str::trim)
        .unwrap_or("")
        .to_ascii_lowercase();
    if content_type != "application/json"
        && !(content_type.starts_with("application/") && content_type.ends_with("+json"))
    {
        return bad("Request body must be a JSON object");
    }
    if request
        .headers()
        .get(header::CONTENT_LENGTH)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.parse::<u64>().ok())
        .is_some_and(|n| n > config.max_content_length as u64)
    {
        return Err(body_limit(config, id));
    }
    let Ok(read_deadline) = Duration::try_from_secs_f64(config.request_deadline) else {
        return Err(json_error(
            StatusCode::INTERNAL_SERVER_ERROR,
            "internal_error",
            Some(id),
        ));
    };
    let bytes = match tokio::time::timeout(
        read_deadline,
        to_bytes(request.into_body(), config.max_content_length),
    )
    .await
    {
        Ok(Ok(bytes)) => bytes,
        Err(_) => {
            return Err(json_error(
                StatusCode::REQUEST_TIMEOUT,
                "candidate_request_timeout",
                Some(id),
            ));
        }
        Ok(Err(error)) => {
            if error
                .source()
                .is_some_and(|e| e.is::<http_body_util::LengthLimitError>())
            {
                return Err(body_limit(config, id));
            }
            return bad("Request body must be a JSON object");
        }
    };
    let data = match serde_json::from_slice::<Value>(&bytes) {
        Ok(Value::Object(data)) => data,
        Err(_) => {
            if let Some((status, diagnostic)) = invalid_unicode_diagnostic(&bytes, batch, config) {
                return Err(json_error(status, diagnostic, None));
            }
            return bad("Request body must be a JSON object");
        }
        _ => return bad("Request body must be a JSON object"),
    };
    if batch {
        let Some(paragraphs) = data.get("paragraphs").and_then(Value::as_array) else {
            return bad("Missing or invalid 'paragraphs' field");
        };
        if paragraphs.len() > config.max_batch_paragraphs {
            return Err(json_error(
                StatusCode::PAYLOAD_TOO_LARGE,
                format!(
                    "Too many paragraphs ({}); max {} per request",
                    paragraphs.len(),
                    config.max_batch_paragraphs
                ),
                None,
            ));
        }
        if paragraphs.iter().any(|p| !p.is_string()) {
            return bad("All 'paragraphs' entries must be strings");
        }
        for (i, paragraph) in paragraphs.iter().enumerate() {
            if paragraph
                .as_str()
                .is_some_and(|p| p.chars().count() > config.max_paragraph_chars)
            {
                return Err(json_error(
                    StatusCode::PAYLOAD_TOO_LARGE,
                    format!(
                        "Paragraph {i} exceeds the {}-character limit",
                        config.max_paragraph_chars
                    ),
                    None,
                ));
            }
        }
    } else {
        let Some(text) = data.get("text").and_then(Value::as_str) else {
            return bad("Missing or invalid 'text' field");
        };
        if py_trim(text).chars().count() > config.max_paragraph_chars {
            return Err(json_error(
                StatusCode::PAYLOAD_TOO_LARGE,
                format!(
                    "'text' exceeds the {}-character limit",
                    config.max_paragraph_chars
                ),
                None,
            ));
        }
    }
    if let Err(error) = validate_languages(&data) {
        return Err(json_error(StatusCode::BAD_REQUEST, error, None));
    }
    if data
        .get("allow_cloud_fallback")
        .is_some_and(|consent| !consent.is_boolean())
    {
        return bad("'allow_cloud_fallback' must be a boolean");
    }
    if let Some(policy) = data.get("provider_policy") {
        let valid = policy.as_object().is_some_and(|policy| {
            policy.len() == 3
                && matches!(
                    policy.get("primary").and_then(Value::as_str),
                    Some("local" | "remote")
                )
                && policy
                    .get("fallback")
                    .is_some_and(|v| v.is_null() || matches!(v.as_str(), Some("local" | "remote")))
                && policy
                    .get("generation")
                    .and_then(Value::as_str)
                    .is_some_and(|s| s.chars().count() == 32)
        });
        if !valid {
            return bad("'provider_policy' must be an exact locality policy");
        }
        // Without a live provider policy, never accept a client-supplied
        // generation as the candidate's own policy.
        if current_policy != Some(policy) {
            return Err(json_error(
                StatusCode::CONFLICT,
                "provider_policy_changed",
                Some(id),
            ));
        }
    } else if config.auth.mode.browser() {
        // Managed browser modes fail closed without a policy binding, so an
        // already-open old reader cannot bypass a policy generation change.
        return Err(json_error(
            StatusCode::CONFLICT,
            "provider_policy_changed",
            Some(id),
        ));
    }
    if let Err(error) = validate_scope(&data, config.scope_max_chars) {
        return Err(json_error(StatusCode::BAD_REQUEST, error, None));
    }
    Ok(data)
}

pub fn router(config: Config) -> Router {
    router_with_auth(config, None, None, AuthKeys::default(), None)
}

pub fn router_with_m2(config: Config, policy: M2Policy, storage: StorageHandle) -> Router {
    router_with_m3(config, policy, storage, None)
}

pub fn router_with_m3(
    config: Config,
    policy: M2Policy,
    storage: StorageHandle,
    m3: Option<Arc<M3State>>,
) -> Router {
    router_with_auth(
        config,
        Some((policy, storage)),
        m3,
        AuthKeys::default(),
        None,
    )
}

/// The worker's router: authentication keys were loaded from the private
/// data root, which also holds a generated operator credential if needed.
pub fn router_with_auth(
    config: Config,
    m2: Option<(M2Policy, StorageHandle)>,
    m3: Option<Arc<M3State>>,
    keys: AuthKeys,
    data_root: Option<std::path::PathBuf>,
) -> Router {
    router_with_state(Arc::new(app_state(config, m2, m3, keys, data_root)))
}

fn app_state(
    config: Config,
    m2: Option<(M2Policy, StorageHandle)>,
    m3: Option<Arc<M3State>>,
    keys: AuthKeys,
    data_root: Option<std::path::PathBuf>,
) -> AppState {
    let auth = Authenticator::new(&config.auth, keys, Arc::new(HttpAuthority));
    let proxies: Vec<String> = config.trusted_proxies.iter().cloned().collect();
    let proxy = ProxyTrust::new(&proxies, &config.trusted_proxy_host, config.trust_proxy);
    let group = m2
        .as_ref()
        .is_some_and(|(policy, _)| policy.store.operator_group);
    let cleanup = CleanupCredential::new(config.auth.api_token().map(str::to_owned), data_root)
        .operator_group(group);
    AppState {
        admission: Admission::new(&config),
        auth,
        proxy,
        cleanup,
        config,
        handlers: Arc::new(Semaphore::new(8)),
        m2,
        metrics: Arc::default(),
        m3,
    }
}

fn router_with_state(state: Arc<AppState>) -> Router {
    Router::new()
        .fallback(dispatch)
        .with_state(state.clone())
        .layer(middleware::from_fn_with_state(state, middleware_entry))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::Environment;
    use tower::ServiceExt;

    fn test_config() -> Config {
        Config::parse(&Environment::from([(
            "BT_API_TOKEN".into(),
            "synthetic-test-token".into(),
        )]))
        .unwrap()
    }

    #[tokio::test]
    async fn public_health_waits_for_the_same_handler_capacity() {
        let state = Arc::new(app_state(
            test_config(),
            None,
            None,
            AuthKeys::default(),
            None,
        ));
        let occupied = state.handlers.clone().acquire_many_owned(8).await.unwrap();
        let app = router_with_state(state);
        let future = app.oneshot(Request::builder().uri("/ping").body(Body::empty()).unwrap());
        tokio::pin!(future);
        assert!(
            tokio::time::timeout(Duration::from_millis(20), &mut future)
                .await
                .is_err()
        );
        drop(occupied);
        assert_eq!(
            tokio::time::timeout(Duration::from_secs(1), future)
                .await
                .unwrap()
                .unwrap()
                .status(),
            StatusCode::OK
        );
    }

    #[tokio::test]
    async fn candidate_body_deadline_bounds_an_unfinished_local_fixture() {
        let mut config = test_config();
        config.request_deadline = 0.01;
        let body = Body::from_stream(futures_util::stream::pending::<
            Result<axum::body::Bytes, std::io::Error>,
        >());
        let mut request = Request::builder()
            .method("POST")
            .uri("/translate")
            .header("Content-Type", "application/json")
            .header("X-BT-Token", "synthetic-test-token")
            .body(body)
            .unwrap();
        request
            .extensions_mut()
            .insert(ConnectInfo(Peer("127.0.0.1:12345".parse().unwrap())));
        let response =
            tokio::time::timeout(Duration::from_secs(1), router(config).oneshot(request))
                .await
                .unwrap()
                .unwrap();
        assert_eq!(response.status(), StatusCode::REQUEST_TIMEOUT);
        let bytes = to_bytes(response.into_body(), 1024).await.unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&bytes).unwrap()["error"],
            "candidate_request_timeout"
        );
    }
}

#[cfg(test)]
#[path = "http_m4_tests.rs"]
mod m4_tests;
