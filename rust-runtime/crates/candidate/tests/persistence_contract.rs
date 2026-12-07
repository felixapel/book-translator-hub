use bth_candidate::persistence::{
    CacheScope, ScopeInput, Subject, authority_identity, cache_key, casefold, python_strip,
    python_timestamp, sha256_hex,
};
use serde_json::Value;
use time::{OffsetDateTime, format_description::well_known::Rfc3339};

const FOUNDATION: &str =
    include_str!("../../../../tests/parity/fixtures/reference-m2-foundation.json");
const VECTORS: &str = include_str!("../../../../tests/parity/fixtures/reference-vectors.json");

#[test]
fn frozen_unicode14_casefold_whitespace_and_scalar_text() {
    let fixture: Value = serde_json::from_str(FOUNDATION).unwrap();
    let folds: std::collections::BTreeMap<u32, &str> = fixture["unicode"]["casefold"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| (v[0].as_u64().unwrap() as u32, v[1].as_str().unwrap()))
        .collect();
    let lower: std::collections::BTreeMap<u32, &str> = fixture["unicode"]["lowercase"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| (v[0].as_u64().unwrap() as u32, v[1].as_str().unwrap()))
        .collect();
    let spaces: std::collections::BTreeSet<u32> = fixture["unicode"]["whitespace"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_u64().unwrap() as u32)
        .collect();
    for cp in 0..=0x10ffff {
        let Some(ch) = char::from_u32(cp) else {
            continue;
        };
        let mut utf8 = [0; 4];
        let value: &str = ch.encode_utf8(&mut utf8);
        assert_eq!(
            casefold(value),
            folds.get(&cp).copied().unwrap_or(value),
            "U+{cp:04X}"
        );
        assert_eq!(
            bth_candidate::persistence::python_lower(value),
            lower.get(&cp).copied().unwrap_or(value),
            "U+{cp:04X}"
        );
        assert_eq!(
            python_strip(value),
            if spaces.contains(&cp) { "" } else { value },
            "U+{cp:04X}"
        );
    }
    for c in fixture["lower_context"].as_array().unwrap() {
        assert_eq!(
            bth_candidate::persistence::python_lower(c["input"].as_str().unwrap()),
            c["output"]
        );
    }
}

#[test]
fn frozen_cache_key_every_scope_dimension() {
    let fixture: Value = serde_json::from_str(FOUNDATION).unwrap();
    let mut seen = std::collections::HashSet::new();
    for case in fixture["cache_key_dimensions"].as_array().unwrap() {
        let scope = CacheScope::try_from(
            serde_json::from_value::<ScopeInput>(case["scope"].clone()).unwrap(),
        )
        .unwrap();
        let result = cache_key(
            case["text"].as_str().unwrap(),
            case["source_lang"].as_str().unwrap(),
            case["target_lang"].as_str().unwrap(),
            &scope,
        )
        .unwrap();
        assert_eq!(result, case["key"], "{}", case["dimension"]);
        assert!(seen.insert(result));
    }
    let original: Value = serde_json::from_str(VECTORS).unwrap();
    let scope = CacheScope::try_from(
        serde_json::from_value::<ScopeInput>(original["cache"]["scope"].clone()).unwrap(),
    )
    .unwrap();
    for case in original["cache"]["keys"].as_array().unwrap() {
        assert_eq!(
            cache_key(
                case["input"].as_str().unwrap(),
                " English ",
                "Spanish",
                &scope
            )
            .unwrap(),
            case["key"]
        );
    }
}

