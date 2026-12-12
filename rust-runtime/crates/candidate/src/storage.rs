//! Synchronous SQLite repositories for one exclusively-owned reader root.
//! Async callers must use a bounded dedicated worker; never call these
//! blocking methods from an executor thread. No production root is selected.
use crate::{
    persistence::{
        CacheScope, TermKind, cache_key, casefold, normalize_term, python_strip, python_timestamp,
        sha256_hex,
    },
    private_artifacts::{create_private_file, owned_file, prepare_root},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::Serialize;
use std::{
    collections::{BTreeMap, HashMap},
    fmt, fs,
    io::{self, Read, Write},
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    time::{Duration, Instant},
};
use time::OffsetDateTime;

pub type Result<T> = std::result::Result<T, StoreError>;
#[derive(Debug)]
pub enum StoreError {
    Validation(String),
    Schema(&'static str),
    Sql(rusqlite::Error),
    Io(io::Error),
    BackupTimeout,
    QueueFull,
    Closed,
    ShutdownTimeout,
}
impl fmt::Display for StoreError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Validation(s) => f.write_str(s),
            Self::Schema(s) => f.write_str(s),
            Self::Sql(_) => f.write_str("candidate storage database operation failed"),
            Self::Io(_) => f.write_str("candidate private storage operation failed"),
            Self::BackupTimeout => f.write_str("candidate storage backup deadline exceeded"),
            Self::QueueFull => f.write_str("candidate storage queue is full"),
            Self::Closed => f.write_str("candidate storage worker is closed"),
            Self::ShutdownTimeout => f.write_str("candidate storage shutdown deadline exceeded"),
        }
    }
}
impl std::error::Error for StoreError {}
impl From<rusqlite::Error> for StoreError {
    fn from(e: rusqlite::Error) -> Self {
        Self::Sql(e)
    }
}
impl From<io::Error> for StoreError {
    fn from(e: io::Error) -> Self {
        Self::Io(e)
    }
}
fn validation(s: impl Into<String>) -> StoreError {
    StoreError::Validation(s.into())
}

const V2_SQL:&str="CREATE TABLE IF NOT EXISTS translations_v2 (
 cache_key TEXT PRIMARY KEY, tenant_hash TEXT NOT NULL, book_hash TEXT NOT NULL,
 chapter_hash TEXT NOT NULL, context_hash TEXT NOT NULL, source_lang TEXT NOT NULL,
 target_lang TEXT NOT NULL, translated_text TEXT NOT NULL, provider TEXT NOT NULL,
 model TEXT NOT NULL, prompt_hash TEXT NOT NULL, protocol_version TEXT NOT NULL,
 created_at TEXT NOT NULL, last_accessed_at TEXT NOT NULL, hit_count INTEGER NOT NULL DEFAULT 0
); CREATE INDEX IF NOT EXISTS idx_cache_v2_langs ON translations_v2(tenant_hash,source_lang,target_lang);
 CREATE INDEX IF NOT EXISTS idx_cache_v2_created ON translations_v2(created_at);
 CREATE INDEX IF NOT EXISTS idx_cache_v2_accessed ON translations_v2(last_accessed_at,created_at);";
const GLOSSARY_SQL:&str="CREATE TABLE IF NOT EXISTS glossary_v1 (
 tenant_hash TEXT NOT NULL, book_hash TEXT NOT NULL, source_norm TEXT NOT NULL,
 source_text TEXT NOT NULL, target_text TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 PRIMARY KEY(tenant_hash,book_hash,source_norm));";
const FEEDBACK_SQL: &str = "CREATE TABLE IF NOT EXISTS feedback_v1 (
 tenant_hash TEXT NOT NULL, book_hash TEXT NOT NULL, para_key TEXT NOT NULL,
 rating INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 PRIMARY KEY(tenant_hash,book_hash,para_key));";
type Column = (&'static str, &'static str, bool, i64);
const V1: &[Column] = &[
    ("cache_key", "TEXT", false, 1),
    ("source_text", "TEXT", true, 0),
    ("source_lang", "TEXT", true, 0),
    ("target_lang", "TEXT", true, 0),
    ("translated_text", "TEXT", true, 0),
    ("model", "TEXT", true, 0),
    ("created_at", "TEXT", true, 0),
    ("hit_count", "INTEGER", true, 0),
];
const V2: &[Column] = &[
    ("cache_key", "TEXT", false, 1),
    ("tenant_hash", "TEXT", true, 0),
    ("book_hash", "TEXT", true, 0),
    ("chapter_hash", "TEXT", true, 0),
    ("context_hash", "TEXT", true, 0),
    ("source_lang", "TEXT", true, 0),
    ("target_lang", "TEXT", true, 0),
    ("translated_text", "TEXT", true, 0),
    ("provider", "TEXT", true, 0),
    ("model", "TEXT", true, 0),
    ("prompt_hash", "TEXT", true, 0),
    ("protocol_version", "TEXT", true, 0),
    ("created_at", "TEXT", true, 0),
    ("last_accessed_at", "TEXT", true, 0),
    ("hit_count", "INTEGER", true, 0),
];
const GLOSSARY: &[Column] = &[
    ("tenant_hash", "TEXT", true, 1),
    ("book_hash", "TEXT", true, 2),
    ("source_norm", "TEXT", true, 3),
    ("source_text", "TEXT", true, 0),
    ("target_text", "TEXT", true, 0),
    ("created_at", "TEXT", true, 0),
    ("updated_at", "TEXT", true, 0),
];
const FEEDBACK: &[Column] = &[
    ("tenant_hash", "TEXT", true, 1),
    ("book_hash", "TEXT", true, 2),
    ("para_key", "TEXT", true, 3),
    ("rating", "INTEGER", true, 0),
    ("created_at", "TEXT", true, 0),
    ("updated_at", "TEXT", true, 0),
];
fn table_shape(
    conn: &Connection,
    table: &'static str,
) -> Result<BTreeMap<String, (String, bool, i64)>> {
    assert!(matches!(
        table,
        "translations" | "translations_v1" | "translations_v2" | "glossary_v1" | "feedback_v1"
    ));
    let mut stmt = conn.prepare(&format!("PRAGMA table_info({table})"))?;
    let rows = stmt.query_map([], |row| {
        Ok((
            row.get::<_, String>(1)?,
            (
                row.get::<_, String>(2)?.to_uppercase(),
                row.get::<_, i64>(3)? != 0,
                row.get::<_, i64>(5)?,
            ),
        ))
    })?;
    Ok(rows.collect::<std::result::Result<_, _>>()?)
}
fn matches_shape(actual: &BTreeMap<String, (String, bool, i64)>, expected: &[Column]) -> bool {
    actual.len() == expected.len()
        && expected.iter().all(|(name, kind, notnull, pk)| {
            actual
                .get(*name)
                .is_some_and(|(a, b, c)| a == kind && b == notnull && c == pk)
        })
}
// Reserved control prefix cannot occur in a normalized client key.
fn feedback_storage_key(tenant: &str, book: &str, key: &str) -> String {
    format!(
        "\x1fbtf1:{}",
        sha256_hex(format!("{tenant}\0{book}\0{key}").as_bytes())
    )
}

