//! Frozen M4 authentication vectors (`tools/parity/m4_vectors.py`).
use bth_candidate::cookies::{
    CookieRejected, cwa_cookie_user, reader_cookie_header, simple_cookie,
};
use serde_json::Value;

fn fixture() -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../tests/parity/fixtures/reference-m4-vectors.json"
    );
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

fn pairs(value: &Value) -> Vec<(String, String)> {
    value
        .as_array()
        .unwrap()
        .iter()
        .map(|p| {
            (
                p[0].as_str().unwrap().to_owned(),
                p[1].as_str().unwrap().to_owned(),
            )
        })
        .collect()
}

#[test]
fn simple_cookie_matches_python_3_11_selection() {
    let fixture = fixture();
    let mut failures = Vec::new();
    for case in fixture["simple_cookie"].as_array().unwrap() {
        let input = case["input"].as_str().unwrap();
        let expected = if case["error"] == true {
            Err(CookieRejected)
        } else {
            Ok(pairs(&case["cookies"]))
        };
        if simple_cookie(input) != expected {
            failures.push(format!(
                "{input:?}: {:?} != {expected:?}",
                simple_cookie(input)
            ));
        }
    }
    assert!(
        failures.is_empty(),
        "{} mismatches:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

#[test]
fn reader_cookie_header_matches_reference() {
    let fixture = fixture();
    let mut failures = Vec::new();
    for case in fixture["reader_cookie_header"].as_array().unwrap() {
        let input = case["input"].as_str().unwrap();
        let expected = if case["rejected"] == true {
            Err(CookieRejected)
        } else {
            Ok(pairs(&case["cookies"]))
        };
        if reader_cookie_header(input) != expected {
            failures.push(format!("{input:?}"));
        }
    }
    assert!(
        failures.is_empty(),
        "{} mismatches:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

#[test]
fn cwa_cookie_user_matches_reference_decoding() {
    let fixture = fixture();
    let mut failures = Vec::new();
    for case in fixture["cwa_cookie_user"].as_array().unwrap() {
        let input = case["input"].as_str().unwrap();
        for name in ["session", "remember_token"] {
            let expected = case[name].as_str().map(str::to_owned);
            if cwa_cookie_user(name, input) != expected {
                failures.push(format!(
                    "{name} {input:?}: {:?} != {expected:?}",
                    cwa_cookie_user(name, input)
                ));
            }
        }
    }
    assert!(
        failures.is_empty(),
        "{} mismatches:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

#[test]
fn compressed_address_text_matches_python_3_11_15() {
    // Observed with the frozen reference interpreter (ipaddress .compressed).
    for (input, expected) in [
        ("::ffff:192.0.2.1", "::ffff:192.0.2.1"),
        ("::ffff:c000:201", "::ffff:192.0.2.1"),
        ("::192.0.2.1", "::c000:201"),
        ("64:ff9b::192.0.2.1", "64:ff9b::c000:201"),
        ("::ffff:0:192.0.2.1", "::ffff:0:c000:201"),
        ("2001:db8:0:0:1:0:0:1", "2001:db8::1:0:0:1"),
        ("192.0.2.1", "192.0.2.1"),
    ] {
        let address: std::net::IpAddr = input.parse().unwrap();
        assert_eq!(
            bth_candidate::auth::python_compressed(address),
            expected,
            "{input}"
        );
    }
}
