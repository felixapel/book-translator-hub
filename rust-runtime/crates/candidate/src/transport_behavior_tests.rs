//! M3 ledger gap rows for the provider transport and its DNS gate.
//!
//! Each test names the reference test (`tests/python/test_provider_*.py`) whose
//! assertions it reproduces. Everything runs on loopback sockets with
//! synthetic credentials; no external host is contacted.
use super::*;
use crate::{
    budget::BudgetLimits,
    config::Environment,
    provider::{Providers, TranslatorSettings},
    translate::{TranslateError, Translator},
};
use std::time::Instant;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
    sync::Mutex,
};

/// The provider resolver slots are a process-wide pool. Tests that read them
/// (hostname posts) or drain them must not overlap.
static RESOLVER_LOCK: Mutex<()> = Mutex::const_new(());

const OK_BODY: &[u8] = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}";

fn budget(deadline: Duration) -> WorkBudget {
    WorkBudget::new(BudgetLimits {
        max_attempts: 20,
        max_input_bytes: 1 << 20,
        max_output_tokens: 1 << 20,
        deadline,
    })
}

fn expired_budget() -> WorkBudget {
    WorkBudget::starting_at(
        BudgetLimits {
            max_attempts: 20,
            max_input_bytes: 1 << 20,
            max_output_tokens: 1 << 20,
            deadline: Duration::from_millis(1),
        },
        Instant::now() - Duration::from_secs(1),
    )
}

fn request<'a>(
    endpoint: &'a Endpoint,
    budget: &'a WorkBudget,
    timeout: Duration,
    pinned: Option<&'a [IpAddr]>,
) -> PostRequest<'a> {
    PostRequest {
        endpoint,
        headers: &[],
        body: b"{}".to_vec(),
        timeout,
        budget,
        pinned,
    }
}

fn http(port: u16) -> Endpoint {
    Endpoint::new(
        Scheme::Http,
        "127.0.0.1",
        Some(port),
        "/v1/chat/completions",
    )
}

/// Read one HTTP request (head and Content-Length body) from a socket.
async fn read_request(socket: &mut tokio::net::TcpStream) -> String {
    let mut seen = Vec::new();
    let mut buf = [0u8; 4096];
    loop {
        let n = socket.read(&mut buf).await.unwrap_or(0);
        seen.extend_from_slice(&buf[..n]);
        if let Some(end) = seen.windows(4).position(|w| w == b"\r\n\r\n") {
            let head = String::from_utf8_lossy(&seen[..end]).to_ascii_lowercase();
            let length = head
                .lines()
                .find_map(|l| l.strip_prefix("content-length: "))
                .and_then(|v| v.trim().parse::<usize>().ok())
                .unwrap_or(0);
            if seen.len() >= end + 4 + length {
                break;
            }
        }
        if n == 0 {
            break;
        }
    }
    String::from_utf8_lossy(&seen).into_owned()
}

/// One loopback connection: read the request, then write `steps` (each after
/// its delay, one write per step) and keep the socket open for `hold`.
async fn serve_steps(
    steps: Vec<(Duration, Vec<u8>)>,
    hold: Duration,
) -> (u16, JoinHandle<Option<String>>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let task = tokio::spawn(async move {
        let (mut socket, _) = tokio::time::timeout(Duration::from_secs(5), listener.accept())
            .await
            .ok()?
            .ok()?;
        socket.set_nodelay(true).unwrap();
        let request = read_request(&mut socket).await;
        for (delay, bytes) in steps {
            tokio::time::sleep(delay).await;
            if socket.write_all(&bytes).await.is_err() || socket.flush().await.is_err() {
                return Some(request);
            }
        }
        tokio::time::sleep(hold).await;
        Some(request)
    });
    (port, task)
}

async fn assert_no_connection(listener: &TcpListener) {
    let accepted = tokio::time::timeout(Duration::from_millis(150), listener.accept()).await;
    assert!(accepted.is_err(), "a provider connection was made");
}