fn migrate_feedback_keys(conn: &Connection) -> Result<()> {
    if table_shape(conn, "feedback_v1")?.is_empty() {
        return Ok(());
    }
    let mut start = i64::MIN;
    let mut select = conn.prepare(
        "SELECT rowid,tenant_hash,book_hash,para_key FROM feedback_v1
         WHERE rowid >= ? AND substr(para_key,1,6) != ? ORDER BY rowid LIMIT 256",
    )?;
    let mut insert = conn.prepare(
        "INSERT INTO feedback_v1 (tenant_hash,book_hash,para_key,rating,created_at,updated_at)
         SELECT tenant_hash, book_hash, ?, rating, created_at, updated_at
         FROM feedback_v1 WHERE rowid=?
         ON CONFLICT(tenant_hash,book_hash,para_key) DO UPDATE SET
         rating=CASE WHEN excluded.updated_at > updated_at THEN excluded.rating ELSE rating END,
         updated_at=max(updated_at,excluded.updated_at), created_at=min(created_at,excluded.created_at)")?;
    let mut delete = conn.prepare("DELETE FROM feedback_v1 WHERE rowid=?")?;
    loop {
        let rows = select
            .query_map(params![start, "\x1fbtf1:"], |r| {
                Ok((
                    r.get::<_, i64>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                ))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        for (rowid, tenant, book, key) in &rows {
            insert.execute(params![feedback_storage_key(tenant, book, key), rowid])?;
            delete.execute([rowid])?;
        }
        if rows.len() < 256 || rows[255].0 == i64::MAX {
            return Ok(());
        }
        start = rows[255].0 + 1;
    }
}

fn check_schema_version(conn: &Connection) -> Result<()> {
    match conn.pragma_query_value(None, "user_version", |row| row.get::<_, i64>(0))? {
        0..=2 => Ok(()), // Unversioned, legacy v1 and current v2.
        _ => Err(StoreError::Schema("unsupported cache schema version")),
    }
}

fn normalize_layout(conn: &Connection) -> Result<()> {
    let primary = table_shape(conn, "translations")?;
    let v2 = table_shape(conn, "translations_v2")?;
    let draft = table_shape(conn, "translations_v1")?;
    let primary_v1 = matches_shape(&primary, V1);
    let primary_v2 = matches_shape(&primary, V2);
    if !primary.is_empty() && primary_v1 == primary_v2 {
        return Err(StoreError::Schema("unsupported translations cache schema"));
    }
    if !v2.is_empty() && !matches_shape(&v2, V2) {
        return Err(StoreError::Schema(
            "translations_v2 does not contain the expected v2 schema",
        ));
    }
    if !draft.is_empty() && !matches_shape(&draft, V1) {
        return Err(StoreError::Schema(
            "translations_v1 does not contain the expected v1 schema",
        ));
    }
    if primary_v2 {
        if !v2.is_empty() {
            return Err(StoreError::Schema("ambiguous duplicate v2 cache tables"));
        }
        conn.execute_batch("ALTER TABLE translations RENAME TO translations_v2;")?;
        if !draft.is_empty() {
            conn.execute_batch("ALTER TABLE translations_v1 RENAME TO translations;")?;
        }
    } else if primary.is_empty() && !draft.is_empty() {
        conn.execute_batch("ALTER TABLE translations_v1 RENAME TO translations;")?;
    }
    for (table, expected) in [("glossary_v1", GLOSSARY), ("feedback_v1", FEEDBACK)] {
        let existing = table_shape(conn, table)?;
        if !existing.is_empty() && !matches_shape(&existing, expected) {
            return Err(StoreError::Schema("unsupported metadata schema"));
        }
    }
    Ok(())
}

#[derive(Clone, Copy, Debug)]
pub struct StoreOptions {
    pub ttl_days: i64,
    /// Bare-`int()` magnitude as parsed; `Store::open` rejects values over
    /// `i64::MAX`, where Python's sqlite3 binding overflows (see `open`).
    pub max_entries: u64,
    pub hit_flush_threshold: u64,
    pub operator_group: bool,
    pub harden_existing: bool,
}
impl Default for StoreOptions {
    fn default() -> Self {
        Self {
            ttl_days: 90,
            max_entries: 100_000,
            hit_flush_threshold: 100,
            operator_group: false,
            harden_existing: false,
        }
    }
}
#[derive(Clone, Copy, Debug)]
pub struct MetadataLimits {
    pub glossary_book: i64,
    pub glossary_tenant: i64,
    pub glossary_term: usize,
    pub feedback_book: i64,
    pub feedback_tenant: i64,
    pub feedback_key: usize,
}
impl Default for MetadataLimits {
    fn default() -> Self {
        Self {
            glossary_book: 200,
            glossary_tenant: 5000,
            glossary_term: 200,
            feedback_book: 5000,
            feedback_tenant: 50000,
            feedback_key: 128,
        }
    }
}
pub struct CacheEntry<'a> {
    pub text: &'a str,
    pub source: &'a str,
    pub target: &'a str,
    pub translation: &'a str,
    pub scope: &'a CacheScope,
}
#[derive(Serialize, PartialEq, Eq)]
pub struct GlossaryEntry {
    pub source: String,
    pub target: String,
}
#[derive(Serialize, PartialEq, Eq)]
pub struct FeedbackEntry {
    pub para_key: String,
    pub rating: i64,
}
#[derive(Serialize, PartialEq, Eq)]
pub struct FeedbackSummary {
    pub up: i64,
    pub down: i64,
    pub total: i64,
    pub score: i64,
}

#[derive(Serialize, Debug, PartialEq)]
pub struct CacheStats {
    pub schema_version: i64,
    pub total_entries: i64,
    pub total_hits: i64,
    pub db_size_mb: f64,
    pub ttl_days: i64,
    pub max_entries: i64,
    pub legacy_tables_preserved: i64,
    pub language_pairs: BTreeMap<String, i64>,
}

pub struct Store {
    conn: Connection,
    root: PathBuf,
    options: StoreOptions,
    pending: HashMap<String, u64>,
    pending_total: u64,
    /// Buffered hit accounting stays bounded while flushes keep failing:
    /// at most ten flush thresholds of counts are retained, further hits
    /// are shed (and logged) until a flush recovers.
    pending_cap: u64,
    shed_logged: bool,
    retry_hits_at: Option<Instant>,
    writes_since_prune: i64,
}
fn file_mode(group: bool) -> u32 {
    if group { 0o640 } else { 0o600 }
}
fn secure_files(root: &Path, group: bool) -> Result<()> {
    for name in [
        "translations.db",
        "translations.db-wal",
        "translations.db-shm",
    ] {
        match owned_file(&root.join(name), true) {
            Ok(file) => file.set_permissions(fs::Permissions::from_mode(file_mode(group)))?,
            Err(e) if e.kind() == io::ErrorKind::NotFound => {}
            Err(e) => return Err(e.into()),
        }
    }
    Ok(())
}
fn cutoff(now: OffsetDateTime, days: i64) -> Result<String> {
    // `_utc_now()` converts the injected clock to UTC before subtracting,
    // so the year-1 boundary below is a UTC date boundary.
    let now = now.to_offset(time::UtcOffset::UTC);
    let delta = time::Duration::seconds(
        days.checked_mul(86400)
            .ok_or_else(|| validation("invalid retention days"))?,
    );
    let time = now
        .checked_sub(delta)
        .ok_or_else(|| validation("invalid retention days"))?;
    // Python datetimes start at year 1: `now - timedelta(days=D)` raises
    // `OverflowError: date value out of range` once the cutoff would fall
    // before 0001-01-01 (the `D_ok` boundary probed from ddcaa33 `cache.py`).
    // The `time` crate admits negative years, whose timestamps would also
    // break the lexicographic `created_at` comparison, so reject them here.
    if time.year() < 1 {
        return Err(validation("invalid retention days"));
    }
    Ok(python_timestamp(time))
}

/// SQLite integers are signed 64-bit: Python accepts `max_entries` at parse
/// time but its `_enforce_cap` OFFSET binding raises `OverflowError: Python
/// int too large to convert to SQLite INTEGER` above `i64::MAX` (ddcaa33
/// `cache.py`). Mirror that at store open, after the TTL cutoff check, as
/// `init()` runs `_delete_expired` before `_enforce_cap`.
fn cap_offset(max_entries: u64) -> Result<i64> {
    i64::try_from(max_entries).map_err(|_| validation("cache max entries exceeds integer range"))
}
fn delete_expired(conn: &Connection, cutoff: &str) -> Result<usize> {
    Ok(conn.execute("DELETE FROM translations_v2 WHERE created_at < ?", [cutoff])?)
}
fn enforce_cap(conn: &Connection, limit: i64) -> Result<()> {
    conn.execute("DELETE FROM translations_v2 WHERE cache_key IN (
        SELECT cache_key FROM translations_v2 ORDER BY last_accessed_at DESC,created_at DESC,cache_key DESC LIMIT -1 OFFSET ?)",[limit])?;
    Ok(())
}
impl Store {
    pub fn open(root: &Path, options: StoreOptions, now: OffsetDateTime) -> Result<Self> {
        if options.ttl_days <= 0 || options.max_entries == 0 || options.hit_flush_threshold == 0 {
            return Err(validation("invalid candidate cache limits"));
        }
        let expiry = cutoff(now, options.ttl_days)?;
        let max_offset = cap_offset(options.max_entries)?;
        prepare_root(root, options.operator_group, options.harden_existing)?;
        let db = root.join("translations.db");
        match create_private_file(&db, file_mode(options.operator_group)) {
            Ok(_) => {}
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {
                owned_file(&db, true)?;
            }
            Err(e) => return Err(e.into()),
        }
        let mut conn = Connection::open(&db)?;
        check_schema_version(&conn)?;
        secure_files(root, options.operator_group)?;
        conn.busy_timeout(Duration::from_secs(5))?;
        conn.execute_batch("PRAGMA journal_mode=WAL;PRAGMA synchronous=NORMAL;PRAGMA busy_timeout=5000;
            PRAGMA wal_autocheckpoint=1000;PRAGMA mmap_size=268435456;PRAGMA cache_size=-64000;PRAGMA temp_store=MEMORY;")?;
        secure_files(root, options.operator_group)?;
        {
            let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
            check_schema_version(&tx)?;
            normalize_layout(&tx)?;
            migrate_feedback_keys(&tx)?;
            tx.execute_batch(V2_SQL)?;
            tx.pragma_update(None, "user_version", 2)?;
            delete_expired(&tx, &expiry)?;
            enforce_cap(&tx, max_offset)?;
            tx.commit()?;
        }
        secure_files(root, options.operator_group)?;
        let pending_cap = options.hit_flush_threshold.saturating_mul(10);
        Ok(Self {
            conn,
            root: root.to_owned(),
            options,
            pending: HashMap::new(),
            pending_total: 0,
            pending_cap,
            shed_logged: false,
            retry_hits_at: None,
            writes_since_prune: 0,
        })
    }
    pub fn get(
        &mut self,
        text: &str,
        source: &str,
        target: &str,
        scope: &CacheScope,
        record_hit: bool,
        now: OffsetDateTime,
    ) -> Result<Option<String>> {
        let key = cache_key(text, source, target, scope).map_err(|e| validation(e.to_string()))?;
        // `get` computes the cutoff before the lookup, so a miss raises too.
        let expiry = cutoff(now, self.options.ttl_days)?;
        let found: Option<(String, String)> = self
            .conn
            .query_row(
                "SELECT translated_text,created_at FROM translations_v2 WHERE cache_key=?",
                [&key],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?;
        let Some((translated, created)) = found else {
            return Ok(None);
        };
        if created < expiry {
            self.conn.execute(
                "DELETE FROM translations_v2 WHERE cache_key=? AND created_at=?",
                params![key, created],
            )?;
            return Ok(None);
        }
        if translated
            .trim_start_matches(crate::persistence::python_whitespace)
            .starts_with("<think>")
            && !text.contains("<think>")
        {
            return Ok(None);
        }
        if record_hit {
            self.queue_hit(key, now)?;
        }
        Ok(Some(translated))
    }
    /// Aligned batch reads; duplicates retain their per-occurrence hit counts.
    /// The dedicated per-reader worker serializes this with all other writes.
    pub fn get_many(
        &mut self,
        entries: &[(&str, &str, &str, &CacheScope)],
        record_hit: bool,
        now: OffsetDateTime,
    ) -> Result<Vec<Option<String>>> {
        let mut memo = HashMap::new();
        let mut keys = Vec::with_capacity(entries.len());
        for &(text, source, target, scope) in entries {
            let key = match memo.entry((text, source, target, scope)) {
                std::collections::hash_map::Entry::Occupied(entry) => entry.into_mut(),
                std::collections::hash_map::Entry::Vacant(entry) => entry.insert(
                    cache_key(text, source, target, scope)
                        .map_err(|e| validation(e.to_string()))?,
                ),
            };
            keys.push(key.clone());
        }
        let threshold = cutoff(now, self.options.ttl_days)?;
        let mut rows = HashMap::new();
        // Chunk placeholders to stay below SQLite's variable bound.
        for chunk in keys.chunks(500) {
            let placeholders = vec!["?"; chunk.len()].join(",");
            let mut statement = self.conn.prepare(&format!("SELECT cache_key,translated_text,created_at FROM translations_v2 WHERE cache_key IN ({placeholders})"))?;
            let found = statement.query_map(rusqlite::params_from_iter(chunk), |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                ))
            })?;
            for row in found {
                let (key, text, created) = row?;
                rows.insert(key, (text, created));
            }
        }
        if rows.values().any(|(_, created)| created < &threshold) {
            let tx = self
                .conn
                .transaction_with_behavior(TransactionBehavior::Immediate)?;
            for (key, (_, created)) in rows.iter().filter(|(_, (_, created))| created < &threshold)
            {
                tx.execute(
                    "DELETE FROM translations_v2 WHERE cache_key=? AND created_at=?",
                    params![key, created],
                )?;
            }
            tx.commit()?;
        }
        let mut result = Vec::with_capacity(keys.len());
        for ((text, _, _, _), key) in entries.iter().zip(keys) {
            let found = rows.get(&key).filter(|(translated, created)| {
                created >= &threshold
                    && (text.contains("<think>")
                        || !translated
                            .trim_start_matches(crate::persistence::python_whitespace)
                            .starts_with("<think>"))
            });
            result.push(found.map(|(translated, _)| translated.clone()));
            if found.is_some() && record_hit {
                self.queue_hit(key, now)?;
            }
        }
        Ok(result)
    }
    pub fn record_hit(
        &mut self,
        text: &str,
        source: &str,
        target: &str,
        scope: &CacheScope,
        now: OffsetDateTime,
    ) -> Result<()> {
        let key = cache_key(text, source, target, scope).map_err(|e| validation(e.to_string()))?;
        self.queue_hit(key, now)
    }
    fn queue_hit(&mut self, key: String, now: OffsetDateTime) -> Result<()> {
        let shed = self.pending_total >= self.pending_cap;
        if !shed {
            *self.pending.entry(key).or_default() += 1;
            self.pending_total += 1;
        }
        if shed && !self.shed_logged {
            eprintln!(
                "WARNING cache hit accounting full at {}. Dropping extra counters.",
                self.pending_cap
            );
            self.shed_logged = true;
        }
        if self.pending_total < self.options.hit_flush_threshold
            || self.retry_hits_at.is_some_and(|at| Instant::now() < at)
        {
            return Ok(());
        }
        // The serialized storage worker must not block other requests behind
        // a writer merely to persist hit counters.
        self.conn.busy_timeout(Duration::ZERO)?;
        let result = self.flush_hits(now);
        self.conn.busy_timeout(Duration::from_secs(5))?;
        if let Err(error) = result {
            use rusqlite::ErrorCode::*;
            match &error {
                StoreError::Sql(e)
                    if matches!(
                        e.sqlite_error_code(),
                        Some(
                            DatabaseBusy
                                | DatabaseLocked
                                | ReadOnly
                                | DiskFull
                                | SystemIoFailure
                                | CannotOpen
                                | AuthorizationForStatementDenied
                                | PermissionDenied
                        )
                    ) =>
                {
                    self.retry_hits_at = Some(Instant::now() + Duration::from_secs(1));
                    eprintln!("WARNING cache hit flush deferred: {error}");
                }
                _ => return Err(error),
            }
        }
        Ok(())
    }
    pub fn flush_hits(&mut self, now: OffsetDateTime) -> Result<usize> {
        if self.pending.is_empty() {
            return Ok(0);
        }
        let timestamp = python_timestamp(now);
        let tx = self
            .conn
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        for (key, count) in &self.pending {
            let count = i64::try_from(*count)
                .map_err(|_| validation("cache hit count exceeds integer range"))?;
            tx.execute("UPDATE translations_v2 SET hit_count=hit_count+?,last_accessed_at=? WHERE cache_key=?",params![count,timestamp,key])?;
        }
        tx.commit()?;
        let total = usize::try_from(self.pending_total)
            .map_err(|_| validation("cache hit count exceeds integer range"))?;
        self.pending.clear();
        self.pending_total = 0;
        self.shed_logged = false;
        self.retry_hits_at = None;
        Ok(total)
    }
    pub fn put_many(&mut self, entries: &[CacheEntry<'_>], now: OffsetDateTime) -> Result<()> {
        if entries.is_empty() {
            return Err(validation("cache entries must be one non-empty list"));
        }
        let mut keys = Vec::with_capacity(entries.len());
        for entry in entries {
            if python_strip(entry.translation).is_empty() {
                return Err(validation("translated_text must be a non-empty string"));
            }
            keys.push(
                cache_key(entry.text, entry.source, entry.target, entry.scope)
                    .map_err(|e| validation(e.to_string()))?,
            );
        }
        let time = python_timestamp(now);
        let total = self
            .writes_since_prune
            .saturating_add(i64::try_from(entries.len()).unwrap_or(i64::MAX));
        let due = total >= i64::try_from(self.options.max_entries.min(1000)).unwrap_or(i64::MAX);
        let tx = self
            .conn
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        for (entry, key) in entries.iter().zip(keys) {
            let s = entry.scope.dimensions();
            tx.execute("INSERT INTO translations_v2 (cache_key,tenant_hash,book_hash,chapter_hash,context_hash,source_lang,target_lang,translated_text,provider,model,prompt_hash,protocol_version,created_at,last_accessed_at,hit_count)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0) ON CONFLICT(cache_key) DO UPDATE SET translated_text=excluded.translated_text,
              provider=excluded.provider,model=excluded.model,prompt_hash=excluded.prompt_hash,protocol_version=excluded.protocol_version,created_at=excluded.created_at,last_accessed_at=excluded.last_accessed_at",
                params![key,sha256_hex(s.tenant.as_bytes()),sha256_hex(s.book_id.as_bytes()),sha256_hex(s.chapter_id.as_bytes()),sha256_hex(s.context_hash.as_bytes()),
                    python_strip(entry.source),python_strip(entry.target),entry.translation,s.provider,s.model,s.prompt_hash,s.protocol_version,time,time])?;
        }
        // `put_many` counts the rows and resets the watermark once the
        // inserts succeed, before retention runs, and computes the cutoff
        // only when retention is due.
        self.writes_since_prune = if due { 0 } else { total };
        if due {
            delete_expired(&tx, &cutoff(now, self.options.ttl_days)?)?;
            enforce_cap(&tx, cap_offset(self.options.max_entries)?)?;
        }
        tx.commit()?;
        Ok(())
    }
    /// Logical monitoring snapshot; expiration is filtered but never pruned by
    /// this read. Existing pending hit accounting is flushed as in v2.
    pub fn stats(&mut self, now: OffsetDateTime) -> Result<CacheStats> {
        self.flush_hits(now)?;
        let threshold = cutoff(now, self.options.ttl_days)?;
        let (total_entries, total_hits) = self.conn.query_row(
            "SELECT COUNT(*),COALESCE(SUM(hit_count),0) FROM translations_v2 WHERE created_at>=?",
            [&threshold],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?;
        let mut stmt = self.conn.prepare("SELECT source_lang,target_lang,COUNT(*) FROM translations_v2 WHERE created_at>=? GROUP BY source_lang,target_lang")?;
        let pairs = stmt.query_map([&threshold], |r| {
            Ok((
                format!("{}→{}", r.get::<_, String>(0)?, r.get::<_, String>(1)?),
                r.get::<_, i64>(2)?,
            ))
        })?;
        let legacy: i64 = self.conn.query_row(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name LIKE 'translations_v1%'", [], |r| r.get(0)
        )?;
        let legacy_tables_preserved = legacy
            + i64::from(table_shape(&self.conn, "translations")?.contains_key("source_text"));
        let mut bytes = 0;
        for name in [
            "translations.db",
            "translations.db-wal",
            "translations.db-shm",
        ] {
            match fs::metadata(self.root.join(name)) {
                Ok(meta) => bytes += meta.len(),
                Err(e) if e.kind() == io::ErrorKind::NotFound => {}
                Err(e) => return Err(e.into()),
            }
        }
        Ok(CacheStats {
            schema_version: 2,
            total_entries,
            total_hits,
            db_size_mb: (bytes as f64 / 1048576.0 * 100.0).round_ties_even() / 100.0,
            ttl_days: self.options.ttl_days,
            max_entries: cap_offset(self.options.max_entries)?,
            legacy_tables_preserved,
            language_pairs: pairs.collect::<std::result::Result<_, _>>()?,
        })
    }
    pub fn cleanup(&mut self, days: i64, now: OffsetDateTime) -> Result<usize> {
        if days <= 0 {
            return Err(validation("days must be a positive integer"));
        }
        // `cleanup` flushes pending hits before it computes the cutoff.
        self.flush_hits(now)?;
        let expiry = cutoff(now, days)?;
        let tx = self
            .conn
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let count = delete_expired(&tx, &expiry)?;
        enforce_cap(&tx, cap_offset(self.options.max_entries)?)?;
        tx.commit()?;
        Ok(count)
    }
    fn glossary_schema(&self) -> Result<()> {
        self.conn.execute_batch(GLOSSARY_SQL)?;
        Ok(())
    }
    fn feedback_schema(&self) -> Result<()> {
        self.conn.execute_batch(FEEDBACK_SQL)?;
        Ok(())
    }
    pub fn list_glossary(&self, tenant: &str, book: &str) -> Result<Vec<GlossaryEntry>> {
        self.glossary_schema()?;
        let mut stmt=self.conn.prepare("SELECT source_text,target_text FROM glossary_v1 WHERE tenant_hash=? AND book_hash=? ORDER BY source_norm ASC")?;
        let rows = stmt.query_map(
            params![sha256_hex(tenant.as_bytes()), sha256_hex(book.as_bytes())],
            |r| {
                Ok(GlossaryEntry {
                    source: r.get(0)?,
                    target: r.get(1)?,
                })
            },
        )?;
        Ok(rows.collect::<std::result::Result<_, _>>()?)
    }
    pub fn put_glossary(
        &mut self,
        tenant: &str,
        book: &str,
        source: &str,
        target: &str,
        limits: &MetadataLimits,
        now: OffsetDateTime,
    ) -> Result<GlossaryEntry> {
        let source = normalize_term(source, TermKind::GlossarySource, limits.glossary_term)
            .map_err(validation)?;
        let target = normalize_term(target, TermKind::GlossaryTarget, limits.glossary_term)
            .map_err(validation)?;
        let norm = casefold(&source);
        let tenant = sha256_hex(tenant.as_bytes());
        let book = sha256_hex(book.as_bytes());
        self.glossary_schema()?;
        let tx = self
            .conn
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let count:i64=tx.query_row("SELECT COUNT(*) FROM glossary_v1 WHERE tenant_hash=? AND book_hash=? AND source_norm!=?",params![tenant,book,norm],|r|r.get(0))?;
        if count >= limits.glossary_book {
            return Err(validation(format!(
                "glossary exceeds the {}-entry limit",
                limits.glossary_book
            )));
        }
        let count:i64=tx.query_row("SELECT COUNT(*) FROM glossary_v1 WHERE tenant_hash=? AND NOT(book_hash=? AND source_norm=?)",params![tenant,book,norm],|r|r.get(0))?;
        if count >= limits.glossary_tenant {
            return Err(validation(format!(
                "glossary exceeds the {}-entry limit across all books",
                limits.glossary_tenant
            )));
        }
        let time = python_timestamp(now);
        tx.execute("INSERT INTO glossary_v1 (tenant_hash,book_hash,source_norm,source_text,target_text,created_at,updated_at) VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(tenant_hash,book_hash,source_norm) DO UPDATE SET source_text=excluded.source_text,target_text=excluded.target_text,updated_at=excluded.updated_at",
            params![tenant,book,norm,source,target,time,time])?;
        tx.commit()?;
        Ok(GlossaryEntry { source, target })
    }
    pub fn delete_glossary(
        &mut self,
        tenant: &str,
        book: &str,
        source: &str,
        limits: &MetadataLimits,
    ) -> Result<bool> {
        let source = normalize_term(source, TermKind::GlossarySource, limits.glossary_term)
            .map_err(validation)?;
        self.glossary_schema()?;
        Ok(self.conn.execute(
            "DELETE FROM glossary_v1 WHERE tenant_hash=? AND book_hash=? AND source_norm=?",
            params![
                sha256_hex(tenant.as_bytes()),
                sha256_hex(book.as_bytes()),
                casefold(&source)
            ],
        )? > 0)
    }
    pub fn put_feedback(
        &mut self,
        tenant: &str,
        book: &str,
        key: &str,
        rating: i64,
        limits: &MetadataLimits,
        now: OffsetDateTime,
    ) -> Result<FeedbackEntry> {
        let key =
            normalize_term(key, TermKind::FeedbackKey, limits.feedback_key).map_err(validation)?;
        if !matches!(rating, -1 | 1) {
            return Err(validation("feedback rating must be +1/-1 (or 'up'/'down')"));
        }
        let tenant = sha256_hex(tenant.as_bytes());
        let book = sha256_hex(book.as_bytes());
        let client_key = key;
        let key = feedback_storage_key(&tenant, &book, &client_key);
        self.feedback_schema()?;
        let tx = self
            .conn
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let count: i64 = tx.query_row(
            "SELECT COUNT(*) FROM feedback_v1 WHERE tenant_hash=? AND book_hash=? AND para_key!=?",
            params![tenant, book, key],
            |r| r.get(0),
        )?;
        if count >= limits.feedback_book {
            return Err(validation(format!(
                "feedback exceeds the {}-entry limit",
                limits.feedback_book
            )));
        }
        let count:i64=tx.query_row("SELECT COUNT(*) FROM feedback_v1 WHERE tenant_hash=? AND NOT(book_hash=? AND para_key=?)",params![tenant,book,key],|r|r.get(0))?;
        if count >= limits.feedback_tenant {
            return Err(validation(format!(
                "feedback exceeds the {}-entry limit across all books",
                limits.feedback_tenant
            )));
        }
        let time = python_timestamp(now);
        tx.execute("INSERT INTO feedback_v1 (tenant_hash,book_hash,para_key,rating,created_at,updated_at) VALUES (?,?,?,?,?,?)
            ON CONFLICT(tenant_hash,book_hash,para_key) DO UPDATE SET rating=excluded.rating,updated_at=excluded.updated_at",
            params![tenant,book,key,rating,time,time])?;
        tx.commit()?;
        Ok(FeedbackEntry {
            para_key: client_key,
            rating,
        })
    }
    pub fn feedback_summary(&self, tenant: &str, book: &str) -> Result<FeedbackSummary> {
        self.feedback_schema()?;
        let (up,down):(i64,i64)=self.conn.query_row("SELECT COALESCE(SUM(CASE WHEN rating=1 THEN 1 ELSE 0 END),0),COALESCE(SUM(CASE WHEN rating=-1 THEN 1 ELSE 0 END),0) FROM feedback_v1 WHERE tenant_hash=? AND book_hash=?",
            params![sha256_hex(tenant.as_bytes()),sha256_hex(book.as_bytes())],|r|Ok((r.get(0)?,r.get(1)?)))?;
        Ok(FeedbackSummary {
            up,
            down,
            total: up + down,
            score: up - down,
        })
    }
    pub fn backup_to(&mut self, dest_root: &Path, now: OffsetDateTime) -> Result<()> {
        self.flush_hits(now)?;
        copy_snapshot(
            &self.conn,
            &self.root,
            dest_root,
            self.options.operator_group,
        )
    }
    pub fn close(mut self, now: OffsetDateTime) -> Result<()> {
        self.flush_hits(now)?;
        self.conn
            .execute_batch("PRAGMA wal_checkpoint(TRUNCATE);")?;
        secure_files(&self.root, self.options.operator_group)?;
        Ok(())
    }
}

/// Retain durable identity keys, not renewable credentials. This is a local
/// sequential synthetic snapshot; no other writer may touch either root.
fn copy_snapshot(
    source: &Connection,
    source_root: &Path,
    dest_root: &Path,
    group: bool,
) -> Result<()> {
    prepare_root(source_root, group, false)?;
    prepare_root(dest_root, group, false)?;
    if fs::read_dir(dest_root)?.next().is_some() {
        return Err(validation("backup destination must be empty"));
    }
    let mut created = Vec::new();
    let result = (|| {
        for name in ["tenant_key", "cwa_tenant_key"] {
            let mut source = match owned_file(&source_root.join(name), false) {
                Ok(file) => file,
                Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                Err(e) => return Err(e.into()),
            };
            let meta = source.metadata()?;
            let mode = meta.mode() & 0o7777;
            if meta.len() != 32 || !matches!(mode, 0o600 | 0o640) {
                return Err(StoreError::Schema("invalid retained identity key"));
            }
            let mut key = [0; 32];
            source.read_exact(&mut key)?;
            let path = dest_root.join(name);
            let mut dest = create_private_file(&path, mode)?;
            created.push(path);
            dest.write_all(&key)?;
            dest.sync_all()?;
        }
        copy_sqlite(source, dest_root, group)
    })();
    if result.is_err() {
        for path in created {
            let _ = fs::remove_file(path);
        }
    }
    result
}

/// SQLite-supported, bounded backup into a fresh private root. Source stays
/// readable; the destination is not published as a database until integrity
/// passes. No raw copying of pages from a live WAL database.
fn copy_sqlite(source: &Connection, dest_root: &Path, group: bool) -> Result<()> {
    prepare_root(dest_root, group, false)?;
    let final_path = dest_root.join("translations.db");
    if final_path.exists() {
        return Err(validation("backup destination already exists"));
    }
    let partial = dest_root.join("translations.db.partial");
    create_private_file(&partial, file_mode(group))?;
    let result = (|| {
        let mut dest = Connection::open(&partial)?;
        dest.busy_timeout(Duration::from_secs(5))?;
        {
            let backup = rusqlite::backup::Backup::new(source, &mut dest)?;
            let deadline = Instant::now() + Duration::from_secs(30);
            loop {
                if Instant::now() >= deadline {
                    return Err(StoreError::BackupTimeout);
                }
                match backup.step(128)? {
                    rusqlite::backup::StepResult::Done => break,
                    rusqlite::backup::StepResult::More => {}
                    rusqlite::backup::StepResult::Busy | rusqlite::backup::StepResult::Locked => {
                        std::thread::sleep(Duration::from_millis(10))
                    }
                    _ => return Err(StoreError::BackupTimeout),
                }
            }
        }
        let integrity: String = dest.query_row("PRAGMA integrity_check", [], |r| r.get(0))?;
        if integrity != "ok" {
            return Err(StoreError::Schema("backup integrity check failed"));
        }
        dest.execute_batch("PRAGMA journal_mode=DELETE;")?;
        drop(dest);
        owned_file(&partial, true)?.sync_all()?;
        // Destination is an exclusively-owned, empty scratch root.
        if fs::symlink_metadata(&final_path).is_ok() {
            return Err(validation("backup destination already exists"));
        }
        fs::rename(&partial, &final_path)?;
        if let Err(error) = fs::File::open(dest_root).and_then(|directory| directory.sync_all()) {
            let _ = fs::remove_file(&final_path);
            return Err(error.into());
        }
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(&partial);
    }
    result
}
pub fn restore_backup(source_root: &Path, dest_root: &Path, group: bool) -> Result<()> {
    prepare_root(source_root, group, false)?;
    let path = source_root.join("translations.db");
    owned_file(&path, false)?;
    let source = Connection::open_with_flags(path, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let integrity: String = source.query_row("PRAGMA integrity_check", [], |r| r.get(0))?;
    if integrity != "ok" {
        return Err(StoreError::Schema("backup integrity check failed"));
    }
    copy_snapshot(&source, source_root, dest_root, group)
}

#[cfg(test)]
mod flush_failure_tests {
    use super::*;
    use crate::persistence::ScopeInput;

    struct Scratch(PathBuf);
    impl Drop for Scratch {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    fn scope() -> CacheScope {
        CacheScope::try_from(ScopeInput {
            tenant: "user:42".into(),
            book_id: "book:7".into(),
            chapter_id: "chapter:3".into(),
            context_hash: "ctx-a".into(),
            provider: "local".into(),
            model: "gemma4-12b".into(),
            prompt_hash: "prompt-a".into(),
            protocol_version: "cwa-translate-segments/v1".into(),
        })
        .unwrap()
    }

    /// A transient write failure during hit-counter flushing must
    /// not fail reads that already found a valid translation. Buffered
    /// counters stay bounded, explicit flushes stay visible, and recovery
    /// persists exactly the buffered counts once.
    #[test]
    fn hit_flush_failure_never_fails_reads_and_recovers() {
        let root = Scratch(
            std::env::temp_dir().join(format!("bth-storage-flush-test-{}", uuid::Uuid::new_v4())),
        );
        let options = StoreOptions {
            ttl_days: 30,
            max_entries: 1000,
            hit_flush_threshold: 3,
            operator_group: false,
            harden_existing: false,
        };
        fs::create_dir(&root.0).unwrap();
        fs::set_permissions(&root.0, fs::Permissions::from_mode(0o700)).unwrap();
        let now = OffsetDateTime::now_utc();
        let mut store = Store::open(&root.0, options, now).unwrap();
        let scope = scope();
        store
            .put_many(
                &[CacheEntry {
                    text: "hello",
                    source: "English",
                    target: "Spanish",
                    translation: "hola",
                    scope: &scope,
                }],
                now,
            )
            .unwrap();

        store.conn.execute_batch("PRAGMA query_only=ON").unwrap();
        for _ in 0..100 {
            assert_eq!(
                store
                    .get("hello", "English", "Spanish", &scope, true, now)
                    .unwrap()
                    .as_deref(),
                Some("hola")
            );
        }
        // Buffered counters cap at ten times the flush threshold.
        assert_eq!(store.pending_total, 30);
        assert!(
            store.flush_hits(now).is_err(),
            "explicit flush stays visible"
        );
        assert!(store.stats(now).is_err());

        store.conn.execute_batch("PRAGMA query_only=OFF").unwrap();
        assert_eq!(store.flush_hits(now).unwrap(), 30);
        for _ in 0..3 {
            store
                .get("hello", "English", "Spanish", &scope, true, now)
                .unwrap();
        }
        assert_eq!(store.stats(now).unwrap().total_hits, 33);
        assert_eq!(store.flush_hits(now).unwrap(), 0);
        store
            .conn
            .execute_batch(
                "CREATE TRIGGER bad_count BEFORE UPDATE ON translations_v2
            BEGIN SELECT RAISE(ABORT, 'constraint'); END;",
            )
            .unwrap();
        for _ in 0..2 {
            store
                .get("hello", "English", "Spanish", &scope, true, now)
                .unwrap();
        }
        assert!(
            store
                .get("hello", "English", "Spanish", &scope, true, now)
                .is_err()
        );
        store.conn.execute_batch("DROP TRIGGER bad_count").unwrap();
        assert_eq!(store.flush_hits(now).unwrap(), 3);
        store.close(now).unwrap();
    }
}
