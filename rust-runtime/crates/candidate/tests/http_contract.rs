use axum::{
    body::{Body, to_bytes},
    extract::ConnectInfo,
    http::{Request, StatusCode},
};
use bth_candidate::{
    config::{Config, Environment},
    http::router,
};
use serde_json::{Value, json};
use tower::ServiceExt;

fn config() -> Config {
    Config::parse(&Environment::from([
        ("BT_API_TOKEN".into(), "synthetic-test-token".into()),
        (
            "BT_ALLOWED_ORIGINS".into(),
            "https://reader.example.test".into(),
        ),
    ]))
    .unwrap()
}

async fn request(
    app: axum::Router,
    method: &str,
    path: &str,
    token: bool,
    origin: bool,
    body: Option<Value>,
) -> (StatusCode, axum::http::HeaderMap, Value) {
    let mut req = Request::builder().method(method).uri(path);
    if token {
        req = req.header("X-BT-Token", "synthetic-test-token");
    }
    if origin {
        req = req.header("Origin", "https://reader.example.test");
    }
    if body.is_some() {
        req = req.header("Content-Type", "application/json");
    }
    let mut req = req
        .body(body.map_or(Body::empty(), |v| Body::from(v.to_string())))
        .unwrap();
    req.extensions_mut()
        .insert(ConnectInfo(bth_candidate::runtime::Peer(
            "127.0.0.1:12345".parse::<std::net::SocketAddr>().unwrap(),
        )));
    let response = app.oneshot(req).await.unwrap();
    let (parts, body) = response.into_parts();
    let bytes = to_bytes(body, 1024 * 1024).await.unwrap();
    let value = if bytes.is_empty() {
        Value::String(String::new())
    } else {
        serde_json::from_slice(&bytes).unwrap()
    };
    (parts.status, parts.headers, value)
}

#[tokio::test]
async fn frozen_public_health_and_token_rejection_contract() {
    let app = router(config());
    let expected: Value = serde_json::from_str(include_str!(
        "../../../../tests/parity/fixtures/reference-http.json"
    ))
    .unwrap();
    for (key, method, path, token) in [
        ("ping", "GET", "/ping", false),
        ("health", "GET", "/health", false),
        ("ready", "GET", "/ready", false),
        ("unauthenticated", "GET", "/stats", false),
        ("unknown_route", "GET", "/fixture-not-a-route", true),
        ("wrong_method", "GET", "/translate", true),
    ] {
        let (status, headers, mut body) =
            request(app.clone(), method, path, token, false, None).await;
        assert_eq!(
            status.as_u16(),
            expected[key]["status"].as_u64().unwrap() as u16,
            "{key}"
        );
        let id = headers["x-request-id"].to_str().unwrap();
        assert!(uuid::Uuid::parse_str(id).is_ok());
        if body.get("request_id").is_some() {
            assert_eq!(body["request_id"], id);
            body["request_id"] = json!("<request-id>");
        }
        let mut reference = expected[key]["body"].clone();
        if key == "health" || key == "ready" {
            reference["version"] = json!(bth_candidate::http::CANDIDATE_VERSION);
        }
        assert_eq!(body, reference, "{key}");
    }
}

#[tokio::test]
async fn frozen_internal_error_envelope_on_missing_internal_context() {
    // A direct in-process router call lacks the listener-supplied context.
    // This exercises the existing typed error boundary, not a wire fault
    // or a production fault-injection path.
    let fixture: Value = serde_json::from_str(include_str!(
        "../../../../tests/parity/fixtures/reference-m1-logic.json"
    ))
    .unwrap();
    let expected = &fixture["internal_error"];
    let request = Request::builder()
        .method("GET")
        .uri("/metrics")
        .header("X-BT-Token", "synthetic-test-token")
        .body(Body::empty())
        .unwrap();
    let (parts, body) = router(config())
        .oneshot(request)
        .await
        .unwrap()
        .into_parts();
    assert_eq!(
        parts.status.as_u16() as u64,
        expected["status"].as_u64().unwrap()
    );
    assert_eq!(
        parts.headers["content-type"].to_str().unwrap(),
        expected["content_type"]
    );
    let id = parts.headers["x-request-id"].to_str().unwrap();
    assert!(uuid::Uuid::parse_str(id).is_ok());
    let bytes = to_bytes(body, 4096).await.unwrap();
    let mut actual: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(actual["request_id"], id);
    actual["request_id"] = json!("<request-id>");
    assert_eq!(actual, expected["body"]);
    assert!(!String::from_utf8_lossy(&bytes).contains("synthetic-test-token"));
}