/// test_provider_configuration.py::test_builtin_provider_connections_use_the_bounded_resolver
/// and ::test_builtin_resolution_failure_is_fallback_eligible (transport half).
///
/// The hostname posts reach a 127.0.0.1-only server only through the
/// resolver (`localhost` answers `::1` first and `127.0.0.1` second here),
/// and with every resolver slot taken the same post fails as a connection
/// error before any socket is opened.
#[tokio::test]
async fn unpinned_hostname_post_goes_through_the_bounded_resolver() {
    let _serial = RESOLVER_LOCK.lock().await;
    let (port, server) =
        serve_steps(vec![(Duration::ZERO, OK_BODY.to_vec())], Duration::ZERO).await;
    let endpoint = Endpoint::new(
        Scheme::Http,
        "localhost",
        Some(port),
        "/v1/chat/completions",
    );
    let b = budget(Duration::from_secs(5));
    let response = post(request(&endpoint, &b, Duration::from_secs(5), None))
        .await
        .unwrap();
    assert_eq!(response.status, 200);
    let seen = server.await.unwrap().unwrap().to_ascii_lowercase();
    assert!(
        seen.contains(&format!("\r\nhost: localhost:{port}\r\n")),
        "{seen}"
    );
    drop(response);

    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let endpoint = Endpoint::new(
        Scheme::Http,
        "localhost",
        Some(port),
        "/v1/chat/completions",
    );
    let held = provider_resolver_slots()
        .clone()
        .acquire_many_owned(8)
        .await
        .unwrap();
    let result = post(request(&endpoint, &b, Duration::from_secs(5), None)).await;
    assert!(
        matches!(result, Err(TransportError::Connect)),
        "{:?}",
        result.err()
    );
    assert_no_connection(&listener).await;
    drop(held);
    // The slots are returned: the lookup works again.
    let (port, server) =
        serve_steps(vec![(Duration::ZERO, OK_BODY.to_vec())], Duration::ZERO).await;
    let endpoint = Endpoint::new(
        Scheme::Http,
        "localhost",
        Some(port),
        "/v1/chat/completions",
    );
    assert_eq!(
        post(request(&endpoint, &b, Duration::from_secs(5), None))
            .await
            .unwrap()
            .status,
        200
    );
    server.await.unwrap();
}

/// test_provider_configuration.py::test_builtin_provider_attempts_second_address_after_timeout
/// (pinned `connect_any` order: a failed first address falls through).
#[tokio::test]
async fn pinned_addresses_fall_through_to_the_second_when_the_first_fails() {
    let (port, server) =
        serve_steps(vec![(Duration::ZERO, OK_BODY.to_vec())], Duration::ZERO).await;
    let endpoint = http(port);
    let b = budget(Duration::from_secs(5));
    // Nothing listens on [::1]:port, so the connect to the first address fails.
    let pinned: [IpAddr; 2] = ["::1".parse().unwrap(), "127.0.0.1".parse().unwrap()];
    let response = post(request(
        &endpoint,
        &b,
        Duration::from_secs(2),
        Some(&pinned),
    ))
    .await
    .unwrap();
    assert_eq!(response.status, 200);
    assert!(server.await.unwrap().is_some());

    // When every pinned address fails the failure stays connection-class.
    let unused = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = unused.local_addr().unwrap().port();
    drop(unused);
    let pinned: [IpAddr; 2] = ["::1".parse().unwrap(), "127.0.0.1".parse().unwrap()];
    let result = post(request(
        &http(port),
        &b,
        Duration::from_secs(2),
        Some(&pinned),
    ))
    .await;
    assert!(matches!(result, Err(TransportError::Connect)));
}

/// test_provider_configuration.py::test_expired_budget_never_consumes_dns_thread_capacity
#[tokio::test]
async fn expired_budget_never_takes_a_resolver_slot() {
    let slots = Arc::new(Semaphore::new(1));
    let result =
        bounded_resolve("expired.example.test", 443, Some(&expired_budget()), &slots).await;
    assert_eq!(
        result,
        Err(ResolveError::Budget(BudgetExceeded("deadline")))
    );
    // The slot was never taken.
    assert_eq!(slots.available_permits(), 1);
    drop(slots.clone().try_acquire_owned().expect("slot is free"));

    // An exhausted pool is a capacity error, not a budget error, and resolves nothing.
    let held = slots.clone().try_acquire_owned().unwrap();
    let result = bounded_resolve(
        "localhost",
        443,
        Some(&budget(Duration::from_secs(5))),
        &slots,
    )
    .await;
    assert_eq!(result, Err(ResolveError::Capacity));
    drop(held);
}

