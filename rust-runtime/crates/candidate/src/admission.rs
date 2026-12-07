//! Bounded reader-local request admission. No forwarded identity trust.
use crate::config::Config;
use std::{
    collections::{HashMap, VecDeque},
    hash::Hash,
    net::IpAddr,
    sync::{Arc, Mutex, MutexGuard},
    time::{Duration, Instant},
};

const WINDOW: Duration = Duration::from_secs(60);

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    // A poisoned admission state is not safe to reuse. The enclosing
    // supervisor owns worker restart; never silently reset an active limit.
    mutex.lock().unwrap_or_else(|_| std::process::abort())
}

struct Window<K> {
    entries: HashMap<K, VecDeque<Instant>>,
    limit: usize,
    capacity: usize,
}

impl<K: Eq + Hash + Clone> Window<K> {
    fn new(limit: usize, capacity: usize) -> Self {
        Self {
            entries: HashMap::new(),
            limit,
            capacity,
        }
    }

    fn take(&mut self, key: K, now: Instant) -> bool {
        let recent = |t: &Instant| now.saturating_duration_since(*t) < WINDOW;
        if !self.entries.contains_key(&key) && self.entries.len() >= self.capacity {
            self.entries.retain(|_, times| times.iter().any(recent));
            if self.entries.len() >= self.capacity {
                return false;
            }
        }
        let times = self.entries.entry(key).or_default();
        while times.front().is_some_and(|t| !recent(t)) {
            times.pop_front();
        }
        if times.len() >= self.limit {
            return false;
        }
        times.push_back(now);
        true
    }
}

#[derive(Clone)]
pub struct ReservationPool {
    inner: Arc<Mutex<HashMap<IpAddr, usize>>>,
    per_client: usize,
    capacity: usize,
}

impl ReservationPool {
    pub fn new(per_client: usize, capacity: usize) -> Self {
        Self {
            inner: Arc::new(Mutex::new(HashMap::new())),
            per_client,
            capacity,
        }
    }

    pub fn reserve(&self, client: IpAddr) -> Option<Reservation> {
        let mut entries = lock(&self.inner);
        let current = entries.get(&client).copied().unwrap_or(0);
        if current >= self.per_client || (current == 0 && entries.len() >= self.capacity) {
            return None;
        }
        entries.insert(client, current + 1);
        Some(Reservation {
            pool: self.clone(),
            client,
        })
    }
}

pub struct Reservation {
    pool: ReservationPool,
    client: IpAddr,
}
impl Drop for Reservation {
    fn drop(&mut self) {
        let mut entries = lock(&self.pool.inner);
        if let Some(count) = entries.get_mut(&self.client) {
            if *count <= 1 {
                entries.remove(&self.client);
            } else {
                *count -= 1;
            }
        }
    }
}

/// A single configured token is one opaque, reader-local principal. This is
/// not the durable subject/key contract of M2.
#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
pub(crate) struct LocalPrincipal;

pub(crate) struct Admission {
    auth: Mutex<Window<IpAddr>>,
    api: Mutex<Window<LocalPrincipal>>,
    reservations: ReservationPool,
}

impl Admission {
    pub(crate) fn new(config: &Config) -> Self {
        Self {
            auth: Mutex::new(Window::new(config.auth_rate, config.max_rate_clients)),
            api: Mutex::new(Window::new(config.api_rate, config.max_rate_clients)),
            reservations: ReservationPool::new(config.auth_max_inflight, config.max_rate_clients),
        }
    }

    pub(crate) fn auth_slot(&self, client: IpAddr) -> Option<Reservation> {
        if !lock(&self.auth).take(client, Instant::now()) {
            return None;
        }
        self.reservations.reserve(client)
    }

    pub(crate) fn api_slot(&self, principal: LocalPrincipal) -> bool {
        lock(&self.api).take(principal, Instant::now())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn sliding_window_keeps_active_capacity_and_reclaims_expired() {
        let start = Instant::now();
        let mut window = Window::new(2, 1);
        assert!(window.take("fixture-one", start));
        assert!(window.take("fixture-one", start));
        assert!(!window.take("fixture-one", start));
        assert!(!window.take("fixture-two", start));
        assert!(window.take("fixture-two", start + WINDOW));
    }

    #[test]
    fn offline_reservations_match_frozen_control_fixture() {
        let expected: serde_json::Value = serde_json::from_str(include_str!(
            "../../../../tests/parity/fixtures/reference-m1-logic.json"
        ))
        .unwrap();
        let expected = &expected["auth_reservation"];
        let pool = ReservationPool::new(2, 2);
        let a = "192.0.2.1".parse().unwrap();
        let b = "192.0.2.2".parse().unwrap();
        let c = "192.0.2.3".parse().unwrap();
        let first = pool.reserve(a);
        let second = pool.reserve(a);
        let third = pool.reserve(a);
        let mut actual = vec![first.is_some(), second.is_some(), third.is_some()];
        drop(first);
        let fourth = pool.reserve(a);
        actual.push(fourth.is_some());
        drop(second);
        drop(fourth);
        assert_eq!(
            serde_json::json!(actual),
            expected["reserve_reserve_denied_release_reserve"]
        );
        let first = pool.reserve(a);
        let second = pool.reserve(b);
        let third = pool.reserve(c);
        let mut actual = vec![first.is_some(), second.is_some(), third.is_some()];
        drop(first);
        let fourth = pool.reserve(c);
        actual.push(fourth.is_some());
        drop(second);
        drop(fourth);
        assert_eq!(
            serde_json::json!(actual),
            expected["client_capacity_decisions"]
        );
        assert!(lock(&pool.inner).is_empty());
    }
}
