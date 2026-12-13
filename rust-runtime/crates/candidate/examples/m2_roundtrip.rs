//! Test-only entrypoint for the frozen-reference round-trip. Never included
//! in the candidate Docker build or exposed through its CLI.
use bth_candidate::{
    epub::build_epub,
    persistence::{CacheScope, ScopeInput, Subject},
    private_artifacts::{KeyKind, create_private_file, load_or_create_key, load_reader_keys},
    storage::{CacheEntry, MetadataLimits, Store, StoreOptions, restore_backup},
};
use std::{fs, io::Write, path::PathBuf};
use time::{Duration as TimeDelta, OffsetDateTime, format_description::well_known::Rfc3339};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut args = std::env::args_os().skip(1);
    let root = PathBuf::from(args.next().ok_or("missing scratch root")?).canonicalize()?;
    if args.next().is_some()
        || !root
            .file_name()
            .and_then(|s| s.to_str())
            .is_some_and(|name| name.starts_with("bth-m2-roundtrip-"))
        || !root.join("synthetic-fixture").is_file()
    {
        return Err("requires a marked synthetic round-trip root".into());
    }
    let data = root.join("data");
    let backup = root.join("backup");
    let restored = root.join("restored");
    let t = OffsetDateTime::parse("2026-01-02T03:04:05+00:00", &Rfc3339)? + TimeDelta::seconds(1);
    let (_session, tenant_key) = load_reader_keys(&data, false)?;
    load_or_create_key(&data, KeyKind::CwaTenant, false)?;
    let subject = Subject::reader_verified(
        "kavita",
        "http://reader.example.test/api/Account",
        "fixture-user",
        &tenant_key,
    )?;
    let scope = CacheScope::try_from(ScopeInput {
        tenant: subject.as_str().into(),
        book_id: "fixture-book".into(),
        chapter_id: "fixture-chapter".into(),
        context_hash: "fixture-context".into(),
        provider: "local".into(),
        model: "fixture-model".into(),
        prompt_hash: "fixture-prompt".into(),
        protocol_version: "cwa-translate-single/v1".into(),
    })?;
    let mut store = Store::open(&data, StoreOptions::default(), t)?;
    assert_eq!(
        store
            .get(
                "Python fixture paragraph",
                "English",
                "Spanish",
                &scope,
                true,
                t
            )?
            .as_deref(),
        Some("Texto Python")
    );
    assert_eq!(
        store.get(
            "Rust fixture paragraph",
            "English",
            "Spanish",
            &scope,
            false,
            t
        )?,
        None
    );
    let limits = MetadataLimits::default();
    let entries = store.list_glossary(subject.as_str(), "fixture-book")?;
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0].source, "Straße");
    assert_eq!(
        store.feedback_summary(subject.as_str(), "fixture-book")?.up,
        1
    );
    store.put_many(
        &[CacheEntry {
            text: "Rust fixture paragraph",
            source: "English",
            target: "Spanish",
            translation: "Texto Rust",
            scope: &scope,
        }],
        t,
    )?;
    store.put_glossary(
        subject.as_str(),
        "fixture-book",
        "STRASSE",
        "avenida",
        &limits,
        t,
    )?;
    store.put_glossary(subject.as_str(), "fixture-book", "Café", "café", &limits, t)?;
    store.put_feedback(subject.as_str(), "fixture-book", "para-one", -1, &limits, t)?;
    store.put_feedback(subject.as_str(), "fixture-book", "para-two", 1, &limits, t)?;
    store.backup_to(&backup, t)?;
    store.close(t)?;
    restore_backup(&backup, &restored, false)?;
    let (renewed_session, restored_tenant) = load_reader_keys(&restored, false)?;
    assert_ne!(renewed_session, _session);
    assert_eq!(restored_tenant, tenant_key);
    let renewed = Subject::reader_verified(
        "kavita",
        "http://reader.example.test/api/Account",
        "fixture-user",
        &restored_tenant,
    )?;
    assert_eq!(renewed.as_str(), subject.as_str());

    let mut restored_store = Store::open(&restored, StoreOptions::default(), t)?;
    assert_eq!(
        restored_store
            .get(
                "Rust fixture paragraph",
                "English",
                "Spanish",
                &scope,
                false,
                t
            )?
            .as_deref(),
        Some("Texto Rust")
    );
    restored_store.close(t)?;
    let bytes = build_epub(
        "  Café & <chapter>  ",
        &[
            " Primero & <segundo>. ".into(),
            " ".into(),
            "Después 🌱.".into(),
        ],
        "Spanish",
        "12345678123442348234123456789abc",
    )
    .map_err(|e| e.message)?;
    let mut out = create_private_file(&root.join("synthetic.epub"), 0o600)?;
    out.write_all(&bytes)?;
    out.sync_all()?;
    fs::File::open(&root)?.sync_all()?;
    println!(
        "{{\"python_fixture_read\":true,\"rust_write\":true,\"backup_restore\":true,\"epub_generated\":true}}"
    );
    Ok(())
}
