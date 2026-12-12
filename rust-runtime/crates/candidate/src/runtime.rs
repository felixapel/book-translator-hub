//! Local candidate listener and per-reader supervisor. Only the opted-in
//! candidate process is started; no operator or production integration.
use crate::{
    config::{CandidateConfig, Environment, worker_environment},
    http::{CANDIDATE_VERSION, router, router_with_auth},
    storage_worker::StorageWorker,
};
use axum::{
    Router,
    body::Body,
    extract::ConnectInfo,
    http::{Request, StatusCode, Version, header},
    response::Response,
    serve::Listener,
};
use hyper::{body::Incoming, server::conn::http1, service::service_fn};
use hyper_util::rt::{TokioIo, TokioTimer};
use rustix::process::{
    Pid, Signal, geteuid, getpid, getppid, kill_process, set_parent_process_death_signal,
};
use socket2::{Domain, Protocol, Socket, Type};
use std::sync::Arc;
use std::{
    io,
    net::SocketAddr,
    os::unix::process::ExitStatusExt,
    pin::Pin,
    process::{ExitStatus, Stdio},
    task::{Context, Poll},
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncRead, AsyncWrite, BufReader, ReadBuf},
    net::{TcpListener, TcpStream},
    process::{Child, Command},
    signal::unix::{Signal as TokioSignal, SignalKind, signal},
    sync::{OwnedSemaphorePermit, Semaphore, oneshot, watch},
    task::JoinSet,
    time::{Instant, timeout},
};
use tower::ServiceExt;

const CONNECTIONS: usize = 1000;
const BACKLOG: i32 = 2048;

/// The supervisor watchdog: `max(120, ceil(deadline + 30))` (the
/// entrypoint's `--timeout` / hub `_worker_timeout` rule).
pub(crate) fn watchdog_budget(request_deadline: f64) -> Duration {
    Duration::from_secs_f64((request_deadline + 30.0).ceil().max(120.0))
}

/// Graceful drain for admitted work on shutdown: the watchdog budget
/// plus the 60 s stream-total allowance, so a busy worker drains its
/// longest admitted request instead of being cut at a fixed 30 s.
pub(crate) fn worker_drain_budget(request_deadline: f64) -> Duration {
    watchdog_budget(request_deadline) + Duration::from_secs(60)
}

/// HTTP finishes before StorageWorker::shutdown starts. Leave time to
/// checkpoint and exit before resorting to a forced kill.
pub(crate) fn worker_stop_budget(drain: Duration) -> Duration {
    drain + crate::storage_worker::SHUTDOWN + Duration::from_secs(10)
}

pub(crate) const REAP_GRACE: Duration = Duration::from_secs(10);

const RESTART_DELAY: Duration = Duration::from_millis(250);
const RAPID_FAILURE_WINDOW: Duration = Duration::from_secs(30);

#[derive(Clone, Copy, Debug)]
pub struct Peer(pub SocketAddr);

struct LimitedStream {
    stream: TcpStream,
    _permit: OwnedSemaphorePermit,
}
impl AsyncRead for LimitedStream {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_read(cx, buf)
    }
}
impl AsyncWrite for LimitedStream {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.stream).poll_write(cx, buf)
    }
    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_flush(cx)
    }
    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_shutdown(cx)
    }
}

struct BoundedListener {
    listener: TcpListener,
    connections: Arc<Semaphore>,
}

impl BoundedListener {
    fn bind(address: SocketAddr, production: bool) -> io::Result<Self> {
        // Only the production api role publishes a wildcard listener.
        if !production && !address.ip().is_loopback() {
            return Err(io::Error::other("candidate listener must be loopback"));
        }
        let socket = Socket::new(Domain::IPV4, Type::STREAM, Some(Protocol::TCP))?;
        socket.set_reuse_address(true)?;
        socket.set_nonblocking(true)?;
        socket.bind(&address.into())?;
        socket.listen(BACKLOG)?;
        let listener = TcpListener::from_std(socket.into())?;
        Ok(Self {
            listener,
            connections: Arc::new(Semaphore::new(CONNECTIONS)),
        })
    }
}
impl Listener for BoundedListener {
    type Io = LimitedStream;
    type Addr = SocketAddr;
    async fn accept(&mut self) -> (Self::Io, Self::Addr) {
        let permit = self
            .connections
            .clone()
            .acquire_owned()
            .await
            .unwrap_or_else(|_| std::process::abort());
        let (stream, addr) = Listener::accept(&mut self.listener).await;
        (
            LimitedStream {
                stream,
                _permit: permit,
            },
            addr,
        )
    }
    fn local_addr(&self) -> io::Result<Self::Addr> {
        self.listener.local_addr()
    }
}
struct StopSignals {
    term: TokioSignal,
    interrupt: TokioSignal,
}
impl StopSignals {
    fn new() -> io::Result<Self> {
        Ok(Self {
            term: signal(SignalKind::terminate())?,
            interrupt: signal(SignalKind::interrupt())?,
        })
    }
    async fn recv(&mut self) {
        tokio::select! {
            _ = self.term.recv() => {},
            _ = self.interrupt.recv() => {},
        }
    }
}

