//! Opt-in token-mode M2 handlers. No live reader/provider authorization is
//! introduced here; tenant comes only from the already-authenticated config.
use crate::{
    config::{Config, M2Policy, py_trim},
    epub::{build_epub, validate_limits},
    http::{body_limit, json_error, validate_languages, validate_scope},
    persistence::epub_filename,
    storage::StoreError,
    storage_worker::StorageHandle,
};
use axum::{
    Json,
    body::{Body, to_bytes},
    extract::Request,
    http::{HeaderValue, Method, StatusCode, header},
    response::{IntoResponse, Response},
};
use serde_json::{Map, Value, json, value::RawValue};
use std::{collections::BTreeMap, error::Error, time::Duration};
use time::OffsetDateTime;
use uuid::Uuid;

fn bad(message: impl Into<String>) -> Response {
    json_error(StatusCode::BAD_REQUEST, message, None)
}
fn store_error(error: StoreError, fallback: &str, id: Uuid) -> Response {
    match error {
        StoreError::Validation(message) => bad(message),
        _ => json_error(StatusCode::INTERNAL_SERVER_ERROR, fallback, Some(id)),
    }
}
fn query(request: &Request) -> Map<String, Value> {
    let mut data = Map::new();
    for (name, value) in url::form_urlencoded::parse(request.uri().query().unwrap_or("").as_bytes())
    {
        data.entry(name.into_owned())
            .or_insert(Value::String(value.into_owned()));
    }
    data
}
fn book(data: &Map<String, Value>) -> String {
    py_trim(
        data.get("book_id")
            .and_then(Value::as_str)
            .unwrap_or("unscoped"),
    )
    .to_owned()
}
fn export_invalid_unicode(bytes: &[u8], policy: M2Policy) -> Option<Response> {
    let object: BTreeMap<String, Box<RawValue>> = serde_json::from_slice(bytes).ok()?;
    let paragraphs: Vec<Box<RawValue>> = match object
        .get("paragraphs")
        .and_then(|value| serde_json::from_str(value.get()).ok())
    {
        Some(paragraphs) => paragraphs,
        None => return Some(bad("Missing or invalid 'paragraphs' field")),
    };
    if paragraphs.is_empty() {
        return Some(bad("'paragraphs' must not be empty"));
    }
    if paragraphs.len() > policy.export.paragraphs {
        return Some(json_error(
            StatusCode::PAYLOAD_TOO_LARGE,
            format!(
                "Too many paragraphs ({}); max {} per export",
                paragraphs.len(),
                policy.export.paragraphs
            ),
            None,
        ));
    }
    if paragraphs.iter().any(|p| !p.get().starts_with('"')) {
        return Some(bad("All 'paragraphs' entries must be strings"));
    }
    if let Some(index) = paragraphs
        .iter()
        .position(|p| serde_json::from_str::<String>(p.get()).is_err())
    {
        return Some(bad(format!("Paragraph {index} contains invalid Unicode")));
    }
    let paragraphs = paragraphs
        .iter()
        .map(|p| serde_json::from_str::<String>(p.get()))
        .collect::<Result<Vec<_>, _>>()
        .ok()?;
    // v2 completes all paragraph size checks before inspecting the title,
    // including when a title cannot decode into a Rust Unicode scalar string.
    if let Err(error) = validate_limits("x", &paragraphs, policy.export) {
        return Some(json_error(
            StatusCode::from_u16(error.status).unwrap_or(StatusCode::BAD_REQUEST),
            error.message,
            None,
        ));
    }
    let title = object.get("title")?.get();
    if !title.starts_with('"') {
        return Some(bad("Missing or invalid 'title' field"));
    }
    if serde_json::from_str::<String>(title).is_ok() {
        return None;
    }
    // A Python JSON string can contain lone UTF-16 surrogates. For the
    // length check only, decode them to a single non-whitespace placeholder.
    // Never accept or persist this lossy form.
    let mut units = Vec::new();
    let mut chars = title[1..title.len() - 1].chars();
    while let Some(c) = chars.next() {
        let c = if c == '\\' {
            match chars.next()? {
                'u' => {
                    let digits: String = chars.by_ref().take(4).collect();
                    units.push(u16::from_str_radix(&digits, 16).ok()?);
                    continue;
                }
                'b' => '\u{0008}',
                'f' => '\u{000c}',
                'n' => '\n',
                'r' => '\r',
                't' => '\t',
                escaped => escaped,
            }
        } else {
            c
        };
        units.extend_from_slice(c.encode_utf16(&mut [0; 2]));
    }
    let length_only = String::from_utf16_lossy(&units);
    if py_trim(&length_only).chars().count() > policy.export.title_chars {
        return Some(json_error(
            StatusCode::PAYLOAD_TOO_LARGE,
            format!(
                "'title' exceeds the {}-character limit",
                policy.export.title_chars
            ),
            None,
        ));
    }
    Some(bad("'title' contains invalid Unicode"))
}
async fn read_object(
    request: Request,
    config: &Config,
    policy: M2Policy,
    id: Uuid,
    export: bool,
    cleanup: bool,
) -> Result<Map<String, Value>, Box<Response>> {
    let ct = request
        .headers()
        .get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.split(';').next())
        .map(str::trim)
        .unwrap_or("")
        .to_ascii_lowercase();
    let is_json =
        ct == "application/json" || (ct.starts_with("application/") && ct.ends_with("+json"));
    // Ordinary metadata routes use get_json(silent=True), which checks the
    // media type before reading. Cleanup deliberately reads its raw body first.
    if !cleanup && !is_json {
        return Err(Box::new(bad("Request body must be a JSON object")));
    }
    if request
        .headers()
        .get(header::CONTENT_LENGTH)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.parse::<u64>().ok())
        .is_some_and(|n| n > config.max_content_length as u64)
    {
        return Err(Box::new(body_limit(config, id)));
    }
    let deadline = Duration::try_from_secs_f64(config.request_deadline).map_err(|_| {
        Box::new(json_error(
            StatusCode::INTERNAL_SERVER_ERROR,
            "internal_error",
            Some(id),
        ))
    })?;
    let bytes = match tokio::time::timeout(
        deadline,
        to_bytes(request.into_body(), config.max_content_length),
    )
    .await
    {
        Ok(Ok(bytes)) => bytes,
        Err(_) => {
            return Err(Box::new(json_error(
                StatusCode::REQUEST_TIMEOUT,
                "candidate_request_timeout",
                Some(id),
            )));
        }
        Ok(Err(e)) => {
            if e.source()
                .is_some_and(|e| e.is::<http_body_util::LengthLimitError>())
            {
                return Err(Box::new(body_limit(config, id)));
            }
            return Err(Box::new(bad("Request body must be a JSON object")));
        }
    };
    if cleanup && bytes.is_empty() {
        return Ok(Map::new());
    }
    if !is_json {
        return Err(Box::new(bad("Request body must be a JSON object")));
    }
    match serde_json::from_slice::<Value>(&bytes) {
        Ok(Value::Object(data)) => Ok(data),
        _ => Err(Box::new(if export {
            export_invalid_unicode(&bytes, policy)
                .unwrap_or_else(|| bad("Request body must be a JSON object"))
        } else {
            bad("Request body must be a JSON object")
        })),
    }
}
fn rating(value: &Value) -> Option<i64> {
    match value {
        Value::String(s) if s == "up" => Some(1),
        Value::String(s) if s == "down" => Some(-1),
        Value::Number(n) => n.as_i64().filter(|v| matches!(v, 1 | -1)),
        _ => None,
    }
}
pub(crate) async fn dispatch(
    request: Request,
    config: &Config,
    policy: M2Policy,
    storage: &StorageHandle,
    id: Uuid,
    tenant: &str,
) -> Response {
    let path = request.uri().path().to_owned();
    if path == "/export/limits" {
        return Json(json!({
            "max_paragraphs": policy.export.paragraphs,
            "max_paragraph_chars": policy.export.paragraph_chars,
            "max_total_chars": policy.export.total_chars,
            "max_title_chars": policy.export.title_chars,
            "max_content_bytes": config.max_content_length,
        }))
        .into_response();
    }
    let method = request.method().clone();
    let tenant = tenant.to_owned();
    let data = if method == Method::GET || method == Method::HEAD {
        query(&request)
    } else {
        match read_object(
            request,
            config,
            policy,
            id,
            path == "/export/epub",
            path == "/cache/cleanup",
        )
        .await
        {
            Ok(data) => data,
            Err(response) => return *response,
        }
    };
    if path == "/export/epub" {
        let Some(array) = data.get("paragraphs").and_then(Value::as_array) else {
            return bad("Missing or invalid 'paragraphs' field");
        };
        if array.is_empty() {
            return bad("'paragraphs' must not be empty");
        }
        if array.len() > policy.export.paragraphs {
            return json_error(
                StatusCode::PAYLOAD_TOO_LARGE,
                format!(
                    "Too many paragraphs ({}); max {} per export",
                    array.len(),
                    policy.export.paragraphs
                ),
                None,
            );
        }
        let Some(paragraphs) = array
            .iter()
            .map(|p| p.as_str().map(str::to_owned))
            .collect::<Option<Vec<_>>>()
        else {
            return bad("All 'paragraphs' entries must be strings");
        };
        let title = data
            .get("title")
            .map_or(Some("Translated chapter"), Value::as_str);
        // Size bounds precede title-type validation, as in the reference.
        if let Err(error) = validate_limits(title.unwrap_or(""), &paragraphs, policy.export) {
            return json_error(
                StatusCode::from_u16(error.status).unwrap_or(StatusCode::BAD_REQUEST),
                error.message,
                None,
            );
        }
        if let Err(e) = validate_languages(&data) {
            return bad(e);
        }
        if let Err(e) = validate_scope(&data, config.scope_max_chars) {
            return bad(e);
        }
        let title = py_trim(title.expect("validated title")).to_owned();
        let filename = epub_filename(&title);
        let language = data
            .get("target_lang")
            .and_then(Value::as_str)
            .unwrap_or("Spanish")
            .to_owned();
        let result = tokio::task::spawn_blocking(move || {
            build_epub(
                &title,
                &paragraphs,
                &language,
                &Uuid::new_v4().simple().to_string(),
            )
        })
        .await;
        return match result {
            Ok(Ok(bytes)) => {
                let mut response = Response::new(Body::from(bytes));
                response.headers_mut().insert(
                    header::CONTENT_TYPE,
                    HeaderValue::from_static("application/epub+zip"),
                );
                response
                    .headers_mut()
                    .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
                response.headers_mut().insert(
                    header::CONTENT_DISPOSITION,
                    HeaderValue::from_str(&format!("attachment; filename=\"{filename}\""))
                        .expect("ASCII filename"),
                );
                response
            }
            Ok(Err(e)) => json_error(
                StatusCode::from_u16(e.status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR),
                e.message,
                None,
            ),
            Err(_) => json_error(
                StatusCode::INTERNAL_SERVER_ERROR,
                "internal_error",
                Some(id),
            ),
        };
    }
    if path == "/cache/cleanup" {
        let days = data.get("days").map_or(Some(30), Value::as_i64);
        let Some(days) = days.filter(|n| (1..=3650).contains(n)) else {
            return bad("'days' must be an integer between 1 and 3650");
        };
        // In the explicitly selected token profile, auth middleware already
        // establishes the same configured token used by v2 cleanup. M4 owns
        // separate renewable cleanup credentials and other authority modes.
        return match storage
            .call(move |s| s.cleanup(days, OffsetDateTime::now_utc()))
            .await
        {
            Ok(deleted) => Json(json!({"deleted":deleted,"days":days})).into_response(),
            Err(e) => store_error(e, "internal_error", id),
        };
    }
    if let Err(e) = validate_scope(&data, config.scope_max_chars) {
        return bad(e);
    }
    let book = book(&data);
    let limits = policy.metadata;
    match (path.as_str(), method.as_str()) {
        ("/glossary", "GET" | "HEAD") => {
            match storage.call(move |s| s.list_glossary(&tenant, &book)).await {
                Ok(entries) => {
                    Json(json!({"entries":entries,"request_id":id.to_string()})).into_response()
                }
                Err(e) => store_error(e, "glossary_unavailable", id),
            }
        }
        ("/glossary", "POST") => {
            let (Some(source), Some(target)) = (
                data.get("source").and_then(Value::as_str),
                data.get("target").and_then(Value::as_str),
            ) else {
                return bad("Missing or invalid 'source'/'target' field");
            };
            let (source, target) = (source.to_owned(), target.to_owned());
            match storage
                .call(move |s| {
                    s.put_glossary(
                        &tenant,
                        &book,
                        &source,
                        &target,
                        &limits,
                        OffsetDateTime::now_utc(),
                    )
                })
                .await
            {
                Ok(entry) => {
                    Json(json!({"entry":entry,"request_id":id.to_string()})).into_response()
                }
                Err(e) => store_error(e, "glossary_unavailable", id),
            }
        }
        ("/glossary", "DELETE") => {
            let Some(source) = data
                .get("source")
                .and_then(Value::as_str)
                .map(str::to_owned)
            else {
                return bad("Missing or invalid 'source' field");
            };
            match storage
                .call(move |s| s.delete_glossary(&tenant, &book, &source, &limits))
                .await
            {
                Ok(true) => {
                    Json(json!({"deleted":true,"request_id":id.to_string()})).into_response()
                }
                Ok(false) => json_error(StatusCode::NOT_FOUND, "glossary_term_not_found", Some(id)),
                Err(e) => store_error(e, "glossary_unavailable", id),
            }
        }
        ("/feedback", "POST") => {
            let (Some(key), Some(raw_rating)) = (data.get("para_key"), data.get("rating")) else {
                return bad("Missing 'para_key'/'rating' field");
            };
            let Some(key) = key.as_str() else {
                return bad("feedback paragraph key must be a string");
            };
            // Key validation precedes rating validation.
            let key = match crate::persistence::normalize_term(
                key,
                crate::persistence::TermKind::FeedbackKey,
                limits.feedback_key,
            ) {
                Ok(k) => k,
                Err(e) => return bad(e),
            };
            let Some(score) = rating(raw_rating) else {
                return bad("feedback rating must be +1/-1 (or 'up'/'down')");
            };
            match storage
                .call(move |s| {
                    s.put_feedback(
                        &tenant,
                        &book,
                        &key,
                        score,
                        &limits,
                        OffsetDateTime::now_utc(),
                    )
                })
                .await
            {
                Ok(record) => {
                    Json(json!({"feedback":record,"request_id":id.to_string()})).into_response()
                }
                Err(e) => store_error(e, "feedback_unavailable", id),
            }
        }
        ("/feedback/summary", "GET" | "HEAD") => match storage
            .call(move |s| s.feedback_summary(&tenant, &book))
            .await
        {
            Ok(summary) => {
                Json(json!({"summary":summary,"request_id":id.to_string()})).into_response()
            }
            Err(e) => store_error(e, "feedback_unavailable", id),
        },
        _ => json_error(StatusCode::NOT_FOUND, "not_found", Some(id)),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        config::Environment,
        epub::ExportLimits,
        storage::{MetadataLimits, StoreOptions},
    };

    #[test]
    fn rating_requires_integer_or_named_vote() {
        let cases = [
            (json!(true), None),
            (json!(1), Some(1)),
            (json!(1.0), None),
            (json!(-1), Some(-1)),
            (json!(-1.0), None),
            (json!("up"), Some(1)),
            (json!("down"), Some(-1)),
            (json!(false), None),
            (json!(0), None),
            (json!(2), None),
            (json!(1.5), None),
            (json!("UP"), None),
            (json!("sideways"), None),
            (json!(null), None),
            (json!([]), None),
            (json!({}), None),
        ];
        for (value, expected) in cases {
            assert_eq!(rating(&value), expected, "{value}");
        }
    }

    fn test_config() -> Config {
        Config::parse(&Environment::from([(
            "BT_API_TOKEN".to_owned(),
            "synthetic-test-token".to_owned(),
        )]))
        .unwrap()
    }

    fn test_policy() -> M2Policy {
        M2Policy {
            store: StoreOptions::default(),
            metadata: MetadataLimits::default(),
            export: ExportLimits::default(),
        }
    }

    fn request(content_type: Option<&str>, body: &str) -> Request {
        let mut builder = Request::builder().method("POST").uri("/");
        if let Some(content_type) = content_type {
            builder = builder.header(header::CONTENT_TYPE, content_type);
        }
        builder.body(Body::from(body.as_bytes().to_vec())).unwrap()
    }

    #[tokio::test]
    async fn read_object_rejects_non_json_content_type_for_ordinary_routes() {
        let config = test_config();
        let policy = test_policy();
        for content_type in [
            None,
            Some("text/plain"),
            Some("application/x-www-form-urlencoded"),
        ] {
            let result = read_object(
                request(content_type, "{}"),
                &config,
                policy,
                Uuid::new_v4(),
                false,
                false,
            )
            .await;
            let error = result.unwrap_err();
            assert_eq!(error.status(), StatusCode::BAD_REQUEST, "{content_type:?}");
        }
        let data = read_object(
            request(Some("application/json"), "{\"days\": 7}"),
            &config,
            policy,
            Uuid::new_v4(),
            false,
            false,
        )
        .await
        .unwrap();
        assert_eq!(data["days"], json!(7));
        let data = read_object(
            request(Some("application/vnd.test+json"), "{\"days\": 3}"),
            &config,
            policy,
            Uuid::new_v4(),
            false,
            false,
        )
        .await
        .unwrap();
        assert_eq!(data["days"], json!(3));
    }

    #[tokio::test]
    async fn read_object_accepts_empty_body_only_for_cleanup() {
        let config = test_config();
        let policy = test_policy();
        for content_type in [None, Some("text/plain")] {
            let data = read_object(
                request(content_type, ""),
                &config,
                policy,
                Uuid::new_v4(),
                false,
                true,
            )
            .await
            .unwrap();
            assert!(data.is_empty(), "{content_type:?}");
        }
        let data = read_object(
            request(Some("application/json"), "{\"days\": 30}"),
            &config,
            policy,
            Uuid::new_v4(),
            false,
            true,
        )
        .await
        .unwrap();
        assert_eq!(data["days"], json!(30));

        let result = read_object(
            request(Some("text/plain"), "not json"),
            &config,
            policy,
            Uuid::new_v4(),
            false,
            true,
        )
        .await;
        assert_eq!(result.unwrap_err().status(), StatusCode::BAD_REQUEST);

        let result = read_object(
            request(Some("application/json"), ""),
            &config,
            policy,
            Uuid::new_v4(),
            false,
            false,
        )
        .await;
        assert_eq!(result.unwrap_err().status(), StatusCode::BAD_REQUEST);
    }
}
