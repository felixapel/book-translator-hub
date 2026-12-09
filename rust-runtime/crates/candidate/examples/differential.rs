//! Test-only differential driver: reads JSON lines
//! `{"fn": "...", "input": ...}` on stdin and writes one JSON result line
//! per request on stdout, calling the candidate's real pure functions.
//! Driven by `tools.parity.differential`; never included in the candidate
//! Docker build or exposed through its CLI.
use bth_candidate::{
    auth::AuthSettings,
    config::{Config, Environment, cors_origin, python_float, python_int},
    cookies::{
        CookiePayload, cookie_name_ok, cwa_cookie_user, ordered_cookie_header,
        reader_cookie_header, selected_simple_cookies, signed_cookie_payload, simple_cookie,
    },
    hub::{HubError, identity_header, origin},
    persistence::authority_identity,
    provider::{RoleInput, provider_from_config},
    proxy_config::{self, ProxyError},
    reader_session::BrokerSettings,
};
use serde_json::Value;
use std::collections::BTreeMap;
use std::io::{BufRead, Write};

const ERROR_LINE: &str = "{\"error\":\"error\"}";

fn ok_line(encoded: &str) -> String {
    format!("{{\"ok\":{encoded}}}")
}

fn err_line(message: &str) -> String {
    format!("{{\"err\":{}}}", encoded(&message))
}

fn env(pairs: &[(&str, &str)]) -> Environment {
    pairs
        .iter()
        .map(|(name, value)| ((*name).to_owned(), (*value).to_owned()))
        .collect()
}

/// Valid background for `BrokerSettings::parse`, varying one input at a time.
fn broker_env(reader_type: &str, auth_url: &str, public_origin: &str) -> Environment {
    let version = if reader_type == "kavita" {
        "0.9.1.4"
    } else {
        "4.0.6"
    };
    env(&[
        ("BT_READER_TYPE", reader_type),
        ("BT_READER_VERSION", version),
        (
            "BT_READER_CONNECTOR_ID",
            "01234567-89ab-4cde-8123-0123456789ab",
        ),
        ("BT_READER_AUTH_URL", auth_url),
        ("BT_PUBLIC_ORIGIN", public_origin),
    ])
}

fn encoded<T: serde::Serialize>(value: &T) -> String {
    serde_json::to_string(value).unwrap_or_else(|_| "null".to_owned())
}

fn as_text(value: &Value) -> Option<&str> {
    value.as_str()
}

/// Encodes a cookie payload as JSON text Python's `json.loads`
/// parses back to the same value. serde_json cannot represent the
/// payloads Python accepts here (NaN/Infinity floats, arbitrary-
/// precision ints, lone surrogates), so the previous `Value`
/// serialization could not compare outcomes faithfully; this
/// encoder emits the Python-accepted spellings instead.
fn encode_units(units: &[u32]) -> String {
    let mut out = String::from("\"");
    for &unit in units {
        match unit {
            0x22 => out.push_str("\\\""),
            0x5C => out.push_str("\\\\"),
            0x00..=0x1F | 0xD800..=0xDFFF => {
                out.push_str(&format!("\\u{unit:04x}"));
            }
            0x10000.. => {
                let value = unit - 0x10000;
                out.push_str(&format!(
                    "\\u{:04x}\\u{:04x}",
                    0xD800 + (value >> 10),
                    0xDC00 + (value & 0x3FF)
                ));
            }
            _ => out.push(char::from_u32(unit).unwrap_or('\u{fffd}')),
        }
    }
    out.push('"');
    out
}

fn encode_payload(payload: &CookiePayload) -> String {
    match payload {
        CookiePayload::Null => "null".to_owned(),
        CookiePayload::Bool(value) => value.to_string(),
        CookiePayload::Int(decimal) => decimal.clone(),
        CookiePayload::Float(value) if value.is_nan() => "NaN".to_owned(),
        CookiePayload::Float(value) if *value == f64::INFINITY => "Infinity".to_owned(),
        CookiePayload::Float(value) if *value == f64::NEG_INFINITY => "-Infinity".to_owned(),
        CookiePayload::Float(value) => serde_json::Number::from_f64(*value)
            .map(|number| number.to_string())
            .unwrap_or_else(|| "null".to_owned()),
        CookiePayload::Str(units) => encode_units(units),
        CookiePayload::Array(items) => {
            let items: Vec<String> = items.iter().map(encode_payload).collect();
            format!("[{}]", items.join(","))
        }
        CookiePayload::Object(entries) => {
            // Python dict: first key order, last value per key.
            let mut deduped: Vec<(&Vec<u32>, &CookiePayload)> = Vec::new();
            for (key, value) in entries {
                match deduped.iter_mut().find(|(k, _)| *k == key) {
                    Some(existing) => existing.1 = value,
                    None => deduped.push((key, value)),
                }
            }
            let fields: Vec<String> = deduped
                .iter()
                .map(|(key, value)| format!("{}:{}", encode_units(key), encode_payload(value)))
                .collect();
            format!("{{{}}}", fields.join(","))
        }
    }
}