pub fn ensure_nonroot() -> io::Result<()> {
    if geteuid().is_root() {
        return Err(io::Error::other("candidate refuses root execution"));
    }
    Ok(())
}

/// Durable reader keys, created only after the configuration validated
/// (the reference creates reader keys before validating the broker).
fn load_auth_keys(config: &CandidateConfig) -> io::Result<crate::auth::AuthKeys> {
    use crate::{
        auth::Mode,
        private_artifacts::{KeyKind, load_or_create_key, load_reader_keys},
    };
    let root = &config.data_root;
    Ok(match config.policy.auth.mode {
        Mode::CwaSession => crate::auth::AuthKeys {
            cwa_tenant: Some(load_or_create_key(
                root,
                KeyKind::CwaTenant,
                config.operator_group,
            )?),
            reader: None,
        },
        Mode::ReaderSession => crate::auth::AuthKeys {
            cwa_tenant: None,
            reader: Some(load_reader_keys(root, config.operator_group)?),
        },
        _ => crate::auth::AuthKeys::default(),
    })
}

pub async fn run_worker(config: CandidateConfig, parent: Pid) -> io::Result<()> {
    ensure_nonroot()?;
    // Install the parent-death rule before checking identity, closing the
    // race in which the supervisor dies during boot.
    let mut stop = StopSignals::new()?;
    set_parent_process_death_signal(Some(Signal::KILL)).map_err(io::Error::from)?;
    if getppid() != Some(parent) {
        return Err(io::Error::other("candidate supervisor unavailable"));
    }
    let listener = BoundedListener::bind(config.listen, config.production)?;
    let drain = worker_drain_budget(config.policy.request_deadline);
    let mut storage = None;
    let app = if let Some(policy) = config.m2 {
        let worker = StorageWorker::start(config.data_root.clone(), policy.store)
            .await
            .map_err(|_| io::Error::other("candidate storage initialization failed"))?;
        let keys = load_auth_keys(&config)
            .map_err(|_| io::Error::other("candidate authentication key initialization failed"))?;
        let m3 = match config.m3 {
            Some(m3) => {
                for warning in &m3.providers.startup_warnings {
                    eprintln!("WARNING {warning}");
                }
                let translator = crate::translate::Translator::new(m3.settings, m3.providers);
                for warning in translator.locality_warnings().await {
                    eprintln!("WARNING {warning}");
                }
                translator
                    .vet_custom_endpoints()
                    .await
                    .map_err(io::Error::other)?;
                Some(std::sync::Arc::new(crate::m3_http::M3State::new(
                    translator,
                )))
            }
            None => None,
        };
        let app = router_with_auth(
            config.policy,
            Some((policy, worker.handle())),
            m3,
            keys,
            Some(config.data_root.clone()),
        );
        storage = Some(worker);
        app
    } else {
        router(config.policy)
    };

    let (tx, rx) = oneshot::channel();
    let server = serve_http(listener, app, rx);
    tokio::pin!(server);
    println!("READY {}", config.listen.port());
    let mut heartbeat = tokio::time::interval(Duration::from_secs(1));
    heartbeat.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    let mut result = loop {
        tokio::select! {
            result = &mut server => break result,
            _ = stop.recv() => {
                let _ = tx.send(());
                break match timeout(drain, &mut server).await {
                    Ok(result) => result,
                    Err(_) => {
                        eprintln!(
                            "candidate event=graceful_drain_expired budget_secs={}",
                            drain.as_secs()
                        );
                        Err(io::Error::other("candidate graceful drain expired"))
                    }
                };
            },
            _ = heartbeat.tick() => println!("HEARTBEAT"),
        }
    };
    if let Some(worker) = storage {
        // Storage drains even when the HTTP drain expired: accepted DB
        // work must not be abandoned by the forced path. Its own
        // bounded shutdown budget applies inside StorageWorker.
        let storage_result = worker.shutdown().await;
        if result.is_ok() {
            result =
                storage_result.map_err(|_| io::Error::other("candidate storage shutdown failed"));
        } else if storage_result.is_err() {
            eprintln!("candidate event=storage_shutdown_failed_after_drain_expiry");
        }
    }
    result
}

