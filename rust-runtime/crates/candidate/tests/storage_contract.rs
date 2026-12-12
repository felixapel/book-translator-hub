use bth_candidate::{
    persistence::{CacheScope, ScopeInput},
    storage::{CacheEntry, MetadataLimits, Store, StoreError, StoreOptions},
};
use serde_json::{Value, json};
use std::{
    fs,
    os::unix::fs::DirBuilderExt,
    path::{Path, PathBuf},
};
use time::{Duration as TimeDelta, OffsetDateTime, format_description::well_known::Rfc3339};

const FIXTURE: &str = include_str!("../../../../tests/parity/fixtures/reference-m2-storage.json");
struct Scratch(PathBuf);
impl Scratch {
    fn new() -> Self {
        let root = std::env::temp_dir().join(format!("bth-m2-test-{}", uuid::Uuid::new_v4()));
        fs::DirBuilder::new().mode(0o700).create(&root).unwrap();
        Self(root)
    }
}
impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn stamp() -> OffsetDateTime {
    OffsetDateTime::parse("2026-01-02T03:04:05+00:00", &Rfc3339).unwrap()
}
fn options() -> StoreOptions {
    StoreOptions {
        ttl_days: 30,
        max_entries: 4,
        hit_flush_threshold: 2,
        ..StoreOptions::default()
    }
}
fn schema_snapshot(path: &Path) -> Value {
    use rusqlite::{Connection, types::Value as SqlValue};
    let conn = Connection::open(path).unwrap();
    let names = conn
        .prepare("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        .unwrap()
        .query_map([], |r| r.get::<_, String>(0))
        .unwrap()
        .collect::<Result<Vec<_>, _>>()
        .unwrap();
    let mut tables = serde_json::Map::new();
    for name in names {
        assert!(matches!(
            name.as_str(),
            "translations" | "translations_v1" | "translations_v2" | "glossary_v1" | "feedback_v1"
        ));
        let column_rows = conn
            .prepare(&format!("PRAGMA table_info({name})"))
            .unwrap()
            .query_map([], |row| {
                Ok(json!([
                    row.get::<_, i64>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, i64>(3)?,
                    row.get::<_, Option<String>>(4)?,
                    row.get::<_, i64>(5)?
                ]))
            })
            .unwrap()
            .collect::<Result<Vec<_>, _>>()
            .unwrap();
        let idx = conn
            .prepare(&format!("PRAGMA index_list({name})"))
            .unwrap()
            .query_map([], |row| {
                Ok((
                    row.get::<_, String>(1)?,
                    row.get::<_, i64>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, i64>(4)?,
                ))
            })
            .unwrap()
            .collect::<Result<Vec<_>, _>>()
            .unwrap();
        let mut indices = serde_json::Map::new();
        for (index, unique, origin, partial) in idx {
            // Test uses only fixed reference table/index names.
            assert!(index.starts_with("idx_cache_v2_") || index.starts_with("sqlite_autoindex_"));
            assert!(index.chars().all(|c| c.is_ascii_alphanumeric() || c == '_'));
            let cols = conn
                .prepare(&format!("PRAGMA index_info({index})"))
                .unwrap()
                .query_map([], |r| r.get::<_, String>(2))
                .unwrap()
                .collect::<Result<Vec<_>, _>>()
                .unwrap();
            indices.insert(
                index,
                json!({"unique":unique!=0,"origin":origin,"partial":partial!=0,"columns":cols}),
            );
        }
        let order = (1..=column_rows.len())
            .map(|n| n.to_string())
            .collect::<Vec<_>>()
            .join(",");
        let rows = conn
            .prepare(&format!("SELECT * FROM {name} ORDER BY {order}"))
            .unwrap()
            .query_map([], |r| {
                let mut vals = Vec::new();
                for i in 0..column_rows.len() {
                    let v = r.get::<_, SqlValue>(i)?;
                    vals.push(match v {
                        SqlValue::Null => Value::Null,
                        SqlValue::Integer(n) => json!(n),
                        SqlValue::Text(s) => json!(s),
                        _ => panic!("unexpected fixture value"),
                    });
                }
                Ok(vals)
            })
            .unwrap()
            .collect::<Result<Vec<_>, _>>()
            .unwrap();
        tables.insert(
            name,
            json!({"columns":column_rows,"indices":indices,"rows":rows}),
        );
    }
    json!({"tables":tables,"user_version":conn.query_row("PRAGMA user_version",[],|r|r.get::<_,i64>(0)).unwrap(),
        "integrity":conn.query_row("PRAGMA integrity_check",[],|r|r.get::<_,String>(0)).unwrap()})
}
#[test]
fn frozen_storage_rows_metadata_and_backup() {
    let mut f: Value = serde_json::from_str(FIXTURE).unwrap();
    // Only the stored key and resulting sort order differ from ddcaa33.
    let votes = f["snapshot"]["tables"]["feedback_v1"]["rows"]
        .as_array_mut()
        .unwrap();
    for row in votes.iter_mut() {
        let scoped = format!(
            "{}\0{}\0{}",
            row[0].as_str().unwrap(),
            row[1].as_str().unwrap(),
            row[2].as_str().unwrap()
        );
        row[2] = json!(format!(
            "\x1fbtf1:{}",
            bth_candidate::persistence::sha256_hex(scoped.as_bytes())
        ));
    }
    votes.sort_by_key(|row| row.to_string());
    let root = Scratch::new();
    let input: ScopeInput = serde_json::from_value(f["scope"].clone()).unwrap();
    let mut other = input.clone();
    other.tenant = "fixture-tenant-two".into();
    let mut other_chapter = input.clone();
    other_chapter.chapter_id = "other-chapter".into();
    let scope = CacheScope::try_from(input).unwrap();
    let other = CacheScope::try_from(other).unwrap();
    let other_chapter = CacheScope::try_from(other_chapter).unwrap();
    let mut store = Store::open(&root.0, options(), stamp()).unwrap();
    store
        .put_many(
            &[
                CacheEntry {
                    text: "Synthetic chapter one",
                    source: " English ",
                    target: "Spanish",
                    translation: "Texto uno",
                    scope: &scope,
                },
                CacheEntry {
                    text: "Synthetic chapter two",
                    source: "English",
                    target: "Spanish",
                    translation: "Texto dos",
                    scope: &other,
                },
            ],
            stamp(),
        )
        .unwrap();
    let t1 = stamp() + TimeDelta::seconds(1) + TimeDelta::microseconds(1);
    let reads = [
        store
            .get(
                "Synthetic chapter one",
                "English",
                "Spanish",
                &scope,
                true,
                t1,
            )
            .unwrap(),
        store
            .get(
                " Synthetic chapter one ",
                "English",
                "Spanish",
                &scope,
                true,
                t1,
            )
            .unwrap(),
        store
            .get(
                "Synthetic chapter one",
                "English",
                "Spanish",
                &other_chapter,
                true,
                t1,
            )
            .unwrap(),
    ];
    assert_eq!(json!(reads), f["reads"]);
    let lim = MetadataLimits::default();
    store
        .put_glossary(
            "fixture-tenant-one",
            "fixture-book",
            " Straße ",
            " calle ",
            &lim,
            t1,
        )
        .unwrap();
    store
        .put_glossary(
            "fixture-tenant-two",
            "fixture-book",
            "Straße",
            "otro",
            &lim,
            t1,
        )
        .unwrap();
    store
        .put_feedback(
            "fixture-tenant-one",
            "fixture-book",
            " para-one ",
            1,
            &lim,
            t1,
        )
        .unwrap();
    let t2 = t1 + TimeDelta::seconds(1);
    store
        .put_glossary(
            "fixture-tenant-one",
            "fixture-book",
            "STRASSE",
            "avenida",
            &lim,
            t2,
        )
        .unwrap();
    store
        .put_glossary(
            "fixture-tenant-one",
            "fixture-book",
            "Café",
            "café",
            &lim,
            t2,
        )
        .unwrap();
    store
        .put_feedback(
            "fixture-tenant-one",
            "fixture-book",
            "para-one",
            -1,
            &lim,
            t2,
        )
        .unwrap();
    store
        .put_feedback(
            "fixture-tenant-one",
            "fixture-book",
            "para-two",
            1,
            &lim,
            t2,
        )
        .unwrap();
    assert_eq!(
        json!(
            store
                .list_glossary("fixture-tenant-one", "fixture-book")
                .unwrap()
        ),
        f["metadata"]["glossary"]
    );
    assert_eq!(
        json!(
            store
                .list_glossary("fixture-tenant-two", "fixture-book")
                .unwrap()
        ),
        f["metadata"]["other_glossary"]
    );
    assert_eq!(
        json!(
            store
                .feedback_summary("fixture-tenant-one", "fixture-book")
                .unwrap()
        ),
        f["metadata"]["feedback"]
    );
    assert_eq!(
        json!(
            store
                .feedback_summary("fixture-tenant-two", "fixture-book")
                .unwrap()
        ),
        f["metadata"]["other_feedback"]
    );
    let backup = Scratch::new();
    store.backup_to(&backup.0, t2).unwrap();
    store.close(t2).unwrap();
    assert_eq!(
        schema_snapshot(&root.0.join("translations.db")),
        f["snapshot"]
    );
    assert_eq!(
        schema_snapshot(&backup.0.join("translations.db")),
        f["snapshot"]
    );
}

#[test]
fn frozen_legacy_layouts_are_preserved_or_rejected_without_schema_change() {
    use rusqlite::Connection;
    let f: Value = serde_json::from_str(FIXTURE).unwrap();
    let v1 = "CREATE TABLE translations (cache_key TEXT PRIMARY KEY,source_text TEXT NOT NULL,source_lang TEXT NOT NULL,target_lang TEXT NOT NULL,translated_text TEXT NOT NULL,model TEXT NOT NULL,created_at TEXT NOT NULL,hit_count INTEGER NOT NULL DEFAULT 0);";
    let v2 = "CREATE TABLE translations_v2 (cache_key TEXT PRIMARY KEY,tenant_hash TEXT NOT NULL,book_hash TEXT NOT NULL,chapter_hash TEXT NOT NULL,context_hash TEXT NOT NULL,source_lang TEXT NOT NULL,target_lang TEXT NOT NULL,translated_text TEXT NOT NULL,provider TEXT NOT NULL,model TEXT NOT NULL,prompt_hash TEXT NOT NULL,protocol_version TEXT NOT NULL,created_at TEXT NOT NULL,last_accessed_at TEXT NOT NULL,hit_count INTEGER NOT NULL DEFAULT 0);";
    for case in f["layouts"].as_array().unwrap() {
        let root = Scratch::new();
        let path = root.0.join("translations.db");
        let conn = Connection::open(&path).unwrap();
        match case["id"].as_str().unwrap() {
            "v1" | "draft" => {
                conn.execute_batch(v1).unwrap();
                conn.execute(
                    "INSERT INTO translations VALUES (?,?,?,?,?,?,?,?)",
                    rusqlite::params![
                        "legacy-key",
                        "Synthetic old source",
                        "English",
                        "Spanish",
                        "Texto anterior",
                        "legacy",
                        "2026-01-01T00:00:00+00:00",
                        1
                    ],
                )
                .unwrap();
                if case["id"] == "draft" {
                    conn.execute_batch("ALTER TABLE translations RENAME TO translations_v1;")
                        .unwrap();
                    conn.execute_batch(&v2.replacen("translations_v2", "translations", 1))
                        .unwrap();
                }
            }
            "ambiguous-v2" => {
                conn.execute_batch(v2).unwrap();
                conn.execute_batch(&v2.replacen("translations_v2", "translations", 1))
                    .unwrap();
            }
            "invalid-v2" => conn
                .execute_batch("CREATE TABLE translations_v2(cache_key TEXT PRIMARY KEY);")
                .unwrap(),
            _ => panic!("unexpected fixture layout"),
        }
        drop(conn);
        assert_eq!(schema_snapshot(&path), case["before"]);
        let result = Store::open(&root.0, options(), stamp());
        assert_eq!(
            result.is_ok(),
            case["accepted"].as_bool().unwrap(),
            "{}",
            case["id"]
        );
        match result {
            Ok(mut store) => {
                let scope = CacheScope::try_from(
                    serde_json::from_value::<ScopeInput>(f["scope"].clone()).unwrap(),
                )
                .unwrap();
                assert_eq!(
                    store
                        .get(
                            "Synthetic old source",
                            "English",
                            "Spanish",
                            &scope,
                            false,
                            stamp()
                        )
                        .unwrap(),
                    None
                );
                store.close(stamp()).unwrap()
            }
            Err(e) => assert_eq!(e.to_string(), case["diagnostic"]),
        }
        assert_eq!(schema_snapshot(&path), case["after"], "{}", case["id"]);
    }
}

#[test]
fn populated_draft_cache_normalizes_and_serves_only_v2() {
    let root = Scratch::new();
    let path = root.0.join("translations.db");
    let f: Value = serde_json::from_str(FIXTURE).unwrap();
    let scope =
        CacheScope::try_from(serde_json::from_value::<ScopeInput>(f["scope"].clone()).unwrap())
            .unwrap();
    let mut store = Store::open(&root.0, options(), stamp()).unwrap();
    store
        .put_many(
            &[CacheEntry {
                text: "draft v2 source",
                source: "English",
                target: "Spanish",
                translation: "draft v2 target",
                scope: &scope,
            }],
            stamp(),
        )
        .unwrap();
    store.close(stamp()).unwrap();
    let conn = rusqlite::Connection::open(&path).unwrap();
    conn.execute_batch("ALTER TABLE translations_v2 RENAME TO translations;
        CREATE TABLE translations_v1 (cache_key TEXT PRIMARY KEY,source_text TEXT NOT NULL,source_lang TEXT NOT NULL,target_lang TEXT NOT NULL,translated_text TEXT NOT NULL,model TEXT NOT NULL,created_at TEXT NOT NULL,hit_count INTEGER NOT NULL DEFAULT 0);
        INSERT INTO translations_v1 VALUES ('draft-v1-key','draft v1 source','English','Spanish','draft v1 target','legacy','2026-01-01T00:00:00+00:00',2);").unwrap();
    drop(conn);
    let mut store = Store::open(&root.0, options(), stamp()).unwrap();
    assert_eq!(
        store
            .get(
                "draft v2 source",
                "English",
                "Spanish",
                &scope,
                false,
                stamp()
            )
            .unwrap()
            .as_deref(),
        Some("draft v2 target")
    );
    assert_eq!(
        store
            .get(
                "draft v1 source",
                "English",
                "Spanish",
                &scope,
                false,
                stamp()
            )
            .unwrap(),
        None
    );
    store.close(stamp()).unwrap();
    let normalized = schema_snapshot(&path);
    assert!(normalized["tables"].get("translations_v1").is_none());
    assert_eq!(
        normalized["tables"]["translations"]["rows"][0][4],
        "draft v1 target"
    );
    assert_eq!(normalized["integrity"], "ok");
}

#[test]
fn refusal_leaves_future_database_and_journal_mode_untouched() {
    for version in [-1, 3, i32::MAX] {
        let root = Scratch::new();
        let db = root.0.join("translations.db");
        let conn = rusqlite::Connection::open(&db).unwrap();
        conn.execute_batch("CREATE TABLE newer(payload TEXT)")
            .unwrap();
        conn.pragma_update(None, "user_version", version).unwrap();
        drop(conn);
        let before = fs::read(&db).unwrap();
        assert!(matches!(
            Store::open(&root.0, options(), stamp()),
            Err(StoreError::Schema("unsupported cache schema version"))
        ));
        assert_eq!(fs::read(&db).unwrap(), before);
        assert!(!root.0.join("translations.db-wal").exists());
    }
}

#[test]
fn invalid_storage_limits_do_not_create_database() {
    // Negative capacity is rejected before conversion to u64 in config.
    // The store must reject an unrepresentable SQLite OFFSET before any write.
    for (ttl_days, max_entries, hit_flush_threshold) in [
        (0, 1, 1),
        (-1, 1, 1),
        (1, 0, 1),
        (1, u64::MAX, 1),
        (1, 1, 0),
    ] {
        let root = Scratch::new();
        assert!(
            Store::open(
                &root.0,
                StoreOptions {
                    ttl_days,
                    max_entries,
                    hit_flush_threshold,
                    ..options()
                },
                stamp()
            )
            .is_err()
        );
        assert_eq!(fs::read_dir(&root.0).unwrap().count(), 0);
    }
}

#[test]
fn two_valid_legacy_tables_remain_distinct_and_are_never_served_by_v2() {
    let root = Scratch::new();
    let path = root.0.join("translations.db");
    let conn = rusqlite::Connection::open(&path).unwrap();
    for (table, translated) in [
        ("translations", "old primary"),
        ("translations_v1", "old draft"),
    ] {
        conn.execute_batch(&format!("CREATE TABLE {table} (cache_key TEXT PRIMARY KEY,source_text TEXT NOT NULL,source_lang TEXT NOT NULL,target_lang TEXT NOT NULL,translated_text TEXT NOT NULL,model TEXT NOT NULL,created_at TEXT NOT NULL,hit_count INTEGER NOT NULL DEFAULT 0);" )).unwrap();
        conn.execute(
            &format!("INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?)"),
            rusqlite::params![
                "same-key",
                "old source",
                "English",
                "Spanish",
                translated,
                "legacy",
                "2026-01-01T00:00:00+00:00",
                1
            ],
        )
        .unwrap();
    }
    drop(conn);
    let fixture: Value = serde_json::from_str(FIXTURE).unwrap();
    let scope = CacheScope::try_from(
        serde_json::from_value::<ScopeInput>(fixture["scope"].clone()).unwrap(),
    )
    .unwrap();
    let mut store = Store::open(&root.0, options(), stamp()).unwrap();
    assert_eq!(
        store
            .get("old source", "English", "Spanish", &scope, false, stamp())
            .unwrap(),
        None
    );
    store
        .put_many(
            &[CacheEntry {
                text: "old source",
                source: "English",
                target: "Spanish",
                translation: "new v2",
                scope: &scope,
            }],
            stamp(),
        )
        .unwrap();
    assert_eq!(
        store
            .get("old source", "English", "Spanish", &scope, false, stamp())
            .unwrap()
            .as_deref(),
        Some("new v2")
    );
    assert_eq!(store.stats(stamp()).unwrap().legacy_tables_preserved, 2);
    store.close(stamp()).unwrap();
    let conn = rusqlite::Connection::open(path).unwrap();
    for (table, translated) in [
        ("translations", "old primary"),
        ("translations_v1", "old draft"),
    ] {
        let row: (String, String) = conn
            .query_row(
                &format!("SELECT cache_key, translated_text FROM {table}"),
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(row, ("same-key".into(), translated.into()));
        let count: i64 = conn
            .query_row(&format!("SELECT COUNT(*) FROM {table}"), [], |row| {
                row.get(0)
            })
            .unwrap();
        assert_eq!(count, 1);
    }
}

#[test]
fn cache_retention_batch_atomicity_and_metadata_caps() {
    let root = Scratch::new();
    let f: Value = serde_json::from_str(FIXTURE).unwrap();
    let scope =
        CacheScope::try_from(serde_json::from_value::<ScopeInput>(f["scope"].clone()).unwrap())
            .unwrap();
    let mut store = Store::open(
        &root.0,
        StoreOptions {
            ttl_days: 1,
            max_entries: 2,
            hit_flush_threshold: 2,
            ..StoreOptions::default()
        },
        stamp(),
    )
    .unwrap();
    let entry = |text, translation| CacheEntry {
        text,
        source: "English",
        target: "Spanish",
        translation,
        scope: &scope,
    };
    store.put_many(&[entry("first", "uno")], stamp()).unwrap();
    assert!(
        store
            .put_many(&[entry("second", "dos"), entry("bad", " ")], stamp())
            .is_err()
    );
    assert_eq!(
        store
            .get("second", "English", "Spanish", &scope, false, stamp())
            .unwrap(),
        None
    );
    assert_eq!(
        store
            .get("first", "English", "Spanish", &scope, true, stamp())
            .unwrap()
            .as_deref(),
        Some("uno")
    );
    assert_eq!(
        store
            .get_many(
                &[
                    ("first", "English", "Spanish", &scope),
                    ("missing", "English", "Spanish", &scope),
                    ("first", "English", "Spanish", &scope),
                ],
                false,
                stamp()
            )
            .unwrap(),
        vec![Some("uno".into()), None, Some("uno".into())]
    );
    assert!(store.get_many(&[], false, stamp()).unwrap().is_empty());
    store
        .record_hit("first", "English", "Spanish", &scope, stamp())
        .unwrap();
    store.flush_hits(stamp()).unwrap();
    assert_eq!(
        store
            .get(
                "first",
                "English",
                "Spanish",
                &scope,
                false,
                stamp() + TimeDelta::days(1)
            )
            .unwrap()
            .as_deref(),
        Some("uno")
    );
    assert_eq!(
        store
            .get(
                "first",
                "English",
                "Spanish",
                &scope,
                false,
                stamp() + TimeDelta::days(1) + TimeDelta::microseconds(1)
            )
            .unwrap(),
        None
    );
    let t = stamp() + TimeDelta::days(2);
    store
        .put_many(&[entry("a", "uno"), entry("b", "dos")], t)
        .unwrap();
    store
        .put_many(
            &[entry("c", "tres"), entry("d", "cuatro")],
            t + TimeDelta::seconds(1),
        )
        .unwrap();
    assert_eq!(
        store
            .stats(t + TimeDelta::seconds(1))
            .unwrap()
            .total_entries,
        2
    );
    assert_eq!(
        store
            .get("a", "English", "Spanish", &scope, false, t)
            .unwrap(),
        None
    );
    assert_eq!(
        store
            .get("d", "English", "Spanish", &scope, false, t)
            .unwrap()
            .as_deref(),
        Some("cuatro")
    );
    let limits = MetadataLimits {
        glossary_book: 1,
        glossary_tenant: 2,
        feedback_book: 1,
        feedback_tenant: 2,
        ..MetadataLimits::default()
    };
    store
        .put_glossary("tenant", "book", "Straße", "calle", &limits, t)
        .unwrap();
    store
        .put_glossary("tenant", "book", "STRASSE", "avenida", &limits, t)
        .unwrap();
    assert!(
        store
            .put_glossary("tenant", "book", "other", "otro", &limits, t)
            .is_err()
    );
    store
        .put_glossary("tenant", "other-book", "other", "otro", &limits, t)
        .unwrap();
    assert!(
        store
            .put_glossary("tenant", "third-book", "other", "otro", &limits, t)
            .is_err()
    );
    assert!(
        store
            .delete_glossary("tenant", "book", "straße", &limits)
            .unwrap()
    );
    assert!(
        !store
            .delete_glossary("tenant", "book", "straße", &limits)
            .unwrap()
    );
    store
        .put_feedback("tenant", "book", "paragraph", 1, &limits, t)
        .unwrap();
    store
        .put_feedback("tenant", "book", "paragraph", -1, &limits, t)
        .unwrap();
    assert!(
        store
            .put_feedback("tenant", "book", "other", 1, &limits, t)
            .is_err()
    );
    assert_eq!(store.feedback_summary("tenant", "book").unwrap().score, -1);
    assert_eq!(
        store
            .feedback_summary("another-tenant", "book")
            .unwrap()
            .total,
        0
    );
    store.close(t).unwrap();
}

#[test]
fn glossary_feedback_huge_limits_behave_like_python_compares() {
    // Recorded from frozen ddcaa33 glossary.py/feedback.py on Python
    // 3.11.15: with entry limits >= 2^63 (saturated to i64::MAX in Rust
    // fields) and term/key limits of 10^6/2^31 or more, writes, listing
    // and summaries all succeed -- Python compares COUNT(*) and len()
    // itself and never binds a limit to SQL. A 5000-char term/key against
    // an exact 4097 limit fails with the configured limit in the message.
    let root = Scratch::new();
    let mut store = Store::open(&root.0, options(), stamp()).unwrap();
    let huge = MetadataLimits {
        glossary_book: i64::MAX,
        glossary_tenant: i64::MAX,
        glossary_term: usize::MAX,
        feedback_book: i64::MAX,
        feedback_tenant: i64::MAX,
        feedback_key: usize::MAX,
    };
    let long_term = "x".repeat(5000);
    store
        .put_glossary("tenant", "book", &long_term, "y", &huge, stamp())
        .unwrap();
    store
        .put_glossary("tenant", "other-book", "Alpha", "Alfa", &huge, stamp())
        .unwrap();
    assert_eq!(store.list_glossary("tenant", "book").unwrap().len(), 1);
    let long_key = "k".repeat(5000);
    store
        .put_feedback("tenant", "book", &long_key, 1, &huge, stamp())
        .unwrap();
    assert_eq!(store.feedback_summary("tenant", "book").unwrap().total, 1);
    let exact = MetadataLimits {
        glossary_term: 4097,
        feedback_key: 4097,
        ..MetadataLimits::default()
    };
    assert!(matches!(
        store.put_glossary("tenant", "book", &long_term, "y", &exact, stamp()),
        Err(StoreError::Validation(message))
            if message == "glossary source exceeds the 4097-character limit"
    ));
    assert!(matches!(
        store.put_feedback("tenant", "book", &long_key, 1, &exact, stamp()),
        Err(StoreError::Validation(message))
            if message == "feedback paragraph key exceeds the 4097-character limit"
    ));
    store.close(stamp()).unwrap();
}

#[test]
fn private_key_modes_and_restore() {
    use bth_candidate::private_artifacts::{KeyKind, load_or_create_key};
    use std::os::unix::fs::{MetadataExt, PermissionsExt};
    for (group, root_mode, key_mode) in [(false, 0o700, 0o600), (true, 0o2750, 0o640)] {
        let root = Scratch::new();
        fs::set_permissions(&root.0, fs::Permissions::from_mode(root_mode)).unwrap();
        let session = load_or_create_key(&root.0, KeyKind::ReaderSession, group).unwrap();
        let tenant = load_or_create_key(&root.0, KeyKind::ReaderTenant, group).unwrap();
        let cwa = load_or_create_key(&root.0, KeyKind::CwaTenant, group).unwrap();
        assert_ne!(tenant, cwa);
        for (name, mode) in [
            ("reader_session_key", 0o600),
            ("tenant_key", key_mode),
            ("cwa_tenant_key", key_mode),
        ] {
            let m = fs::metadata(root.0.join(name)).unwrap();
            assert_eq!(m.mode() & 0o7777, mode);
            assert_eq!(m.len(), 32);
            assert_eq!(m.nlink(), 1);
        }
        assert_eq!(
            load_or_create_key(&root.0, KeyKind::ReaderSession, group).unwrap(),
            session
        );
        fs::remove_file(root.0.join("reader_session_key")).unwrap();
        assert_ne!(
            load_or_create_key(&root.0, KeyKind::ReaderSession, group).unwrap(),
            session
        );
        assert_eq!(
            load_or_create_key(&root.0, KeyKind::ReaderTenant, group).unwrap(),
            tenant
        );
        assert_eq!(
            load_or_create_key(&root.0, KeyKind::CwaTenant, group).unwrap(),
            cwa
        );
        fs::set_permissions(
            root.0.join("reader_session_key"),
            fs::Permissions::from_mode(0o644),
        )
        .unwrap();
        assert!(load_or_create_key(&root.0, KeyKind::ReaderSession, group).is_err());
    }
    let root = Scratch::new();
    let backup = Scratch::new();
    let restored = Scratch::new();
    let mut store = Store::open(&root.0, options(), stamp()).unwrap();
    store
        .put_glossary(
            "fixture-tenant",
            "fixture-book",
            "abc",
            "def",
            &MetadataLimits::default(),
            stamp(),
        )
        .unwrap();
    store.backup_to(&backup.0, stamp()).unwrap();
    store.close(stamp()).unwrap();
    bth_candidate::storage::restore_backup(&backup.0, &restored.0, false).unwrap();
    assert_eq!(
        schema_snapshot(&root.0.join("translations.db")),
        schema_snapshot(&restored.0.join("translations.db"))
    );
}

#[tokio::test]
async fn bounded_worker_drains_and_flushes_accepted_jobs() {
    use bth_candidate::storage_worker::StorageWorker;
    let root = Scratch::new();
    let worker = StorageWorker::start(root.0.clone(), StoreOptions::default())
        .await
        .unwrap();
    let handle = worker.handle();
    let result = handle
        .call(|store| {
            store.put_glossary(
                "tenant",
                "book",
                "one",
                "uno",
                &MetadataLimits::default(),
                OffsetDateTime::now_utc(),
            )
        })
        .await
        .unwrap();
    assert_eq!(result.target, "uno");
    let result = handle
        .call(|store| store.list_glossary("tenant", "book"))
        .await
        .unwrap();
    assert_eq!(result[0].target, "uno");
    worker.shutdown().await.unwrap();
    assert!(handle.call(|_| Ok(())).await.is_err());
    assert_eq!(
        schema_snapshot(&root.0.join("translations.db"))["integrity"],
        "ok"
    );
}

#[test]
fn frozen_reader_key_migration_and_two_hits_flush_count() {
    use bth_candidate::persistence::Subject;
    use bth_candidate::private_artifacts::{KeyKind, load_or_create_key, load_reader_keys};
    let f: Value = serde_json::from_str(include_str!(
        "../../../../tests/parity/fixtures/reference-m2-foundation.json"
    ))
    .unwrap();
    for case in f["reader_key_migration"].as_array().unwrap() {
        let root = Scratch::new();
        if case["legacy_session_only"] == true {
            load_or_create_key(&root.0, KeyKind::ReaderSession, false).unwrap();
        }
        let (session, tenant) = load_reader_keys(&root.0, false).unwrap();
        assert_eq!(
            session == tenant,
            case["tenant_seeded_from_session"].as_bool().unwrap()
        );
        let before = Subject::reader_verified(
            "kavita",
            "http://reader.example.test/api/Account",
            "fixture-user",
            &tenant,
        )
        .unwrap();
        fs::remove_file(root.0.join("reader_session_key")).unwrap();
        let (renewed, retained) = load_reader_keys(&root.0, false).unwrap();
        let after = Subject::reader_verified(
            "kavita",
            "http://reader.example.test/api/Account",
            "fixture-user",
            &retained,
        )
        .unwrap();
        assert_eq!(before.as_str(), after.as_str());
        assert_ne!(renewed, retained);
    }
    let root = Scratch::new();
    let mut store = Store::open(&root.0, StoreOptions::default(), stamp()).unwrap();
    let fixture: Value = serde_json::from_str(FIXTURE).unwrap();
    let scope = CacheScope::try_from(
        serde_json::from_value::<ScopeInput>(fixture["scope"].clone()).unwrap(),
    )
    .unwrap();
    store
        .put_many(
            &[CacheEntry {
                text: "one",
                source: "English",
                target: "Spanish",
                translation: "uno",
                scope: &scope,
            }],
            stamp(),
        )
        .unwrap();
    for _ in 0..2 {
        assert!(
            store
                .get("one", "English", "Spanish", &scope, true, stamp())
                .unwrap()
                .is_some()
        );
    }
    assert_eq!(store.flush_hits(stamp()).unwrap(), 2);
    store.close(stamp()).unwrap();
}

#[test]
fn sqlite_writer_contention_is_bounded_and_does_not_publish_partial_metadata() {
    let root = Scratch::new();
    let mut store = Store::open(&root.0, StoreOptions::default(), stamp()).unwrap();
    let contender = rusqlite::Connection::open(root.0.join("translations.db")).unwrap();
    contender.execute_batch("BEGIN IMMEDIATE").unwrap();
    let started = std::time::Instant::now();
    let result = store.put_glossary(
        "fixture-tenant",
        "fixture-book",
        "Source",
        "Target",
        &MetadataLimits::default(),
        stamp(),
    );
    let elapsed = started.elapsed();
    assert!(matches!(
        result,
        Err(bth_candidate::storage::StoreError::Sql(_))
    ));
    assert!(
        (std::time::Duration::from_secs(4)..std::time::Duration::from_secs(8)).contains(&elapsed),
        "{elapsed:?}"
    );
    contender.execute_batch("ROLLBACK").unwrap();
    assert!(
        store
            .list_glossary("fixture-tenant", "fixture-book")
            .unwrap()
            .is_empty()
    );
    store
        .put_glossary(
            "fixture-tenant",
            "fixture-book",
            "Source",
            "Target",
            &MetadataLimits::default(),
            stamp(),
        )
        .unwrap();
    assert_eq!(
        store
            .list_glossary("fixture-tenant", "fixture-book")
            .unwrap()
            .len(),
        1
    );
    store.close(stamp()).unwrap();
}

#[test]
fn logical_stats_excludes_expired_rows_without_pruning() {
    let root = Scratch::new();
    let f: Value = serde_json::from_str(FIXTURE).unwrap();
    let scope =
        CacheScope::try_from(serde_json::from_value::<ScopeInput>(f["scope"].clone()).unwrap())
            .unwrap();
    let mut store = Store::open(
        &root.0,
        StoreOptions {
            ttl_days: 1,
            ..StoreOptions::default()
        },
        stamp(),
    )
    .unwrap();
    store
        .put_many(
            &[CacheEntry {
                text: "old",
                source: "English",
                target: "Spanish",
                translation: "viejo",
                scope: &scope,
            }],
            stamp(),
        )
        .unwrap();
    let later = stamp() + TimeDelta::days(2);
    store
        .put_many(
            &[CacheEntry {
                text: "new",
                source: "English",
                target: "French",
                translation: "nouveau",
                scope: &scope,
            }],
            later,
        )
        .unwrap();
    let stats = store.stats(later).unwrap();
    // Audit B1: the size counts the WAL and shared-memory files, so a WAL-only
    // cache is never reported as empty, and it is never below the main file.
    let size = |suffix: &str| {
        fs::metadata(root.0.join(format!("translations.db{suffix}")))
            .map(|m| m.len())
            .unwrap_or(0)
    };
    let total = size("") + size("-wal") + size("-shm");
    assert!(size("-wal") > 0 && stats.db_size_mb > 0.0);
    assert!(stats.db_size_mb * 1048576.0 >= size("") as f64 - 1024.0);
    assert_eq!(
        stats.db_size_mb,
        format!("{:.2}", total as f64 / 1048576.0)
            .parse::<f64>()
            .unwrap()
    );
    assert_eq!(stats.total_entries, 1);
    assert_eq!(
        stats.language_pairs,
        std::collections::BTreeMap::from([("English→French".into(), 1)])
    );
    let conn = rusqlite::Connection::open(root.0.join("translations.db")).unwrap();
    let count: i64 = conn
        .query_row("SELECT COUNT(*) FROM translations_v2", [], |r| r.get(0))
        .unwrap();
    assert_eq!(count, 2);
    store.close(later).unwrap();
}

#[test]
fn retained_group_readable_durable_keys_remain_stable_in_private_root() {
    use bth_candidate::private_artifacts::{KeyKind, load_or_create_key};
    use std::os::unix::fs::{MetadataExt, PermissionsExt};
    let root = Scratch::new();
    fs::set_permissions(&root.0, fs::Permissions::from_mode(0o2750)).unwrap();
    let tenant = load_or_create_key(&root.0, KeyKind::ReaderTenant, true).unwrap();
    let cwa = load_or_create_key(&root.0, KeyKind::CwaTenant, true).unwrap();
    fs::set_permissions(&root.0, fs::Permissions::from_mode(0o700)).unwrap();
    assert_eq!(
        tenant,
        load_or_create_key(&root.0, KeyKind::ReaderTenant, false).unwrap()
    );
    assert_eq!(
        cwa,
        load_or_create_key(&root.0, KeyKind::CwaTenant, false).unwrap()
    );
    for name in ["tenant_key", "cwa_tenant_key"] {
        assert_eq!(
            fs::metadata(root.0.join(name)).unwrap().mode() & 0o7777,
            0o640
        );
    }
}

#[test]
fn independent_reader_roots_have_distinct_durable_subjects_and_validate_key_length() {
    use bth_candidate::persistence::Subject;
    use bth_candidate::private_artifacts::{KeyKind, load_or_create_key, load_reader_keys};
    use std::os::unix::fs::PermissionsExt;
    let one = Scratch::new();
    let two = Scratch::new();
    let (_, first) = load_reader_keys(&one.0, false).unwrap();
    let (_, second) = load_reader_keys(&two.0, false).unwrap();
    let subject = |key: &[u8; 32]| {
        Subject::reader_verified(
            "kavita",
            "http://reader.example.test/api/Account",
            "fixture-user",
            key,
        )
        .unwrap()
    };
    assert_ne!(subject(&first).as_str(), subject(&second).as_str());
    let path = two.0.join("tenant_key");
    fs::write(&path, b"incomplete synthetic data").unwrap();
    fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
    assert!(load_or_create_key(&two.0, KeyKind::ReaderTenant, false).is_err());
    assert_eq!(fs::read(&path).unwrap(), b"incomplete synthetic data");
    assert_eq!(load_reader_keys(&one.0, false).unwrap().1, first);
}

#[test]
fn cache_batch_expiration_reasoning_and_buffered_hit_semantics() {
    let fixture: Value = serde_json::from_str(FIXTURE).unwrap();
    let scope = CacheScope::try_from(
        serde_json::from_value::<ScopeInput>(fixture["scope"].clone()).unwrap(),
    )
    .unwrap();
    let root = Scratch::new();
    let mut store = Store::open(
        &root.0,
        StoreOptions {
            ttl_days: 1,
            ..StoreOptions::default()
        },
        stamp(),
    )
    .unwrap();
    let entry = |text, translation| CacheEntry {
        text,
        source: "English",
        target: "Spanish",
        translation,
        scope: &scope,
    };
    store
        .put_many(
            &[
                entry("hello", "<think>synthetic explanation</think>\nHola"),
                entry(
                    "<think>literal source</think> Bye",
                    "<think>literal translation</think> Adiós",
                ),
                entry("normal", "normal translation"),
            ],
            stamp(),
        )
        .unwrap();
    assert_eq!(
        store
            .get("hello", "English", "Spanish", &scope, true, stamp())
            .unwrap(),
        None
    );
    let literal = "<think>literal source</think> Bye";
    assert_eq!(
        store
            .get_many(
                &[
                    ("hello", "English", "Spanish", &scope),
                    (literal, "English", "Spanish", &scope),
                    ("normal", "English", "Spanish", &scope)
                ],
                true,
                stamp()
            )
            .unwrap(),
        vec![
            None,
            Some("<think>literal translation</think> Adiós".into()),
            Some("normal translation".into())
        ]
    );
    let db = rusqlite::Connection::open(root.0.join("translations.db")).unwrap();
    let hits = || {
        db.query_row("SELECT SUM(hit_count) FROM translations_v2", [], |r| {
            r.get::<_, i64>(0)
        })
        .unwrap()
    };
    assert_eq!(hits(), 0, "reads must not write counters before flush");
    assert_eq!(store.flush_hits(stamp()).unwrap(), 2);
    assert_eq!(hits(), 2);
    let later = stamp() + TimeDelta::days(2);
    assert_eq!(
        store
            .get_many(
                &[
                    ("hello", "English", "Spanish", &scope),
                    (literal, "English", "Spanish", &scope),
                    ("normal", "English", "Spanish", &scope)
                ],
                false,
                later
            )
            .unwrap(),
        vec![None, None, None]
    );
    assert_eq!(
        db.query_row("SELECT COUNT(*) FROM translations_v2", [], |r| r
            .get::<_, i64>(0))
            .unwrap(),
        0
    );
    store.close(later).unwrap();
}

#[test]
fn persisted_cache_bytes_and_owned_database_modes() {
    use std::os::unix::fs::{MetadataExt, PermissionsExt};
    let fixture: Value = serde_json::from_str(FIXTURE).unwrap();
    let mut raw: ScopeInput = serde_json::from_value(fixture["scope"].clone()).unwrap();
    raw.tenant = "synthetic-private-tenant-203".into();
    raw.book_id = "synthetic-private-book-309".into();
    raw.chapter_id = "synthetic-private-chapter-421".into();
    let scope = CacheScope::try_from(raw.clone()).unwrap();
    let source = "synthetic source not persisted 999";
    for (group, root_mode, db_mode) in [(false, 0o700, 0o600), (true, 0o2750, 0o640)] {
        let root = Scratch::new();
        fs::set_permissions(&root.0, fs::Permissions::from_mode(root_mode)).unwrap();
        let mut store = Store::open(
            &root.0,
            StoreOptions {
                operator_group: group,
                ..StoreOptions::default()
            },
            stamp(),
        )
        .unwrap();
        store
            .put_many(
                &[CacheEntry {
                    text: source,
                    source: "English",
                    target: "Spanish",
                    translation: "Texto",
                    scope: &scope,
                }],
                stamp(),
            )
            .unwrap();
        store
            .put_glossary(
                &raw.tenant,
                &raw.book_id,
                "fixture term",
                "fixture translation",
                &MetadataLimits::default(),
                stamp(),
            )
            .unwrap();
        store
            .put_feedback(
                &raw.tenant,
                &raw.book_id,
                "fixture paragraph",
                1,
                &MetadataLimits::default(),
                stamp(),
            )
            .unwrap();
        assert_eq!(fs::metadata(&root.0).unwrap().mode() & 0o7777, root_mode);
        for name in [
            "translations.db",
            "translations.db-wal",
            "translations.db-shm",
        ] {
            assert_eq!(
                fs::metadata(root.0.join(name)).unwrap().mode() & 0o777,
                db_mode,
                "{name}"
            );
        }
        store.close(stamp()).unwrap();
        let bytes = fs::read(root.0.join("translations.db")).unwrap();
        for value in [
            source,
            raw.tenant.as_str(),
            raw.book_id.as_str(),
            raw.chapter_id.as_str(),
        ] {
            assert!(
                !bytes.windows(value.len()).any(|w| w == value.as_bytes()),
                "raw identifier or source persisted"
            );
        }
    }
}

#[test]
fn alternate_unsupported_schema_shapes_preserve_original_layout() {
    let v1 = "CREATE TABLE translations (cache_key TEXT PRIMARY KEY,source_text TEXT NOT NULL,source_lang TEXT NOT NULL,target_lang TEXT NOT NULL,translated_text TEXT NOT NULL,model TEXT NOT NULL,created_at TEXT NOT NULL,hit_count INTEGER NOT NULL DEFAULT 0);";
    let v2 = "CREATE TABLE translations_v2 (cache_key TEXT PRIMARY KEY,tenant_hash TEXT NOT NULL,book_hash TEXT NOT NULL,chapter_hash TEXT NOT NULL,context_hash TEXT NOT NULL,source_lang TEXT NOT NULL,target_lang TEXT NOT NULL,translated_text TEXT NOT NULL,provider TEXT NOT NULL,model TEXT NOT NULL,prompt_hash TEXT NOT NULL,protocol_version TEXT NOT NULL,created_at TEXT NOT NULL,last_accessed_at TEXT NOT NULL,hit_count INTEGER NOT NULL DEFAULT 0);";
    for sql in [
        v1.replace(" PRIMARY KEY", ""),
        v2.replace(" PRIMARY KEY", ""),
        v2.replace(
            "tenant_hash TEXT NOT NULL",
            "source_text TEXT NOT NULL,tenant_hash TEXT NOT NULL",
        ),
        v2.replace(" PRIMARY KEY", "").replace(
            "DEFAULT 0);",
            "DEFAULT 0, PRIMARY KEY(cache_key,tenant_hash));",
        ),
        // Accepted draft renames are transactional even if a later schema validation fails.
        format!(
            "{}{}CREATE TABLE glossary_v1 (source_text TEXT);",
            v1.replace("translations (", "translations_v1 ("),
            v2.replace("translations_v2 (", "translations (")
        ),
    ] {
        let root = Scratch::new();
        let path = root.0.join("translations.db");
        let conn = rusqlite::Connection::open(&path).unwrap();
        conn.execute_batch(&sql).unwrap();
        drop(conn);
        let before = schema_snapshot(&path);
        assert!(Store::open(&root.0, options(), stamp()).is_err());
        assert_eq!(schema_snapshot(&path), before);
    }
    let root = Scratch::new();
    let path = root.0.join("translations.db");
    fs::write(&path, b"synthetic non-SQLite content").unwrap();
    for _ in 0..2 {
        assert!(Store::open(&root.0, options(), stamp()).is_err());
        assert_eq!(fs::read(&path).unwrap(), b"synthetic non-SQLite content");
    }
}

#[test]
fn invalid_private_root_leaves_key_files_uncreated() {
    use bth_candidate::private_artifacts::{KeyKind, load_or_create_key};
    use std::os::unix::fs::PermissionsExt;
    let root = Scratch::new();
    fs::set_permissions(&root.0, fs::Permissions::from_mode(0o500)).unwrap();
    for kind in [
        KeyKind::ReaderSession,
        KeyKind::ReaderTenant,
        KeyKind::CwaTenant,
    ] {
        assert!(load_or_create_key(&root.0, kind, false).is_err());
        assert!(!root.0.join(kind.filename()).exists());
    }
    fs::set_permissions(&root.0, fs::Permissions::from_mode(0o700)).unwrap();
}

/// Boundaries probed from the reference interpreter (Python 3.11.15,
/// ddcaa33 `cache.py`, 2026-12-09): import accepts any positive int up to
/// 4300 digits; `init_db()` then raises `OverflowError` for a TTL whose
/// cutoff precedes year 1 (`date value out of range`, then timedelta and
/// C-int limits at larger magnitudes) and for `max_entries` above
/// `i64::MAX` (sqlite3 OFFSET binding). `hit_flush_threshold` has no such
/// failure at any magnitude. TTL errors surface first: `init()` runs
/// `_delete_expired` before `_enforce_cap`.
#[test]
fn cache_limit_boundaries_match_reference_init_db() {
    use bth_candidate::storage::StoreError;
    let f: Value = serde_json::from_str(FIXTURE).unwrap();
    let scope =
        CacheScope::try_from(serde_json::from_value::<ScopeInput>(f["scope"].clone()).unwrap())
            .unwrap();
    let entry = |text, translation| CacheEntry {
        text,
        source: "English",
        target: "Spanish",
        translation,
        scope: &scope,
    };
    // Largest TTL whose cutoff is still >= 0001-01-01 at `stamp()`.
    let year_one = time::Date::from_calendar_date(1, time::Month::January, 1)
        .unwrap()
        .with_hms(3, 4, 5)
        .unwrap()
        .assume_utc();
    let max_working_ttl = (stamp() - year_one).whole_days();

    for ttl_days in [3651, 5000, max_working_ttl] {
        let root = Scratch::new();
        let mut store = Store::open(
            &root.0,
            StoreOptions {
                ttl_days,
                ..StoreOptions::default()
            },
            stamp(),
        )
        .unwrap();
        store.put_many(&[entry("hello", "hola")], stamp()).unwrap();
        assert_eq!(
            store
                .get("hello", "English", "Spanish", &scope, false, stamp())
                .unwrap()
                .as_deref(),
            Some("hola"),
            "ttl_days={ttl_days}"
        );
        assert_eq!(store.stats(stamp()).unwrap().ttl_days, ttl_days);
        store.close(stamp()).unwrap();
    }
    for ttl_days in [max_working_ttl + 1, 999_999_999, 1_000_000_000, i64::MAX] {
        let root = Scratch::new();
        assert!(
            matches!(
                Store::open(
                    &root.0,
                    StoreOptions {
                        ttl_days,
                        ..StoreOptions::default()
                    },
                    stamp(),
                ),
                Err(StoreError::Validation(ref msg)) if msg == "invalid retention days"
            ),
            "ttl_days={ttl_days}"
        );
    }

    let root = Scratch::new();
    let mut store = Store::open(
        &root.0,
        StoreOptions {
            max_entries: i64::MAX as u64,
            ..StoreOptions::default()
        },
        stamp(),
    )
    .unwrap();
    store.put_many(&[entry("hello", "hola")], stamp()).unwrap();
    assert_eq!(store.stats(stamp()).unwrap().max_entries, i64::MAX);
    store.close(stamp()).unwrap();

    for max_entries in [(i64::MAX as u64) + 1, u64::MAX] {
        let root = Scratch::new();
        assert!(
            matches!(
                Store::open(
                    &root.0,
                    StoreOptions {
                        max_entries,
                        ..StoreOptions::default()
                    },
                    stamp(),
                ),
                Err(StoreError::Validation(ref msg))
                    if msg == "cache max entries exceeds integer range"
            ),
            "max_entries={max_entries}"
        );
    }
    // TTL expiry runs before cap enforcement, as in Python `init()`.
    let root = Scratch::new();
    assert!(matches!(
        Store::open(
            &root.0,
            StoreOptions {
                ttl_days: max_working_ttl + 1,
                max_entries: (i64::MAX as u64) + 1,
                ..StoreOptions::default()
            },
            stamp(),
        ),
        Err(StoreError::Validation(ref msg)) if msg == "invalid retention days"
    ));

    // A huge hit-flush threshold never auto-flushes; hits stay pending
    // until an explicit flush (here via `stats()`), as in Python.
    let root = Scratch::new();
    let mut store = Store::open(
        &root.0,
        StoreOptions {
            hit_flush_threshold: u64::MAX,
            ..StoreOptions::default()
        },
        stamp(),
    )
    .unwrap();
    store.put_many(&[entry("hello", "hola")], stamp()).unwrap();
    for _ in 0..3 {
        assert!(
            store
                .get("hello", "English", "Spanish", &scope, true, stamp())
                .unwrap()
                .is_some()
        );
    }
    assert_eq!(store.flush_hits(stamp()).unwrap(), 3);
    assert_eq!(store.flush_hits(stamp()).unwrap(), 0);
    assert_eq!(store.stats(stamp()).unwrap().total_hits, 3);
    store.close(stamp()).unwrap();
}

#[test]
fn retention_cutoff_follows_reference_clock_and_ordering() {
    use bth_candidate::storage::StoreError;
    let f: Value = serde_json::from_str(FIXTURE).unwrap();
    let scope =
        CacheScope::try_from(serde_json::from_value::<ScopeInput>(f["scope"].clone()).unwrap())
            .unwrap();
    let entry = |text, translation| CacheEntry {
        text,
        source: "English",
        target: "Spanish",
        translation,
        scope: &scope,
    };
    let invalid = |r: Result<_, StoreError>| matches!(r, Err(StoreError::Validation(ref msg)) if msg == "invalid retention days");
    let open = |root: &Scratch, ttl_days, hit_flush_threshold, now| {
        Store::open(
            &root.0,
            StoreOptions {
                ttl_days,
                hit_flush_threshold,
                ..StoreOptions::default()
            },
            now,
        )
    };

    // `_utc_now()` converts to UTC before subtracting (ddcaa33 cache.py),
    // so the year-1 boundary is a UTC date boundary. Outcomes recorded from
    // the frozen reference on Python 3.11.15.
    let east = OffsetDateTime::parse("2026-12-09T01:00:00+14:00", &Rfc3339).unwrap();
    assert!(invalid(
        open(&Scratch::new(), 739_958, 100, east).map(|_| ())
    ));
    let west = OffsetDateTime::parse("2026-12-09T23:00:00-14:00", &Rfc3339).unwrap();
    assert!(open(&Scratch::new(), 739_959, 100, west).is_ok());

    let year_one = time::Date::from_calendar_date(1, time::Month::January, 1)
        .unwrap()
        .with_hms(3, 4, 5)
        .unwrap()
        .assume_utc();
    let max_ttl = (stamp() - year_one).whole_days();
    let earlier = stamp() - TimeDelta::days(1);

    // `get` computes the cutoff before the lookup, so a miss raises too.
    let root = Scratch::new();
    let mut store = open(&root, max_ttl, 100, stamp()).unwrap();
    assert!(invalid(
        store
            .get("absent", "English", "Spanish", &scope, false, earlier)
            .map(|_| ())
    ));
    // `put_many` computes the cutoff only when retention is due.
    store.put_many(&[entry("hello", "hola")], earlier).unwrap();
    store.close(stamp()).unwrap();

    // `cleanup` flushes pending hits before computing the cutoff, so the
    // hit is persisted even though the cutoff then fails.
    let root = Scratch::new();
    let mut store = open(&root, 30, u64::MAX, stamp()).unwrap();
    store.put_many(&[entry("hello", "hola")], stamp()).unwrap();
    assert!(
        store
            .get("hello", "English", "Spanish", &scope, true, stamp())
            .unwrap()
            .is_some()
    );
    assert!(invalid(store.cleanup(max_ttl + 1, stamp()).map(|_| ())));
    let hits: i64 = rusqlite::Connection::open(root.0.join("translations.db"))
        .unwrap()
        .query_row("SELECT hit_count FROM translations_v2", [], |r| r.get(0))
        .unwrap();
    assert_eq!(hits, 1);
    store.close(stamp()).unwrap();
}

#[test]
fn feedback_keys_are_scoped_and_legacy_votes_can_be_replaced() {
    let root = Scratch::new();
    let raw = "synthetic paragraph";
    let digest = "\x1fbtf1:16a5a50b711061286b156137c329f83de93ff3ce00daebe766a864848fbec7a5";
    let limits = MetadataLimits {
        feedback_book: 1,
        ..Default::default()
    };
    let mut store = Store::open(&root.0, options(), stamp()).unwrap();
    let entry = store
        .put_feedback("tenant", "book", raw, 1, &limits, stamp())
        .unwrap();
    assert_eq!(entry.para_key, raw);
    drop(store);
    let db = rusqlite::Connection::open(root.0.join("translations.db")).unwrap();
    let read = || {
        db.query_row("SELECT para_key FROM feedback_v1", [], |r| {
            r.get::<_, String>(0)
        })
        .unwrap()
    };
    assert_eq!(read(), digest);
    db.execute("UPDATE feedback_v1 SET para_key=?", [raw])
        .unwrap();
    for _ in 0..2 {
        let mut store = Store::open(&root.0, options(), stamp()).unwrap();
        assert_eq!(read(), digest);
        store
            .put_feedback("tenant", "book", raw, -1, &limits, stamp())
            .unwrap();
        assert_eq!(store.feedback_summary("tenant", "book").unwrap().score, -1);
    }
}
