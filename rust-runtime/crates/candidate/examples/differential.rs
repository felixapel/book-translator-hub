//! Test-only differential driver: reads JSON lines
//! `{"fn": "...", "input": ...}` on stdin and writes one JSON result line
//! per request on stdout, calling the candidate's real pure functions.
//! Driven by `tools.parity.differential`; never included in the candidate
//! Docker build or exposed through its CLI.
use bth_candidate::{
    config::{python_float, python_int},
    cookies::{cwa_cookie_user, signed_cookie_payload},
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
            ok_line(&encoded(&signed_cookie_payload(value)))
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
                Some(number) => ok_line(&number.to_string()),
                None => ok_line("null"),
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
