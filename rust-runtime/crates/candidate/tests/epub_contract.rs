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
const LANGUAGES_JSON: &str = include_str!("../src/languages.json");
const VALID_EPUB_ID: &str = "12345678123442348234123456789abc";
const INVALID_XML_CHARS: [char; 7] = [
    '\u{0000}', '\u{0008}', '\u{000B}', '\u{000C}', '\u{001F}', '\u{FFFE}', '\u{FFFF}',
];
fn is_ascii_bcp47_tag(code: &str) -> bool {
    // Hand-rolled [A-Za-z0-9-]+ check; this crate has no regex dependency.
    !code.is_empty() && code.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
}
fn epub_member_texts(bytes: &[u8]) -> Vec<String> {
    let mut archive = zip::ZipArchive::new(Cursor::new(bytes)).unwrap();
    let mut texts = Vec::with_capacity(archive.len());
    for i in 0..archive.len() {
        let mut file = archive.by_index(i).unwrap();
        let mut text = String::new();
        file.read_to_string(&mut text).unwrap();
        texts.push(text);
    }
    texts
}
fn epub_member_text(bytes: &[u8], wanted: &str) -> String {
    let mut archive = zip::ZipArchive::new(Cursor::new(bytes)).unwrap();
    for i in 0..archive.len() {
        let mut file = archive.by_index(i).unwrap();
        if file.name().unwrap().as_ref() == wanted {
            let mut text = String::new();
            file.read_to_string(&mut text).unwrap();
            return text;
        }
    }
    panic!("EPUB member {wanted} not found");
}
#[test]
fn languages_json_has_102_entries_with_pinned_language_codes() {
    let languages: Vec<String> = serde_json::from_str(LANGUAGES_JSON).unwrap();
    assert_eq!(languages.len(), 102);
    assert!(languages.iter().any(|language| language == "English"));
    assert_eq!(language_code("English"), "en");
    for language in &languages {
        let code = language_code(language);
        assert!(!code.is_empty(), "{language} maps to an empty code");
        assert!(
            code.is_ascii(),
            "{language} maps to non-ASCII code {code:?}"
        );
        assert!(
            is_ascii_bcp47_tag(code),
            "{language} maps to a code outside [A-Za-z0-9-]+: {code:?}"
        );
        if language != "English" {
            assert_ne!(code, "en", "{language} must not fall back to English");
        }
    }
    assert_eq!(language_code("Klingon"), "en");
    assert_eq!(language_code(""), "en");
}
#[test]
fn build_epub_strips_xml_invalid_controls_from_title_and_paragraphs() {
    for invalid in INVALID_XML_CHARS {
        let title = format!("A{invalid}B{invalid}C");
        let paragraphs = vec![
            format!("one{invalid}two"),
            format!("three{invalid}"),
            invalid.to_string(),
        ];
        let bytes = build_epub(&title, &paragraphs, "English", VALID_EPUB_ID).unwrap();
        for text in epub_member_texts(&bytes) {
            assert!(
                !text.contains(invalid),
                "U+{:04X} leaked into an EPUB member",
                invalid as u32
            );
        }
        let chapter = epub_member_text(&bytes, "OEBPS/chapter.xhtml");
        assert!(
            chapter.contains("<title>ABC</title>"),
            "cleaned title missing from chapter: {chapter}"
        );
        assert!(chapter.contains("<p>onetwo</p>"), "{chapter}");
        assert!(chapter.contains("<p>three</p>"), "{chapter}");
        let opf = epub_member_text(&bytes, "OEBPS/content.opf");
        assert!(
            opf.contains("<dc:title>ABC</dc:title>"),
            "cleaned title missing from OPF: {opf}"
        );
    }
    let invalids: String = INVALID_XML_CHARS.iter().collect();
    let title = format!("A{invalids}B");
    let paragraphs = vec![format!("x{invalids}y")];
    let bytes = build_epub(&title, &paragraphs, "English", VALID_EPUB_ID).unwrap();
    let chapter = epub_member_text(&bytes, "OEBPS/chapter.xhtml");
    assert!(chapter.contains("<title>AB</title>"), "{chapter}");
    assert!(chapter.contains("<p>xy</p>"), "{chapter}");
}
#[test]
fn build_epub_xml_escapes_title_and_paragraphs() {
    // escape() handles &, < and > in that order. Double and single quotes
    // stay literal because the title and paragraphs are interpolated only
    // into element text, never into attributes, so no &quot;/&apos; appears.
    let title = "A & <B> \"C\" 'D'";
    let paragraphs = vec![
        "<script> & \"x\" 'y'".to_string(),
        "&lt;not-a-tag&gt;".to_string(),
    ];
    let bytes = build_epub(title, &paragraphs, "English", VALID_EPUB_ID).unwrap();
    let escaped_title = "A &amp; &lt;B&gt; \"C\" 'D'";
    let chapter = epub_member_text(&bytes, "OEBPS/chapter.xhtml");
    assert!(
        chapter.contains(&format!("<title>{escaped_title}</title>")),
        "{chapter}"
    );
    assert!(
        chapter.contains(&format!("<h1>{escaped_title}</h1>")),
        "{chapter}"
    );
    assert!(
        chapter.contains("<p>&lt;script&gt; &amp; \"x\" 'y'</p>"),
        "{chapter}"
    );
    assert!(
        chapter.contains("<p>&amp;lt;not-a-tag&amp;gt;</p>"),
        "{chapter}"
    );
    assert!(!chapter.contains("<script>"), "{chapter}");
    assert!(!chapter.contains("A & <B>"), "{chapter}");
    let opf = epub_member_text(&bytes, "OEBPS/content.opf");
    assert!(
        opf.contains(&format!("<dc:title>{escaped_title}</dc:title>")),
        "{opf}"
    );
    let toc = epub_member_text(&bytes, "OEBPS/toc.ncx");
    assert!(
        toc.contains(&format!("<text>{escaped_title}</text>")),
        "{toc}"
    );
}
#[test]
fn build_epub_rejects_all_invalid_title_and_all_blank_paragraphs_with_400() {
    let all_invalid: String = INVALID_XML_CHARS.iter().collect();
    let err = build_epub(&all_invalid, &["one".to_string()], "English", VALID_EPUB_ID).unwrap_err();
    assert_eq!(err.status, 400);
    assert_eq!(err.message, "'title' must be a non-empty string");
    for invalid in INVALID_XML_CHARS {
        let err = build_epub(
            &invalid.to_string(),
            &["one".to_string()],
            "English",
            VALID_EPUB_ID,
        )
        .unwrap_err();
        assert_eq!(
            err.status, 400,
            "U+{:04X} alone as title must be rejected",
            invalid as u32
        );
        assert_eq!(err.message, "'title' must be a non-empty string");
    }
    for paragraphs in [
        Vec::new(),
        vec!["".to_string()],
        vec![" ".to_string(), "\u{0000}".to_string()],
        vec![
            "\u{0008}".to_string(),
            "\u{001F} \u{FFFE}\u{FFFF}".to_string(),
        ],
    ] {
        let err = build_epub("Synthetic", &paragraphs, "English", VALID_EPUB_ID).unwrap_err();
        assert_eq!(err.status, 400, "{paragraphs:?} must be rejected");
    }
    let empty = build_epub("Synthetic", &[], "English", VALID_EPUB_ID).unwrap_err();
    assert_eq!(empty.status, 400);
    assert_eq!(empty.message, "'paragraphs' must be a non-empty list");
    let blank = build_epub(
        "Synthetic",
        &[" ".to_string(), "\u{0000}".to_string()],
        "English",
        VALID_EPUB_ID,
    )
    .unwrap_err();
    assert_eq!(blank.status, 400);
    assert_eq!(
        blank.message,
        "'paragraphs' must contain at least one non-empty entry"
    );
}
