//! Test-only differential driver: reads JSON lines
//! `{"fn": "...", "input": ...}` on stdin and writes one JSON result line
//! per request on stdout, calling the candidate's real pure functions.
//! Driven by `tools.parity.differential`; never included in the candidate
//! Docker build or exposed through its CLI.
use bth_candidate::{
    config::{python_float, python_int},
    cookies::{
        CookiePayload, cookie_name_ok, cwa_cookie_user, ordered_cookie_header,
        reader_cookie_header, selected_simple_cookies, signed_cookie_payload, simple_cookie,
    },
    persistence::authority_identity,
};
use serde_json::Value;
use std::io::{BufRead, Write};

const ERROR_LINE: &str = "{\"error\":\"error\"}";

fn ok_line(encoded: &str) -> String {
    format!("{{\"ok\":{encoded}}}")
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
