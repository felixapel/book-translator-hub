use bth_candidate::{
    epub::{ExportLimits, build_epub, language_code, validate_limits},
    persistence::epub_filename,
};
use serde_json::Value;
use std::io::{Cursor, Read};
const FIXTURE: &str = include_str!("../../../../tests/parity/fixtures/reference-m2-export.json");
#[test]
fn frozen_epub_members_and_language_map() {
    let f: Value = serde_json::from_str(FIXTURE).unwrap();
    for (lang, code) in f["language_codes"].as_object().unwrap() {
        assert_eq!(language_code(lang), code);
    }
    for case in f["cases"].as_array().unwrap() {
        let title = case["title"].as_str().unwrap();
        let paragraphs: Vec<String> = serde_json::from_value(case["paragraphs"].clone()).unwrap();
        let result = build_epub(
            title,
            &paragraphs,
            case["language"].as_str().unwrap(),
            case["identifier"].as_str().unwrap(),
        );
        if case["result"]["accepted"] == false {
            assert_eq!(result.unwrap_err().message, case["result"]["error"]);
            continue;
        }
        let bytes = result.unwrap();
        assert_eq!(&bytes[0..4], b"PK\x03\x04");
        assert_eq!(u16::from_le_bytes([bytes[8], bytes[9]]), 0);
        assert_eq!(
            u16::from_le_bytes([bytes[28], bytes[29]]),
            0,
            "mimetype must not carry ZIP extra fields"
        );
        assert_eq!(epub_filename(title), case["result"]["filename"]);
        let mut archive = zip::ZipArchive::new(Cursor::new(bytes)).unwrap();
        let members = case["result"]["members"].as_array().unwrap();
        assert_eq!(archive.len(), members.len());
        for (i, expected) in members.iter().enumerate() {
            let mut file = archive.by_index(i).unwrap();
            assert_eq!(
                file.name().unwrap().as_ref(),
                expected["name"].as_str().unwrap()
            );
            assert_eq!(
                file.compression(),
                if expected["compression"] == 0 {
                    zip::CompressionMethod::Stored
                } else {
                    zip::CompressionMethod::Deflated
                }
            );
            let mut text = String::new();
            file.read_to_string(&mut text).unwrap();
            assert_eq!(
                text, expected["content_utf8"],
                "{} / {}",
                case["id"], expected["name"]
            );
        }
    }
}
#[test]
fn frozen_export_size_boundaries() {
    let f: Value = serde_json::from_str(FIXTURE).unwrap();
    for case in f["wire_limits"].as_array().unwrap() {
        let mut paragraphs = vec![
            "x".repeat(case["first_length"].as_u64().unwrap() as usize);
            case["paragraph_count"].as_u64().unwrap() as usize
        ];
        *paragraphs.last_mut().unwrap() =
            "x".repeat(case["last_length"].as_u64().unwrap() as usize);
        let result = validate_limits("Synthetic export", &paragraphs, ExportLimits::default());
        if case["status"] == 200 {
            assert!(result.is_ok());
        } else {
            let e = result.unwrap_err();
            assert_eq!(e.status as u64, case["status"].as_u64().unwrap());
            assert_eq!(e.message, case["error"]);
        }
    }
}