async fn raw_request(
    app: axum::Router,
    method: &str,
    path: &str,
    token: Option<&str>,
    origin: Option<&str>,
    content_type: Option<&str>,
    body: Vec<u8>,
) -> (StatusCode, axum::http::HeaderMap, Value) {
    let mut req = Request::builder().method(method).uri(path);
    if let Some(token) = token {
        req = req.header("X-BT-Token", token);
    }
    if let Some(origin) = origin {
        req = req.header("Origin", origin);
    }
    if let Some(content_type) = content_type {
        req = req.header("Content-Type", content_type);
    }
    let mut req = req.body(Body::from(body)).unwrap();
    req.extensions_mut()
        .insert(ConnectInfo(bth_candidate::runtime::Peer(
            "127.0.0.1:12345".parse().unwrap(),
        )));
    let (parts, body) = app.oneshot(req).await.unwrap().into_parts();
    let bytes = to_bytes(body, 1024 * 1024).await.unwrap();
    let value = if bytes.is_empty() {
        json!("")
    } else {
        serde_json::from_slice(&bytes).unwrap()
    };
    (parts.status, parts.headers, value)
}

fn compare_reference(
    (status, headers, mut body): (StatusCode, axum::http::HeaderMap, Value),
    reference: &Value,
    case_id: &str,
    exact_body: bool,
) {
    assert_eq!(
        status.as_u16(),
        reference["status"].as_u64().unwrap() as u16,
        "{case_id}"
    );
    let id = headers["x-request-id"].to_str().unwrap();
    assert_eq!(uuid::Uuid::parse_str(id).unwrap().to_string(), id);
    if let Some(request_id) = body.get("request_id") {
        assert_eq!(request_id, id, "{case_id}");
        body["request_id"] = json!("<request-id>");
    }
    if exact_body {
        assert_eq!(body, reference["body"], "{case_id}");
    }
    // Every non-public response now has a mandatory no-store policy.
    let mut reference = reference.clone();
    reference["headers"]["Cache-Control"] = json!("no-store");
    for name in [
        "Content-Type",
        "Content-Disposition",
        "Cache-Control",
        "X-Accel-Buffering",
        "Retry-After",
        "Allow",
        "Access-Control-Allow-Origin",
        "Access-Control-Allow-Headers",
        "Access-Control-Allow-Methods",
        "Access-Control-Expose-Headers",
        "Access-Control-Allow-Credentials",
        "Vary",
    ] {
        assert_eq!(
            headers.contains_key(name),
            reference["headers"].get(name).is_some(),
            "{case_id}: stable header presence {name}"
        );
    }
    for (name, expected) in reference["headers"].as_object().unwrap() {
        let actual = headers
            .get(name)
            .unwrap_or_else(|| panic!("{case_id}: missing {name}"))
            .to_str()
            .unwrap();
        if name == "Allow" {
            let mut methods = actual.split(',').map(str::trim).collect::<Vec<_>>();
            methods.sort_unstable();
            assert_eq!(json!(methods), *expected, "{case_id}: {name}");
        } else {
            assert_eq!(actual, expected.as_str().unwrap(), "{case_id}: {name}");
        }
    }
}