#[test]
fn frozen_persisted_subject_families() {
    let f: Value = serde_json::from_str(VECTORS).unwrap();
    let foundation: Value = serde_json::from_str(FOUNDATION).unwrap();
    for case in f["authority"].as_array().unwrap() {
        assert_eq!(
            authority_identity(case["input"].as_str().unwrap()).unwrap(),
            case["canonical"]
        );
    }
    for case in foundation["authority"].as_array().unwrap() {
        assert_eq!(
            authority_identity(case["input"].as_str().unwrap()).unwrap(),
            case["canonical"]
        );
    }
    for case in f["opaque_subjects"].as_array().unwrap() {
        let material = case["material"].as_str().unwrap();
        let subject = match case["family"].as_str().unwrap() {
            "token" => Subject::token(material),
            "forwarded" => Subject::forwarded_verified(material),
            _ => panic!("unexpected fixture identity"),
        };
        assert_eq!(subject.as_str(), case["subject"]);
    }
    for case in f["reader_subjects"].as_array().unwrap() {
        let key: [u8; 32] = sha256_bytes(case["tenant_material_label"].as_str().unwrap());
        let subject = Subject::reader_verified(
            case["reader_type"].as_str().unwrap(),
            case["authority"].as_str().unwrap(),
            case["upstream_identity"].as_str().unwrap(),
            &key,
        )
        .unwrap();
        assert_eq!(subject.as_str(), case["subject"]);
    }
    for case in f["legacy_cwa_subjects"].as_array().unwrap() {
        let key = sha256_bytes(case["tenant_material_label"].as_str().unwrap());
        let subject = Subject::cwa_user_verified(
            case["authority"].as_str().unwrap(),
            case["upstream_identity"].as_str().unwrap(),
            &key,
        )
        .unwrap();
        assert_eq!(subject.as_str(), case["subject"]);
    }
    for case in foundation["opaque_cwa_subjects"].as_array().unwrap() {
        assert_eq!(
            Subject::cwa_opaque_verified(case["canonical_material"].as_str().unwrap()).as_str(),
            case["subject"]
        );
    }
    assert_eq!(
        Subject::legacy_anonymous().as_str(),
        foundation["anonymous_subject"]
    );
}
fn sha256_bytes(input: &str) -> [u8; 32] {
    let digest = sha256_hex(input.as_bytes());
    let mut key = [0; 32];
    for (index, slot) in key.iter_mut().enumerate() {
        *slot = u8::from_str_radix(&digest[index * 2..index * 2 + 2], 16).unwrap();
    }
    key
}

#[test]
fn frozen_python_timestamp_precision() {
    let v: Value = serde_json::from_str(VECTORS).unwrap();
    for case in v["cache"]["timestamps"].as_array().unwrap() {
        let expected = case["created_at"].as_str().unwrap();
        let stamp = OffsetDateTime::parse(expected, &Rfc3339).unwrap();
        assert_eq!(python_timestamp(stamp), expected);
        assert_eq!(
            python_timestamp(stamp - time::Duration::days(30)),
            case["cutoff"]
        );
    }
}

#[test]
fn frozen_json_and_glossary_encoding_profiles() {
    use bth_candidate::persistence::{
        JsonProfile, contract_hash, glossary_fingerprint, glossary_prompt_block,
        normalized_glossary, python_json_object,
    };
    let f: Value = serde_json::from_str(VECTORS).unwrap();
    let foundation: Value = serde_json::from_str(FOUNDATION).unwrap();
    let pairs: Vec<(String, Value)> =
        serde_json::from_value(f["json"]["input_ordered_pairs"].clone()).unwrap();
    for (name, profile) in [
        ("compact_utf8", JsonProfile::CompactUtf8),
        ("sorted_compact_utf8", JsonProfile::SortedCompactUtf8),
        ("sorted_compact_ascii", JsonProfile::SortedCompactAscii),
        ("default_utf8", JsonProfile::DefaultUtf8),
    ] {
        let out = python_json_object(&pairs, profile).unwrap();
        let bytes_hex: String = out.as_bytes().iter().map(|v| format!("{v:02x}")).collect();
        assert_eq!(bytes_hex, f["json"]["profiles"][name]["utf8_hex"]);
        assert_eq!(
            sha256_hex(out.as_bytes()),
            f["json"]["profiles"][name]["sha256"]
        );
        let nested: Value =
            serde_json::from_str(foundation["nested_json"]["input"].as_str().unwrap()).unwrap();
        assert_eq!(
            bth_candidate::persistence::python_json_value(&nested, profile).unwrap(),
            foundation["nested_json"]["profiles"][name]
        );
    }
    let obj = Value::Object(pairs.into_iter().collect());
    assert_eq!(
        contract_hash(&obj).unwrap(),
        f["json"]["translation_contract_hash"]
    );
    let glossary: Vec<(String, String)> =
        serde_json::from_value(f["glossary"]["input"].clone()).unwrap();
    assert_eq!(
        serde_json::json!(
            normalized_glossary(
                &glossary,
                Some(f["glossary"]["search"].as_str().unwrap()),
                50
            )
            .unwrap()
        ),
        f["glossary"]["matched"]
    );
    assert_eq!(
        glossary_fingerprint(&glossary, 50).unwrap(),
        f["glossary"]["fingerprint"]
    );
    assert_eq!(
        glossary_prompt_block(&glossary, 50).unwrap(),
        f["glossary"]["prompt_block"]
    );
}