async fn stop_child(child: &mut Child, drain: Duration) -> io::Result<()> {
    if let Some(pid) = child
        .id()
        .and_then(|id| i32::try_from(id).ok())
        .and_then(Pid::from_raw)
    {
        // Only the Child handle spawned below can reach this function.
        let _ = kill_process(pid, Signal::TERM);
    }
    // The worker drains within `drain`; allow a reap margin past it
    // before the explicit, logged forced kill.
    let budget = worker_stop_budget(drain);
    match timeout(budget, child.wait()).await {
        Ok(result) => {
            if result?.success() {
                Ok(())
            } else {
                Err(io::Error::other("candidate worker did not drain cleanly"))
            }
        }
        Err(_) => {
            eprintln!(
                "candidate event=forced_kill budget_secs={}",
                budget.as_secs()
            );
            let _ = child.start_kill();
            if timeout(REAP_GRACE, child.wait()).await.is_err() {
                eprintln!("candidate event=forced_kill_timeout");
            }
            Err(io::Error::other("candidate worker exceeded graceful drain"))
        }
    }
}

enum WorkerExit {
    Exit(ExitStatus, bool),
    Watchdog(bool),
    Stop,
}

/// The image may request a longer watchdog, never a shorter one than
/// required by the validated request deadline.
pub async fn supervise(
    config: CandidateConfig,
    env: Environment,
    worker_timeout: Option<Duration>,
) -> io::Result<()> {
    ensure_nonroot()?;
    // The production engine writes no marker (ADR-024: no new durable root
    // entries); like the reference, one container owns its data directory.
    let _root_lock = if config.m2.is_some() && !config.production {
        crate::private_artifacts::initialize_m2_root(&config.data_root)?;
        let marker = crate::private_artifacts::owned_file(
            &config.data_root.join("candidate-m2.marker"),
            true,
        )?;
        marker
            .try_lock()
            .map_err(|_| io::Error::other("candidate M2 root already owned"))?;
        Some(marker)
    } else {
        None
    };
    let mut stop = StopSignals::new()?;
    let watchdog = worker_timeout
        .unwrap_or_default()
        .max(watchdog_budget(config.policy.request_deadline));
    let mut rapid_failures = 0u8;
    let child_env = worker_environment(&env);
    loop {
        let spawn_time = Instant::now();
        let mut child = Command::new(std::env::current_exe()?)
            .arg("worker")
            .arg(getpid().as_raw_pid().to_string())
            .env_clear()
            .envs(&child_env)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit())
            .kill_on_drop(true)
            .spawn()?;
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| io::Error::other("candidate child pipe unavailable"))?;
        let mut lines = BufReader::new(stdout).lines();
        let mut ready = false;
        let mut deadline = Instant::now() + watchdog;
        let expected_ready = format!("READY {}", config.listen.port());
        let outcome = loop {
            tokio::select! {
                _ = stop.recv() => break WorkerExit::Stop,
                status = child.wait() => break WorkerExit::Exit(status?, ready),
                _ = tokio::time::sleep_until(deadline) => break WorkerExit::Watchdog(ready),
                line = lines.next_line() => {
                    match line? {
                        Some(line) if line == expected_ready && !ready => {
                            ready = true;
                            deadline = Instant::now() + watchdog;
                            println!("candidate-ready {} {}", config.listen.port(), CANDIDATE_VERSION);
                        }
                        Some(line) if line == "HEARTBEAT" && ready => {
                            deadline = Instant::now() + watchdog;
                        }
                        None => {
                            // EOF means no further heartbeat is possible.
                            // Wait for the owned child or stop/timeout.
                            let remaining = deadline.saturating_duration_since(Instant::now());
                            tokio::select! {
                                _ = stop.recv() => break WorkerExit::Stop,
                                result = timeout(remaining, child.wait()) => {
                                    break match result {
                                        Ok(status) => WorkerExit::Exit(status?, ready),
                                        Err(_) => WorkerExit::Watchdog(ready),
                                    };
                                }
                            }
                        }
                        _ => {
                            child.kill().await?;
                            return Err(io::Error::other("invalid candidate worker control message"));
                        }
                    }
                }
            }
        };
        let (last_code, last_signal) = match outcome {
            WorkerExit::Stop => {
                return stop_child(
                    &mut child,
                    worker_drain_budget(config.policy.request_deadline),
                )
                .await;
            }
            WorkerExit::Watchdog(was_ready) => {
                child.kill().await?;
                // Reap the killed worker so the diag line reports how it died.
                let status = child.wait().await.ok();
                let code = status.and_then(|status| status.code());
                let signal = status.and_then(|status| status.signal());
                crate::diag::log_worker_exit(
                    "watchdog_timeout",
                    code,
                    signal,
                    usize::from(rapid_failures),
                );
                if !was_ready {
                    return Err(io::Error::other("candidate worker boot timed out"));
                }
                eprintln!("candidate worker watchdog expired");
                (code, signal)
            }
            WorkerExit::Exit(status, was_ready) => {
                let code = status.code();
                let signal = status.signal();
                if !was_ready {
                    crate::diag::log_worker_exit(
                        "boot_failed",
                        code,
                        signal,
                        usize::from(rapid_failures),
                    );
                    return Err(io::Error::other("candidate worker boot failed"));
                }
                crate::diag::log_worker_exit("exited", code, signal, usize::from(rapid_failures));
                eprintln!("candidate worker exited ({:?})", status.code());
                (code, signal)
            }
        };
        if spawn_time.elapsed() >= RAPID_FAILURE_WINDOW {
            rapid_failures = 0;
        }
        rapid_failures += 1;
        if rapid_failures >= 3 {
            crate::diag::log_worker_exit(
                "rapid_restart_limit",
                last_code,
                last_signal,
                usize::from(rapid_failures),
            );
            return Err(io::Error::other("candidate rapid restart limit reached"));
        }
        tokio::select! {
            _ = stop.recv() => return Ok(()),
            _ = tokio::time::sleep(RESTART_DELAY) => {}
        }
    }
}