fn fixture_body(case: &Value) -> (Vec<u8>, Option<&str>) {
    if let Some(hex) = case["raw_body_hex"].as_str() {
        let raw = hex
            .as_bytes()
            .chunks_exact(2)
            .map(|pair| u8::from_str_radix(std::str::from_utf8(pair).unwrap(), 16).unwrap())
            .collect();
        return (raw, case["content_type"].as_str());
    }
    if let Some(recipe) = case["raw_body_recipe"].as_object() {
        let mut raw = serde_json::to_vec(&recipe["compact_ascii_json"]).unwrap();
        raw.resize(
            recipe["trailing_spaces_to_bytes"].as_u64().unwrap() as usize,
            b' ',
        );
        return (raw, case["content_type"].as_str());
    }
    if let Some(recipe) = case["json_recipe"].as_object() {
        let mut object = recipe["base"].clone();
        if let Some(field) = recipe.get("repeat_field").and_then(Value::as_str) {
            object[field] = json!(
                recipe["char"]
                    .as_str()
                    .unwrap()
                    .repeat(recipe["count"].as_u64().unwrap() as usize)
            );
        } else {
            let repeat = &recipe["repeat_paragraph"];
            object["paragraphs"] = json!([repeat["char"]
                .as_str()
                .unwrap()
                .repeat(repeat["count"].as_u64().unwrap() as usize)]);
        }
        return (
            serde_json::to_vec(&object).unwrap(),
            Some("application/json"),
        );
    }
    if case["json"].is_null() {
        (vec![], None)
    } else {
        (
            serde_json::to_vec(&case["json"]).unwrap(),
            Some("application/json"),
        )
    }
}

#[tokio::test]
async fn frozen_shared_rejections_on_candidate_router() {
    let fixture: Value = serde_json::from_str(include_str!(
        "../../../../tests/parity/fixtures/reference-validation.json"
    ))
    .unwrap();
    let mut exact = 0;
    for case in fixture["cases"].as_array().unwrap() {
        let path = case["path"].as_str().unwrap();
        let id = case["id"].as_str().unwrap();
        if !(case.get("credential").is_some()
            || (matches!(
                path,
                "/translate" | "/translate/stream" | "/translate/batch"
            ) && case["response"]["status"].as_u64().unwrap() >= 400))
        {
            continue;
        }
        let (body, content_type) = fixture_body(case);
        let token = match case["credential"].as_str() {
            Some("missing") => None,
            Some("nonmatching") => Some("different-synthetic-token"),
            _ => Some("synthetic-test-token"),
        };
        let actual = raw_request(
            router(config()),
            case["method"].as_str().unwrap(),
            path,
            token,
            None,
            content_type,
            body,
        )
        .await;
        compare_reference(actual, &case["response"], id, true);
        exact += 1;
    }
    assert_eq!(exact, 66);
}

#[tokio::test]
async fn frozen_cors_and_rate_admission() {
    let x: Value = serde_json::from_str(include_str!(
        "../../../../tests/parity/fixtures/reference-http.json"
    ))
    .unwrap();
    compare_reference(
        raw_request(
            router(config()),
            "OPTIONS",
            "/translate",
            None,
            Some("https://reader.example.test"),
            None,
            vec![],
        )
        .await,
        &x["preflight"],
        "preflight",
        true,
    );
    let x: Value = serde_json::from_str(include_str!(
        "../../../../tests/parity/fixtures/reference-admission.json"
    ))
    .unwrap();
    let nonmatching = x["cases"]
        .as_array()
        .unwrap()
        .iter()
        .find(|case| case["id"] == "m1-token-disallowed-preflight")
        .unwrap();
    compare_reference(
        raw_request(
            router(config()),
            "OPTIONS",
            "/translate",
            None,
            Some(nonmatching["origin"].as_str().unwrap()),
            None,
            vec![],
        )
        .await,
        &nonmatching["response"],
        "m1-token-disallowed-preflight",
        true,
    );
    for case in x["cases"].as_array().unwrap().iter().take(2) {
        let mut parsed = config();
        if case["id"] == "api_admission" {
            parsed.api_rate = 1;
        } else {
            parsed.auth_rate = 1;
        }
        let app = router(parsed);
        let (status, _, _) = request(
            app.clone(),
            "POST",
            "/translate",
            true,
            true,
            Some(case["json"].clone()),
        )
        .await;
        assert_eq!(status, StatusCode::NOT_IMPLEMENTED); // M3 operation is not implemented.
        compare_reference(
            request(
                app.clone(),
                "POST",
                "/translate",
                true,
                true,
                Some(case["json"].clone()),
            )
            .await,
            &case["second"],
            case["id"].as_str().unwrap(),
            true,
        );
        for path in ["/health", "/ready", "/ping"] {
            assert_eq!(
                request(app.clone(), "GET", path, false, false, None)
                    .await
                    .0,
                StatusCode::OK
            );
        }
        if case["id"] == "auth_admission" {
            compare_reference(
                request(app.clone(), "GET", "/stats", true, false, None).await,
                &case["metadata_after_auth_limit"],
                "metadata still requires auth admission",
                true,
            );
        }
    }
}