#[test]
fn frozen_metadata_text_and_filename_validation() {
    use bth_candidate::persistence::{TermKind, epub_filename, normalize_term};
    let f: Value = serde_json::from_str(FOUNDATION).unwrap();
    for c in f["normalization"].as_array().unwrap() {
        let (kind, cap) = if c["kind"] == "glossary" {
            (TermKind::GlossarySource, 200)
        } else {
            (TermKind::FeedbackKey, 128)
        };
        let result = normalize_term(c["input"].as_str().unwrap(), kind, cap);
        if c["result"]["accepted"] == true {
            assert_eq!(result.unwrap(), c["result"]["normalized"]);
        } else {
            assert_eq!(result.unwrap_err(), c["result"]["diagnostic"]);
        }
    }
    for c in f["filename"].as_array().unwrap() {
        assert_eq!(epub_filename(c["input"].as_str().unwrap()), c["output"]);
    }
    for c in f["timestamps"].as_array().unwrap() {
        let stamp = OffsetDateTime::parse(c["input"].as_str().unwrap(), &Rfc3339).unwrap();
        assert_eq!(python_timestamp(stamp), c["utc"]);
    }
    let mut input: ScopeInput =
        serde_json::from_value(f["cache_key_dimensions"][0]["scope"].clone()).unwrap();
    for c in f["scope_validation"].as_array().unwrap() {
        input.book_id = c["book_id"].as_str().unwrap().to_owned();
        let result = CacheScope::try_from(input.clone());
        assert_eq!(result.is_ok(), c["result"]["accepted"].as_bool().unwrap());
        if let Ok(scope) = result {
            assert_eq!(scope.dimensions().book_id, c["result"]["book_id"]);
        }
    }
}

#[test]
fn durable_subject_namespace_changes_with_reader_and_retained_key() {
    let material = sha256_bytes("synthetic-retained-key");
    let changed_key = sha256_bytes("synthetic-independent-key");
    let authority = "http://reader.example.test/api/Account";
    let equivalent = "HTTP://READER.EXAMPLE.TEST:80/api/Account";
    let other = "http://other-reader.example.test/api/Account";
    fn reader(authority: &str, key: &[u8; 32]) -> Subject {
        Subject::reader_verified("kavita", authority, "fixture-user", key).unwrap()
    }
    fn cwa(authority: &str, key: &[u8; 32]) -> Subject {
        Subject::cwa_user_verified(authority, "fixture-user", key).unwrap()
    }
    for family in [reader as fn(&str, &[u8; 32]) -> Subject, cwa] {
        let base = family(authority, &material);
        assert_eq!(base.as_str(), family(equivalent, &material).as_str());
        assert_ne!(base.as_str(), family(other, &material).as_str());
        assert_ne!(base.as_str(), family(authority, &changed_key).as_str());
        assert_eq!(
            family("http://[2001:db8::1]/api/Account", &material).as_str(),
            family("HTTP://[2001:DB8::1]:80/api/Account", &material).as_str()
        );
    }
}

#[test]
fn glossary_empty_and_matched_term_contracts() {
    use bth_candidate::persistence::{glossary_prompt_block, normalized_glossary};
    let terms = vec![
        ("Aardvark".into(), "unrelated".into()),
        ("warp".into(), "curvatura".into()),
    ];
    assert_eq!(
        normalized_glossary(&terms, Some("Warp now"), 1).unwrap(),
        vec![("warp".into(), "curvatura".into())]
    );
    assert_eq!(glossary_prompt_block(&[], 50).unwrap(), "");
    assert!(
        glossary_prompt_block(&[("Starship".into(), "Nave estelar".into())], 50)
            .unwrap()
            .contains("- {\"source\": \"Starship\", \"target\": \"Nave estelar\"}")
    );
    assert!(normalized_glossary(&[(" ".into(), "term".into())], None, 50).is_err());
}