// Transport guards operate on Hyper's already parsed HTTP/1 request. They
// preserve ordinary line/count/value boundaries without implementing another
// raw HTTP parser. Raw framing/whitespace equivalence remains unqualified.
const REQUEST_LINE: usize = 4094;
const HEADER_FIELDS: usize = 100;
const HEADER_FIELD_BYTES: usize = 8190;
const KEEPALIVE: Duration = Duration::from_secs(2);
const PARSER_HEADER_SLOTS: usize = 128;
const PARSER_BYTES: usize = 1024 * 1024;

fn transport_rejection(request: &Request<Incoming>) -> Option<Response> {
    let version = match request.version() {
        Version::HTTP_10 => "HTTP/1.0",
        Version::HTTP_11 => "HTTP/1.1",
        _ => return Some(transport_error(StatusCode::BAD_REQUEST)),
    };
    let line_bytes =
        request.method().as_str().len() + 1 + request.uri().to_string().len() + 1 + version.len();
    if line_bytes > REQUEST_LINE {
        return Some(transport_error(StatusCode::BAD_REQUEST));
    }
    if request.headers().len() > HEADER_FIELDS
        || request.headers().iter().any(|(name, value)| {
            name.as_str().len() + 4 + value.as_bytes().len() > HEADER_FIELD_BYTES
        })
    {
        return Some(transport_error(StatusCode::REQUEST_HEADER_FIELDS_TOO_LARGE));
    }
    None
}

fn transport_error(status: StatusCode) -> Response {
    let mut response = Response::new(Body::from("<html><body>Request rejected</body></html>"));
    *response.status_mut() = status;
    response.headers_mut().insert(
        header::CONTENT_TYPE,
        "text/html".parse().expect("static header"),
    );
    response
        .headers_mut()
        .insert(header::CONNECTION, "close".parse().expect("static header"));
    response
}