#[tokio::test]
async fn frozen_api_admission_exemptions_include_metadata_and_options() {
    let fixture: Value = serde_json::from_str(include_str!(
        "../../../../tests/parity/fixtures/reference-admission.json"
    ))
    .unwrap();
    let case = fixture["cases"]
        .as_array()
        .unwrap()
        .iter()
        .find(|case| case["id"] == "m1-health-and-metadata-admission")
        .unwrap();
    let mut parsed = config();
    parsed.api_rate = case["settings"]["BT_RATE_LIMIT_PER_MINUTE"]
        .as_str()
        .unwrap()
        .parse()
        .unwrap();
    let app = router(parsed);
    let payload =
        json!({"text":"Synthetic input.","source_lang":"English","target_lang":"English"});
    assert_eq!(
        request(
            app.clone(),
            "POST",
            "/translate",
            true,
            false,
            Some(payload.clone())
        )
        .await
        .0,
        StatusCode::NOT_IMPLEMENTED
    );
    assert_eq!(
        request(
            app.clone(),
            "POST",
            "/translate",
            true,
            false,
            Some(payload)
        )
        .await
        .0,
        StatusCode::TOO_MANY_REQUESTS
    );
    for (path, expected) in case["status_by_route"].as_object().unwrap() {
        let (status, _, body) = request(app.clone(), "GET", path, true, false, None).await;
        if matches!(path.as_str(), "/stats" | "/metrics") {
            // Only the admission decision is in M1; metadata handlers are not.
            assert_eq!(expected, 200, "{path}: reference permits metadata");
            assert_eq!(status, StatusCode::NOT_IMPLEMENTED, "{path}");
            assert_eq!(body["error"], "candidate_not_implemented", "{path}");
        } else {
            assert_eq!(status.as_u16() as u64, expected.as_u64().unwrap(), "{path}");
        }
    }
    compare_reference(
        raw_request(
            app,
            "OPTIONS",
            "/translate",
            None,
            Some("https://reader.example.test"),
            None,
            vec![],
        )
        .await,
        &case["preflight"],
        "preflight after API limit",
        true,
    );
}

#[tokio::test]
async fn valid_shared_boundaries_stop_at_unimplemented_work() {
    let fixture: Value = serde_json::from_str(include_str!(
        "../../../../tests/parity/fixtures/reference-validation.json"
    ))
    .unwrap();
    let mut count = 0;
    for case in fixture["cases"].as_array().unwrap() {
        if !matches!(
            case["id"].as_str().unwrap(),
            "m1-scope-at-limit"
                | "m1-batch-paragraph-at-limit"
                | "m1-body-at-limit"
                | "non-bmp-exact-limit"
                | "batch-exact-limit"
        ) {
            continue;
        }
        let (body, content_type) = fixture_body(case);
        let (status, headers, response) = raw_request(
            router(config()),
            case["method"].as_str().unwrap(),
            case["path"].as_str().unwrap(),
            Some("synthetic-test-token"),
            None,
            content_type,
            body,
        )
        .await;
        assert_eq!(status, StatusCode::NOT_IMPLEMENTED, "{}", case["id"]);
        assert_eq!(response["error"], "candidate_not_implemented");
        assert_eq!(
            response["request_id"],
            headers["x-request-id"].to_str().unwrap()
        );
        count += 1;
    }
    assert_eq!(count, 5);
}
