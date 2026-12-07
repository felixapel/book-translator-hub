//! Local candidate listener and per-reader supervisor. Only the opted-in
//! candidate process is started; no operator or production integration.
use crate::{
    config::{CandidateConfig, Environment, worker_environment},
    http::{CANDIDATE_VERSION, router},
};
use axum::{
    extract::connect_info::Connected,
    serve::{IncomingStream, Listener},
};
use rustix::process::{
    Pid, Signal, geteuid, getpid, getppid, kill_process, set_parent_process_death_signal,
};
use socket2::{Domain, Protocol, Socket, Type};
use std::sync::Arc;
use std::{
    future::IntoFuture,
    io,
    net::SocketAddr,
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
    sync::{OwnedSemaphorePermit, Semaphore, oneshot},
    time::{Instant, timeout},
};

const CONNECTIONS: usize = 1000;
const BACKLOG: i32 = 2048;
const DRAIN: Duration = Duration::from_secs(30);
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
    fn bind(address: SocketAddr) -> io::Result<Self> {
        if !address.ip().is_loopback() {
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
impl Connected<IncomingStream<'_, BoundedListener>> for Peer {
    fn connect_info(stream: IncomingStream<'_, BoundedListener>) -> Self {
        Self(*stream.remote_addr())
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

pub async fn run_worker(config: CandidateConfig, parent: Pid) -> io::Result<()> {
    ensure_nonroot()?;
    // Install the parent-death rule before checking identity, closing the
    // race in which the supervisor dies during boot.
    let mut stop = StopSignals::new()?;
    set_parent_process_death_signal(Some(Signal::KILL)).map_err(io::Error::from)?;
    if getppid() != Some(parent) {
        return Err(io::Error::other("candidate supervisor unavailable"));
    }
    let listener = BoundedListener::bind(config.listen)?;
    let app = router(config.policy);
    let (tx, rx) = oneshot::channel();
    let server = axum::serve(listener, app.into_make_service_with_connect_info::<Peer>())
        .with_graceful_shutdown(async {
            let _ = rx.await;
        })
        .into_future();
    tokio::pin!(server);
    println!("READY {}", config.listen.port());
    let mut heartbeat = tokio::time::interval(Duration::from_secs(1));
    heartbeat.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    loop {
        tokio::select! {
            result = &mut server => return result,
            _ = stop.recv() => {
                let _ = tx.send(());
                return timeout(DRAIN, &mut server).await
                    .map_err(|_|io::Error::other("candidate graceful drain expired"))?;
            },
            _ = heartbeat.tick() => println!("HEARTBEAT"),
        }
    }
}

async fn stop_child(child: &mut Child) -> io::Result<()> {
    if let Some(pid) = child
        .id()
        .and_then(|id| i32::try_from(id).ok())
        .and_then(Pid::from_raw)
    {
        // Only the Child handle spawned below can reach this function.
        let _ = kill_process(pid, Signal::TERM);
    }
    match timeout(DRAIN + Duration::from_secs(1), child.wait()).await {
        Ok(result) => {
            if result?.success() {
                Ok(())
            } else {
                Err(io::Error::other("candidate worker did not drain cleanly"))
            }
        }
        Err(_) => {
            child.kill().await?;
            Err(io::Error::other("candidate worker exceeded graceful drain"))
        }
    }
}

enum WorkerExit {
    Exit(ExitStatus, bool),
    Watchdog(bool),
    Stop,
}

pub async fn supervise(config: CandidateConfig, env: Environment) -> io::Result<()> {
    ensure_nonroot()?;
    let mut stop = StopSignals::new()?;
    let watchdog =
        Duration::from_secs_f64((config.policy.request_deadline + 30.0).ceil().max(120.0));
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
        match outcome {
            WorkerExit::Stop => return stop_child(&mut child).await,
            WorkerExit::Watchdog(was_ready) => {
                child.kill().await?;
                if !was_ready {
                    return Err(io::Error::other("candidate worker boot timed out"));
                }
                eprintln!("candidate worker watchdog expired");
            }
            WorkerExit::Exit(status, was_ready) => {
                if !was_ready {
                    return Err(io::Error::other("candidate worker boot failed"));
                }
                eprintln!("candidate worker exited ({:?})", status.code());
            }
        }
        if spawn_time.elapsed() >= RAPID_FAILURE_WINDOW {
            rapid_failures = 0;
        }
        rapid_failures += 1;
        if rapid_failures >= 3 {
            return Err(io::Error::other("candidate rapid restart limit reached"));
        }
        tokio::select! {
            _ = stop.recv() => return Ok(()),
            _ = tokio::time::sleep(RESTART_DELAY) => {}
        }
    }
}
