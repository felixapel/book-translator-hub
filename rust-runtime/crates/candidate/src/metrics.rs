//! Fixed-cardinality, content-free process metrics (reference `server.py`).
use crate::translate::{CallStats, RECOVERY_NAMES};
use serde_json::{Map, Value, json};
use std::sync::{Mutex, MutexGuard};

const HTTP_CLASSES: [&str; 4] = ["2xx", "3xx", "4xx", "5xx"];
pub const OUTCOMES: [&str; 11] = [
    "auth_rejected",
    "auth_unavailable",
    "auth_rate_limited",
    "csrf_rejected",
    "api_rate_limited",
    "work_budget_exhausted",
    "provider_unavailable",
    "invalid_provider_response",
    "translation_failed",
    "internal_error",
    "batch_partial_failure_requests",
];
const BUDGET_REASONS: [&str; 7] = [
    "attempts",
    "input_bytes",
    "output_tokens",
    "deadline",
    "queue",
    "cancelled",
    "unknown",
];
const SIZE_BUCKETS: [&str; 5] = ["single", "2_4", "5_8", "9_10", "over_10"];
const TOKEN_BUCKETS: [&str; 5] = [
    "up_to_128",
    "up_to_256",
    "up_to_450",
    "up_to_600",
    "over_600",
];
const LATENCY_BUCKETS: [&str; 6] = [
    "up_to_250",
    "up_to_500",
    "up_to_1000",
    "up_to_2500",
    "up_to_5000",
    "over_5000",
];

#[derive(Default)]
struct Inner {
    total_requests: u64,
    total_latency_ms: f64,
    cache_hits: u64,
    cache_misses: u64,
    errors: u64,
    latency: [u64; 6],
    http: [u64; 4],
    outcomes: [u64; 11],
    reasons: [u64; 7],
    recovery: [u64; 5],
    partial_segments: u64,
    groups_total: u64,
    paragraphs_total: u64,
    sizes: [u64; 5],
    tokens: [u64; 5],
}

#[derive(Default)]
pub struct Metrics(Mutex<Inner>);

fn object<const N: usize>(names: [&str; N], values: [u64; N]) -> Value {
    Value::Object(
        names
            .iter()
            .zip(values)
            .map(|(k, v)| ((*k).to_owned(), json!(v)))
            .collect::<Map<_, _>>(),
    )
}

/// Python `round(x, 1)`: correctly rounded from the exact binary value.
fn round1(value: f64) -> Value {
    let rounded: f64 = format!("{value:.1}").parse().unwrap_or(value);
    json!(rounded)
}