/// test_provider_configuration.py::test_hung_custom_dns_resolution_has_bounded_thread_capacity
/// (capacity half only). The lookup itself runs in `getaddrinfo` and cannot
/// be made to hang without an injectable resolver, so a pool of two slots is
/// drained by hand: the third caller is refused at once and a returned slot
/// is usable again. The translator's own pool size is asserted in
/// `translate_behavior_tests`.
#[tokio::test]
async fn resolver_capacity_is_bounded_and_recovers() {
    let slots = Arc::new(Semaphore::new(2));
    let first = slots.clone().try_acquire_owned().unwrap();
    let second = slots.clone().try_acquire_owned().unwrap();
    let started = Instant::now();
    let result = bounded_resolve("localhost", 443, None, &slots).await;
    assert_eq!(result, Err(ResolveError::Capacity));
    assert!(started.elapsed() < Duration::from_secs(1));
    drop((first, second));
    let result = bounded_resolve("localhost", 443, None, &slots).await;
    assert!(result.is_ok_and(|addresses| !addresses.is_empty()));
    assert_eq!(slots.available_permits(), 2);
}

/// test_provider_budget.py::test_expired_budget_starts_no_provider_call
/// (transport half): an expired budget opens no socket, pinned or not.
#[tokio::test]
async fn expired_budget_makes_no_provider_connection() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let endpoint = http(port);
    let b = expired_budget();
    let result = post(request(&endpoint, &b, Duration::from_secs(5), None)).await;
    assert!(matches!(
        result,
        Err(TransportError::Budget(BudgetExceeded("deadline")))
    ));
    let pinned: [IpAddr; 1] = ["127.0.0.1".parse().unwrap()];
    let result = post(request(
        &endpoint,
        &b,
        Duration::from_secs(5),
        Some(&pinned),
    ))
    .await;
    assert!(matches!(
        result,
        Err(TransportError::Budget(BudgetExceeded("deadline")))
    ));
    assert_no_connection(&listener).await;
}

/// test_provider_budget.py::test_deadline_covers_slow_response_headers_and_releases_slot
/// (transport half): headers dripped one byte every 20 ms, 70+ bytes, against
/// an 80 ms budget and a 5 s inactivity timeout. The inactivity timer is
/// refreshed by every byte, so only the absolute deadline can end the call.
#[tokio::test]
async fn headers_dripped_byte_by_byte_hit_the_absolute_deadline() {
    let response =
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}";
    let steps = response
        .iter()
        .map(|byte| (Duration::from_millis(20), vec![*byte]))
        .collect();
    let (port, server) = serve_steps(steps, Duration::ZERO).await;
    let endpoint = http(port);
    let b = budget(Duration::from_millis(80));
    let started = Instant::now();
    let result = post(request(&endpoint, &b, Duration::from_secs(5), None)).await;
    let elapsed = started.elapsed();
    assert!(
        matches!(
            result,
            Err(TransportError::Budget(BudgetExceeded("deadline")))
        ),
        "{:?}",
        result.err()
    );
    assert!(elapsed < Duration::from_millis(500), "{elapsed:?}");
    // The abandoned connection is closed, which ends the writer early.
    assert!(
        tokio::time::timeout(Duration::from_secs(2), server)
            .await
            .is_ok()
    );
}

