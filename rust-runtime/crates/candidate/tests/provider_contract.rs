//! Offline provider adapter, consent and retry vectors from the frozen reference.
use bth_candidate::{
    config::Environment,
    provider::{Providers, completion_request, parse_completion, retry_after_seconds},
    translate::http_failure_policy,
};
use serde_json::Value;

fn fixture(name: &str) -> Value {
    let path = format!(
        "{}/../../../tests/parity/fixtures/{name}",
        env!("CARGO_MANIFEST_DIR")
    );
    serde_json::from_str(&std::fs::read_to_string(path).expect("fixture")).expect("JSON fixture")
}

fn env(pairs: &[(&str, &str)]) -> Environment {
    pairs
        .iter()
        .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
        .collect()
}

#[test]
fn offline_adapter_vectors_match_requests_and_completions() {
    let vectors = fixture("reference-vectors.json");
    let vectors = vectors["offline_adapter_vectors"].as_array().unwrap();
    assert_eq!(vectors.len(), 20);
    for vector in vectors {
        let name = vector["provider"].as_str().unwrap();
        let request = &vector["request"];
        let endpoint = request["endpoint"].as_str().unwrap();
        let mut pairs = vec![("LLM_PROVIDER", name), ("LLM_MODEL", "synthetic-model")];
        match name {
            "local" => pairs.push(("BT_LOCAL_URL", endpoint)),
            "openai-compatible" => {
                pairs.push(("LLM_CUSTOM_ENDPOINT", endpoint));
                pairs.push(("LLM_CUSTOM_API_KEY", "<synthetic credential>"));
            }
            _ => pairs.push(("LLM_API_KEY", "<synthetic credential>")),
        }
        let providers = Providers::parse(&env(&pairs)).unwrap_or_else(|e| panic!("{name}: {e}"));
        let provider = &providers.primary;
        assert_eq!(provider.spec.url, endpoint, "{name}");
        let input = &vector["input"];
        let wire = completion_request(
            provider,
            input["text"].as_str().unwrap(),
            input["system"].as_str().unwrap(),
            input["max_tokens"].as_u64().unwrap(),
            false,
        );
        let headers: serde_json::Map<String, Value> = request["headers"]
            .as_object()
            .unwrap()
            .iter()
            .map(|(k, v)| (k.to_ascii_lowercase(), v.clone()))
            .collect();
        let actual: serde_json::Map<String, Value> = wire
            .headers
            .iter()
            .map(|(k, v)| ((*k).to_owned(), Value::String(v.clone())))
            .collect();
        assert_eq!(actual, headers, "{name} headers");
        let payload: Value = serde_json::from_slice(&wire.body).unwrap();
        assert_eq!(payload, request["payload"], "{name} payload");
        // `requests` serializes with json.dumps defaults: ", "/": " and ASCII escapes.
        assert!(
            std::str::from_utf8(&wire.body)
                .unwrap()
                .contains("\"max_tokens\": 128")
        );
        let parsed = parse_completion(
            provider.spec.protocol,
            &vector["response_fixture"],
            input["text"].as_str().unwrap(),
            1 << 20,
        );
        match vector["result"]["accepted"].as_bool().unwrap() {
            true => assert_eq!(
                parsed.as_deref().ok(),
                vector["result"]["translation"].as_str(),
                "{name}"
            ),
            false => assert!(parsed.is_err(), "{name} accepted an incomplete completion"),
        }
    }
}

#[test]
fn consent_eligibility_and_retry_policy_vectors() {
    let policy = fixture("reference-provider-policy.json");
    for case in policy["eligibility"].as_array().unwrap() {
        let primary = case["primary"].as_str().unwrap();
        let mut pairs = vec![("LLM_PROVIDER", primary), ("LLM_MODEL", "synthetic-model")];
        if primary != "local" {
            pairs.push(("LLM_API_KEY", "synthetic"));
        }
        if let Some(fallback) = case["fallback"].as_str() {
            pairs.push(("LLM_FALLBACK_PROVIDER", fallback));
            pairs.push(("LLM_FALLBACK_MODEL", "synthetic-fallback"));
            if fallback != "local" {
                pairs.push(("LLM_FALLBACK_API_KEY", "synthetic"));
            }
        }
        let providers = Providers::parse(&env(&pairs)).unwrap();
        let eligible: Vec<&str> = providers
            .eligible(case["allow_cloud_fallback"].as_bool().unwrap())
            .iter()
            .map(|p| p.name())
            .collect();
        let expected: Vec<&str> = case["eligible"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap())
            .collect();
        assert_eq!(eligible, expected, "{case}");
        assert_eq!(
            providers.primary.locality(),
            case["policy"]["primary"].as_str().unwrap()
        );
        assert_eq!(
            providers.fallback.as_ref().map(|f| f.locality()),
            case["policy"]["fallback"].as_str()
        );
    }
    for case in policy["retry_after"].as_array().unwrap() {
        assert_eq!(
            retry_after_seconds(case["input"].as_str()),
            case["seconds"].as_u64(),
            "{case}"
        );
    }
    for case in policy["stream_error_classification"].as_array().unwrap() {
        let (retryable, fallback, retry_after) = http_failure_policy(
            case["http_status"].as_u64().unwrap() as u16,
            case["retry_after_header"].as_str(),
        );
        let result = &case["result"];
        assert_eq!(retryable, result["retryable"].as_bool().unwrap(), "{case}");
        assert_eq!(
            fallback,
            result["fallback_eligible"].as_bool().unwrap(),
            "{case}"
        );
        assert_eq!(
            retry_after,
            result["retry_after_seconds"].as_u64(),
            "{case}"
        );
    }
}

#[test]
fn json_adapters_require_explicit_completion_markers() {
    // test_stream_provider.py::test_json_adapters_require_explicit_completion:
    // a missing or null finish_reason / stop_reason is incomplete (ValueError).
    use bth_candidate::provider::Protocol;
    use serde_json::json;
    let message = json!({"content": "partial"});
    for choice in [
        json!({"message": message}),
        json!({"message": message, "finish_reason": null}),
    ] {
        let body = json!({"choices": [choice]});
        assert!(
            parse_completion(Protocol::OpenAi, &body, "source", 1 << 20).is_err(),
            "{body}"
        );
    }
    let content = json!([{"type": "text", "text": "partial"}]);
    for body in [
        json!({"content": content}),
        json!({"content": content, "stop_reason": null}),
    ] {
        assert!(
            parse_completion(Protocol::Anthropic, &body, "source", 1 << 20).is_err(),
            "{body}"
        );
    }
    // Control: the explicit markers are accepted.
    assert_eq!(
        parse_completion(
            Protocol::OpenAi,
            &json!({"choices": [{"finish_reason": "stop", "message": message}]}),
            "source",
            1 << 20
        )
        .as_deref(),
        Ok("partial")
    );
    assert_eq!(
        parse_completion(
            Protocol::Anthropic,
            &json!({"stop_reason": "end_turn", "content": content}),
            "source",
            1 << 20
        )
        .as_deref(),
        Ok("partial")
    );
}
