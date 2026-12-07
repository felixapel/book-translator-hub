//! Provider HTTP/1.1 transport with absolute request deadlines.
//!
//! Mirrors the reference `deadline_http.py` policy: no ambient proxy, no
//! redirects, bounded DNS on a small resolver pool, ordered connection attempts
//! across resolved (or pre-vetted pinned) addresses, and every socket read or
//! write limited to min(inactivity timeout, remaining request deadline).
use crate::budget::{BudgetExceeded, WorkBudget};
use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper::{
    HeaderMap, Request,
    body::Incoming,
    header::{CONTENT_LENGTH, HOST, HeaderName, HeaderValue},
};
use hyper_util::rt::TokioIo;
use std::{
    error::Error as StdError,
    fmt, io,
    net::{IpAddr, SocketAddr, ToSocketAddrs},
    pin::Pin,
    sync::{Arc, OnceLock},
    task::{Context, Poll},
    time::Duration,
};
use tokio::{
    io::{AsyncRead, AsyncWrite, ReadBuf},
    net::TcpStream,
    sync::Semaphore,
    task::JoinHandle,
    time::Sleep,
};
use tokio_rustls::TlsConnector;

const DNS_TIMEOUT: Duration = Duration::from_secs(5);

/// The failure classes the reference retry policy distinguishes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TransportError {
    /// The request work budget forbids more I/O (deadline or cancellation).
    Budget(BudgetExceeded),
    /// Certificate or TLS protocol failure (`requests.exceptions.SSLError`).
    Tls,
    /// DNS, connect, or pre-response read failure/timeout (`ConnectionError`/`Timeout`).
    Connect,
    /// Inactivity timeout while reading the body (`requests` wraps it as `ConnectionError`).
    ReadTimeout,
    /// Truncated/invalid response body framing (`ChunkedEncodingError`).
    Protocol,
}
impl fmt::Display for TransportError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("provider transport failure")
    }
}
impl StdError for TransportError {}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Scheme {
    Http,
    Https,
}

/// One validated provider URL. `host` is the URL hostname without brackets.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Endpoint {
    pub scheme: Scheme,
    pub host: String,
    pub port: u16,
    pub path: String,
    /// Host header value as the reference HTTP stack renders it.
    pub authority: String,
}

impl Endpoint {
    pub fn new(scheme: Scheme, host: &str, explicit_port: Option<u16>, path: &str) -> Self {
        let default = if scheme == Scheme::Https { 443 } else { 80 };
        let port = explicit_port.unwrap_or(default);
        let bracketed = if host.contains(':') {
            format!("[{host}]")
        } else {
            host.to_owned()
        };
        let authority = if port == default {
            bracketed
        } else {
            format!("{bracketed}:{port}")
        };
        Self {
            scheme,
            host: host.to_owned(),
            port,
            path: path.to_owned(),
            authority,
        }
    }
}

#[derive(Debug)]
struct BudgetIo(BudgetExceeded);
impl fmt::Display for BudgetIo {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}", self.0)
    }
}
impl StdError for BudgetIo {}

/// Socket wrapper applying the remaining request budget to each I/O wait.
struct DeadlineIo<S> {
    inner: S,
    budget: WorkBudget,
    inactivity: Duration,
    read_timer: Option<Pin<Box<Sleep>>>,
    write_timer: Option<Pin<Box<Sleep>>>,
}

impl<S> DeadlineIo<S> {
    fn new(inner: S, budget: WorkBudget, inactivity: Duration) -> Self {
        Self {
            inner,
            budget,
            inactivity,
            read_timer: None,
            write_timer: None,
        }
    }
    fn before_io(budget: &WorkBudget) -> io::Result<()> {
        budget
            .ensure_active()
            .map_err(|e| io::Error::other(BudgetIo(e)))
    }
    fn poll_timer(
        timer: &mut Option<Pin<Box<Sleep>>>,
        budget: &WorkBudget,
        inactivity: Duration,
        cx: &mut Context<'_>,
    ) -> io::Result<()> {
        let sleep = timer.get_or_insert_with(|| {
            Box::pin(tokio::time::sleep(inactivity.min(budget.remaining())))
        });
        if sleep.as_mut().poll(cx).is_ready() {
            *timer = None;
            Self::before_io(budget)?;
            return Err(io::ErrorKind::TimedOut.into());
        }
        Ok(())
    }
}