impl Metrics {
    fn lock(&self) -> MutexGuard<'_, Inner> {
        self.0.lock().unwrap_or_else(|p| p.into_inner())
    }
    pub fn record(&self, latency_ms: f64, hits: u64, misses: u64, error: bool) {
        let mut m = self.lock();
        m.total_requests += 1;
        m.total_latency_ms += latency_ms;
        m.cache_hits += hits;
        m.cache_misses += misses;
        let bucket = [250.0, 500.0, 1000.0, 2500.0, 5000.0]
            .iter()
            .position(|&limit| latency_ms <= limit)
            .unwrap_or(5);
        m.latency[bucket] += 1;
        if error {
            m.errors += 1;
        }
    }
    pub fn http_response(&self, status: u16) {
        if let Some(index) = (status / 100)
            .checked_sub(2)
            .map(usize::from)
            .filter(|&i| i < 4)
        {
            self.lock().http[index] += 1;
        }
    }
    pub fn outcome(&self, name: &str) {
        if let Some(index) = OUTCOMES.iter().position(|&o| o == name) {
            self.lock().outcomes[index] += 1;
        }
    }
    pub fn budget_exhausted(&self, reason: &str) {
        let index = BUDGET_REASONS
            .iter()
            .position(|&r| r == reason)
            .unwrap_or(6);
        let mut m = self.lock();
        m.outcomes[5] += 1;
        m.reasons[index] += 1;
    }
    pub fn partial_failure(&self, segments: u64) {
        if segments > 0 {
            let mut m = self.lock();
            m.outcomes[10] += 1;
            m.partial_segments += segments;
        }
    }
    pub fn recovery(&self, increments: [u64; 5]) {
        let mut m = self.lock();
        for (total, add) in m.recovery.iter_mut().zip(increments) {
            *total += add;
        }
    }
    /// `_record_batch_plan`: group count, size and source-token buckets.
    pub fn batch_plan(&self, groups: &[(usize, u64)]) {
        let mut m = self.lock();
        for &(size, tokens) in groups {
            m.groups_total += 1;
            m.paragraphs_total += size as u64;
            let s = match size {
                1 => 0,
                2..=4 => 1,
                5..=8 => 2,
                9..=10 => 3,
                _ => 4,
            };
            m.sizes[s] += 1;
            let t = [128, 256, 450, 600]
                .iter()
                .position(|&limit| tokens <= limit)
                .unwrap_or(4);
            m.tokens[t] += 1;
        }
    }
    pub fn snapshot(&self, calls: Option<&CallStats>) -> Value {
        let m = self.lock();
        let total = m.total_requests;
        let average = if total > 0 {
            round1(m.total_latency_ms / total as f64)
        } else {
            json!(0)
        };
        let cache_total = m.cache_hits + m.cache_misses;
        let hit_rate = if cache_total > 0 {
            round1(m.cache_hits as f64 / cache_total as f64 * 100.0)
        } else {
            json!(0)
        };
        let provider_calls = calls.map_or_else(
            || json!({"attempts": 0, "successes": 0, "rate_limited": 0, "failures": 0}),
            CallStats::snapshot,
        );
        json!({
            "total_requests": total,
            "average_latency_ms": average,
            "cache_hit_rate_pct": hit_rate,
            "cache_hits": m.cache_hits,
            "cache_misses": m.cache_misses,
            "errors": m.errors,
            "translation_latency_ms_buckets": object(LATENCY_BUCKETS, m.latency),
            "http_responses_total": m.http.iter().sum::<u64>(),
            "http_responses": object(HTTP_CLASSES, m.http),
            "outcomes": object(OUTCOMES, m.outcomes),
            "work_budget_reasons": object(BUDGET_REASONS, m.reasons),
            "segment_recovery": object(RECOVERY_NAMES, m.recovery),
            "batch_partial_failure_segments": m.partial_segments,
            "batch_groups_total": m.groups_total,
            "batch_paragraphs_total": m.paragraphs_total,
            "batch_group_size_buckets": object(SIZE_BUCKETS, m.sizes),
            "batch_group_source_token_buckets": object(TOKEN_BUCKETS, m.tokens),
            "provider_calls": provider_calls,
            // Public routes always pass a work budget, which bypasses the
            // reference singleflight registry; its counters therefore stay zero.
            "singleflight": {"leaders": 0, "shared_results": 0, "followers_waiting": 0, "wait_timeouts": 0,
                "capacity_rejections": 0, "active_entries": 0, "retained_entries": 0},
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rounding_and_buckets_follow_reference_arithmetic() {
        let metrics = Metrics::default();
        metrics.record(250.0, 1, 0, false);
        metrics.record(0.0, 0, 2, true);
        metrics.record(5001.0, 0, 0, false);
        metrics.http_response(200);
        metrics.http_response(429);
        metrics.http_response(101);
        metrics.batch_plan(&[(1, 128), (5, 129), (11, 601)]);
        let s = metrics.snapshot(None);
        assert_eq!(s["average_latency_ms"], json!(1750.3));
        assert_eq!(s["cache_hit_rate_pct"], json!(33.3));
        assert_eq!(s["translation_latency_ms_buckets"]["up_to_250"], json!(2));
        assert_eq!(s["translation_latency_ms_buckets"]["over_5000"], json!(1));
        assert_eq!(s["http_responses_total"], json!(2));
        assert_eq!(
            s["batch_group_size_buckets"],
            json!({"single":1,"2_4":0,"5_8":1,"9_10":0,"over_10":1})
        );
        assert_eq!(s["batch_group_source_token_buckets"]["up_to_256"], json!(1));
        assert_eq!(
            Metrics::default().snapshot(None)["average_latency_ms"],
            json!(0)
        );
        assert_eq!(round1(0.25), json!(0.2));
        assert_eq!(round1(0.35), json!(0.3));
        // 601 source tokens is above the 600 boundary (server.py
        // `_batch_group_source_token_bucket`).
        assert_eq!(s["batch_group_source_token_buckets"]["over_600"], json!(1));
    }

    #[test]
    fn upper_latency_and_token_bucket_boundaries_are_inclusive() {
        // server.py `_record_metric` and `_batch_group_source_token_bucket`.
        let metrics = Metrics::default();
        metrics.record(2500.0, 0, 0, false);
        metrics.record(2500.1, 0, 0, false);
        metrics.record(5000.0, 0, 0, false);
        metrics.record(5000.1, 0, 0, false);
        metrics.batch_plan(&[(1, 450), (1, 451), (1, 600), (1, 601)]);
        let s = metrics.snapshot(None);
        let latency = &s["translation_latency_ms_buckets"];
        assert_eq!(latency["up_to_2500"], json!(1));
        assert_eq!(latency["up_to_5000"], json!(2));
        assert_eq!(latency["over_5000"], json!(1));
        let tokens = &s["batch_group_source_token_buckets"];
        assert_eq!(tokens["up_to_450"], json!(1));
        assert_eq!(tokens["up_to_600"], json!(2));
        assert_eq!(tokens["over_600"], json!(1));
    }
}