fn dispatch(line: &str) -> String {
    let Ok(request) = serde_json::from_str::<Value>(line) else {
        return ERROR_LINE.to_owned();
    };
    let (Some(function), Some(input)) = (
        request.get("fn").and_then(Value::as_str),
        request.get("input"),
    ) else {
        return ERROR_LINE.to_owned();
    };
    match function {
        "cwa_cookie_user" => {
            let (Some(name), Some(value)) = (
                input.get("name").and_then(as_text),
                input.get("value").and_then(as_text),
            ) else {
                return ERROR_LINE.to_owned();
            };
            ok_line(&encoded(&cwa_cookie_user(name, value)))
        }
        "signed_cookie_payload" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            match signed_cookie_payload(value) {
                Some(payload) => ok_line(&encode_payload(&payload)),
                None => ok_line("null"),
            }
        }
        "authority_identity" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            match authority_identity(value) {
                Ok(identity) => ok_line(&encoded(&identity)),
                Err(_) => ERROR_LINE.to_owned(),
            }
        }
        // The ok string is the f64 bit pattern as 16 hex digits: JSON
        // cannot represent inf/NaN, and Debug text drops the NaN sign bit.
        "python_float" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            match python_float(value) {
                Some(number) => ok_line(&encoded(&format!("{:016x}", number.to_bits()))),
                None => ok_line("null"),
            }
        }
        "python_int" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            match python_int(value) {
                Some(number) => ok_line(&number),
                None => ok_line("null"),
            }
        }
        "simple_cookie" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            match simple_cookie(value) {
                Ok(pairs) => ok_line(&encoded(&pairs)),
                Err(_) => ERROR_LINE.to_owned(),
            }
        }
        "reader_cookie_header" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            match reader_cookie_header(value) {
                Ok(pairs) => ok_line(&encoded(&pairs)),
                Err(_) => ERROR_LINE.to_owned(),
            }
        }
        // The default CWA configured names, as in `auth` defaults.
        "cwa_selected_cookies" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            match selected_simple_cookies(value, &["session", "remember_token"]) {
                Ok(pairs) => {
                    let render = |sep: &str| {
                        pairs
                            .iter()
                            .map(|(n, v)| format!("{n}={v}"))
                            .collect::<Vec<_>>()
                            .join(sep)
                    };
                    ok_line(&encoded(&(render("; "), render("\0"))))
                }
                Err(_) => ERROR_LINE.to_owned(),
            }
        }
        // [CWA ordered header, Kavita base header], each null when absent.
        "reader_selected_cookies" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            match reader_cookie_header(value) {
                Ok(pairs) => ok_line(&encoded(&(
                    ordered_cookie_header(&pairs, &["session", "remember_token"]),
                    ordered_cookie_header(&pairs, &[".AspNetCore.Cookies"]),
                ))),
                Err(_) => ERROR_LINE.to_owned(),
            }
        }
        "cookie_name_ok" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            ok_line(&encoded(&cookie_name_ok(value)))
        }
        "cwa_auth_url" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            let source = env(&[
                ("BT_AUTH_MODE", "cwa_session"),
                ("BT_CWA_AUTH_URL", value),
                ("BT_PUBLIC_ORIGIN", "https://books.example.test"),
            ]);
            match AuthSettings::parse(&source) {
                Ok(settings) => match &settings.cwa {
                    Some(cwa) => ok_line(&encoded(&cwa.url)),
                    None => ERROR_LINE.to_owned(),
                },
                Err(error) => err_line(&error.to_string()),
            }
        }
        "reader_auth_url" => {
            let (Some(reader_type), Some(value)) = (
                input.get("type").and_then(as_text),
                input.get("url").and_then(as_text),
            ) else {
                return ERROR_LINE.to_owned();
            };
            let source = broker_env(reader_type, value, "https://books.example.test");
            match BrokerSettings::parse(&source) {
                Ok(settings) => ok_line(&encoded(&settings.auth_url)),
                Err(error) => err_line(&error.to_string()),
            }
        }
        "public_origin_reader" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            let source = broker_env("cwa", "http://calibre-web:8083/ajax/emailstat", value);
            match BrokerSettings::parse(&source) {
                Ok(settings) => ok_line(&encoded(&vec![
                    serde_json::json!(settings.public_origin),
                    serde_json::json!(settings.secure_cookie),
                ])),
                Err(error) => err_line(&error.to_string()),
            }
        }
        "public_origin_server" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            let source = env(&[
                ("BT_AUTH_MODE", "forwarded"),
                ("BT_IDENTITY_TRUSTED_PROXIES", "127.0.0.1"),
                ("BT_PUBLIC_ORIGIN", value),
            ]);
            match AuthSettings::parse(&source) {
                Ok(settings) => ok_line(&encoded(&settings.public_origin)),
                Err(error) => err_line(&error.to_string()),
            }
        }
        // `cors_origin` and `trusted_proxies` reject with the bare setting
        // name (the candidate's M1 convention; see auth_tests), so only the
        // accept/reject decision and the normalized value are comparable.
        "cors_origin" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            match cors_origin(value) {
                Ok(origin) => ok_line(&encoded(&origin)),
                Err(_) => ERROR_LINE.to_owned(),
            }
        }
        "cors_origins" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            let source = env(&[
                ("BT_API_TOKEN", "synthetic-token"),
                ("BT_ALLOWED_ORIGINS", value),
            ]);
            match Config::parse(&source) {
                Ok(config) => ok_line(&encoded(
                    &config.allowed_origins.iter().cloned().collect::<Vec<_>>(),
                )),
                Err(_) => ERROR_LINE.to_owned(),
            }
        }
        "trusted_proxies" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            let source = env(&[
                ("BT_API_TOKEN", "synthetic-token"),
                ("BT_TRUSTED_PROXIES", value),
            ]);
            match Config::parse(&source) {
                Ok(config) => ok_line(&encoded(
                    &config.trusted_proxies.iter().cloned().collect::<Vec<_>>(),
                )),
                Err(_) => ERROR_LINE.to_owned(),
            }
        }
        "custom_endpoint" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            match provider_from_config(
                RoleInput {
                    name: "openai-compatible",
                    model: "m",
                    api_key: "",
                    custom_endpoint: value,
                    custom_api_key: "k",
                },
                "",
            ) {
                Ok(provider) => ok_line(&encoded(&provider.spec.url)),
                Err(error) => {
                    err_line(&bth_candidate::config::ConfigError::from(error).to_string())
                }
            }
        }
        "local_url" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            match provider_from_config(
                RoleInput {
                    name: "local",
                    model: "m",
                    api_key: "",
                    custom_endpoint: "",
                    custom_api_key: "",
                },
                value,
            ) {
                Ok(provider) => ok_line(&encoded(&provider.spec.url)),
                Err(error) => {
                    err_line(&bth_candidate::config::ConfigError::from(error).to_string())
                }
            }
        }
        "edge_trusted_proxies" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            match proxy_config::parse_edge_trusted_proxies(value) {
                Ok(peers) => ok_line(&encoded(&peers)),
                Err(message) => err_line(&message),
            }
        }
        "identity_header" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            match identity_header(value) {
                Ok(name) => ok_line(&encoded(&name)),
                Err(message) => err_line(&message),
            }
        }
        "identity_header_proxy" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            let source: BTreeMap<String, String> =
                [("BT_CWA_IDENTITY_HEADER".to_owned(), value.to_owned())]
                    .into_iter()
                    .collect();
            match proxy_config::validated_header_name(&source) {
                Ok(name) => ok_line(&encoded(&name)),
                Err(ProxyError::Config(message)) => err_line(&message),
                Err(_) => ERROR_LINE.to_owned(),
            }
        }
        "reader_upstream_base" => {
            let Some(value) = as_text(input) else {
                return ERROR_LINE.to_owned();
            };
            match proxy_config::validated_base_url("BT_PUBLIC_ORIGIN", value) {
                Ok(upstream) => ok_line(&encoded(&[
                    upstream.url.clone(),
                    upstream.scheme.clone(),
                    upstream.netloc.clone(),
                ])),
                Err(ProxyError::Config(message)) => err_line(&message),
                Err(_) => ERROR_LINE.to_owned(),
            }
        }
        "hub_origin" => {
            let (Some(value), Some(upstream)) = (
                input.get("url").and_then(as_text),
                input.get("up").and_then(Value::as_u64),
            ) else {
                return ERROR_LINE.to_owned();
            };
            let port = (upstream != 0).then_some(8083);
            match origin("BT_PUBLIC_ORIGIN", value, port) {
                Ok(normalized) => ok_line(&encoded(&normalized)),
                Err(HubError::Config(message)) => err_line(&message),
                Err(_) => ERROR_LINE.to_owned(),
            }
        }
        _ => ERROR_LINE.to_owned(),
    }
}

fn main() {
    let stdin = std::io::stdin();
    let mut stdout = std::io::BufWriter::new(std::io::stdout());
    for line in stdin.lock().lines() {
        let result = match line {
            Ok(line) => dispatch(&line),
            Err(_) => ERROR_LINE.to_owned(),
        };
        if writeln!(stdout, "{result}").is_err() || stdout.flush().is_err() {
            return;
        }
    }
}