impl<S: AsyncRead + Unpin> AsyncRead for DeadlineIo<S> {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let this = self.get_mut();
        if this.read_timer.is_none() {
            Self::before_io(&this.budget)?;
        }
        match Pin::new(&mut this.inner).poll_read(cx, buf) {
            Poll::Ready(result) => {
                this.read_timer = None;
                Poll::Ready(result)
            }
            Poll::Pending => {
                Self::poll_timer(&mut this.read_timer, &this.budget, this.inactivity, cx)?;
                Poll::Pending
            }
        }
    }
}

impl<S: AsyncWrite + Unpin> AsyncWrite for DeadlineIo<S> {
    fn poll_write(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        data: &[u8],
    ) -> Poll<io::Result<usize>> {
        let this = self.get_mut();
        if this.write_timer.is_none() {
            Self::before_io(&this.budget)?;
        }
        match Pin::new(&mut this.inner).poll_write(cx, data) {
            Poll::Ready(result) => {
                this.write_timer = None;
                Poll::Ready(result)
            }
            Poll::Pending => {
                Self::poll_timer(&mut this.write_timer, &this.budget, this.inactivity, cx)?;
                Poll::Pending
            }
        }
    }
    fn poll_flush(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.get_mut().inner).poll_flush(cx)
    }
    fn poll_shutdown(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.get_mut().inner).poll_shutdown(cx)
    }
}

trait Stream: AsyncRead + AsyncWrite + Unpin + Send {}
impl<T: AsyncRead + AsyncWrite + Unpin + Send> Stream for T {}

