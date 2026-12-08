//! Frozen M5 hub configuration vectors (`tools/parity/m5_hub.py`).
use bth_candidate::{
    hub::{HubConfig, HubError, process_specs},
    proxy_config::Environ,
};
use serde_json::{Map, Value, json};

const FIXTURE: &str = include_str!("../../../../tests/parity/fixtures/reference-m5-hub.json");

fn strings(value: &Value) -> Environ {
    value
        .as_object()
        .unwrap()
        .iter()
        .map(|(name, text)| (name.clone(), text.as_str().unwrap().to_owned()))
        .collect()
}

fn object(map: &Environ) -> Value {
    Value::Object(
        map.iter()
            .map(|(name, value)| (name.clone(), json!(value)))
            .collect::<Map<_, _>>(),
    )
}

/// Rust's result in the fixture's shape; the reader environments carry the
/// Rust API's production-mode selector, the only addition to the reference.
fn observed(environment: &Environ) -> Value {
    let plan = HubConfig::from_environment(environment).and_then(|config| {
        let specs = process_specs(&config)?;
        Ok((config, specs))
    });
    match plan {
        Err(HubError::Config(message)) => json!({ "error": message }),
        Err(HubError::Internal) => json!({ "internal_error": "ValueError" }),
        Ok((config, specs)) => {
            let readers: Vec<Value> = config
                .readers
                .iter()
                .map(|reader| {
                    json!({
                        "name": reader.name,
                        "api_port": reader.api_port,
                        "proxy_port": reader.proxy_port,
                        "published_port": reader.published_port,
                        "environment": object(&reader.environment),
                        "proxy_environment": object(&reader.proxy_environment),
                    })
                })
                .collect();
            json!({
                "readers": readers,
                "nginx_environment": object(&specs.last().unwrap().environment),
            })
        }
    }
}

fn expected(result: &Value) -> Value {
    let mut result = result.clone();
    if let Some(readers) = result.get_mut("readers").and_then(Value::as_array_mut) {
        for reader in readers {
            reader["environment"]["BT_RUNTIME_ENGINE"] = json!("rust");
        }
    }
    result
}

#[test]
fn hub_configuration_matches_the_frozen_reference() {
    let fixture: Value = serde_json::from_str(FIXTURE).unwrap();
    let cases = fixture["cases"].as_array().unwrap();
    assert!(
        cases.len() >= 150,
        "fixture shrank to {} cases",
        cases.len()
    );
    let mut failures = Vec::new();
    let (mut accepted, mut rejected) = (0, 0);
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let want = expected(&case["result"]);
        if want.get("readers").is_some() {
            accepted += 1;
        } else {
            rejected += 1;
        }
        let got = observed(&strings(&case["environment"]));
        if got != want {
            let detail = match (want.get("error"), got.get("error")) {
                (Some(want), Some(got)) => format!("expected error {want}, got {got}"),
                _ if got.get("readers").is_some() && want.get("readers").is_some() => {
                    "environments differ".to_owned()
                }
                _ => format!("expected {}, got {}", short(&want), short(&got)),
            };
            failures.push(format!("{name}: {detail}"));
        }
    }
    assert!(accepted > 50 && rejected > 100, "{accepted}/{rejected}");
    assert!(
        failures.is_empty(),
        "{} of {} cases differ:\n{}",
        failures.len(),
        cases.len(),
        failures.join("\n")
    );
}

fn short(value: &Value) -> String {
    match value.get("readers") {
        Some(_) => "a configuration".to_owned(),
        None => value.to_string(),
    }
}