#[derive(Clone, Copy)]
enum Activity {
    FirstRequest,
    Handling,
    Idle(Instant),
}

async fn serve_connection(
    stream: LimitedStream,
    peer: SocketAddr,
    app: Router,
    mut stop: watch::Receiver<bool>,
) {
    let (activity, mut state) = watch::channel(Activity::FirstRequest);
    let service = service_fn(move |request: Request<Incoming>| {
        let app = app.clone();
        let activity = activity.clone();
        async move {
            activity.send_replace(Activity::Handling);
            let response = match transport_rejection(&request) {
                Some(rejection) => rejection,
                None => {
                    let mut request = request.map(Body::new);
                    request.extensions_mut().insert(ConnectInfo(Peer(peer)));
                    app.oneshot(request)
                        .await
                        .unwrap_or_else(|never| match never {})
                }
            };
            // Responses in M1 are buffered, not streaming. The idle policy
            // is based on completed application handling; graceful shutdown
            // still lets the connection finish sending its response.
            activity.send_replace(Activity::Idle(Instant::now()));
            Ok::<_, std::convert::Infallible>(response)
        }
    });
    let mut builder = http1::Builder::new();
    builder
        .keep_alive(true)
        .max_headers(PARSER_HEADER_SLOTS)
        .max_header_size(PARSER_BYTES)
        .max_buf_size(PARSER_BYTES)
        .header_read_timeout(Duration::from_secs(120))
        .timer(TokioTimer::new());
    let connection = builder.serve_connection(TokioIo::new(stream), service);
    tokio::pin!(connection);
    loop {
        if *stop.borrow() {
            connection.as_mut().graceful_shutdown();
            break;
        }
        let deadline = match *state.borrow_and_update() {
            Activity::Idle(since) => Some(since + KEEPALIVE),
            _ => None,
        };
        let idle = async {
            if let Some(deadline) = deadline {
                tokio::time::sleep_until(deadline).await;
            } else {
                std::future::pending::<()>().await;
            }
        };
        tokio::select! {
            _ = &mut connection => return,
            _ = stop.changed() => {
                connection.as_mut().graceful_shutdown();
                break;
            }
            _ = idle => {
                connection.as_mut().graceful_shutdown();
                break;
            }
            _ = state.changed() => {}
        }
    }
    let _ = connection.await;
}

async fn serve_http(
    mut listener: BoundedListener,
    app: Router,
    mut stop: oneshot::Receiver<()>,
) -> io::Result<()> {
    let (close_all, _) = watch::channel(false);
    let mut connections = JoinSet::new();
    loop {
        tokio::select! {
            _ = &mut stop => break,
            outcome = connections.join_next(), if !connections.is_empty() => {
                if outcome.is_some_and(|result| result.is_err()) {
                    return Err(io::Error::other("candidate connection task failed"));
                }
            }
            (stream, peer) = listener.accept(), if connections.len() < CONNECTIONS => {
                connections.spawn(serve_connection(stream, peer, app.clone(), close_all.subscribe()));
            }
        }
    }
    drop(listener);
    close_all.send_replace(true);
    while let Some(result) = connections.join_next().await {
        if result.is_err() {
            return Err(io::Error::other("candidate connection drain failed"));
        }
    }
    Ok(())
}

#[cfg(test)]
mod shutdown_budget_tests {
    use super::*;

    /// H12 nesting: the worker's graceful drain must outlive both the
    /// supervisor watchdog budget and the longest admitted stream
    /// (request deadline + 60 s drain allowance).
    #[test]
    fn worker_drain_nests_above_watchdog_and_stream_total() {
        for deadline in [1.0, 90.0, 600.0] {
            let watchdog = watchdog_budget(deadline);
            let drain = worker_drain_budget(deadline);
            assert!(worker_stop_budget(drain) > drain + crate::storage_worker::SHUTDOWN);
            assert!(drain > watchdog, "deadline {deadline}");
            assert!(
                drain.as_secs_f64() > deadline + 60.0,
                "deadline {deadline}: drain {drain:?} must cover the stream total"
            );
        }
        assert_eq!(watchdog_budget(90.0), Duration::from_secs(120));
        assert_eq!(worker_drain_budget(90.0), Duration::from_secs(180));
    }
}

#[cfg(test)]
#[path = "runtime_m4_tests.rs"]
mod m4_tests;