/// Walk an error chain, including payloads wrapped in `io::Error` (whose
/// `source()` skips the wrapped error itself).
fn any_in(
    error: &(dyn StdError + 'static),
    predicate: &mut dyn FnMut(&(dyn StdError + 'static)) -> bool,
) -> bool {
    let mut current = Some(error);
    while let Some(e) = current {
        if predicate(e) {
            return true;
        }
        if let Some(inner) = e.downcast_ref::<io::Error>().and_then(io::Error::get_ref)
            && any_in(inner, predicate)
        {
            return true;
        }
        current = e.source();
    }
    false
}

fn budget_in(error: &(dyn StdError + 'static)) -> Option<BudgetExceeded> {
    let mut found = None;
    any_in(error, &mut |e| {
        found = e.downcast_ref::<BudgetIo>().map(|b| b.0.clone());
        found.is_some()
    });
    found
}
fn tls_in(error: &(dyn StdError + 'static)) -> bool {
    any_in(error, &mut |e| e.is::<rustls::Error>())
}
fn timeout_in(error: &(dyn StdError + 'static)) -> bool {
    any_in(error, &mut |e| {
        e.downcast_ref::<io::Error>()
            .is_some_and(|io| io.kind() == io::ErrorKind::TimedOut)
    })
}

/// Pre-response failures are connection-class unless the budget or TLS says otherwise.
fn classify(error: &(dyn StdError + 'static), budget: &WorkBudget, body: bool) -> TransportError {
    if let Some(exceeded) = budget_in(error) {
        return TransportError::Budget(exceeded);
    }
    if let Err(exceeded) = budget.ensure_active() {
        return TransportError::Budget(exceeded);
    }
    if tls_in(error) {
        return TransportError::Tls;
    }
    if !body {
        return TransportError::Connect;
    }
    if timeout_in(error) {
        TransportError::ReadTimeout
    } else {
        TransportError::Protocol
    }
}

/// Provider DNS shares eight reference resolver slots per process.
fn provider_resolver_slots() -> &'static Arc<Semaphore> {
    static SLOTS: OnceLock<Arc<Semaphore>> = OnceLock::new();
    SLOTS.get_or_init(|| Arc::new(Semaphore::new(8)))
}

#[derive(Debug, PartialEq, Eq)]
pub enum ResolveError {
    Budget(BudgetExceeded),
    Failed,
}

/// Bounded getaddrinfo: a slot is held until libc returns, even after the
/// caller's deadline has abandoned the lookup (reference daemon thread).
pub async fn bounded_resolve(
    host: &str,
    port: u16,
    budget: Option<&WorkBudget>,
    slots: &Arc<Semaphore>,
) -> Result<Vec<IpAddr>, ResolveError> {
    let mut wait = DNS_TIMEOUT;
    if let Some(budget) = budget {
        budget.ensure_active().map_err(ResolveError::Budget)?;
        wait = wait.min(budget.remaining());
    }
    let permit = slots
        .clone()
        .try_acquire_owned()
        .map_err(|_| ResolveError::Failed)?;
    let target = (host.to_owned(), port);
    let lookup = tokio::task::spawn_blocking(move || {
        let _permit = permit;
        target
            .to_socket_addrs()
            .map(|addrs| addrs.map(|a| a.ip()).collect::<Vec<_>>())
    });
    let outcome = tokio::time::timeout(wait, lookup).await;
    if let Some(budget) = budget {
        budget.ensure_active().map_err(ResolveError::Budget)?;
    }
    match outcome {
        Ok(Ok(Ok(addresses))) if !addresses.is_empty() => Ok(addresses),
        _ => Err(ResolveError::Failed),
    }
}

fn tls_config() -> Arc<rustls::ClientConfig> {
    static CONFIG: OnceLock<Arc<rustls::ClientConfig>> = OnceLock::new();
    CONFIG
        .get_or_init(|| {
            let roots =
                rustls::RootCertStore::from_iter(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
            Arc::new(tls_config_with(roots))
        })
        .clone()
}

fn tls_config_with(roots: rustls::RootCertStore) -> rustls::ClientConfig {
    // ring keeps the qualified cold source build free of cmake/nasm. It has
    // no post-quantum hybrid key exchange; that difference from an OpenSSL 3.5
    // reference handshake is a recorded TLS qualification gap, not parity.
    #[allow(deprecated)]
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let mut config = rustls::ClientConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .expect("ring supports the default TLS versions")
        .with_root_certificates(roots)
        .with_no_client_auth();
    config.alpn_protocols = vec![b"http/1.1".to_vec()];
    config
}

pub struct UpstreamResponse {
    pub status: u16,
    pub headers: HeaderMap,
    body: Incoming,
    budget: WorkBudget,
    connection: JoinHandle<()>,
}

impl UpstreamResponse {
    /// Next body chunk; `None` at end of body.
    pub async fn chunk(&mut self) -> Result<Option<Bytes>, TransportError> {
        loop {
            match self.body.frame().await {
                None => return Ok(None),
                Some(Ok(frame)) => {
                    if let Ok(data) = frame.into_data()
                        && !data.is_empty()
                    {
                        return Ok(Some(data));
                    }
                }
                Some(Err(error)) => return Err(classify(&error, &self.budget, true)),
            }
        }
    }
    /// Header lookup with repeated values joined as the reference does.
    pub fn header(&self, name: &str) -> Option<String> {
        let mut values = self.headers.get_all(name).iter().peekable();
        values.peek()?;
        let mut joined = Vec::new();
        for (i, value) in values.enumerate() {
            if i > 0 {
                joined.extend_from_slice(b", ");
            }
            joined.extend_from_slice(value.as_bytes());
        }
        // Header bytes are latin-1 in the reference; non-ASCII values never
        // match the numeric grammars that consume them.
        String::from_utf8(joined).ok()
    }
}

impl Drop for UpstreamResponse {
    fn drop(&mut self) {
        self.connection.abort();
    }
}

pub struct PostRequest<'a> {
    pub endpoint: &'a Endpoint,
    pub headers: &'a [(&'static str, String)],
    pub body: Vec<u8>,
    pub timeout: Duration,
    pub budget: &'a WorkBudget,
    /// Vetted addresses for custom endpoints; otherwise resolved here.
    pub pinned: Option<&'a [IpAddr]>,
}

async fn connect_any(
    addresses: &[IpAddr],
    port: u16,
    timeout: Duration,
    budget: &WorkBudget,
) -> Result<TcpStream, TransportError> {
    for address in addresses {
        budget.ensure_active().map_err(TransportError::Budget)?;
        let wait = timeout.min(budget.remaining());
        if let Ok(Ok(stream)) =
            tokio::time::timeout(wait, TcpStream::connect(SocketAddr::new(*address, port))).await
        {
            let _ = stream.set_nodelay(true);
            return Ok(stream);
        }
    }
    budget.ensure_active().map_err(TransportError::Budget)?;
    Err(TransportError::Connect)
}

/// Start one POST; the body is read incrementally by the caller.
pub async fn post(request: PostRequest<'_>) -> Result<UpstreamResponse, TransportError> {
    post_with_tls(request, tls_config()).await
}

async fn post_with_tls(
    request: PostRequest<'_>,
    tls: Arc<rustls::ClientConfig>,
) -> Result<UpstreamResponse, TransportError> {
    let PostRequest {
        endpoint,
        headers,
        body,
        timeout,
        budget,
        pinned,
    } = request;
    budget.ensure_active().map_err(TransportError::Budget)?;
    let resolved;
    let addresses: &[IpAddr] = match pinned {
        Some(pinned) => pinned,
        None => {
            resolved = match endpoint.host.parse::<IpAddr>() {
                Ok(ip) => vec![ip],
                Err(_) => bounded_resolve(
                    &endpoint.host,
                    endpoint.port,
                    Some(budget),
                    provider_resolver_slots(),
                )
                .await
                .map_err(|e| match e {
                    ResolveError::Budget(b) => TransportError::Budget(b),
                    ResolveError::Failed => TransportError::Connect,
                })?,
            };
            &dedupe(&resolved)
        }
    };
    let tcp = connect_any(addresses, endpoint.port, timeout, budget).await?;
    let io = DeadlineIo::new(tcp, budget.clone(), timeout);
    let stream: Box<dyn Stream> = match endpoint.scheme {
        Scheme::Http => Box::new(io),
        Scheme::Https => {
            let name = rustls::pki_types::ServerName::try_from(endpoint.host.clone())
                .map_err(|_| TransportError::Tls)?;
            let tls = TlsConnector::from(tls)
                .connect(name, io)
                .await
                .map_err(|e| classify(&e, budget, false))?;
            Box::new(tls)
        }
    };
    let (mut sender, connection) = hyper::client::conn::http1::handshake(TokioIo::new(stream))
        .await
        .map_err(|e| classify(&e, budget, false))?;
    let connection = tokio::spawn(async move {
        let _ = connection.await;
    });
    let mut builder = Request::post(endpoint.path.as_str())
        .header(HOST, endpoint.authority.as_str())
        .header(
            "User-Agent",
            concat!("book-translator-rust-candidate/", env!("CARGO_PKG_VERSION")),
        )
        .header("Accept", "*/*")
        .header(CONTENT_LENGTH, body.len());
    for (name, value) in headers {
        // Values were checked by the caller; latin-1 is the reference encoding.
        let bytes: Vec<u8> = value.chars().map(|c| c as u32 as u8).collect();
        let value = HeaderValue::from_bytes(&bytes).map_err(|_| TransportError::Connect)?;
        builder = builder.header(HeaderName::from_static(name), value);
    }
    let request = builder
        .body(Full::new(Bytes::from(body)))
        .map_err(|_| TransportError::Connect)?;
    let response = match sender.send_request(request).await {
        Ok(response) => response,
        Err(error) => {
            connection.abort();
            return Err(classify(&error, budget, false));
        }
    };
    let (parts, body) = response.into_parts();
    Ok(UpstreamResponse {
        status: parts.status.as_u16(),
        headers: parts.headers,
        body,
        budget: budget.clone(),
        connection,
    })
}

/// First-seen order, as `dict.fromkeys` in the reference.
pub fn dedupe(addresses: &[IpAddr]) -> Vec<IpAddr> {
    let mut seen = Vec::with_capacity(addresses.len());
    for address in addresses {
        if !seen.contains(address) {
            seen.push(*address);
        }
    }
    seen
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::budget::BudgetLimits;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;

    fn budget(deadline: Duration) -> WorkBudget {
        WorkBudget::new(BudgetLimits {
            max_attempts: 5,
            max_input_bytes: 1 << 20,
            max_output_tokens: 1 << 20,
            deadline,
        })
    }

    async fn serve_once(response: &'static [u8], delay: Duration) -> (u16, JoinHandle<Vec<u8>>) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let task = tokio::spawn(async move {
            let (mut socket, _) = listener.accept().await.unwrap();
            let mut seen = Vec::new();
            let mut buf = [0u8; 4096];
            loop {
                let n = socket.read(&mut buf).await.unwrap();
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
            tokio::time::sleep(delay).await;
            let _ = socket.write_all(response).await;
            let _ = socket.shutdown().await;
            seen
        });
        (port, task)
    }

    async fn read_all(response: &mut UpstreamResponse) -> Result<Vec<u8>, TransportError> {
        let mut out = Vec::new();
        while let Some(chunk) = response.chunk().await? {
            out.extend_from_slice(&chunk);
        }
        Ok(out)
    }

    #[tokio::test]
    async fn posts_exact_body_and_host_without_ambient_proxy_or_redirects() {
        let (port, server) = serve_once(
            b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:9/x\r\nRetry-After: 3\r\nRetry-After: 4\r\nContent-Length: 2\r\n\r\n{}",
            Duration::ZERO,
        )
        .await;
        let endpoint = Endpoint::new(
            Scheme::Http,
            "127.0.0.1",
            Some(port),
            "/v1/chat/completions",
        );
        let budget = budget(Duration::from_secs(5));
        let mut response = post(PostRequest {
            endpoint: &endpoint,
            headers: &[("content-type", "application/json".into())],
            body: b"{\"a\": 1}".to_vec(),
            timeout: Duration::from_secs(5),
            budget: &budget,
            pinned: None,
        })
        .await
        .unwrap();
        assert_eq!(response.status, 302);
        assert_eq!(response.header("retry-after").as_deref(), Some("3, 4"));
        assert_eq!(read_all(&mut response).await.unwrap(), b"{}");
        let request = String::from_utf8(server.await.unwrap()).unwrap();
        assert!(request.starts_with("POST /v1/chat/completions HTTP/1.1\r\n"));
        assert!(
            request
                .to_ascii_lowercase()
                .contains(&format!("host: 127.0.0.1:{port}\r\n"))
        );
        assert!(request.ends_with("\r\n\r\n{\"a\": 1}"));
    }

    #[tokio::test]
    async fn classifies_truncated_bodies_timeouts_and_refused_connections() {
        let (port, _server) = serve_once(
            b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n{\"a\"",
            Duration::ZERO,
        )
        .await;
        let endpoint = Endpoint::new(
            Scheme::Http,
            "127.0.0.1",
            Some(port),
            "/v1/chat/completions",
        );
        let b = budget(Duration::from_secs(5));
        let request = |endpoint, budget, timeout| PostRequest {
            endpoint,
            headers: &[],
            body: Vec::new(),
            timeout,
            budget,
            pinned: None,
        };
        let mut response = post(request(&endpoint, &b, Duration::from_secs(5)))
            .await
            .unwrap();
        assert_eq!(read_all(&mut response).await, Err(TransportError::Protocol));

        let (port, _slow) =
            serve_once(b"HTTP/1.1 200 OK\r\n\r\n", Duration::from_millis(500)).await;
        let endpoint = Endpoint::new(
            Scheme::Http,
            "127.0.0.1",
            Some(port),
            "/v1/chat/completions",
        );
        let result = post(request(&endpoint, &b, Duration::from_millis(100))).await;
        assert!(matches!(result, Err(TransportError::Connect)));

        let (port, _deadline) =
            serve_once(b"HTTP/1.1 200 OK\r\n\r\n", Duration::from_millis(500)).await;
        let endpoint = Endpoint::new(
            Scheme::Http,
            "127.0.0.1",
            Some(port),
            "/v1/chat/completions",
        );
        let short = budget(Duration::from_millis(100));
        let result = post(request(&endpoint, &short, Duration::from_secs(5))).await;
        assert!(matches!(
            result,
            Err(TransportError::Budget(BudgetExceeded("deadline")))
        ));

        let unused = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = unused.local_addr().unwrap().port();
        drop(unused);
        let endpoint = Endpoint::new(
            Scheme::Http,
            "127.0.0.1",
            Some(port),
            "/v1/chat/completions",
        );
        let result = post(request(&endpoint, &b, Duration::from_secs(1))).await;
        assert!(matches!(result, Err(TransportError::Connect)));
    }

    #[tokio::test]
    async fn untrusted_certificates_are_tls_failures() {
        // A plaintext peer on an HTTPS endpoint fails the handshake as TLS.
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let _server = tokio::spawn(async move {
            let (mut socket, _) = listener.accept().await.unwrap();
            let _ = socket.write_all(b"HTTP/1.1 200 OK\r\n\r\n").await;
            tokio::time::sleep(Duration::from_secs(1)).await;
        });
        let endpoint = Endpoint::new(
            Scheme::Https,
            "localhost",
            Some(port),
            "/v1/chat/completions",
        );
        let b = budget(Duration::from_secs(5));
        let result = post(PostRequest {
            endpoint: &endpoint,
            headers: &[],
            body: Vec::new(),
            timeout: Duration::from_secs(2),
            budget: &b,
            pinned: Some(&["127.0.0.1".parse().unwrap()]),
        })
        .await;
        assert!(
            matches!(result, Err(TransportError::Tls)),
            "{:?}",
            result.err()
        );
    }

    #[test]
    fn host_header_matches_reference_rendering() {
        assert_eq!(
            Endpoint::new(Scheme::Https, "api.openai.com", None, "/v1").authority,
            "api.openai.com"
        );
        assert_eq!(
            Endpoint::new(Scheme::Http, "::1", Some(8080), "/v1").authority,
            "[::1]:8080"
        );
        assert_eq!(
            Endpoint::new(Scheme::Http, "h", Some(80), "/v1").authority,
            "h"
        );
        assert_eq!(
            dedupe(&["1.1.1.1".parse().unwrap(), "1.1.1.1".parse().unwrap()]).len(),
            1
        );
    }
}