/// test_provider_budget.py::test_deadline_closes_blocked_stream_and_releases_slot:
/// 200 headers and a first body byte arrive, then the body stalls.
#[tokio::test]
async fn stalled_body_after_200_headers_hits_the_deadline() {
    let (port, _server) = serve_steps(
        vec![(
            Duration::ZERO,
            b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{".to_vec(),
        )],
        Duration::from_secs(5),
    )
    .await;
    let endpoint = http(port);
    let b = budget(Duration::from_millis(150));
    let mut response = post(request(&endpoint, &b, Duration::from_secs(5), None))
        .await
        .unwrap();
    assert_eq!(response.status, 200);
    let started = Instant::now();
    assert_eq!(response.chunk().await.unwrap().unwrap().as_ref(), b"{");
    let stalled = response.chunk().await;
    assert_eq!(
        stalled.err(),
        Some(TransportError::Budget(BudgetExceeded("deadline")))
    );
    assert!(started.elapsed() < Duration::from_secs(1));
}

/// test_provider_budget.py::test_drip_stream_stops_at_absolute_deadline_and_releases_slot:
/// body bytes keep arriving inside the inactivity timeout, but the absolute
/// deadline (200 ms) cuts the read off long before the drip would finish.
#[tokio::test]
async fn dripped_body_stops_at_the_absolute_deadline() {
    let mut steps = vec![(
        Duration::ZERO,
        b"HTTP/1.1 200 OK\r\nContent-Length: 40\r\n\r\n".to_vec(),
    )];
    steps.extend((0..40).map(|_| (Duration::from_millis(40), b"x".to_vec())));
    let (port, _server) = serve_steps(steps, Duration::ZERO).await;
    let endpoint = http(port);
    let b = budget(Duration::from_millis(200));
    let mut response = post(request(&endpoint, &b, Duration::from_secs(5), None))
        .await
        .unwrap();
    let started = Instant::now();
    let mut received = 0usize;
    let failure = loop {
        match response.chunk().await {
            Ok(Some(chunk)) => received += chunk.len(),
            Ok(None) => panic!("the body must not complete"),
            Err(error) => break error,
        }
    };
    assert_eq!(failure, TransportError::Budget(BudgetExceeded("deadline")));
    assert!((1..40).contains(&received), "{received}");
    assert!(started.elapsed() < Duration::from_secs(1));
}

fn translator_with_loopback_roles(primary: Endpoint, fallback: Endpoint) -> Translator {
    // A named provider exercises the built-in resolver pool. Local roles
    // now vet addresses before transport using a dedicated bounded pool.
    let env: Environment = [
        ("LLM_PROVIDER", "openai"),
        ("LLM_API_KEY", "synthetic"),
        ("LLM_MODEL", "primary-model"),
        ("LLM_FALLBACK_PROVIDER", "local"),
        ("LLM_FALLBACK_MODEL", "fallback-model"),
        ("BT_LOCAL_URL", "http://127.0.0.1:1/v1/chat/completions"),
    ]
    .iter()
    .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
    .collect();
    let mut providers = Providers::parse(&env).unwrap();
    providers.primary.spec.endpoint = primary;
    providers.fallback.as_mut().unwrap().spec.endpoint = fallback;
    Translator::new(TranslatorSettings::parse(&env).unwrap(), providers)
}

/// test_provider_configuration.py::test_builtin_resolution_failure_is_fallback_eligible
/// at the translator boundary. The primary is a hostname on a live loopback
/// server, so only the exhausted resolver can keep it from being reached.
/// With two retries the primary is attempted twice (retryable) and the
/// fallback is then used (fallback eligible).
#[tokio::test]
async fn exhausted_resolver_slots_are_retryable_and_fallback_eligible() {
    let _serial = RESOLVER_LOCK.lock().await;
    let primary = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let primary_endpoint = Endpoint::new(
        Scheme::Http,
        "localhost",
        Some(primary.local_addr().unwrap().port()),
        "/v1/chat/completions",
    );
    let body =
        br#"{"choices":[{"finish_reason":"stop","message":{"content":"desde el respaldo"}}]}"#;
    let reply = format!(
        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
        body.len(),
        std::str::from_utf8(body).unwrap()
    );
    let (fallback_port, fallback) =
        serve_steps(vec![(Duration::ZERO, reply.into_bytes())], Duration::ZERO).await;
    let translator = translator_with_loopback_roles(primary_endpoint, http(fallback_port));
    let held = provider_resolver_slots()
        .clone()
        .acquire_many_owned(8)
        .await
        .unwrap();
    let budget = translator.budget();
    let result = translator
        .complete(
            "Synthetic text.",
            "Synthetic system.",
            2,
            64,
            &budget,
            false,
        )
        .await;
    drop(held);
    let (text, namespace) = result.expect("fallback serves the request");
    assert_eq!(text, "desde el respaldo");
    assert_eq!(translator.providers.public_name(&namespace), "local");
    assert_eq!(translator.providers.model_for(&namespace), "fallback-model");
    // Two primary attempts (retryable) plus the fallback attempt.
    assert_eq!(translator.calls.snapshot()["attempts"], 3);
    assert_eq!(budget.snapshot().0, 3);
    assert_no_connection(&primary).await;
    let seen = fallback.await.unwrap().unwrap();
    assert!(seen.contains("\"model\": \"fallback-model\""), "{seen}");

    // The same exhaustion with no fallback is a plain provider failure.
    let primary_only = Providers::parse(
        &[
            ("LLM_PROVIDER", "openai"),
            ("LLM_API_KEY", "synthetic"),
            ("LLM_MODEL", "primary-model"),
        ]
        .iter()
        .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
        .collect(),
    )
    .unwrap();
    let mut providers = primary_only;
    providers.primary.spec.endpoint = Endpoint::new(
        Scheme::Http,
        "localhost",
        Some(primary.local_addr().unwrap().port()),
        "/v1/chat/completions",
    );
    let translator = Translator::new(
        TranslatorSettings::parse(&Environment::new()).unwrap(),
        providers,
    );
    let held = provider_resolver_slots()
        .clone()
        .acquire_many_owned(8)
        .await
        .unwrap();
    let budget = translator.budget();
    let result = translator
        .complete(
            "Synthetic text.",
            "Synthetic system.",
            1,
            64,
            &budget,
            false,
        )
        .await;
    drop(held);
    assert!(matches!(
        result,
        Err(TranslateError::Provider {
            code: "provider_unavailable",
            retry_after: None
        })
    ));
    assert_no_connection(&primary).await;
}

/// test_provider_configuration.py::test_hung_custom_dns_resolution_has_bounded_thread_capacity:
/// an abandoned lookup keeps its resolver slot until libc returns, so hung
/// DNS can occupy at most the pool; further callers fail without a lookup.
#[tokio::test]
async fn hung_lookups_keep_their_slots_until_they_return() {
    use std::sync::{atomic::AtomicUsize, mpsc};
    let slots = Arc::new(Semaphore::new(2));
    let started = Arc::new(AtomicUsize::new(0));
    let (release, gate) = mpsc::channel::<()>();
    let gate = Arc::new(std::sync::Mutex::new(gate));
    let hung = |started: Arc<AtomicUsize>, gate: Arc<std::sync::Mutex<mpsc::Receiver<()>>>| {
        move || {
            started.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            let _ = gate.lock().unwrap().recv();
            Ok(vec!["127.0.0.1".parse::<IpAddr>().unwrap()])
        }
    };
    let short = || {
        WorkBudget::new(BudgetLimits {
            max_attempts: 5,
            max_input_bytes: 1 << 20,
            max_output_tokens: 1 << 20,
            deadline: Duration::from_millis(20),
        })
    };
    for _ in 0..2 {
        let budget = short();
        let result =
            bounded_lookup(Some(&budget), &slots, hung(started.clone(), gate.clone())).await;
        assert_eq!(
            result,
            Err(ResolveError::Budget(BudgetExceeded("deadline")))
        );
    }
    // Both slots stay held by the abandoned lookups.
    assert_eq!(slots.available_permits(), 0);
    let begun = Instant::now();
    let third = bounded_lookup(None, &slots, hung(started.clone(), gate.clone())).await;
    assert_eq!(third, Err(ResolveError::Capacity));
    assert!(begun.elapsed() < Duration::from_millis(500));
    // Once libc returns, the slots are released.
    release.send(()).unwrap();
    release.send(()).unwrap();
    let deadline = Instant::now() + Duration::from_secs(5);
    while slots.available_permits() < 2 && Instant::now() < deadline {
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    assert_eq!(slots.available_permits(), 2);
    // Only the two slot holders ever started a lookup.
    assert_eq!(started.load(std::sync::atomic::Ordering::SeqCst), 2);
}

// Connection reuse qualification. The comparison client is intentionally
// confined to one authority and one already vetted loopback socket. It is
// not an implementation of a production connection pool.
async fn benchmark_origin(connections: usize, calls: usize) -> (u16, JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let server = tokio::spawn(async move {
        for _ in 0..connections {
            let (mut socket, peer) = listener.accept().await.unwrap();
            assert!(peer.ip().is_loopback());
            socket.set_nodelay(true).unwrap();
            for _ in 0..calls {
                let request = read_request(&mut socket).await;
                assert!(
                    request
                        .to_ascii_lowercase()
                        .contains(&format!("\r\nhost: bench.example:{port}\r\n"))
                );
                assert!(request.ends_with("\r\n\r\n{}"));
                socket
                    .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
                    .await
                    .unwrap();
            }
        }
    });
    (port, server)
}

#[tokio::test]
async fn consecutive_calls_revalidate_authority_and_destination() {
    // Same port and pin, different Host. A stale sender must never carry
    // either tenant's request into the other authority's connection.
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let pins = ["127.0.0.1".parse().unwrap()];
    for host in ["first.example", "second.example"] {
        let endpoint = Endpoint::new(Scheme::Http, host, Some(port), "/request");
        let b = budget(Duration::from_secs(3));
        let client = async {
            let mut response = post(request(&endpoint, &b, Duration::from_secs(2), Some(&pins)))
                .await
                .unwrap();
            assert_eq!(response.status, 200);
            assert_eq!(response.chunk().await.unwrap().unwrap(), "{}");
            assert!(response.chunk().await.unwrap().is_none());
        };
        let server = async {
            let (mut socket, _) = listener.accept().await.unwrap();
            let raw = read_request(&mut socket).await.to_ascii_lowercase();
            assert!(raw.contains(&format!("\r\nhost: {host}:{port}\r\n")));
            socket
                .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
                .await
                .unwrap();
        };
        tokio::time::timeout(Duration::from_secs(5), async {
            tokio::join!(client, server)
        })
        .await
        .unwrap();
        let other_pin = ["127.0.0.2".parse().unwrap()];
        assert!(matches!(
            post(request(
                &endpoint,
                &b,
                Duration::from_secs(1),
                Some(&other_pin)
            ))
            .await,
            Err(TransportError::Connect)
        ));
    }
}

#[tokio::test]
async fn compare_fresh_and_reused_loopback_transport() {
    const SAMPLES: usize = 200;
    const WARMUP: usize = 10;
    let n = SAMPLES + WARMUP;
    let (fresh_port, fresh_server) = benchmark_origin(n, 1).await;
    let (warm_port, warm_server) = benchmark_origin(1, n).await;
    let endpoint = Endpoint::new(
        Scheme::Http,
        "bench.example",
        Some(fresh_port),
        "/v1/chat/completions",
    );
    let pins = ["127.0.0.1".parse().unwrap()];
    let stream = TcpStream::connect(("127.0.0.1", warm_port)).await.unwrap();
    stream.set_nodelay(true).unwrap();
    let (mut sender, connection) = hyper::client::conn::http1::handshake(TokioIo::new(stream))
        .await
        .unwrap();
    let connection = tokio::spawn(connection);
    let mut fresh = Vec::new();
    let mut reused = Vec::new();
    tokio::time::timeout(Duration::from_secs(20), async {
        for i in 0..n {
            let start = Instant::now();
            let b = budget(Duration::from_secs(3));
            let mut response = post(request(&endpoint, &b, Duration::from_secs(2), Some(&pins)))
                .await
                .unwrap();
            assert_eq!(response.status, 200);
            let mut payload = Vec::new();
            while let Some(data) = response.chunk().await.unwrap() {
                payload.extend_from_slice(&data);
            }
            assert_eq!(payload, b"{}");
            drop(response);
            if i >= WARMUP {
                fresh.push(start.elapsed().as_nanos());
            }

            let start = Instant::now();
            let req = Request::post("/v1/chat/completions")
                .header(HOST, format!("bench.example:{warm_port}"))
                .header(
                    "user-agent",
                    concat!("book-translator-rust-candidate/", env!("CARGO_PKG_VERSION")),
                )
                .header("accept", "*/*")
                .header(CONTENT_LENGTH, 2)
                .body(Full::new(Bytes::from_static(b"{}")))
                .unwrap();
            sender.ready().await.unwrap();
            let reply = sender.send_request(req).await.unwrap();
            assert_eq!(reply.status(), 200);
            assert_eq!(reply.into_body().collect().await.unwrap().to_bytes(), "{}");
            if i >= WARMUP {
                reused.push(start.elapsed().as_nanos());
            }
        }
        fresh_server.await.unwrap();
        warm_server.await.unwrap();
    })
    .await
    .expect("benchmark exceeded bounded runtime");
    connection.abort();
    for (name, mut samples) in [("fresh", fresh), ("reused", reused)] {
        samples.sort_unstable();
        println!(
            "{name} n={SAMPLES} median_ns={} p95_ns={}",
            samples[SAMPLES / 2],
            samples[SAMPLES * 95 / 100 - 1]
        );
    }
}
