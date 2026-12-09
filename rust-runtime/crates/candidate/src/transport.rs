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
    HeaderMap, Method, Request,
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
    /// The URL host cannot be prepared by the reference HTTP stack
    /// (`requests.exceptions.InvalidURL` from urllib3's host parsing).
    InvalidUrl,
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
    /// libc resolution failed (also the reference's IDNA encoding failure).
    Failed,
    /// The lookup outlived the bounded wait (`upstream DNS timed out`).
    TimedOut,
    /// No resolver slot was free (`upstream DNS capacity exhausted`).
    Capacity,
}

/// Bounded getaddrinfo: a slot is held until libc returns, even after the
/// caller's deadline has abandoned the lookup (reference daemon thread).
/// The host is encoded exactly as CPython's `socket.getaddrinfo` encodes it
/// (the stdlib `idna` codec, IDNA 2003) before libc sees it; a host the
/// codec rejects fails as `Failed`, like the reference's `ResolutionError`.
pub async fn bounded_resolve(
    host: &str,
    port: u16,
    budget: Option<&WorkBudget>,
    slots: &Arc<Semaphore>,
) -> Result<Vec<IpAddr>, ResolveError> {
    let target = (host.to_owned(), port);
    bounded_lookup(budget, slots, move || {
        // Encoding happens under the slot, as in the reference resolver thread.
        let encoded = idna2003_encode(&target.0)
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "idna encoding failed"))?;
        (encoded, target.1)
            .to_socket_addrs()
            .map(|addrs| addrs.map(|a| a.ip()).collect::<Vec<_>>())
    })
    .await
}

/// The slot/deadline discipline of `bounded_resolve` around any blocking
/// lookup (separate so tests can supply a lookup that hangs).
pub(crate) async fn bounded_lookup<F>(
    budget: Option<&WorkBudget>,
    slots: &Arc<Semaphore>,
    resolve: F,
) -> Result<Vec<IpAddr>, ResolveError>
where
    F: FnOnce() -> io::Result<Vec<IpAddr>> + Send + 'static,
{
    let mut wait = DNS_TIMEOUT;
    if let Some(budget) = budget {
        budget.ensure_active().map_err(ResolveError::Budget)?;
        wait = wait.min(budget.remaining());
    }
    let permit = slots
        .clone()
        .try_acquire_owned()
        .map_err(|_| ResolveError::Capacity)?;
    let lookup = tokio::task::spawn_blocking(move || {
        let _permit = permit;
        resolve()
    });
    let outcome = tokio::time::timeout(wait, lookup).await;
    if let Some(budget) = budget {
        budget.ensure_active().map_err(ResolveError::Budget)?;
    }
    match outcome {
        Ok(Ok(Ok(addresses))) if !addresses.is_empty() => Ok(addresses),
        Err(_) => Err(ResolveError::TimedOut),
        _ => Err(ResolveError::Failed),
    }
}

pub(crate) fn tls_config() -> Arc<rustls::ClientConfig> {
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
    let defaults = [
        (
            "user-agent",
            concat!("book-translator-rust-candidate/", env!("CARGO_PKG_VERSION")).to_owned(),
        ),
        ("accept", "*/*".to_owned()),
    ];
    exchange(
        Exchange {
            method: Method::POST,
            endpoint,
            leading: &defaults,
            headers,
            body: Some(body),
            timeout,
            budget,
            pinned,
            resolver: provider_resolver_slots(),
        },
        tls,
    )
    .await
}

/// One authority GET (reader/CWA identity probe): exactly the caller's
/// headers, no body and no implicit User-Agent, on the separate eight-slot
/// authority resolver pool of the reference.
pub struct GetRequest<'a> {
    pub endpoint: &'a Endpoint,
    /// Lowercase names; latin-1 text values, already validated by the caller.
    pub headers: &'a [(&'static str, String)],
    pub timeout: Duration,
    pub budget: &'a WorkBudget,
}

pub async fn get(request: GetRequest<'_>) -> Result<UpstreamResponse, TransportError> {
    get_with_tls(request, tls_config()).await
}

pub(crate) async fn get_with_tls(
    request: GetRequest<'_>,
    tls: Arc<rustls::ClientConfig>,
) -> Result<UpstreamResponse, TransportError> {
    exchange(
        Exchange {
            method: Method::GET,
            endpoint: request.endpoint,
            leading: &[],
            headers: request.headers,
            body: None,
            timeout: request.timeout,
            budget: request.budget,
            pinned: None,
            resolver: authority_resolver_slots(),
        },
        tls,
    )
    .await
}

fn authority_resolver_slots() -> &'static Arc<Semaphore> {
    static SLOTS: OnceLock<Arc<Semaphore>> = OnceLock::new();
    SLOTS.get_or_init(|| Arc::new(Semaphore::new(8)))
}

struct Exchange<'a> {
    method: Method,
    endpoint: &'a Endpoint,
    /// Written before Content-Length, preserving the provider request order.
    leading: &'a [(&'static str, String)],
    headers: &'a [(&'static str, String)],
    body: Option<Vec<u8>>,
    timeout: Duration,
    budget: &'a WorkBudget,
    pinned: Option<&'a [IpAddr]>,
    resolver: &'a Arc<Semaphore>,
}

async fn exchange(
    request: Exchange<'_>,
    tls: Arc<rustls::ClientConfig>,
) -> Result<UpstreamResponse, TransportError> {
    let Exchange {
        method,
        endpoint,
        leading,
        headers,
        body,
        timeout,
        budget,
        pinned,
        resolver,
    } = request;
    budget.ensure_active().map_err(TransportError::Budget)?;
    // The reference prepares the URL (urllib3 `_normalize_host`, the `idna`
    // package per label) before any DNS or connect step; the resulting pool
    // host drives resolution, TLS and the Host header.
    let wire_host = wire_host_encode(&endpoint.host).ok_or(TransportError::InvalidUrl)?;
    if pinned.is_some() {
        // `deadline_http` pinned path: the pool host must casefold-match the
        // urlsplit hostname the addresses were vetted for. Any host the
        // IDNA2008 wire encoding rewrites (punycode, `%25` unquoting) fails
        // here with a connection error, exactly as in the reference.
        if crate::persistence::casefold(&wire_host) != crate::persistence::casefold(&endpoint.host)
        {
            return Err(TransportError::Connect);
        }
        if wire_host.contains('%') {
            // Scoped literal: the reference re-resolves the scoped address
            // string when connecting (`create_connection`), so an unknown
            // zone fails here; the candidate's unscoped `IpAddr` drops the
            // scope for the connect itself.
            bounded_resolve(&wire_host, endpoint.port, Some(budget), resolver)
                .await
                .map_err(|e| match e {
                    ResolveError::Budget(b) => TransportError::Budget(b),
                    _ => TransportError::Connect,
                })?;
        }
    }
    let resolved;
    let addresses: &[IpAddr] = match pinned {
        Some(pinned) => pinned,
        None => {
            resolved = match wire_host.parse::<IpAddr>() {
                Ok(ip) => vec![ip],
                Err(_) => bounded_resolve(&wire_host, endpoint.port, Some(budget), resolver)
                    .await
                    .map_err(|e| match e {
                        ResolveError::Budget(b) => TransportError::Budget(b),
                        _ => TransportError::Connect,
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
            // Certificate/SNI name is the pool host without trailing dots
            // (`HTTPConnection.host` strips them in the reference).
            let name =
                rustls::pki_types::ServerName::try_from(wire_host.trim_end_matches('.').to_owned())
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
    let mut builder = Request::builder()
        .method(method)
        .uri(endpoint.path.as_str())
        .header(HOST, wire_authority(&wire_host, endpoint).as_str());
    for (name, value) in leading {
        builder = builder.header(HeaderName::from_static(name), value.as_str());
    }
    if let Some(body) = &body {
        builder = builder.header(CONTENT_LENGTH, body.len());
    }
    for (name, value) in headers {
        // Values were checked by the caller; latin-1 is the reference encoding.
        let bytes: Vec<u8> = value.chars().map(|c| c as u32 as u8).collect();
        let value = HeaderValue::from_bytes(&bytes).map_err(|_| TransportError::Connect)?;
        builder = builder.header(HeaderName::from_static(name), value);
    }
    let request = builder
        .body(Full::new(Bytes::from(body.unwrap_or_default())))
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

/// Host header value for the wire host: pool host without trailing dots,
/// bracketed when it contains a colon, `:port` only for a non-default port
/// (`http.client` rendering in the reference).
fn wire_authority(wire_host: &str, endpoint: &Endpoint) -> String {
    let host = wire_host.trim_end_matches('.');
    let bracketed = if host.contains(':') {
        format!("[{host}]")
    } else {
        host.to_owned()
    };
    let default = if endpoint.scheme == Scheme::Https {
        443
    } else {
        80
    };
    if endpoint.port == default {
        bracketed
    } else {
        format!("{bracketed}:{}", endpoint.port)
    }
}

// ---------------------------------------------------------------------------
// IDNA encoders. The reference uses two different algorithms:
//  * vetting resolution goes through CPython `socket.getaddrinfo`, which
//    encodes the host with the stdlib `idna` codec (IDNA 2003 nameprep):
//    `faß` queries `fass`, `ς` queries `xn--4xa` (nameprep folds it to
//    `σ`), fullwidth folds to ASCII, ZWJ/ZWNJ are mapped to nothing.
//  * the wire host (urllib3 `_normalize_host` -> `idna` package, strict
//    IDNA2008 per label on the lowercased label) keeps `ß` as `xn--fa-hia`
//    and `ς` as `xn--3xa`, and rejects fullwidth, `☃`, ligatures and
//    non-NFC labels. ASCII labels bypass the package entirely.
// Both are mirrored here; `None` means the reference encoder raises.
// Unicode-version note: nameprep's NFKC and the wire NFC check run on the
// ICU normalizer data in Cargo.lock (Unicode 16) rather than Python's
// Unicode 3.2/14 tables. Decomposition and composition mappings are stable
// for codepoints assigned in the older versions, so results differ only
// for codepoints assigned after them.
#[rustfmt::skip]
static SP_B1: &[(u32, u32)] = &[
    (0xAD,0xAD), (0x34F,0x34F), (0x1806,0x1806), (0x180B,0x180D), (0x200B,0x200D),
    (0x2060,0x2060), (0xFE00,0xFE0F), (0xFEFF,0xFEFF),
];
#[rustfmt::skip]
static SP_PROHIBITED: &[(u32, u32)] = &[
    (0x80,0xA0), (0x340,0x341), (0x6DD,0x6DD), (0x70F,0x70F), (0x1680,0x1680), (0x180E,0x180E),
    (0x2000,0x200F), (0x2028,0x202F), (0x205F,0x2063), (0x206A,0x206F), (0x2FF0,0x2FFB),
    (0x3000,0x3000), (0xE000,0xF8FF), (0xFDD0,0xFDEF), (0xFEFF,0xFEFF), (0xFFF9,0xFFFF),
    (0x1D173,0x1D17A), (0x1FFFE,0x1FFFF), (0x2FFFE,0x2FFFF), (0x3FFFE,0x3FFFF),
    (0x4FFFE,0x4FFFF), (0x5FFFE,0x5FFFF), (0x6FFFE,0x6FFFF), (0x7FFFE,0x7FFFF),
    (0x8FFFE,0x8FFFF), (0x9FFFE,0x9FFFF), (0xAFFFE,0xAFFFF), (0xBFFFE,0xBFFFF),
    (0xCFFFE,0xCFFFF), (0xDFFFE,0xDFFFF), (0xE0001,0xE0001), (0xE0020,0xE007F),
    (0xEFFFE,0x10FFFF),
];
#[rustfmt::skip]
static SP_D1: &[(u32, u32)] = &[
    (0x5BE,0x5BE), (0x5C0,0x5C0), (0x5C3,0x5C3), (0x5D0,0x5EA), (0x5F0,0x5F4), (0x61B,0x61B),
    (0x61F,0x61F), (0x621,0x63A), (0x640,0x64A), (0x66D,0x66F), (0x671,0x6D5), (0x6DD,0x6DD),
    (0x6E5,0x6E6), (0x6FA,0x6FE), (0x700,0x70D), (0x710,0x710), (0x712,0x72C), (0x780,0x7A5),
    (0x7B1,0x7B1), (0x200F,0x200F), (0xFB1D,0xFB1D), (0xFB1F,0xFB28), (0xFB2A,0xFB36),
    (0xFB38,0xFB3C), (0xFB3E,0xFB3E), (0xFB40,0xFB41), (0xFB43,0xFB44), (0xFB46,0xFBB1),
    (0xFBD3,0xFD3D), (0xFD50,0xFD8F), (0xFD92,0xFDC7), (0xFDF0,0xFDFC), (0xFE70,0xFE74),
    (0xFE76,0xFEFC),
];
#[rustfmt::skip]
static SP_D2: &[(u32, u32)] = &[
    (0x41,0x5A), (0x61,0x7A), (0xAA,0xAA), (0xB5,0xB5), (0xBA,0xBA), (0xC0,0xD6), (0xD8,0xF6),
    (0xF8,0x220), (0x222,0x233), (0x250,0x2AD), (0x2B0,0x2B8), (0x2BB,0x2C1), (0x2D0,0x2D1),
    (0x2E0,0x2E4), (0x2EE,0x2EE), (0x37A,0x37A), (0x386,0x386), (0x388,0x38A), (0x38C,0x38C),
    (0x38E,0x3A1), (0x3A3,0x3CE), (0x3D0,0x3F5), (0x400,0x482), (0x48A,0x4CE), (0x4D0,0x4F5),
    (0x4F8,0x4F9), (0x500,0x50F), (0x531,0x556), (0x559,0x55F), (0x561,0x587), (0x589,0x589),
    (0x903,0x903), (0x905,0x939), (0x93D,0x940), (0x949,0x94C), (0x950,0x950), (0x958,0x961),
    (0x964,0x970), (0x982,0x983), (0x985,0x98C), (0x98F,0x990), (0x993,0x9A8), (0x9AA,0x9B0),
    (0x9B2,0x9B2), (0x9B6,0x9B9), (0x9BE,0x9C0), (0x9C7,0x9C8), (0x9CB,0x9CC), (0x9D7,0x9D7),
    (0x9DC,0x9DD), (0x9DF,0x9E1), (0x9E6,0x9F1), (0x9F4,0x9FA), (0xA05,0xA0A), (0xA0F,0xA10),
    (0xA13,0xA28), (0xA2A,0xA30), (0xA32,0xA33), (0xA35,0xA36), (0xA38,0xA39), (0xA3E,0xA40),
    (0xA59,0xA5C), (0xA5E,0xA5E), (0xA66,0xA6F), (0xA72,0xA74), (0xA83,0xA83), (0xA85,0xA8B),
    (0xA8D,0xA8D), (0xA8F,0xA91), (0xA93,0xAA8), (0xAAA,0xAB0), (0xAB2,0xAB3), (0xAB5,0xAB9),
    (0xABD,0xAC0), (0xAC9,0xAC9), (0xACB,0xACC), (0xAD0,0xAD0), (0xAE0,0xAE0), (0xAE6,0xAEF),
    (0xB02,0xB03), (0xB05,0xB0C), (0xB0F,0xB10), (0xB13,0xB28), (0xB2A,0xB30), (0xB32,0xB33),
    (0xB36,0xB39), (0xB3D,0xB3E), (0xB40,0xB40), (0xB47,0xB48), (0xB4B,0xB4C), (0xB57,0xB57),
    (0xB5C,0xB5D), (0xB5F,0xB61), (0xB66,0xB70), (0xB83,0xB83), (0xB85,0xB8A), (0xB8E,0xB90),
    (0xB92,0xB95), (0xB99,0xB9A), (0xB9C,0xB9C), (0xB9E,0xB9F), (0xBA3,0xBA4), (0xBA8,0xBAA),
    (0xBAE,0xBB5), (0xBB7,0xBB9), (0xBBE,0xBBF), (0xBC1,0xBC2), (0xBC6,0xBC8), (0xBCA,0xBCC),
    (0xBD7,0xBD7), (0xBE7,0xBF2), (0xC01,0xC03), (0xC05,0xC0C), (0xC0E,0xC10), (0xC12,0xC28),
    (0xC2A,0xC33), (0xC35,0xC39), (0xC41,0xC44), (0xC60,0xC61), (0xC66,0xC6F), (0xC82,0xC83),
    (0xC85,0xC8C), (0xC8E,0xC90), (0xC92,0xCA8), (0xCAA,0xCB3), (0xCB5,0xCB9), (0xCBE,0xCBE),
    (0xCC0,0xCC4), (0xCC7,0xCC8), (0xCCA,0xCCB), (0xCD5,0xCD6), (0xCDE,0xCDE), (0xCE0,0xCE1),
    (0xCE6,0xCEF), (0xD02,0xD03), (0xD05,0xD0C), (0xD0E,0xD10), (0xD12,0xD28), (0xD2A,0xD39),
    (0xD3E,0xD40), (0xD46,0xD48), (0xD4A,0xD4C), (0xD57,0xD57), (0xD60,0xD61), (0xD66,0xD6F),
    (0xD82,0xD83), (0xD85,0xD96), (0xD9A,0xDB1), (0xDB3,0xDBB), (0xDBD,0xDBD), (0xDC0,0xDC6),
    (0xDCF,0xDD1), (0xDD8,0xDDF), (0xDF2,0xDF4), (0xE01,0xE30), (0xE32,0xE33), (0xE40,0xE46),
    (0xE4F,0xE5B), (0xE81,0xE82), (0xE84,0xE84), (0xE87,0xE88), (0xE8A,0xE8A), (0xE8D,0xE8D),
    (0xE94,0xE97), (0xE99,0xE9F), (0xEA1,0xEA3), (0xEA5,0xEA5), (0xEA7,0xEA7), (0xEAA,0xEAB),
    (0xEAD,0xEB0), (0xEB2,0xEB3), (0xEBD,0xEBD), (0xEC0,0xEC4), (0xEC6,0xEC6), (0xED0,0xED9),
    (0xEDC,0xEDD), (0xF00,0xF17), (0xF1A,0xF34), (0xF36,0xF36), (0xF38,0xF38), (0xF3E,0xF47),
    (0xF49,0xF6A), (0xF7F,0xF7F), (0xF85,0xF85), (0xF88,0xF8B), (0xFBE,0xFC5), (0xFC7,0xFCC),
    (0xFCF,0xFCF), (0x1000,0x1021), (0x1023,0x1027), (0x1029,0x102A), (0x102C,0x102C),
    (0x1031,0x1031), (0x1038,0x1038), (0x1040,0x1057), (0x10A0,0x10C5), (0x10D0,0x10F8),
    (0x10FB,0x10FB), (0x1100,0x1159), (0x115F,0x11A2), (0x11A8,0x11F9), (0x1200,0x1206),
    (0x1208,0x1246), (0x1248,0x1248), (0x124A,0x124D), (0x1250,0x1256), (0x1258,0x1258),
    (0x125A,0x125D), (0x1260,0x1286), (0x1288,0x1288), (0x128A,0x128D), (0x1290,0x12AE),
    (0x12B0,0x12B0), (0x12B2,0x12B5), (0x12B8,0x12BE), (0x12C0,0x12C0), (0x12C2,0x12C5),
    (0x12C8,0x12CE), (0x12D0,0x12D6), (0x12D8,0x12EE), (0x12F0,0x130E), (0x1310,0x1310),
    (0x1312,0x1315), (0x1318,0x131E), (0x1320,0x1346), (0x1348,0x135A), (0x1361,0x137C),
    (0x13A0,0x13F4), (0x1401,0x1676), (0x1681,0x169A), (0x16A0,0x16F0), (0x1700,0x170C),
    (0x170E,0x1711), (0x1720,0x1731), (0x1735,0x1736), (0x1740,0x1751), (0x1760,0x176C),
    (0x176E,0x1770), (0x1780,0x17B6), (0x17BE,0x17C5), (0x17C7,0x17C8), (0x17D4,0x17DA),
    (0x17DC,0x17DC), (0x17E0,0x17E9), (0x1810,0x1819), (0x1820,0x1877), (0x1880,0x18A8),
    (0x1E00,0x1E9B), (0x1EA0,0x1EF9), (0x1F00,0x1F15), (0x1F18,0x1F1D), (0x1F20,0x1F45),
    (0x1F48,0x1F4D), (0x1F50,0x1F57), (0x1F59,0x1F59), (0x1F5B,0x1F5B), (0x1F5D,0x1F5D),
    (0x1F5F,0x1F7D), (0x1F80,0x1FB4), (0x1FB6,0x1FBC), (0x1FBE,0x1FBE), (0x1FC2,0x1FC4),
    (0x1FC6,0x1FCC), (0x1FD0,0x1FD3), (0x1FD6,0x1FDB), (0x1FE0,0x1FEC), (0x1FF2,0x1FF4),
    (0x1FF6,0x1FFC), (0x200E,0x200E), (0x2071,0x2071), (0x207F,0x207F), (0x2102,0x2102),
    (0x2107,0x2107), (0x210A,0x2113), (0x2115,0x2115), (0x2119,0x211D), (0x2124,0x2124),
    (0x2126,0x2126), (0x2128,0x2128), (0x212A,0x212D), (0x212F,0x2131), (0x2133,0x2139),
    (0x213D,0x213F), (0x2145,0x2149), (0x2160,0x2183), (0x2336,0x237A), (0x2395,0x2395),
    (0x249C,0x24E9), (0x3005,0x3007), (0x3021,0x3029), (0x3031,0x3035), (0x3038,0x303C),
    (0x3041,0x3096), (0x309D,0x309F), (0x30A1,0x30FA), (0x30FC,0x30FF), (0x3105,0x312C),
    (0x3131,0x318E), (0x3190,0x31B7), (0x31F0,0x321C), (0x3220,0x3243), (0x3260,0x327B),
    (0x327F,0x32B0), (0x32C0,0x32CB), (0x32D0,0x32FE), (0x3300,0x3376), (0x337B,0x33DD),
    (0x33E0,0x33FE), (0x3400,0x4DB5), (0x4E00,0x9FA5), (0xA000,0xA48C), (0xAC00,0xD7A3),
    (0xE000,0xFA2D), (0xFA30,0xFA6A), (0xFB00,0xFB06), (0xFB13,0xFB17), (0xFF21,0xFF3A),
    (0xFF41,0xFF5A), (0xFF66,0xFFBE), (0xFFC2,0xFFC7), (0xFFCA,0xFFCF), (0xFFD2,0xFFD7),
    (0xFFDA,0xFFDC), (0x10300,0x1031E), (0x10320,0x10323), (0x10330,0x1034A), (0x10400,0x10425),
    (0x10428,0x1044D), (0x1D000,0x1D0F5), (0x1D100,0x1D126), (0x1D12A,0x1D166),
    (0x1D16A,0x1D172), (0x1D183,0x1D184), (0x1D18C,0x1D1A9), (0x1D1AE,0x1D1DD),
    (0x1D400,0x1D454), (0x1D456,0x1D49C), (0x1D49E,0x1D49F), (0x1D4A2,0x1D4A2),
    (0x1D4A5,0x1D4A6), (0x1D4A9,0x1D4AC), (0x1D4AE,0x1D4B9), (0x1D4BB,0x1D4BB),
    (0x1D4BD,0x1D4C0), (0x1D4C2,0x1D4C3), (0x1D4C5,0x1D505), (0x1D507,0x1D50A),
    (0x1D50D,0x1D514), (0x1D516,0x1D51C), (0x1D51E,0x1D539), (0x1D53B,0x1D53E),
    (0x1D540,0x1D544), (0x1D546,0x1D546), (0x1D54A,0x1D550), (0x1D552,0x1D6A3),
    (0x1D6A8,0x1D7C9), (0x20000,0x2A6D6), (0x2F800,0x2FA1D), (0xF0000,0xFFFFD),
    (0x100000,0x10FFFD),
];
#[rustfmt::skip]
static SP_B2_OVERRIDES: &[(u32, &str)] = &[
    (0x37A," \u{3b9}"), (0x3D2,"\u{3c5}"), (0x3D3,"\u{3cd}"), (0x3D4,"\u{3cb}"),
    (0x3F2,"\u{3c3}"), (0x3F9,"\u{3c3}"), (0x13A0,"\u{ab70}"), (0x13A1,"\u{ab71}"),
    (0x13A2,"\u{ab72}"), (0x13A3,"\u{ab73}"), (0x13A4,"\u{ab74}"), (0x13A5,"\u{ab75}"),
    (0x13A6,"\u{ab76}"), (0x13A7,"\u{ab77}"), (0x13A8,"\u{ab78}"), (0x13A9,"\u{ab79}"),
    (0x13AA,"\u{ab7a}"), (0x13AB,"\u{ab7b}"), (0x13AC,"\u{ab7c}"), (0x13AD,"\u{ab7d}"),
    (0x13AE,"\u{ab7e}"), (0x13AF,"\u{ab7f}"), (0x13B0,"\u{ab80}"), (0x13B1,"\u{ab81}"),
    (0x13B2,"\u{ab82}"), (0x13B3,"\u{ab83}"), (0x13B4,"\u{ab84}"), (0x13B5,"\u{ab85}"),
    (0x13B6,"\u{ab86}"), (0x13B7,"\u{ab87}"), (0x13B8,"\u{ab88}"), (0x13B9,"\u{ab89}"),
    (0x13BA,"\u{ab8a}"), (0x13BB,"\u{ab8b}"), (0x13BC,"\u{ab8c}"), (0x13BD,"\u{ab8d}"),
    (0x13BE,"\u{ab8e}"), (0x13BF,"\u{ab8f}"), (0x13C0,"\u{ab90}"), (0x13C1,"\u{ab91}"),
    (0x13C2,"\u{ab92}"), (0x13C3,"\u{ab93}"), (0x13C4,"\u{ab94}"), (0x13C5,"\u{ab95}"),
    (0x13C6,"\u{ab96}"), (0x13C7,"\u{ab97}"), (0x13C8,"\u{ab98}"), (0x13C9,"\u{ab99}"),
    (0x13CA,"\u{ab9a}"), (0x13CB,"\u{ab9b}"), (0x13CC,"\u{ab9c}"), (0x13CD,"\u{ab9d}"),
    (0x13CE,"\u{ab9e}"), (0x13CF,"\u{ab9f}"), (0x13D0,"\u{aba0}"), (0x13D1,"\u{aba1}"),
    (0x13D2,"\u{aba2}"), (0x13D3,"\u{aba3}"), (0x13D4,"\u{aba4}"), (0x13D5,"\u{aba5}"),
    (0x13D6,"\u{aba6}"), (0x13D7,"\u{aba7}"), (0x13D8,"\u{aba8}"), (0x13D9,"\u{aba9}"),
    (0x13DA,"\u{abaa}"), (0x13DB,"\u{abab}"), (0x13DC,"\u{abac}"), (0x13DD,"\u{abad}"),
    (0x13DE,"\u{abae}"), (0x13DF,"\u{abaf}"), (0x13E0,"\u{abb0}"), (0x13E1,"\u{abb1}"),
    (0x13E2,"\u{abb2}"), (0x13E3,"\u{abb3}"), (0x13E4,"\u{abb4}"), (0x13E5,"\u{abb5}"),
    (0x13E6,"\u{abb6}"), (0x13E7,"\u{abb7}"), (0x13E8,"\u{abb8}"), (0x13E9,"\u{abb9}"),
    (0x13EA,"\u{abba}"), (0x13EB,"\u{abbb}"), (0x13EC,"\u{abbc}"), (0x13ED,"\u{abbd}"),
    (0x13EE,"\u{abbe}"), (0x13EF,"\u{abbf}"), (0x13F0,"\u{13f8}"), (0x13F1,"\u{13f9}"),
    (0x13F2,"\u{13fa}"), (0x13F3,"\u{13fb}"), (0x13F4,"\u{13fc}"), (0x13F5,"\u{13fd}"),
    (0x13F8,"\u{13f8}"), (0x13F9,"\u{13f9}"), (0x13FA,"\u{13fa}"), (0x13FB,"\u{13fb}"),
    (0x13FC,"\u{13fc}"), (0x13FD,"\u{13fd}"), (0x1C80,"\u{1c80}"), (0x1C81,"\u{1c81}"),
    (0x1C82,"\u{1c82}"), (0x1C83,"\u{1c83}"), (0x1C84,"\u{1c84}"), (0x1C85,"\u{1c85}"),
    (0x1C86,"\u{1c86}"), (0x1C87,"\u{1c87}"), (0x1C88,"\u{1c88}"), (0x20A8,"rs"), (0x2102,"c"),
    (0x2103,"\u{b0}c"), (0x2107,"\u{25b}"), (0x2109,"\u{b0}f"), (0x210B,"h"), (0x210C,"h"),
    (0x210D,"h"), (0x2110,"i"), (0x2111,"i"), (0x2112,"l"), (0x2115,"n"), (0x2116,"no"),
    (0x2119,"p"), (0x211A,"q"), (0x211B,"r"), (0x211C,"r"), (0x211D,"r"), (0x2120,"sm"),
    (0x2121,"tel"), (0x2122,"tm"), (0x2124,"z"), (0x2128,"z"), (0x212C,"b"), (0x212D,"c"),
    (0x2130,"e"), (0x2131,"f"), (0x2133,"m"), (0x213E,"\u{3b3}"), (0x213F,"\u{3c0}"),
    (0x2145,"d"), (0x3371,"hpa"), (0x3373,"au"), (0x3375,"ov"), (0x3380,"pa"), (0x3381,"na"),
    (0x3382,"\u{3bc}a"), (0x3383,"ma"), (0x3384,"ka"), (0x3385,"kb"), (0x3386,"mb"),
    (0x3387,"gb"), (0x338A,"pf"), (0x338B,"nf"), (0x338C,"\u{3bc}f"), (0x3390,"hz"),
    (0x3391,"khz"), (0x3392,"mhz"), (0x3393,"ghz"), (0x3394,"thz"), (0x33A9,"pa"),
    (0x33AA,"kpa"), (0x33AB,"mpa"), (0x33AC,"gpa"), (0x33B4,"pv"), (0x33B5,"nv"),
    (0x33B6,"\u{3bc}v"), (0x33B7,"mv"), (0x33B8,"kv"), (0x33B9,"mv"), (0x33BA,"pw"),
    (0x33BB,"nw"), (0x33BC,"\u{3bc}w"), (0x33BD,"mw"), (0x33BE,"kw"), (0x33BF,"mw"),
    (0x33C0,"k\u{3c9}"), (0x33C1,"m\u{3c9}"), (0x33C3,"bq"), (0x33C6,"c\u{2215}kg"),
    (0x33C7,"co."), (0x33C8,"db"), (0x33C9,"gy"), (0x33CB,"hp"), (0x33CD,"kk"), (0x33CE,"km"),
    (0x33D7,"ph"), (0x33D9,"ppm"), (0x33DA,"pr"), (0x33DC,"sv"), (0x33DD,"wb"),
    (0xAB70,"\u{ab70}"), (0xAB71,"\u{ab71}"), (0xAB72,"\u{ab72}"), (0xAB73,"\u{ab73}"),
    (0xAB74,"\u{ab74}"), (0xAB75,"\u{ab75}"), (0xAB76,"\u{ab76}"), (0xAB77,"\u{ab77}"),
    (0xAB78,"\u{ab78}"), (0xAB79,"\u{ab79}"), (0xAB7A,"\u{ab7a}"), (0xAB7B,"\u{ab7b}"),
    (0xAB7C,"\u{ab7c}"), (0xAB7D,"\u{ab7d}"), (0xAB7E,"\u{ab7e}"), (0xAB7F,"\u{ab7f}"),
    (0xAB80,"\u{ab80}"), (0xAB81,"\u{ab81}"), (0xAB82,"\u{ab82}"), (0xAB83,"\u{ab83}"),
    (0xAB84,"\u{ab84}"), (0xAB85,"\u{ab85}"), (0xAB86,"\u{ab86}"), (0xAB87,"\u{ab87}"),
    (0xAB88,"\u{ab88}"), (0xAB89,"\u{ab89}"), (0xAB8A,"\u{ab8a}"), (0xAB8B,"\u{ab8b}"),
    (0xAB8C,"\u{ab8c}"), (0xAB8D,"\u{ab8d}"), (0xAB8E,"\u{ab8e}"), (0xAB8F,"\u{ab8f}"),
    (0xAB90,"\u{ab90}"), (0xAB91,"\u{ab91}"), (0xAB92,"\u{ab92}"), (0xAB93,"\u{ab93}"),
    (0xAB94,"\u{ab94}"), (0xAB95,"\u{ab95}"), (0xAB96,"\u{ab96}"), (0xAB97,"\u{ab97}"),
    (0xAB98,"\u{ab98}"), (0xAB99,"\u{ab99}"), (0xAB9A,"\u{ab9a}"), (0xAB9B,"\u{ab9b}"),
    (0xAB9C,"\u{ab9c}"), (0xAB9D,"\u{ab9d}"), (0xAB9E,"\u{ab9e}"), (0xAB9F,"\u{ab9f}"),
    (0xABA0,"\u{aba0}"), (0xABA1,"\u{aba1}"), (0xABA2,"\u{aba2}"), (0xABA3,"\u{aba3}"),
    (0xABA4,"\u{aba4}"), (0xABA5,"\u{aba5}"), (0xABA6,"\u{aba6}"), (0xABA7,"\u{aba7}"),
    (0xABA8,"\u{aba8}"), (0xABA9,"\u{aba9}"), (0xABAA,"\u{abaa}"), (0xABAB,"\u{abab}"),
    (0xABAC,"\u{abac}"), (0xABAD,"\u{abad}"), (0xABAE,"\u{abae}"), (0xABAF,"\u{abaf}"),
    (0xABB0,"\u{abb0}"), (0xABB1,"\u{abb1}"), (0xABB2,"\u{abb2}"), (0xABB3,"\u{abb3}"),
    (0xABB4,"\u{abb4}"), (0xABB5,"\u{abb5}"), (0xABB6,"\u{abb6}"), (0xABB7,"\u{abb7}"),
    (0xABB8,"\u{abb8}"), (0xABB9,"\u{abb9}"), (0xABBA,"\u{abba}"), (0xABBB,"\u{abbb}"),
    (0xABBC,"\u{abbc}"), (0xABBD,"\u{abbd}"), (0xABBE,"\u{abbe}"), (0xABBF,"\u{abbf}"),
    (0x1D400,"a"), (0x1D401,"b"), (0x1D402,"c"), (0x1D403,"d"), (0x1D404,"e"), (0x1D405,"f"),
    (0x1D406,"g"), (0x1D407,"h"), (0x1D408,"i"), (0x1D409,"j"), (0x1D40A,"k"), (0x1D40B,"l"),
    (0x1D40C,"m"), (0x1D40D,"n"), (0x1D40E,"o"), (0x1D40F,"p"), (0x1D410,"q"), (0x1D411,"r"),
    (0x1D412,"s"), (0x1D413,"t"), (0x1D414,"u"), (0x1D415,"v"), (0x1D416,"w"), (0x1D417,"x"),
    (0x1D418,"y"), (0x1D419,"z"), (0x1D434,"a"), (0x1D435,"b"), (0x1D436,"c"), (0x1D437,"d"),
    (0x1D438,"e"), (0x1D439,"f"), (0x1D43A,"g"), (0x1D43B,"h"), (0x1D43C,"i"), (0x1D43D,"j"),
    (0x1D43E,"k"), (0x1D43F,"l"), (0x1D440,"m"), (0x1D441,"n"), (0x1D442,"o"), (0x1D443,"p"),
    (0x1D444,"q"), (0x1D445,"r"), (0x1D446,"s"), (0x1D447,"t"), (0x1D448,"u"), (0x1D449,"v"),
    (0x1D44A,"w"), (0x1D44B,"x"), (0x1D44C,"y"), (0x1D44D,"z"), (0x1D468,"a"), (0x1D469,"b"),
    (0x1D46A,"c"), (0x1D46B,"d"), (0x1D46C,"e"), (0x1D46D,"f"), (0x1D46E,"g"), (0x1D46F,"h"),
    (0x1D470,"i"), (0x1D471,"j"), (0x1D472,"k"), (0x1D473,"l"), (0x1D474,"m"), (0x1D475,"n"),
    (0x1D476,"o"), (0x1D477,"p"), (0x1D478,"q"), (0x1D479,"r"), (0x1D47A,"s"), (0x1D47B,"t"),
    (0x1D47C,"u"), (0x1D47D,"v"), (0x1D47E,"w"), (0x1D47F,"x"), (0x1D480,"y"), (0x1D481,"z"),
    (0x1D49C,"a"), (0x1D49E,"c"), (0x1D49F,"d"), (0x1D4A2,"g"), (0x1D4A5,"j"), (0x1D4A6,"k"),
    (0x1D4A9,"n"), (0x1D4AA,"o"), (0x1D4AB,"p"), (0x1D4AC,"q"), (0x1D4AE,"s"), (0x1D4AF,"t"),
    (0x1D4B0,"u"), (0x1D4B1,"v"), (0x1D4B2,"w"), (0x1D4B3,"x"), (0x1D4B4,"y"), (0x1D4B5,"z"),
    (0x1D4D0,"a"), (0x1D4D1,"b"), (0x1D4D2,"c"), (0x1D4D3,"d"), (0x1D4D4,"e"), (0x1D4D5,"f"),
    (0x1D4D6,"g"), (0x1D4D7,"h"), (0x1D4D8,"i"), (0x1D4D9,"j"), (0x1D4DA,"k"), (0x1D4DB,"l"),
    (0x1D4DC,"m"), (0x1D4DD,"n"), (0x1D4DE,"o"), (0x1D4DF,"p"), (0x1D4E0,"q"), (0x1D4E1,"r"),
    (0x1D4E2,"s"), (0x1D4E3,"t"), (0x1D4E4,"u"), (0x1D4E5,"v"), (0x1D4E6,"w"), (0x1D4E7,"x"),
    (0x1D4E8,"y"), (0x1D4E9,"z"), (0x1D504,"a"), (0x1D505,"b"), (0x1D507,"d"), (0x1D508,"e"),
    (0x1D509,"f"), (0x1D50A,"g"), (0x1D50D,"j"), (0x1D50E,"k"), (0x1D50F,"l"), (0x1D510,"m"),
    (0x1D511,"n"), (0x1D512,"o"), (0x1D513,"p"), (0x1D514,"q"), (0x1D516,"s"), (0x1D517,"t"),
    (0x1D518,"u"), (0x1D519,"v"), (0x1D51A,"w"), (0x1D51B,"x"), (0x1D51C,"y"), (0x1D538,"a"),
    (0x1D539,"b"), (0x1D53B,"d"), (0x1D53C,"e"), (0x1D53D,"f"), (0x1D53E,"g"), (0x1D540,"i"),
    (0x1D541,"j"), (0x1D542,"k"), (0x1D543,"l"), (0x1D544,"m"), (0x1D546,"o"), (0x1D54A,"s"),
    (0x1D54B,"t"), (0x1D54C,"u"), (0x1D54D,"v"), (0x1D54E,"w"), (0x1D54F,"x"), (0x1D550,"y"),
    (0x1D56C,"a"), (0x1D56D,"b"), (0x1D56E,"c"), (0x1D56F,"d"), (0x1D570,"e"), (0x1D571,"f"),
    (0x1D572,"g"), (0x1D573,"h"), (0x1D574,"i"), (0x1D575,"j"), (0x1D576,"k"), (0x1D577,"l"),
    (0x1D578,"m"), (0x1D579,"n"), (0x1D57A,"o"), (0x1D57B,"p"), (0x1D57C,"q"), (0x1D57D,"r"),
    (0x1D57E,"s"), (0x1D57F,"t"), (0x1D580,"u"), (0x1D581,"v"), (0x1D582,"w"), (0x1D583,"x"),
    (0x1D584,"y"), (0x1D585,"z"), (0x1D5A0,"a"), (0x1D5A1,"b"), (0x1D5A2,"c"), (0x1D5A3,"d"),
    (0x1D5A4,"e"), (0x1D5A5,"f"), (0x1D5A6,"g"), (0x1D5A7,"h"), (0x1D5A8,"i"), (0x1D5A9,"j"),
    (0x1D5AA,"k"), (0x1D5AB,"l"), (0x1D5AC,"m"), (0x1D5AD,"n"), (0x1D5AE,"o"), (0x1D5AF,"p"),
    (0x1D5B0,"q"), (0x1D5B1,"r"), (0x1D5B2,"s"), (0x1D5B3,"t"), (0x1D5B4,"u"), (0x1D5B5,"v"),
    (0x1D5B6,"w"), (0x1D5B7,"x"), (0x1D5B8,"y"), (0x1D5B9,"z"), (0x1D5D4,"a"), (0x1D5D5,"b"),
    (0x1D5D6,"c"), (0x1D5D7,"d"), (0x1D5D8,"e"), (0x1D5D9,"f"), (0x1D5DA,"g"), (0x1D5DB,"h"),
    (0x1D5DC,"i"), (0x1D5DD,"j"), (0x1D5DE,"k"), (0x1D5DF,"l"), (0x1D5E0,"m"), (0x1D5E1,"n"),
    (0x1D5E2,"o"), (0x1D5E3,"p"), (0x1D5E4,"q"), (0x1D5E5,"r"), (0x1D5E6,"s"), (0x1D5E7,"t"),
    (0x1D5E8,"u"), (0x1D5E9,"v"), (0x1D5EA,"w"), (0x1D5EB,"x"), (0x1D5EC,"y"), (0x1D5ED,"z"),
    (0x1D608,"a"), (0x1D609,"b"), (0x1D60A,"c"), (0x1D60B,"d"), (0x1D60C,"e"), (0x1D60D,"f"),
    (0x1D60E,"g"), (0x1D60F,"h"), (0x1D610,"i"), (0x1D611,"j"), (0x1D612,"k"), (0x1D613,"l"),
    (0x1D614,"m"), (0x1D615,"n"), (0x1D616,"o"), (0x1D617,"p"), (0x1D618,"q"), (0x1D619,"r"),
    (0x1D61A,"s"), (0x1D61B,"t"), (0x1D61C,"u"), (0x1D61D,"v"), (0x1D61E,"w"), (0x1D61F,"x"),
    (0x1D620,"y"), (0x1D621,"z"), (0x1D63C,"a"), (0x1D63D,"b"), (0x1D63E,"c"), (0x1D63F,"d"),
    (0x1D640,"e"), (0x1D641,"f"), (0x1D642,"g"), (0x1D643,"h"), (0x1D644,"i"), (0x1D645,"j"),
    (0x1D646,"k"), (0x1D647,"l"), (0x1D648,"m"), (0x1D649,"n"), (0x1D64A,"o"), (0x1D64B,"p"),
    (0x1D64C,"q"), (0x1D64D,"r"), (0x1D64E,"s"), (0x1D64F,"t"), (0x1D650,"u"), (0x1D651,"v"),
    (0x1D652,"w"), (0x1D653,"x"), (0x1D654,"y"), (0x1D655,"z"), (0x1D670,"a"), (0x1D671,"b"),
    (0x1D672,"c"), (0x1D673,"d"), (0x1D674,"e"), (0x1D675,"f"), (0x1D676,"g"), (0x1D677,"h"),
    (0x1D678,"i"), (0x1D679,"j"), (0x1D67A,"k"), (0x1D67B,"l"), (0x1D67C,"m"), (0x1D67D,"n"),
    (0x1D67E,"o"), (0x1D67F,"p"), (0x1D680,"q"), (0x1D681,"r"), (0x1D682,"s"), (0x1D683,"t"),
    (0x1D684,"u"), (0x1D685,"v"), (0x1D686,"w"), (0x1D687,"x"), (0x1D688,"y"), (0x1D689,"z"),
    (0x1D6A8,"\u{3b1}"), (0x1D6A9,"\u{3b2}"), (0x1D6AA,"\u{3b3}"), (0x1D6AB,"\u{3b4}"),
    (0x1D6AC,"\u{3b5}"), (0x1D6AD,"\u{3b6}"), (0x1D6AE,"\u{3b7}"), (0x1D6AF,"\u{3b8}"),
    (0x1D6B0,"\u{3b9}"), (0x1D6B1,"\u{3ba}"), (0x1D6B2,"\u{3bb}"), (0x1D6B3,"\u{3bc}"),
    (0x1D6B4,"\u{3bd}"), (0x1D6B5,"\u{3be}"), (0x1D6B6,"\u{3bf}"), (0x1D6B7,"\u{3c0}"),
    (0x1D6B8,"\u{3c1}"), (0x1D6B9,"\u{3b8}"), (0x1D6BA,"\u{3c3}"), (0x1D6BB,"\u{3c4}"),
    (0x1D6BC,"\u{3c5}"), (0x1D6BD,"\u{3c6}"), (0x1D6BE,"\u{3c7}"), (0x1D6BF,"\u{3c8}"),
    (0x1D6C0,"\u{3c9}"), (0x1D6D3,"\u{3c3}"), (0x1D6E2,"\u{3b1}"), (0x1D6E3,"\u{3b2}"),
    (0x1D6E4,"\u{3b3}"), (0x1D6E5,"\u{3b4}"), (0x1D6E6,"\u{3b5}"), (0x1D6E7,"\u{3b6}"),
    (0x1D6E8,"\u{3b7}"), (0x1D6E9,"\u{3b8}"), (0x1D6EA,"\u{3b9}"), (0x1D6EB,"\u{3ba}"),
    (0x1D6EC,"\u{3bb}"), (0x1D6ED,"\u{3bc}"), (0x1D6EE,"\u{3bd}"), (0x1D6EF,"\u{3be}"),
    (0x1D6F0,"\u{3bf}"), (0x1D6F1,"\u{3c0}"), (0x1D6F2,"\u{3c1}"), (0x1D6F3,"\u{3b8}"),
    (0x1D6F4,"\u{3c3}"), (0x1D6F5,"\u{3c4}"), (0x1D6F6,"\u{3c5}"), (0x1D6F7,"\u{3c6}"),
    (0x1D6F8,"\u{3c7}"), (0x1D6F9,"\u{3c8}"), (0x1D6FA,"\u{3c9}"), (0x1D70D,"\u{3c3}"),
    (0x1D71C,"\u{3b1}"), (0x1D71D,"\u{3b2}"), (0x1D71E,"\u{3b3}"), (0x1D71F,"\u{3b4}"),
    (0x1D720,"\u{3b5}"), (0x1D721,"\u{3b6}"), (0x1D722,"\u{3b7}"), (0x1D723,"\u{3b8}"),
    (0x1D724,"\u{3b9}"), (0x1D725,"\u{3ba}"), (0x1D726,"\u{3bb}"), (0x1D727,"\u{3bc}"),
    (0x1D728,"\u{3bd}"), (0x1D729,"\u{3be}"), (0x1D72A,"\u{3bf}"), (0x1D72B,"\u{3c0}"),
    (0x1D72C,"\u{3c1}"), (0x1D72D,"\u{3b8}"), (0x1D72E,"\u{3c3}"), (0x1D72F,"\u{3c4}"),
    (0x1D730,"\u{3c5}"), (0x1D731,"\u{3c6}"), (0x1D732,"\u{3c7}"), (0x1D733,"\u{3c8}"),
    (0x1D734,"\u{3c9}"), (0x1D747,"\u{3c3}"), (0x1D756,"\u{3b1}"), (0x1D757,"\u{3b2}"),
    (0x1D758,"\u{3b3}"), (0x1D759,"\u{3b4}"), (0x1D75A,"\u{3b5}"), (0x1D75B,"\u{3b6}"),
    (0x1D75C,"\u{3b7}"), (0x1D75D,"\u{3b8}"), (0x1D75E,"\u{3b9}"), (0x1D75F,"\u{3ba}"),
    (0x1D760,"\u{3bb}"), (0x1D761,"\u{3bc}"), (0x1D762,"\u{3bd}"), (0x1D763,"\u{3be}"),
    (0x1D764,"\u{3bf}"), (0x1D765,"\u{3c0}"), (0x1D766,"\u{3c1}"), (0x1D767,"\u{3b8}"),
    (0x1D768,"\u{3c3}"), (0x1D769,"\u{3c4}"), (0x1D76A,"\u{3c5}"), (0x1D76B,"\u{3c6}"),
    (0x1D76C,"\u{3c7}"), (0x1D76D,"\u{3c8}"), (0x1D76E,"\u{3c9}"), (0x1D781,"\u{3c3}"),
    (0x1D790,"\u{3b1}"), (0x1D791,"\u{3b2}"), (0x1D792,"\u{3b3}"), (0x1D793,"\u{3b4}"),
    (0x1D794,"\u{3b5}"), (0x1D795,"\u{3b6}"), (0x1D796,"\u{3b7}"), (0x1D797,"\u{3b8}"),
    (0x1D798,"\u{3b9}"), (0x1D799,"\u{3ba}"), (0x1D79A,"\u{3bb}"), (0x1D79B,"\u{3bc}"),
    (0x1D79C,"\u{3bd}"), (0x1D79D,"\u{3be}"), (0x1D79E,"\u{3bf}"), (0x1D79F,"\u{3c0}"),
    (0x1D7A0,"\u{3c1}"), (0x1D7A1,"\u{3b8}"), (0x1D7A2,"\u{3c3}"), (0x1D7A3,"\u{3c4}"),
    (0x1D7A4,"\u{3c5}"), (0x1D7A5,"\u{3c6}"), (0x1D7A6,"\u{3c7}"), (0x1D7A7,"\u{3c8}"),
    (0x1D7A8,"\u{3c9}"), (0x1D7BB,"\u{3c3}"),
];
#[rustfmt::skip]
static IDNA_PVALID: &[(u32, u32)] = &[
    (0x2D,0x2D), (0x30,0x39), (0x61,0x7A), (0xDF,0xF6), (0xF8,0xFF), (0x101,0x101),
    (0x103,0x103), (0x105,0x105), (0x107,0x107), (0x109,0x109), (0x10B,0x10B), (0x10D,0x10D),
    (0x10F,0x10F), (0x111,0x111), (0x113,0x113), (0x115,0x115), (0x117,0x117), (0x119,0x119),
    (0x11B,0x11B), (0x11D,0x11D), (0x11F,0x11F), (0x121,0x121), (0x123,0x123), (0x125,0x125),
    (0x127,0x127), (0x129,0x129), (0x12B,0x12B), (0x12D,0x12D), (0x12F,0x12F), (0x131,0x131),
    (0x135,0x135), (0x137,0x138), (0x13A,0x13A), (0x13C,0x13C), (0x13E,0x13E), (0x142,0x142),
    (0x144,0x144), (0x146,0x146), (0x148,0x148), (0x14B,0x14B), (0x14D,0x14D), (0x14F,0x14F),
    (0x151,0x151), (0x153,0x153), (0x155,0x155), (0x157,0x157), (0x159,0x159), (0x15B,0x15B),
    (0x15D,0x15D), (0x15F,0x15F), (0x161,0x161), (0x163,0x163), (0x165,0x165), (0x167,0x167),
    (0x169,0x169), (0x16B,0x16B), (0x16D,0x16D), (0x16F,0x16F), (0x171,0x171), (0x173,0x173),
    (0x175,0x175), (0x177,0x177), (0x17A,0x17A), (0x17C,0x17C), (0x17E,0x17E), (0x180,0x180),
    (0x183,0x183), (0x185,0x185), (0x188,0x188), (0x18C,0x18D), (0x192,0x192), (0x195,0x195),
    (0x199,0x19B), (0x19E,0x19E), (0x1A1,0x1A1), (0x1A3,0x1A3), (0x1A5,0x1A5), (0x1A8,0x1A8),
    (0x1AA,0x1AB), (0x1AD,0x1AD), (0x1B0,0x1B0), (0x1B4,0x1B4), (0x1B6,0x1B6), (0x1B9,0x1BB),
    (0x1BD,0x1C3), (0x1CE,0x1CE), (0x1D0,0x1D0), (0x1D2,0x1D2), (0x1D4,0x1D4), (0x1D6,0x1D6),
    (0x1D8,0x1D8), (0x1DA,0x1DA), (0x1DC,0x1DD), (0x1DF,0x1DF), (0x1E1,0x1E1), (0x1E3,0x1E3),
    (0x1E5,0x1E5), (0x1E7,0x1E7), (0x1E9,0x1E9), (0x1EB,0x1EB), (0x1ED,0x1ED), (0x1EF,0x1F0),
    (0x1F5,0x1F5), (0x1F9,0x1F9), (0x1FB,0x1FB), (0x1FD,0x1FD), (0x1FF,0x1FF), (0x201,0x201),
    (0x203,0x203), (0x205,0x205), (0x207,0x207), (0x209,0x209), (0x20B,0x20B), (0x20D,0x20D),
    (0x20F,0x20F), (0x211,0x211), (0x213,0x213), (0x215,0x215), (0x217,0x217), (0x219,0x219),
    (0x21B,0x21B), (0x21D,0x21D), (0x21F,0x21F), (0x221,0x221), (0x223,0x223), (0x225,0x225),
    (0x227,0x227), (0x229,0x229), (0x22B,0x22B), (0x22D,0x22D), (0x22F,0x22F), (0x231,0x231),
    (0x233,0x239), (0x23C,0x23C), (0x23F,0x240), (0x242,0x242), (0x247,0x247), (0x249,0x249),
    (0x24B,0x24B), (0x24D,0x24D), (0x24F,0x2AF), (0x2B9,0x2C1), (0x2C6,0x2D1), (0x2EC,0x2EC),
    (0x2EE,0x2EE), (0x300,0x33F), (0x342,0x342), (0x346,0x34E), (0x350,0x36F), (0x371,0x371),
    (0x373,0x373), (0x377,0x377), (0x37B,0x37D), (0x390,0x390), (0x3AC,0x3CE), (0x3D7,0x3D7),
    (0x3D9,0x3D9), (0x3DB,0x3DB), (0x3DD,0x3DD), (0x3DF,0x3DF), (0x3E1,0x3E1), (0x3E3,0x3E3),
    (0x3E5,0x3E5), (0x3E7,0x3E7), (0x3E9,0x3E9), (0x3EB,0x3EB), (0x3ED,0x3ED), (0x3EF,0x3EF),
    (0x3F3,0x3F3), (0x3F8,0x3F8), (0x3FB,0x3FC), (0x430,0x45F), (0x461,0x461), (0x463,0x463),
    (0x465,0x465), (0x467,0x467), (0x469,0x469), (0x46B,0x46B), (0x46D,0x46D), (0x46F,0x46F),
    (0x471,0x471), (0x473,0x473), (0x475,0x475), (0x477,0x477), (0x479,0x479), (0x47B,0x47B),
    (0x47D,0x47D), (0x47F,0x47F), (0x481,0x481), (0x483,0x487), (0x48B,0x48B), (0x48D,0x48D),
    (0x48F,0x48F), (0x491,0x491), (0x493,0x493), (0x495,0x495), (0x497,0x497), (0x499,0x499),
    (0x49B,0x49B), (0x49D,0x49D), (0x49F,0x49F), (0x4A1,0x4A1), (0x4A3,0x4A3), (0x4A5,0x4A5),
    (0x4A7,0x4A7), (0x4A9,0x4A9), (0x4AB,0x4AB), (0x4AD,0x4AD), (0x4AF,0x4AF), (0x4B1,0x4B1),
    (0x4B3,0x4B3), (0x4B5,0x4B5), (0x4B7,0x4B7), (0x4B9,0x4B9), (0x4BB,0x4BB), (0x4BD,0x4BD),
    (0x4BF,0x4BF), (0x4C2,0x4C2), (0x4C4,0x4C4), (0x4C6,0x4C6), (0x4C8,0x4C8), (0x4CA,0x4CA),
    (0x4CC,0x4CC), (0x4CE,0x4CF), (0x4D1,0x4D1), (0x4D3,0x4D3), (0x4D5,0x4D5), (0x4D7,0x4D7),
    (0x4D9,0x4D9), (0x4DB,0x4DB), (0x4DD,0x4DD), (0x4DF,0x4DF), (0x4E1,0x4E1), (0x4E3,0x4E3),
    (0x4E5,0x4E5), (0x4E7,0x4E7), (0x4E9,0x4E9), (0x4EB,0x4EB), (0x4ED,0x4ED), (0x4EF,0x4EF),
    (0x4F1,0x4F1), (0x4F3,0x4F3), (0x4F5,0x4F5), (0x4F7,0x4F7), (0x4F9,0x4F9), (0x4FB,0x4FB),
    (0x4FD,0x4FD), (0x4FF,0x4FF), (0x501,0x501), (0x503,0x503), (0x505,0x505), (0x507,0x507),
    (0x509,0x509), (0x50B,0x50B), (0x50D,0x50D), (0x50F,0x50F), (0x511,0x511), (0x513,0x513),
    (0x515,0x515), (0x517,0x517), (0x519,0x519), (0x51B,0x51B), (0x51D,0x51D), (0x51F,0x51F),
    (0x521,0x521), (0x523,0x523), (0x525,0x525), (0x527,0x527), (0x529,0x529), (0x52B,0x52B),
    (0x52D,0x52D), (0x52F,0x52F), (0x559,0x559), (0x560,0x586), (0x588,0x588), (0x591,0x5BD),
    (0x5BF,0x5BF), (0x5C1,0x5C2), (0x5C4,0x5C5), (0x5C7,0x5C7), (0x5D0,0x5EA), (0x5EF,0x5F2),
    (0x610,0x61A), (0x620,0x63F), (0x641,0x65F), (0x66E,0x674), (0x679,0x6D3), (0x6D5,0x6DC),
    (0x6DF,0x6E8), (0x6EA,0x6EF), (0x6FA,0x6FF), (0x710,0x74A), (0x74D,0x7B1), (0x7C0,0x7F5),
    (0x7FD,0x7FD), (0x800,0x82D), (0x840,0x85B), (0x860,0x86A), (0x870,0x887), (0x889,0x88F),
    (0x897,0x8E1), (0x8E3,0x957), (0x960,0x963), (0x966,0x96F), (0x971,0x983), (0x985,0x98C),
    (0x98F,0x990), (0x993,0x9A8), (0x9AA,0x9B0), (0x9B2,0x9B2), (0x9B6,0x9B9), (0x9BC,0x9C4),
    (0x9C7,0x9C8), (0x9CB,0x9CE), (0x9D7,0x9D7), (0x9E0,0x9E3), (0x9E6,0x9F1), (0x9FC,0x9FC),
    (0x9FE,0x9FE), (0xA01,0xA03), (0xA05,0xA0A), (0xA0F,0xA10), (0xA13,0xA28), (0xA2A,0xA30),
    (0xA32,0xA32), (0xA35,0xA35), (0xA38,0xA39), (0xA3C,0xA3C), (0xA3E,0xA42), (0xA47,0xA48),
    (0xA4B,0xA4D), (0xA51,0xA51), (0xA5C,0xA5C), (0xA66,0xA75), (0xA81,0xA83), (0xA85,0xA8D),
    (0xA8F,0xA91), (0xA93,0xAA8), (0xAAA,0xAB0), (0xAB2,0xAB3), (0xAB5,0xAB9), (0xABC,0xAC5),
    (0xAC7,0xAC9), (0xACB,0xACD), (0xAD0,0xAD0), (0xAE0,0xAE3), (0xAE6,0xAEF), (0xAF9,0xAFF),
    (0xB01,0xB03), (0xB05,0xB0C), (0xB0F,0xB10), (0xB13,0xB28), (0xB2A,0xB30), (0xB32,0xB33),
    (0xB35,0xB39), (0xB3C,0xB44), (0xB47,0xB48), (0xB4B,0xB4D), (0xB55,0xB57), (0xB5F,0xB63),
    (0xB66,0xB6F), (0xB71,0xB71), (0xB82,0xB83), (0xB85,0xB8A), (0xB8E,0xB90), (0xB92,0xB95),
    (0xB99,0xB9A), (0xB9C,0xB9C), (0xB9E,0xB9F), (0xBA3,0xBA4), (0xBA8,0xBAA), (0xBAE,0xBB9),
    (0xBBE,0xBC2), (0xBC6,0xBC8), (0xBCA,0xBCD), (0xBD0,0xBD0), (0xBD7,0xBD7), (0xBE6,0xBEF),
    (0xC00,0xC0C), (0xC0E,0xC10), (0xC12,0xC28), (0xC2A,0xC39), (0xC3C,0xC44), (0xC46,0xC48),
    (0xC4A,0xC4D), (0xC55,0xC56), (0xC58,0xC5A), (0xC5C,0xC5D), (0xC60,0xC63), (0xC66,0xC6F),
    (0xC80,0xC83), (0xC85,0xC8C), (0xC8E,0xC90), (0xC92,0xCA8), (0xCAA,0xCB3), (0xCB5,0xCB9),
    (0xCBC,0xCC4), (0xCC6,0xCC8), (0xCCA,0xCCD), (0xCD5,0xCD6), (0xCDC,0xCDE), (0xCE0,0xCE3),
    (0xCE6,0xCEF), (0xCF1,0xCF3), (0xD00,0xD0C), (0xD0E,0xD10), (0xD12,0xD44), (0xD46,0xD48),
    (0xD4A,0xD4E), (0xD54,0xD57), (0xD5F,0xD63), (0xD66,0xD6F), (0xD7A,0xD7F), (0xD81,0xD83),
    (0xD85,0xD96), (0xD9A,0xDB1), (0xDB3,0xDBB), (0xDBD,0xDBD), (0xDC0,0xDC6), (0xDCA,0xDCA),
    (0xDCF,0xDD4), (0xDD6,0xDD6), (0xDD8,0xDDF), (0xDE6,0xDEF), (0xDF2,0xDF3), (0xE01,0xE32),
    (0xE34,0xE3A), (0xE40,0xE4E), (0xE50,0xE59), (0xE81,0xE82), (0xE84,0xE84), (0xE86,0xE8A),
    (0xE8C,0xEA3), (0xEA5,0xEA5), (0xEA7,0xEB2), (0xEB4,0xEBD), (0xEC0,0xEC4), (0xEC6,0xEC6),
    (0xEC8,0xECE), (0xED0,0xED9), (0xEDE,0xEDF), (0xF00,0xF00), (0xF0B,0xF0B), (0xF18,0xF19),
    (0xF20,0xF29), (0xF35,0xF35), (0xF37,0xF37), (0xF39,0xF39), (0xF3E,0xF42), (0xF44,0xF47),
    (0xF49,0xF4C), (0xF4E,0xF51), (0xF53,0xF56), (0xF58,0xF5B), (0xF5D,0xF68), (0xF6A,0xF6C),
    (0xF71,0xF72), (0xF74,0xF74), (0xF7A,0xF80), (0xF82,0xF84), (0xF86,0xF92), (0xF94,0xF97),
    (0xF99,0xF9C), (0xF9E,0xFA1), (0xFA3,0xFA6), (0xFA8,0xFAB), (0xFAD,0xFB8), (0xFBA,0xFBC),
    (0xFC6,0xFC6), (0x1000,0x1049), (0x1050,0x109D), (0x10D0,0x10FA), (0x10FD,0x10FF),
    (0x1200,0x1248), (0x124A,0x124D), (0x1250,0x1256), (0x1258,0x1258), (0x125A,0x125D),
    (0x1260,0x1288), (0x128A,0x128D), (0x1290,0x12B0), (0x12B2,0x12B5), (0x12B8,0x12BE),
    (0x12C0,0x12C0), (0x12C2,0x12C5), (0x12C8,0x12D6), (0x12D8,0x1310), (0x1312,0x1315),
    (0x1318,0x135A), (0x135D,0x135F), (0x1380,0x138F), (0x13A0,0x13F5), (0x1401,0x166C),
    (0x166F,0x167F), (0x1681,0x169A), (0x16A0,0x16EA), (0x16F1,0x16F8), (0x1700,0x1715),
    (0x171F,0x1734), (0x1740,0x1753), (0x1760,0x176C), (0x176E,0x1770), (0x1772,0x1773),
    (0x1780,0x17B3), (0x17B6,0x17D3), (0x17D7,0x17D7), (0x17DC,0x17DD), (0x17E0,0x17E9),
    (0x1810,0x1819), (0x1820,0x1878), (0x1880,0x18AA), (0x18B0,0x18F5), (0x1900,0x191E),
    (0x1920,0x192B), (0x1930,0x193B), (0x1946,0x196D), (0x1970,0x1974), (0x1980,0x19AB),
    (0x19B0,0x19C9), (0x19D0,0x19D9), (0x1A00,0x1A1B), (0x1A20,0x1A5E), (0x1A60,0x1A7C),
    (0x1A7F,0x1A89), (0x1A90,0x1A99), (0x1AA7,0x1AA7), (0x1AB0,0x1ABD), (0x1ABF,0x1ADD),
    (0x1AE0,0x1AEB), (0x1B00,0x1B4C), (0x1B50,0x1B59), (0x1B6B,0x1B73), (0x1B80,0x1BF3),
    (0x1C00,0x1C37), (0x1C40,0x1C49), (0x1C4D,0x1C7D), (0x1C8A,0x1C8A), (0x1CD0,0x1CD2),
    (0x1CD4,0x1CFA), (0x1D00,0x1D2B), (0x1D2F,0x1D2F), (0x1D3B,0x1D3B), (0x1D4E,0x1D4E),
    (0x1D6B,0x1D77), (0x1D79,0x1D9A), (0x1DC0,0x1DFF), (0x1E01,0x1E01), (0x1E03,0x1E03),
    (0x1E05,0x1E05), (0x1E07,0x1E07), (0x1E09,0x1E09), (0x1E0B,0x1E0B), (0x1E0D,0x1E0D),
    (0x1E0F,0x1E0F), (0x1E11,0x1E11), (0x1E13,0x1E13), (0x1E15,0x1E15), (0x1E17,0x1E17),
    (0x1E19,0x1E19), (0x1E1B,0x1E1B), (0x1E1D,0x1E1D), (0x1E1F,0x1E1F), (0x1E21,0x1E21),
    (0x1E23,0x1E23), (0x1E25,0x1E25), (0x1E27,0x1E27), (0x1E29,0x1E29), (0x1E2B,0x1E2B),
    (0x1E2D,0x1E2D), (0x1E2F,0x1E2F), (0x1E31,0x1E31), (0x1E33,0x1E33), (0x1E35,0x1E35),
    (0x1E37,0x1E37), (0x1E39,0x1E39), (0x1E3B,0x1E3B), (0x1E3D,0x1E3D), (0x1E3F,0x1E3F),
    (0x1E41,0x1E41), (0x1E43,0x1E43), (0x1E45,0x1E45), (0x1E47,0x1E47), (0x1E49,0x1E49),
    (0x1E4B,0x1E4B), (0x1E4D,0x1E4D), (0x1E4F,0x1E4F), (0x1E51,0x1E51), (0x1E53,0x1E53),
    (0x1E55,0x1E55), (0x1E57,0x1E57), (0x1E59,0x1E59), (0x1E5B,0x1E5B), (0x1E5D,0x1E5D),
    (0x1E5F,0x1E5F), (0x1E61,0x1E61), (0x1E63,0x1E63), (0x1E65,0x1E65), (0x1E67,0x1E67),
    (0x1E69,0x1E69), (0x1E6B,0x1E6B), (0x1E6D,0x1E6D), (0x1E6F,0x1E6F), (0x1E71,0x1E71),
    (0x1E73,0x1E73), (0x1E75,0x1E75), (0x1E77,0x1E77), (0x1E79,0x1E79), (0x1E7B,0x1E7B),
    (0x1E7D,0x1E7D), (0x1E7F,0x1E7F), (0x1E81,0x1E81), (0x1E83,0x1E83), (0x1E85,0x1E85),
    (0x1E87,0x1E87), (0x1E89,0x1E89), (0x1E8B,0x1E8B), (0x1E8D,0x1E8D), (0x1E8F,0x1E8F),
    (0x1E91,0x1E91), (0x1E93,0x1E93), (0x1E95,0x1E99), (0x1E9C,0x1E9D), (0x1E9F,0x1E9F),
    (0x1EA1,0x1EA1), (0x1EA3,0x1EA3), (0x1EA5,0x1EA5), (0x1EA7,0x1EA7), (0x1EA9,0x1EA9),
    (0x1EAB,0x1EAB), (0x1EAD,0x1EAD), (0x1EAF,0x1EAF), (0x1EB1,0x1EB1), (0x1EB3,0x1EB3),
    (0x1EB5,0x1EB5), (0x1EB7,0x1EB7), (0x1EB9,0x1EB9), (0x1EBB,0x1EBB), (0x1EBD,0x1EBD),
    (0x1EBF,0x1EBF), (0x1EC1,0x1EC1), (0x1EC3,0x1EC3), (0x1EC5,0x1EC5), (0x1EC7,0x1EC7),
    (0x1EC9,0x1EC9), (0x1ECB,0x1ECB), (0x1ECD,0x1ECD), (0x1ECF,0x1ECF), (0x1ED1,0x1ED1),
    (0x1ED3,0x1ED3), (0x1ED5,0x1ED5), (0x1ED7,0x1ED7), (0x1ED9,0x1ED9), (0x1EDB,0x1EDB),
    (0x1EDD,0x1EDD), (0x1EDF,0x1EDF), (0x1EE1,0x1EE1), (0x1EE3,0x1EE3), (0x1EE5,0x1EE5),
    (0x1EE7,0x1EE7), (0x1EE9,0x1EE9), (0x1EEB,0x1EEB), (0x1EED,0x1EED), (0x1EEF,0x1EEF),
    (0x1EF1,0x1EF1), (0x1EF3,0x1EF3), (0x1EF5,0x1EF5), (0x1EF7,0x1EF7), (0x1EF9,0x1EF9),
    (0x1EFB,0x1EFB), (0x1EFD,0x1EFD), (0x1EFF,0x1F07), (0x1F10,0x1F15), (0x1F20,0x1F27),
    (0x1F30,0x1F37), (0x1F40,0x1F45), (0x1F50,0x1F57), (0x1F60,0x1F67), (0x1F70,0x1F70),
    (0x1F72,0x1F72), (0x1F74,0x1F74), (0x1F76,0x1F76), (0x1F78,0x1F78), (0x1F7A,0x1F7A),
    (0x1F7C,0x1F7C), (0x1FB0,0x1FB1), (0x1FB6,0x1FB6), (0x1FC6,0x1FC6), (0x1FD0,0x1FD2),
    (0x1FD6,0x1FD7), (0x1FE0,0x1FE2), (0x1FE4,0x1FE7), (0x1FF6,0x1FF6), (0x214E,0x214E),
    (0x2184,0x2184), (0x2C30,0x2C5F), (0x2C61,0x2C61), (0x2C65,0x2C66), (0x2C68,0x2C68),
    (0x2C6A,0x2C6A), (0x2C6C,0x2C6C), (0x2C71,0x2C71), (0x2C73,0x2C74), (0x2C76,0x2C7B),
    (0x2C81,0x2C81), (0x2C83,0x2C83), (0x2C85,0x2C85), (0x2C87,0x2C87), (0x2C89,0x2C89),
    (0x2C8B,0x2C8B), (0x2C8D,0x2C8D), (0x2C8F,0x2C8F), (0x2C91,0x2C91), (0x2C93,0x2C93),
    (0x2C95,0x2C95), (0x2C97,0x2C97), (0x2C99,0x2C99), (0x2C9B,0x2C9B), (0x2C9D,0x2C9D),
    (0x2C9F,0x2C9F), (0x2CA1,0x2CA1), (0x2CA3,0x2CA3), (0x2CA5,0x2CA5), (0x2CA7,0x2CA7),
    (0x2CA9,0x2CA9), (0x2CAB,0x2CAB), (0x2CAD,0x2CAD), (0x2CAF,0x2CAF), (0x2CB1,0x2CB1),
    (0x2CB3,0x2CB3), (0x2CB5,0x2CB5), (0x2CB7,0x2CB7), (0x2CB9,0x2CB9), (0x2CBB,0x2CBB),
    (0x2CBD,0x2CBD), (0x2CBF,0x2CBF), (0x2CC1,0x2CC1), (0x2CC3,0x2CC3), (0x2CC5,0x2CC5),
    (0x2CC7,0x2CC7), (0x2CC9,0x2CC9), (0x2CCB,0x2CCB), (0x2CCD,0x2CCD), (0x2CCF,0x2CCF),
    (0x2CD1,0x2CD1), (0x2CD3,0x2CD3), (0x2CD5,0x2CD5), (0x2CD7,0x2CD7), (0x2CD9,0x2CD9),
    (0x2CDB,0x2CDB), (0x2CDD,0x2CDD), (0x2CDF,0x2CDF), (0x2CE1,0x2CE1), (0x2CE3,0x2CE4),
    (0x2CEC,0x2CEC), (0x2CEE,0x2CF1), (0x2CF3,0x2CF3), (0x2D00,0x2D25), (0x2D27,0x2D27),
    (0x2D2D,0x2D2D), (0x2D30,0x2D67), (0x2D7F,0x2D96), (0x2DA0,0x2DA6), (0x2DA8,0x2DAE),
    (0x2DB0,0x2DB6), (0x2DB8,0x2DBE), (0x2DC0,0x2DC6), (0x2DC8,0x2DCE), (0x2DD0,0x2DD6),
    (0x2DD8,0x2DDE), (0x2DE0,0x2DFF), (0x2E2F,0x2E2F), (0x3005,0x3007), (0x302A,0x302D),
    (0x303C,0x303C), (0x3041,0x3096), (0x3099,0x309A), (0x309D,0x309E), (0x30A1,0x30FA),
    (0x30FC,0x30FE), (0x3105,0x312F), (0x31A0,0x31BF), (0x31F0,0x31FF), (0x3400,0x4DBF),
    (0x4E00,0xA48C), (0xA4D0,0xA4FD), (0xA500,0xA60C), (0xA610,0xA62B), (0xA641,0xA641),
    (0xA643,0xA643), (0xA645,0xA645), (0xA647,0xA647), (0xA649,0xA649), (0xA64B,0xA64B),
    (0xA64D,0xA64D), (0xA64F,0xA64F), (0xA651,0xA651), (0xA653,0xA653), (0xA655,0xA655),
    (0xA657,0xA657), (0xA659,0xA659), (0xA65B,0xA65B), (0xA65D,0xA65D), (0xA65F,0xA65F),
    (0xA661,0xA661), (0xA663,0xA663), (0xA665,0xA665), (0xA667,0xA667), (0xA669,0xA669),
    (0xA66B,0xA66B), (0xA66D,0xA66F), (0xA674,0xA67D), (0xA67F,0xA67F), (0xA681,0xA681),
    (0xA683,0xA683), (0xA685,0xA685), (0xA687,0xA687), (0xA689,0xA689), (0xA68B,0xA68B),
    (0xA68D,0xA68D), (0xA68F,0xA68F), (0xA691,0xA691), (0xA693,0xA693), (0xA695,0xA695),
    (0xA697,0xA697), (0xA699,0xA699), (0xA69B,0xA69B), (0xA69E,0xA6E5), (0xA6F0,0xA6F1),
    (0xA717,0xA71F), (0xA723,0xA723), (0xA725,0xA725), (0xA727,0xA727), (0xA729,0xA729),
    (0xA72B,0xA72B), (0xA72D,0xA72D), (0xA72F,0xA731), (0xA733,0xA733), (0xA735,0xA735),
    (0xA737,0xA737), (0xA739,0xA739), (0xA73B,0xA73B), (0xA73D,0xA73D), (0xA73F,0xA73F),
    (0xA741,0xA741), (0xA743,0xA743), (0xA745,0xA745), (0xA747,0xA747), (0xA749,0xA749),
    (0xA74B,0xA74B), (0xA74D,0xA74D), (0xA74F,0xA74F), (0xA751,0xA751), (0xA753,0xA753),
    (0xA755,0xA755), (0xA757,0xA757), (0xA759,0xA759), (0xA75B,0xA75B), (0xA75D,0xA75D),
    (0xA75F,0xA75F), (0xA761,0xA761), (0xA763,0xA763), (0xA765,0xA765), (0xA767,0xA767),
    (0xA769,0xA769), (0xA76B,0xA76B), (0xA76D,0xA76D), (0xA76F,0xA76F), (0xA771,0xA778),
    (0xA77A,0xA77A), (0xA77C,0xA77C), (0xA77F,0xA77F), (0xA781,0xA781), (0xA783,0xA783),
    (0xA785,0xA785), (0xA787,0xA788), (0xA78C,0xA78C), (0xA78E,0xA78F), (0xA791,0xA791),
    (0xA793,0xA795), (0xA797,0xA797), (0xA799,0xA799), (0xA79B,0xA79B), (0xA79D,0xA79D),
    (0xA79F,0xA79F), (0xA7A1,0xA7A1), (0xA7A3,0xA7A3), (0xA7A5,0xA7A5), (0xA7A7,0xA7A7),
    (0xA7A9,0xA7A9), (0xA7AF,0xA7AF), (0xA7B5,0xA7B5), (0xA7B7,0xA7B7), (0xA7B9,0xA7B9),
    (0xA7BB,0xA7BB), (0xA7BD,0xA7BD), (0xA7BF,0xA7BF), (0xA7C1,0xA7C1), (0xA7C3,0xA7C3),
    (0xA7C8,0xA7C8), (0xA7CA,0xA7CA), (0xA7CD,0xA7CD), (0xA7CF,0xA7CF), (0xA7D1,0xA7D1),
    (0xA7D3,0xA7D3), (0xA7D5,0xA7D5), (0xA7D7,0xA7D7), (0xA7D9,0xA7D9), (0xA7DB,0xA7DB),
    (0xA7F6,0xA7F7), (0xA7FA,0xA827), (0xA82C,0xA82C), (0xA840,0xA873), (0xA880,0xA8C5),
    (0xA8D0,0xA8D9), (0xA8E0,0xA8F7), (0xA8FB,0xA8FB), (0xA8FD,0xA92D), (0xA930,0xA953),
    (0xA980,0xA9C0), (0xA9CF,0xA9D9), (0xA9E0,0xA9FE), (0xAA00,0xAA36), (0xAA40,0xAA4D),
    (0xAA50,0xAA59), (0xAA60,0xAA76), (0xAA7A,0xAAC2), (0xAADB,0xAADD), (0xAAE0,0xAAEF),
    (0xAAF2,0xAAF6), (0xAB01,0xAB06), (0xAB09,0xAB0E), (0xAB11,0xAB16), (0xAB20,0xAB26),
    (0xAB28,0xAB2E), (0xAB30,0xAB5A), (0xAB60,0xAB68), (0xABC0,0xABEA), (0xABEC,0xABED),
    (0xABF0,0xABF9), (0xAC00,0xD7A3), (0xFA0E,0xFA0F), (0xFA11,0xFA11), (0xFA13,0xFA14),
    (0xFA1F,0xFA1F), (0xFA21,0xFA21), (0xFA23,0xFA24), (0xFA27,0xFA29), (0xFB1E,0xFB1E),
    (0xFE20,0xFE2F), (0xFE73,0xFE73), (0x10000,0x1000B), (0x1000D,0x10026), (0x10028,0x1003A),
    (0x1003C,0x1003D), (0x1003F,0x1004D), (0x10050,0x1005D), (0x10080,0x100FA),
    (0x101FD,0x101FD), (0x10280,0x1029C), (0x102A0,0x102D0), (0x102E0,0x102E0),
    (0x10300,0x1031F), (0x1032D,0x10340), (0x10342,0x10349), (0x10350,0x1037A),
    (0x10380,0x1039D), (0x103A0,0x103C3), (0x103C8,0x103CF), (0x10428,0x1049D),
    (0x104A0,0x104A9), (0x104D8,0x104FB), (0x10500,0x10527), (0x10530,0x10563),
    (0x10597,0x105A1), (0x105A3,0x105B1), (0x105B3,0x105B9), (0x105BB,0x105BC),
    (0x105C0,0x105F3), (0x10600,0x10736), (0x10740,0x10755), (0x10760,0x10767),
    (0x10780,0x10780), (0x10800,0x10805), (0x10808,0x10808), (0x1080A,0x10835),
    (0x10837,0x10838), (0x1083C,0x1083C), (0x1083F,0x10855), (0x10860,0x10876),
    (0x10880,0x1089E), (0x108E0,0x108F2), (0x108F4,0x108F5), (0x10900,0x10915),
    (0x10920,0x10939), (0x10940,0x10959), (0x10980,0x109B7), (0x109BE,0x109BF),
    (0x10A00,0x10A03), (0x10A05,0x10A06), (0x10A0C,0x10A13), (0x10A15,0x10A17),
    (0x10A19,0x10A35), (0x10A38,0x10A3A), (0x10A3F,0x10A3F), (0x10A60,0x10A7C),
    (0x10A80,0x10A9C), (0x10AC0,0x10AC7), (0x10AC9,0x10AE6), (0x10B00,0x10B35),
    (0x10B40,0x10B55), (0x10B60,0x10B72), (0x10B80,0x10B91), (0x10C00,0x10C48),
    (0x10CC0,0x10CF2), (0x10D00,0x10D27), (0x10D30,0x10D39), (0x10D40,0x10D4F),
    (0x10D69,0x10D6D), (0x10D6F,0x10D85), (0x10E80,0x10EA9), (0x10EAB,0x10EAC),
    (0x10EB0,0x10EB1), (0x10EC2,0x10EC7), (0x10EFA,0x10F1C), (0x10F27,0x10F27),
    (0x10F30,0x10F50), (0x10F70,0x10F85), (0x10FB0,0x10FC4), (0x10FE0,0x10FF6),
    (0x11000,0x11046), (0x11066,0x11075), (0x1107F,0x110BA), (0x110C2,0x110C2),
    (0x110D0,0x110E8), (0x110F0,0x110F9), (0x11100,0x11134), (0x11136,0x1113F),
    (0x11144,0x11147), (0x11150,0x11173), (0x11176,0x11176), (0x11180,0x111C4),
    (0x111C9,0x111CC), (0x111CE,0x111DA), (0x111DC,0x111DC), (0x11200,0x11211),
    (0x11213,0x11237), (0x1123E,0x11241), (0x11280,0x11286), (0x11288,0x11288),
    (0x1128A,0x1128D), (0x1128F,0x1129D), (0x1129F,0x112A8), (0x112B0,0x112EA),
    (0x112F0,0x112F9), (0x11300,0x11303), (0x11305,0x1130C), (0x1130F,0x11310),
    (0x11313,0x11328), (0x1132A,0x11330), (0x11332,0x11333), (0x11335,0x11339),
    (0x1133B,0x11344), (0x11347,0x11348), (0x1134B,0x1134D), (0x11350,0x11350),
    (0x11357,0x11357), (0x1135D,0x11363), (0x11366,0x1136C), (0x11370,0x11374),
    (0x11380,0x11389), (0x1138B,0x1138B), (0x1138E,0x1138E), (0x11390,0x113B5),
    (0x113B7,0x113C0), (0x113C2,0x113C2), (0x113C5,0x113C5), (0x113C7,0x113CA),
    (0x113CC,0x113D3), (0x113E1,0x113E2), (0x11400,0x1144A), (0x11450,0x11459),
    (0x1145E,0x11461), (0x11480,0x114C5), (0x114C7,0x114C7), (0x114D0,0x114D9),
    (0x11580,0x115B5), (0x115B8,0x115C0), (0x115D8,0x115DD), (0x11600,0x11640),
    (0x11644,0x11644), (0x11650,0x11659), (0x11680,0x116B8), (0x116C0,0x116C9),
    (0x116D0,0x116E3), (0x11700,0x1171A), (0x1171D,0x1172B), (0x11730,0x11739),
    (0x11740,0x11746), (0x11800,0x1183A), (0x118C0,0x118E9), (0x118FF,0x11906),
    (0x11909,0x11909), (0x1190C,0x11913), (0x11915,0x11916), (0x11918,0x11935),
    (0x11937,0x11938), (0x1193B,0x11943), (0x11950,0x11959), (0x119A0,0x119A7),
    (0x119AA,0x119D7), (0x119DA,0x119E1), (0x119E3,0x119E4), (0x11A00,0x11A3E),
    (0x11A47,0x11A47), (0x11A50,0x11A99), (0x11A9D,0x11A9D), (0x11AB0,0x11AF8),
    (0x11B60,0x11B67), (0x11BC0,0x11BE0), (0x11BF0,0x11BF9), (0x11C00,0x11C08),
    (0x11C0A,0x11C36), (0x11C38,0x11C40), (0x11C50,0x11C59), (0x11C72,0x11C8F),
    (0x11C92,0x11CA7), (0x11CA9,0x11CB6), (0x11D00,0x11D06), (0x11D08,0x11D09),
    (0x11D0B,0x11D36), (0x11D3A,0x11D3A), (0x11D3C,0x11D3D), (0x11D3F,0x11D47),
    (0x11D50,0x11D59), (0x11D60,0x11D65), (0x11D67,0x11D68), (0x11D6A,0x11D8E),
    (0x11D90,0x11D91), (0x11D93,0x11D98), (0x11DA0,0x11DA9), (0x11DB0,0x11DDB),
    (0x11DE0,0x11DE9), (0x11EE0,0x11EF6), (0x11F00,0x11F10), (0x11F12,0x11F3A),
    (0x11F3E,0x11F42), (0x11F50,0x11F5A), (0x11FB0,0x11FB0), (0x12000,0x12399),
    (0x12480,0x12543), (0x12F90,0x12FF0), (0x13000,0x1342F), (0x13440,0x13455),
    (0x13460,0x143FA), (0x14400,0x14646), (0x16100,0x16139), (0x16800,0x16A38),
    (0x16A40,0x16A5E), (0x16A60,0x16A69), (0x16A70,0x16ABE), (0x16AC0,0x16AC9),
    (0x16AD0,0x16AED), (0x16AF0,0x16AF4), (0x16B00,0x16B36), (0x16B40,0x16B43),
    (0x16B50,0x16B59), (0x16B63,0x16B77), (0x16B7D,0x16B8F), (0x16D40,0x16D6C),
    (0x16D70,0x16D79), (0x16E60,0x16E7F), (0x16EBB,0x16ED3), (0x16F00,0x16F4A),
    (0x16F4F,0x16F87), (0x16F8F,0x16F9F), (0x16FE0,0x16FE1), (0x16FE3,0x16FE4),
    (0x16FF0,0x16FF3), (0x17000,0x18CD5), (0x18CFF,0x18D1E), (0x18D80,0x18DF2),
    (0x1AFF0,0x1AFF3), (0x1AFF5,0x1AFFB), (0x1AFFD,0x1AFFE), (0x1B000,0x1B122),
    (0x1B132,0x1B132), (0x1B150,0x1B152), (0x1B155,0x1B155), (0x1B164,0x1B167),
    (0x1B170,0x1B2FB), (0x1BC00,0x1BC6A), (0x1BC70,0x1BC7C), (0x1BC80,0x1BC88),
    (0x1BC90,0x1BC99), (0x1BC9D,0x1BC9E), (0x1CF00,0x1CF2D), (0x1CF30,0x1CF46),
    (0x1DA00,0x1DA36), (0x1DA3B,0x1DA6C), (0x1DA75,0x1DA75), (0x1DA84,0x1DA84),
    (0x1DA9B,0x1DA9F), (0x1DAA1,0x1DAAF), (0x1DF00,0x1DF1E), (0x1DF25,0x1DF2A),
    (0x1E000,0x1E006), (0x1E008,0x1E018), (0x1E01B,0x1E021), (0x1E023,0x1E024),
    (0x1E026,0x1E02A), (0x1E08F,0x1E08F), (0x1E100,0x1E12C), (0x1E130,0x1E13D),
    (0x1E140,0x1E149), (0x1E14E,0x1E14E), (0x1E290,0x1E2AE), (0x1E2C0,0x1E2F9),
    (0x1E4D0,0x1E4F9), (0x1E5D0,0x1E5FA), (0x1E6C0,0x1E6DE), (0x1E6E0,0x1E6F5),
    (0x1E6FE,0x1E6FF), (0x1E7E0,0x1E7E6), (0x1E7E8,0x1E7EB), (0x1E7ED,0x1E7EE),
    (0x1E7F0,0x1E7FE), (0x1E800,0x1E8C4), (0x1E8D0,0x1E8D6), (0x1E922,0x1E94B),
    (0x1E950,0x1E959), (0x20000,0x2A6DF), (0x2A700,0x2B81D), (0x2B820,0x2CEAD),
    (0x2CEB0,0x2EBE0), (0x2EBF0,0x2EE5D), (0x30000,0x3134A), (0x31350,0x33479),
];
#[rustfmt::skip]
static IDNA_CONTEXTJ: &[(u32, u32)] = &[
    (0x200C,0x200D),
];
#[rustfmt::skip]
static IDNA_CONTEXTO: &[(u32, u32)] = &[
    (0xB7,0xB7), (0x375,0x375), (0x5F3,0x5F4), (0x660,0x669), (0x6F0,0x6F9), (0x30FB,0x30FB),
];
#[rustfmt::skip]
static JOINING_L: &[(u32, u32)] = &[
    (0xA872,0xA872), (0x10ACD,0x10ACD), (0x10AD7,0x10AD7), (0x10D00,0x10D00), (0x10FCB,0x10FCB),
];
#[rustfmt::skip]
static JOINING_R: &[(u32, u32)] = &[
    (0x622,0x625), (0x627,0x627), (0x629,0x629), (0x62F,0x632), (0x648,0x648), (0x671,0x673),
    (0x675,0x677), (0x688,0x699), (0x6C0,0x6C0), (0x6C3,0x6CB), (0x6CD,0x6CD), (0x6CF,0x6CF),
    (0x6D2,0x6D3), (0x6D5,0x6D5), (0x6EE,0x6EF), (0x710,0x710), (0x715,0x719), (0x71E,0x71E),
    (0x728,0x728), (0x72A,0x72A), (0x72C,0x72C), (0x72F,0x72F), (0x74D,0x74D), (0x759,0x75B),
    (0x76B,0x76C), (0x771,0x771), (0x773,0x774), (0x778,0x779), (0x840,0x840), (0x846,0x847),
    (0x849,0x849), (0x854,0x854), (0x856,0x858), (0x867,0x867), (0x869,0x86A), (0x870,0x882),
    (0x88E,0x88E), (0x8AA,0x8AC), (0x8AE,0x8AE), (0x8B1,0x8B2), (0x8B9,0x8B9), (0x10AC5,0x10AC5),
    (0x10AC7,0x10AC7), (0x10AC9,0x10ACA), (0x10ACE,0x10AD2), (0x10ADD,0x10ADD),
    (0x10AE1,0x10AE1), (0x10AE4,0x10AE4), (0x10AEF,0x10AEF), (0x10B81,0x10B81),
    (0x10B83,0x10B85), (0x10B89,0x10B89), (0x10B8C,0x10B8C), (0x10B8E,0x10B8F),
    (0x10B91,0x10B91), (0x10BA9,0x10BAC), (0x10D22,0x10D22), (0x10EC2,0x10EC2),
    (0x10F33,0x10F33), (0x10F54,0x10F54), (0x10F74,0x10F75), (0x10FB4,0x10FB6),
    (0x10FB9,0x10FBA), (0x10FBD,0x10FBD), (0x10FC2,0x10FC3), (0x10FC9,0x10FC9),
];
#[rustfmt::skip]
static JOINING_D: &[(u32, u32)] = &[
    (0x620,0x620), (0x626,0x626), (0x628,0x628), (0x62A,0x62E), (0x633,0x63F), (0x641,0x647),
    (0x649,0x64A), (0x66E,0x66F), (0x678,0x687), (0x69A,0x6BF), (0x6C1,0x6C2), (0x6CC,0x6CC),
    (0x6CE,0x6CE), (0x6D0,0x6D1), (0x6FA,0x6FC), (0x6FF,0x6FF), (0x712,0x714), (0x71A,0x71D),
    (0x71F,0x727), (0x729,0x729), (0x72B,0x72B), (0x72D,0x72E), (0x74E,0x758), (0x75C,0x76A),
    (0x76D,0x770), (0x772,0x772), (0x775,0x777), (0x77A,0x77F), (0x7CA,0x7EA), (0x841,0x845),
    (0x848,0x848), (0x84A,0x853), (0x855,0x855), (0x860,0x860), (0x862,0x865), (0x868,0x868),
    (0x886,0x886), (0x889,0x88D), (0x88F,0x88F), (0x8A0,0x8A9), (0x8AF,0x8B0), (0x8B3,0x8B8),
    (0x8BA,0x8C8), (0x1807,0x1807), (0x1820,0x1878), (0x1887,0x18A8), (0x18AA,0x18AA),
    (0xA840,0xA871), (0x10AC0,0x10AC4), (0x10AD3,0x10AD6), (0x10AD8,0x10ADC), (0x10ADE,0x10AE0),
    (0x10AEB,0x10AEE), (0x10B80,0x10B80), (0x10B82,0x10B82), (0x10B86,0x10B88),
    (0x10B8A,0x10B8B), (0x10B8D,0x10B8D), (0x10B90,0x10B90), (0x10BAD,0x10BAE),
    (0x10D01,0x10D21), (0x10D23,0x10D23), (0x10EC3,0x10EC4), (0x10EC6,0x10EC7),
    (0x10F30,0x10F32), (0x10F34,0x10F44), (0x10F51,0x10F53), (0x10F70,0x10F73),
    (0x10F76,0x10F81), (0x10FB0,0x10FB0), (0x10FB2,0x10FB3), (0x10FB8,0x10FB8),
    (0x10FBB,0x10FBC), (0x10FBE,0x10FBF), (0x10FC1,0x10FC1), (0x10FC4,0x10FC4),
    (0x10FCA,0x10FCA), (0x1E900,0x1E943),
];
#[rustfmt::skip]
static JOINING_T: &[(u32, u32)] = &[
    (0xAD,0xAD), (0x300,0x36F), (0x483,0x489), (0x591,0x5BD), (0x5BF,0x5BF), (0x5C1,0x5C2),
    (0x5C4,0x5C5), (0x5C7,0x5C7), (0x610,0x61A), (0x61C,0x61C), (0x64B,0x65F), (0x670,0x670),
    (0x6D6,0x6DC), (0x6DF,0x6E4), (0x6E7,0x6E8), (0x6EA,0x6ED), (0x70F,0x70F), (0x711,0x711),
    (0x730,0x74A), (0x7A6,0x7B0), (0x7EB,0x7F3), (0x7FD,0x7FD), (0x816,0x819), (0x81B,0x823),
    (0x825,0x827), (0x829,0x82D), (0x859,0x85B), (0x897,0x89F), (0x8CA,0x8E1), (0x8E3,0x902),
    (0x93A,0x93A), (0x93C,0x93C), (0x941,0x948), (0x94D,0x94D), (0x951,0x957), (0x962,0x963),
    (0x981,0x981), (0x9BC,0x9BC), (0x9C1,0x9C4), (0x9CD,0x9CD), (0x9E2,0x9E3), (0x9FE,0x9FE),
    (0xA01,0xA02), (0xA3C,0xA3C), (0xA41,0xA42), (0xA47,0xA48), (0xA4B,0xA4D), (0xA51,0xA51),
    (0xA70,0xA71), (0xA75,0xA75), (0xA81,0xA82), (0xABC,0xABC), (0xAC1,0xAC5), (0xAC7,0xAC8),
    (0xACD,0xACD), (0xAE2,0xAE3), (0xAFA,0xAFF), (0xB01,0xB01), (0xB3C,0xB3C), (0xB3F,0xB3F),
    (0xB41,0xB44), (0xB4D,0xB4D), (0xB55,0xB56), (0xB62,0xB63), (0xB82,0xB82), (0xBC0,0xBC0),
    (0xBCD,0xBCD), (0xC00,0xC00), (0xC04,0xC04), (0xC3C,0xC3C), (0xC3E,0xC40), (0xC46,0xC48),
    (0xC4A,0xC4D), (0xC55,0xC56), (0xC62,0xC63), (0xC81,0xC81), (0xCBC,0xCBC), (0xCBF,0xCBF),
    (0xCC6,0xCC6), (0xCCC,0xCCD), (0xCE2,0xCE3), (0xD00,0xD01), (0xD3B,0xD3C), (0xD41,0xD44),
    (0xD4D,0xD4D), (0xD62,0xD63), (0xD81,0xD81), (0xDCA,0xDCA), (0xDD2,0xDD4), (0xDD6,0xDD6),
    (0xE31,0xE31), (0xE34,0xE3A), (0xE47,0xE4E), (0xEB1,0xEB1), (0xEB4,0xEBC), (0xEC8,0xECE),
    (0xF18,0xF19), (0xF35,0xF35), (0xF37,0xF37), (0xF39,0xF39), (0xF71,0xF7E), (0xF80,0xF84),
    (0xF86,0xF87), (0xF8D,0xF97), (0xF99,0xFBC), (0xFC6,0xFC6), (0x102D,0x1030), (0x1032,0x1037),
    (0x1039,0x103A), (0x103D,0x103E), (0x1058,0x1059), (0x105E,0x1060), (0x1071,0x1074),
    (0x1082,0x1082), (0x1085,0x1086), (0x108D,0x108D), (0x109D,0x109D), (0x135D,0x135F),
    (0x1712,0x1714), (0x1732,0x1733), (0x1752,0x1753), (0x1772,0x1773), (0x17B4,0x17B5),
    (0x17B7,0x17BD), (0x17C6,0x17C6), (0x17C9,0x17D3), (0x17DD,0x17DD), (0x180B,0x180D),
    (0x180F,0x180F), (0x1885,0x1886), (0x18A9,0x18A9), (0x1920,0x1922), (0x1927,0x1928),
    (0x1932,0x1932), (0x1939,0x193B), (0x1A17,0x1A18), (0x1A1B,0x1A1B), (0x1A56,0x1A56),
    (0x1A58,0x1A5E), (0x1A60,0x1A60), (0x1A62,0x1A62), (0x1A65,0x1A6C), (0x1A73,0x1A7C),
    (0x1A7F,0x1A7F), (0x1AB0,0x1ADD), (0x1AE0,0x1AEB), (0x1B00,0x1B03), (0x1B34,0x1B34),
    (0x1B36,0x1B3A), (0x1B3C,0x1B3C), (0x1B42,0x1B42), (0x1B6B,0x1B73), (0x1B80,0x1B81),
    (0x1BA2,0x1BA5), (0x1BA8,0x1BA9), (0x1BAB,0x1BAD), (0x1BE6,0x1BE6), (0x1BE8,0x1BE9),
    (0x1BED,0x1BED), (0x1BEF,0x1BF1), (0x1C2C,0x1C33), (0x1C36,0x1C37), (0x1CD0,0x1CD2),
    (0x1CD4,0x1CE0), (0x1CE2,0x1CE8), (0x1CED,0x1CED), (0x1CF4,0x1CF4), (0x1CF8,0x1CF9),
    (0x1DC0,0x1DFF), (0x200B,0x200B), (0x200E,0x200F), (0x202A,0x202E), (0x2060,0x2064),
    (0x206A,0x206F), (0x20D0,0x20F0), (0x2CEF,0x2CF1), (0x2D7F,0x2D7F), (0x2DE0,0x2DFF),
    (0x302A,0x302D), (0x3099,0x309A), (0xA66F,0xA672), (0xA674,0xA67D), (0xA69E,0xA69F),
    (0xA6F0,0xA6F1), (0xA802,0xA802), (0xA806,0xA806), (0xA80B,0xA80B), (0xA825,0xA826),
    (0xA82C,0xA82C), (0xA8C4,0xA8C5), (0xA8E0,0xA8F1), (0xA8FF,0xA8FF), (0xA926,0xA92D),
    (0xA947,0xA951), (0xA980,0xA982), (0xA9B3,0xA9B3), (0xA9B6,0xA9B9), (0xA9BC,0xA9BD),
    (0xA9E5,0xA9E5), (0xAA29,0xAA2E), (0xAA31,0xAA32), (0xAA35,0xAA36), (0xAA43,0xAA43),
    (0xAA4C,0xAA4C), (0xAA7C,0xAA7C), (0xAAB0,0xAAB0), (0xAAB2,0xAAB4), (0xAAB7,0xAAB8),
    (0xAABE,0xAABF), (0xAAC1,0xAAC1), (0xAAEC,0xAAED), (0xAAF6,0xAAF6), (0xABE5,0xABE5),
    (0xABE8,0xABE8), (0xABED,0xABED), (0xFB1E,0xFB1E), (0xFE00,0xFE0F), (0xFE20,0xFE2F),
    (0xFEFF,0xFEFF), (0xFFF9,0xFFFB), (0x101FD,0x101FD), (0x102E0,0x102E0), (0x10376,0x1037A),
    (0x10A01,0x10A03), (0x10A05,0x10A06), (0x10A0C,0x10A0F), (0x10A38,0x10A3A),
    (0x10A3F,0x10A3F), (0x10AE5,0x10AE6), (0x10D24,0x10D27), (0x10D69,0x10D6D),
    (0x10EAB,0x10EAC), (0x10EFA,0x10EFF), (0x10F46,0x10F50), (0x10F82,0x10F85),
    (0x11001,0x11001), (0x11038,0x11046), (0x11070,0x11070), (0x11073,0x11074),
    (0x1107F,0x11081), (0x110B3,0x110B6), (0x110B9,0x110BA), (0x110C2,0x110C2),
    (0x11100,0x11102), (0x11127,0x1112B), (0x1112D,0x11134), (0x11173,0x11173),
    (0x11180,0x11181), (0x111B6,0x111BE), (0x111C9,0x111CC), (0x111CF,0x111CF),
    (0x1122F,0x11231), (0x11234,0x11234), (0x11236,0x11237), (0x1123E,0x1123E),
    (0x11241,0x11241), (0x112DF,0x112DF), (0x112E3,0x112EA), (0x11300,0x11301),
    (0x1133B,0x1133C), (0x11340,0x11340), (0x11366,0x1136C), (0x11370,0x11374),
    (0x113BB,0x113C0), (0x113CE,0x113CE), (0x113D0,0x113D0), (0x113D2,0x113D2),
    (0x113E1,0x113E2), (0x11438,0x1143F), (0x11442,0x11444), (0x11446,0x11446),
    (0x1145E,0x1145E), (0x114B3,0x114B8), (0x114BA,0x114BA), (0x114BF,0x114C0),
    (0x114C2,0x114C3), (0x115B2,0x115B5), (0x115BC,0x115BD), (0x115BF,0x115C0),
    (0x115DC,0x115DD), (0x11633,0x1163A), (0x1163D,0x1163D), (0x1163F,0x11640),
    (0x116AB,0x116AB), (0x116AD,0x116AD), (0x116B0,0x116B5), (0x116B7,0x116B7),
    (0x1171D,0x1171D), (0x1171F,0x1171F), (0x11722,0x11725), (0x11727,0x1172B),
    (0x1182F,0x11837), (0x11839,0x1183A), (0x1193B,0x1193C), (0x1193E,0x1193E),
    (0x11943,0x11943), (0x119D4,0x119D7), (0x119DA,0x119DB), (0x119E0,0x119E0),
    (0x11A01,0x11A0A), (0x11A33,0x11A38), (0x11A3B,0x11A3E), (0x11A47,0x11A47),
    (0x11A51,0x11A56), (0x11A59,0x11A5B), (0x11A8A,0x11A96), (0x11A98,0x11A99),
    (0x11B60,0x11B60), (0x11B62,0x11B64), (0x11B66,0x11B66), (0x11C30,0x11C36),
    (0x11C38,0x11C3D), (0x11C3F,0x11C3F), (0x11C92,0x11CA7), (0x11CAA,0x11CB0),
    (0x11CB2,0x11CB3), (0x11CB5,0x11CB6), (0x11D31,0x11D36), (0x11D3A,0x11D3A),
    (0x11D3C,0x11D3D), (0x11D3F,0x11D45), (0x11D47,0x11D47), (0x11D90,0x11D91),
    (0x11D95,0x11D95), (0x11D97,0x11D97), (0x11EF3,0x11EF4), (0x11F00,0x11F01),
    (0x11F36,0x11F3A), (0x11F40,0x11F40), (0x11F42,0x11F42), (0x11F5A,0x11F5A),
    (0x13430,0x13440), (0x13447,0x13455), (0x1611E,0x16129), (0x1612D,0x1612F),
    (0x16AF0,0x16AF4), (0x16B30,0x16B36), (0x16F4F,0x16F4F), (0x16F8F,0x16F92),
    (0x16FE4,0x16FE4), (0x1BC9D,0x1BC9E), (0x1BCA0,0x1BCA3), (0x1CF00,0x1CF2D),
    (0x1CF30,0x1CF46), (0x1D167,0x1D169), (0x1D173,0x1D182), (0x1D185,0x1D18B),
    (0x1D1AA,0x1D1AD), (0x1D242,0x1D244), (0x1DA00,0x1DA36), (0x1DA3B,0x1DA6C),
    (0x1DA75,0x1DA75), (0x1DA84,0x1DA84), (0x1DA9B,0x1DA9F), (0x1DAA1,0x1DAAF),
    (0x1E000,0x1E006), (0x1E008,0x1E018), (0x1E01B,0x1E021), (0x1E023,0x1E024),
    (0x1E026,0x1E02A), (0x1E08F,0x1E08F), (0x1E130,0x1E136), (0x1E2AE,0x1E2AE),
    (0x1E2EC,0x1E2EF), (0x1E4EC,0x1E4EF), (0x1E5EE,0x1E5EF), (0x1E6E3,0x1E6E3),
    (0x1E6E6,0x1E6E6), (0x1E6EE,0x1E6EF), (0x1E6F5,0x1E6F5), (0x1E8D0,0x1E8D6),
    (0x1E944,0x1E94B), (0xE0001,0xE0001), (0xE0020,0xE007F), (0xE0100,0xE01EF),
];
#[rustfmt::skip]
static SCRIPT_GREEK: &[(u32, u32)] = &[
    (0x370,0x373), (0x375,0x377), (0x37A,0x37D), (0x37F,0x37F), (0x384,0x384), (0x386,0x386),
    (0x388,0x38A), (0x38C,0x38C), (0x38E,0x3A1), (0x3A3,0x3E1), (0x3F0,0x3FF), (0x1D26,0x1D2A),
    (0x1D5D,0x1D61), (0x1D66,0x1D6A), (0x1DBF,0x1DBF), (0x1F00,0x1F15), (0x1F18,0x1F1D),
    (0x1F20,0x1F45), (0x1F48,0x1F4D), (0x1F50,0x1F57), (0x1F59,0x1F59), (0x1F5B,0x1F5B),
    (0x1F5D,0x1F5D), (0x1F5F,0x1F7D), (0x1F80,0x1FB4), (0x1FB6,0x1FC4), (0x1FC6,0x1FD3),
    (0x1FD6,0x1FDB), (0x1FDD,0x1FEF), (0x1FF2,0x1FF4), (0x1FF6,0x1FFE), (0x2126,0x2126),
    (0xAB65,0xAB65), (0x10140,0x1018E), (0x101A0,0x101A0), (0x1D200,0x1D245),
];
#[rustfmt::skip]
static SCRIPT_HEBREW: &[(u32, u32)] = &[
    (0x591,0x5C7), (0x5D0,0x5EA), (0x5EF,0x5F4), (0xFB1D,0xFB36), (0xFB38,0xFB3C),
    (0xFB3E,0xFB3E), (0xFB40,0xFB41), (0xFB43,0xFB44), (0xFB46,0xFB4F),
];
#[rustfmt::skip]
static SCRIPT_HIRAGANA: &[(u32, u32)] = &[
    (0x3041,0x3096), (0x309D,0x309F), (0x1B001,0x1B11F), (0x1B132,0x1B132), (0x1B150,0x1B152),
    (0x1F200,0x1F200),
];
#[rustfmt::skip]
static SCRIPT_KATAKANA: &[(u32, u32)] = &[
    (0x30A1,0x30FA), (0x30FD,0x30FF), (0x31F0,0x31FF), (0x32D0,0x32FE), (0x3300,0x3357),
    (0xFF66,0xFF6F), (0xFF71,0xFF9D), (0x1AFF0,0x1AFF3), (0x1AFF5,0x1AFFB), (0x1AFFD,0x1AFFE),
    (0x1B000,0x1B000), (0x1B120,0x1B122), (0x1B155,0x1B155), (0x1B164,0x1B167),
];
#[rustfmt::skip]
static SCRIPT_HAN: &[(u32, u32)] = &[
    (0x2E80,0x2E99), (0x2E9B,0x2EF3), (0x2F00,0x2FD5), (0x3005,0x3005), (0x3007,0x3007),
    (0x3021,0x3029), (0x3038,0x303B), (0x3400,0x4DBF), (0x4E00,0x9FFF), (0xF900,0xFA6D),
    (0xFA70,0xFAD9), (0x16FE2,0x16FE3), (0x16FF0,0x16FF6), (0x20000,0x2A6DF), (0x2A700,0x2B81D),
    (0x2B820,0x2CEAD), (0x2CEB0,0x2EBE0), (0x2EBF0,0x2EE5D), (0x2F800,0x2FA1D),
    (0x30000,0x3134A), (0x31350,0x33479),
];

fn in_ranges(cp: u32, ranges: &[(u32, u32)]) -> bool {
    ranges
        .binary_search_by(|&(lo, hi)| {
            if cp < lo {
                std::cmp::Ordering::Greater
            } else if cp > hi {
                std::cmp::Ordering::Less
            } else {
                std::cmp::Ordering::Equal
            }
        })
        .is_ok()
}

fn punycode_adapt(mut delta: u32, num_points: u32, first: bool) -> u32 {
    delta = if first { delta / 700 } else { delta / 2 };
    delta += delta / num_points.max(1);
    let mut k = 0;
    while delta > (36 - 1) * 26 / 2 {
        delta /= 36 - 1;
        k += 36;
    }
    k + (36 - 1 + 1) * delta / (delta + 38)
}

fn punycode_digit(digit: u32) -> char {
    if digit < 26 {
        (b'a' + digit as u8) as char
    } else {
        (b'0' + (digit - 26) as u8) as char
    }
}

fn punycode_encode(input: &str) -> String {
    let cps: Vec<u32> = input.chars().map(|c| c as u32).collect();
    let mut output = String::new();
    let mut n: u32 = 128;
    let mut delta: u32 = 0;
    let mut bias: u32 = 72;
    let mut handled = 0usize;
    for &cp in &cps {
        if cp < 0x80 {
            output.push(char::from_u32(cp).expect("scalar"));
            handled += 1;
        }
    }
    let basics = handled;
    if basics > 0 && basics < cps.len() {
        output.push('-');
    }
    while handled < cps.len() {
        let m = *cps
            .iter()
            .filter(|&&cp| cp >= n)
            .min()
            .expect("pending codepoint");
        delta = delta.saturating_add((m - n).saturating_mul((handled + 1) as u32));
        n = m;
        for &cp in &cps {
            if cp < n {
                delta += 1;
            } else if cp == n {
                let mut q = delta;
                let mut k = 36u32;
                loop {
                    let t = if k <= bias {
                        1
                    } else if k >= bias + 26 {
                        26
                    } else {
                        k - bias
                    };
                    if q < t {
                        break;
                    }
                    output.push(punycode_digit(t + (q - t) % (36 - t)));
                    q = (q - t) / (36 - t);
                    k += 36;
                }
                output.push(punycode_digit(q));
                bias = punycode_adapt(delta, (handled + 1) as u32, handled == basics);
                delta = 0;
                handled += 1;
            }
        }
        delta += 1;
        n += 1;
    }
    output
}

fn punycode_decode(input: &str) -> Option<String> {
    if !input.is_ascii() {
        return None;
    }
    let (basics, rest) = match input.rfind('-') {
        Some(i) => (&input[..i], &input[i + 1..]),
        None => ("", input),
    };
    let mut output: Vec<u32> = basics.chars().map(|c| c as u32).collect();
    let rest: Vec<char> = rest.chars().collect();
    let mut idx = 0usize;
    let mut n: u32 = 128;
    let mut i: u32 = 0;
    let mut bias: u32 = 72;
    let digit_value = |c: char| -> Option<u32> {
        match c {
            'a'..='z' => Some(c as u32 - 'a' as u32),
            'A'..='Z' => Some(c as u32 - 'A' as u32),
            '0'..='9' => Some(c as u32 - '0' as u32 + 26),
            _ => None,
        }
    };
    while idx < rest.len() {
        let oldi = i;
        let mut w: u32 = 1;
        let mut k: u32 = 36;
        loop {
            let digit = digit_value(*rest.get(idx)?)?;
            idx += 1;
            i = i.checked_add(digit.checked_mul(w)?)?;
            let t = if k <= bias {
                1
            } else if k >= bias + 26 {
                26
            } else {
                k - bias
            };
            if digit < t {
                break;
            }
            w = w.checked_mul(36 - t)?;
            k += 36;
        }
        let out_len = (output.len() + 1) as u32;
        bias = punycode_adapt(i - oldi, out_len, oldi == 0);
        n = n.checked_add(i / out_len)?;
        i %= out_len;
        if n > 0x10FFFF || (0xD800..0xE000).contains(&n) {
            return None;
        }
        output.insert(i as usize, n);
        i += 1;
    }
    output.iter().map(|&cp| char::from_u32(cp)).collect()
}

fn nfkc(text: &str) -> String {
    icu_normalizer::ComposingNormalizer::new_nfkc()
        .normalize(text)
        .into_owned()
}

fn is_nfc(text: &str) -> bool {
    icu_normalizer::ComposingNormalizer::new_nfc().is_normalized(text)
}

/// CPython `encodings.idna.nameprep`: B.1 drops, B.2 maps (the candidate's
/// Unicode 14 casefold table plus the generated stringprep overrides),
/// NFKC, prohibited-table and bidi checks.
fn nameprep(label: &str) -> Option<String> {
    let mut mapped = String::with_capacity(label.len());
    for ch in label.chars() {
        let cp = ch as u32;
        if in_ranges(cp, SP_B1) {
            continue;
        }
        if let Ok(i) = SP_B2_OVERRIDES.binary_search_by_key(&cp, |e| e.0) {
            mapped.push_str(SP_B2_OVERRIDES[i].1);
            continue;
        }
        match crate::unicode14::CASEFOLD.binary_search_by_key(&cp, |e| e.0) {
            Ok(i) => mapped.push_str(crate::unicode14::CASEFOLD[i].1),
            Err(_) => mapped.push(ch),
        }
    }
    let normalized = nfkc(&mapped);
    if normalized
        .chars()
        .any(|c| in_ranges(c as u32, SP_PROHIBITED))
    {
        return None;
    }
    let chars: Vec<char> = normalized.chars().collect();
    if chars.iter().any(|&c| in_ranges(c as u32, SP_D1)) {
        if chars.iter().any(|&c| in_ranges(c as u32, SP_D2)) {
            return None;
        }
        if !in_ranges(chars[0] as u32, SP_D1) || !in_ranges(chars[chars.len() - 1] as u32, SP_D1) {
            return None;
        }
    }
    Some(normalized)
}

fn to_ascii_2003(label: &str) -> Option<String> {
    if label.is_ascii() {
        return (1..64).contains(&label.len()).then(|| label.to_owned());
    }
    let prepped = nameprep(label)?;
    if prepped.is_ascii() {
        return (1..64).contains(&prepped.len()).then_some(prepped);
    }
    if prepped.starts_with("xn--") {
        return None;
    }
    let encoded = format!("xn--{}", punycode_encode(&prepped));
    (1..64).contains(&encoded.len()).then_some(encoded)
}

/// The stdlib `idna` codec whole-name encoding CPython applies inside
/// `socket.getaddrinfo` (including the ASCII fast path's label rules and
/// the Unicode dot separators of the non-ASCII path).
fn idna2003_encode(host: &str) -> Option<String> {
    if host.is_empty() {
        return Some(String::new());
    }
    if host.is_ascii() {
        let labels: Vec<&str> = host.split('.').collect();
        for label in &labels[..labels.len() - 1] {
            if !(1..64).contains(&label.len()) {
                return None;
            }
        }
        if labels[labels.len() - 1].len() >= 64 {
            return None;
        }
        return Some(host.to_owned());
    }
    let mut labels: Vec<&str> = host
        .split(['.', '\u{3002}', '\u{FF0E}', '\u{FF61}'])
        .collect();
    let mut trailing = false;
    if labels.last().is_some_and(|l| l.is_empty()) {
        labels.pop();
        trailing = true;
    }
    let mut out = String::new();
    for label in labels {
        if !out.is_empty() {
            out.push('.');
        }
        out.push_str(&to_ascii_2003(label)?);
    }
    if trailing {
        out.push('.');
    }
    Some(out)
}

fn is_unreserved(byte: u8) -> bool {
    byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b'-' | b'~')
}

fn hex_value(byte: u8) -> Option<u8> {
    match byte {
        b'0'..=b'9' => Some(byte - b'0'),
        b'a'..=b'f' => Some(byte - b'a' + 10),
        b'A'..=b'F' => Some(byte - b'A' + 10),
        _ => None,
    }
}

/// Uppercase every `%XX` hex pair in `text`, rejecting (when `decode` is
/// set) decoded octets below 0x20 or equal to 0x7f, as urllib3's
/// `_decode_percent_encoding` does.
fn percent_normalize(text: &str, decode: bool) -> Option<String> {
    let bytes = text.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%'
            && i + 2 < bytes.len()
            && let (Some(hi), Some(lo)) = (hex_value(bytes[i + 1]), hex_value(bytes[i + 2]))
        {
            let octet = (hi << 4) | lo;
            if decode && (octet < 0x20 || octet == 0x7f) {
                return None;
            }
            out.extend_from_slice(&[
                b'%',
                bytes[i + 1].to_ascii_uppercase(),
                bytes[i + 2].to_ascii_uppercase(),
            ]);
            i += 3;
            continue;
        }
        out.push(bytes[i]);
        i += 1;
    }
    // SAFETY: input was valid UTF-8 and only ASCII case changed.
    Some(String::from_utf8(out).expect("utf8 preserved"))
}

/// urllib3 `_HOST_PERCENT_RE` substitution on a whole host: valid `%XX`
/// decoding to an unreserved character becomes that character, other
/// valid escapes are uppercased, a bare `%` is an error.
fn percent_normalize_host(host: &str) -> Option<String> {
    let bytes = host.as_bytes();
    let mut out = String::with_capacity(host.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' {
            let pair = (bytes.get(i + 1), bytes.get(i + 2));
            let octet = match pair {
                (Some(&hi), Some(&lo)) => match (hex_value(hi), hex_value(lo)) {
                    (Some(hi), Some(lo)) => (hi << 4) | lo,
                    _ => return None,
                },
                _ => return None,
            };
            if octet < 0x20 || octet == 0x7f {
                return None;
            }
            if is_unreserved(octet) {
                out.push(octet as char);
            } else {
                out.push('%');
                out.push(bytes[i + 1].to_ascii_uppercase() as char);
                out.push(bytes[i + 2].to_ascii_uppercase() as char);
            }
            i += 3;
        } else {
            // Copy one UTF-8 char (bytes before `%` may be non-ASCII).
            let ch_len = utf8_len(bytes[i]);
            out.push_str(std::str::from_utf8(&bytes[i..i + ch_len]).ok()?);
            i += ch_len;
        }
    }
    Some(out)
}

fn utf8_len(lead: u8) -> usize {
    if lead < 0x80 {
        1
    } else if lead >= 0xF0 {
        4
    } else if lead >= 0xE0 {
        3
    } else {
        2
    }
}

/// urllib3 `_encode_invalid_chars(text, _UNRESERVED_CHARS)` for a zone id.
fn encode_invalid_chars(text: &str) -> Option<String> {
    let normalized = percent_normalize(text, true)?;
    let bytes = normalized.as_bytes();
    let percent_count = bytes.iter().filter(|&&b| b == b'%').count();
    let mut encodings = 0usize;
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%'
            && i + 2 < bytes.len()
            && hex_value(bytes[i + 1]).is_some()
            && hex_value(bytes[i + 2]).is_some()
        {
            encodings += 1;
            i += 3;
        } else {
            i += 1;
        }
    }
    let is_percent_encoded = encodings == percent_count;
    let mut out = String::with_capacity(bytes.len());
    for &byte in bytes {
        if (is_percent_encoded && byte == b'%') || (byte < 0x80 && is_unreserved(byte)) {
            out.push(byte as char);
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
    }
    Some(out)
}

fn ipv4_loose(host: &str) -> bool {
    let part = |p: &str| -> bool {
        if let Some(hex) = p.strip_prefix("0x").or_else(|| p.strip_prefix("0X")) {
            !hex.is_empty() && hex.bytes().all(|b| b.is_ascii_hexdigit())
        } else {
            !p.is_empty() && p.bytes().all(|b| b.is_ascii_digit())
        }
    };
    let parts: Vec<&str> = host.split('.').collect();
    (1..=4).contains(&parts.len()) && parts.iter().all(|p| part(p))
}

/// urllib3 `_idna_encode` for one label (the label has already had the
/// whole-host percent pass applied when the host contained `%`).
fn idna_encode_label(label: &str) -> Option<String> {
    if label.is_ascii() {
        let lowered = crate::persistence::python_lower(label);
        // `_PERCENT_RE.sub(upper, name.lower())`
        percent_normalize(&lowered, false)
    } else {
        let lowered = crate::persistence::python_lower(label);
        idna2008_encode(&lowered)
    }
}

/// urllib3 `_normalize_host` for an unbracketed host: the pool/`_dns_host`
/// value the reference resolves, presents in TLS, and sends as Host.
fn wire_host_encode(host: &str) -> Option<String> {
    if host.chars().any(|c| (c as u32) <= 0x20 || c == '\u{7f}') {
        return None;
    }
    // urllib3 re-parses the whole URL: userinfo ends at the last `@`, and
    // the netloc ends at the first `\`, `/`, `?` or `#`. (Only `\` is
    // reachable in a urlsplit hostname; the rest is cut here as the
    // reference's URL parser would.)
    let host = match host.rfind('@') {
        Some(at) => &host[at + 1..],
        None => host,
    };
    let host = match host.find(['\\', '#', '/', '?']) {
        Some(end) => &host[..end],
        None => host,
    };
    if host.is_empty() {
        return None;
    }
    if host.contains(':') {
        // IPv6 branch: zone ids have the `%25` separator unquoted.
        return match host.split_once('%') {
            None => Some(crate::persistence::python_lower(host)),
            Some((addr, zone)) => {
                let captured = format!("%{zone}");
                let content = if captured.starts_with("%25") && captured != "%25" {
                    &captured[3..]
                } else {
                    &captured[1..]
                };
                let zoned = encode_invalid_chars(content)?;
                Some(format!(
                    "{}%{}",
                    crate::persistence::python_lower(addr),
                    zoned
                ))
            }
        };
    }
    if ipv4_loose(host) {
        return Some(host.to_owned());
    }
    let lowered_host;
    let prepared: &str = if host.contains('%') {
        lowered_host = percent_normalize_host(host)?;
        &lowered_host
    } else {
        host
    };
    let mut out = String::with_capacity(prepared.len());
    for (i, label) in prepared.split('.').enumerate() {
        if i > 0 {
            out.push('.');
        }
        out.push_str(&idna_encode_label(label)?);
    }
    Some(out)
}

fn combining_class(ch: char) -> u8 {
    use icu_properties::props::CanonicalCombiningClass;
    icu_properties::CodePointMapData::<CanonicalCombiningClass>::new()
        .get(ch)
        .0
}

fn is_mark(ch: char) -> bool {
    use icu_properties::props::GeneralCategory;
    matches!(
        icu_properties::CodePointMapData::<GeneralCategory>::new().get(ch),
        GeneralCategory::NonspacingMark
            | GeneralCategory::SpacingMark
            | GeneralCategory::EnclosingMark
    )
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Bidi {
    L,
    R,
    Al,
    An,
    En,
    Es,
    Cs,
    Et,
    On,
    Bn,
    Nsm,
    Other,
}

fn bidi_class(ch: char) -> Bidi {
    use icu_properties::props::BidiClass;
    let bc = icu_properties::CodePointMapData::<BidiClass>::new().get(ch);
    if bc == BidiClass::LeftToRight {
        Bidi::L
    } else if bc == BidiClass::RightToLeft {
        Bidi::R
    } else if bc == BidiClass::ArabicLetter {
        Bidi::Al
    } else if bc == BidiClass::ArabicNumber {
        Bidi::An
    } else if bc == BidiClass::EuropeanNumber {
        Bidi::En
    } else if bc == BidiClass::EuropeanSeparator {
        Bidi::Es
    } else if bc == BidiClass::CommonSeparator {
        Bidi::Cs
    } else if bc == BidiClass::EuropeanTerminator {
        Bidi::Et
    } else if bc == BidiClass::OtherNeutral {
        Bidi::On
    } else if bc == BidiClass::BoundaryNeutral {
        Bidi::Bn
    } else if bc == BidiClass::NonspacingMark {
        Bidi::Nsm
    } else {
        Bidi::Other
    }
}

fn joining_type(ch: char) -> Option<char> {
    let cp = ch as u32;
    if in_ranges(cp, JOINING_T) {
        Some('T')
    } else if in_ranges(cp, JOINING_L) {
        Some('L')
    } else if in_ranges(cp, JOINING_R) {
        Some('R')
    } else if in_ranges(cp, JOINING_D) {
        Some('D')
    } else {
        None
    }
}

fn in_script(ch: char, ranges: &[(u32, u32)]) -> bool {
    in_ranges(ch as u32, ranges)
}

fn valid_contextj(chars: &[char], pos: usize) -> bool {
    match chars[pos] as u32 {
        0x200C => {
            if pos > 0 && combining_class(chars[pos - 1]) == 9 {
                return true;
            }
            let mut ok = false;
            let mut i = pos;
            while i > 0 {
                i -= 1;
                match joining_type(chars[i]) {
                    Some('T') => continue,
                    Some('L') | Some('D') => ok = true,
                    _ => {}
                }
                break;
            }
            if !ok {
                return false;
            }
            let mut ok = false;
            for &ch in &chars[pos + 1..] {
                match joining_type(ch) {
                    Some('T') => continue,
                    Some('R') | Some('D') => ok = true,
                    _ => {}
                }
                break;
            }
            ok
        }
        0x200D => pos > 0 && combining_class(chars[pos - 1]) == 9,
        _ => false,
    }
}

fn valid_contexto(chars: &[char], pos: usize) -> bool {
    let cp = chars[pos] as u32;
    match cp {
        0x00B7 => {
            pos > 0 && pos + 1 < chars.len() && chars[pos - 1] == 'l' && chars[pos + 1] == 'l'
        }
        0x0375 => {
            pos + 1 < chars.len() && chars.len() > 1 && in_script(chars[pos + 1], SCRIPT_GREEK)
        }
        0x05F3 | 0x05F4 => pos > 0 && in_script(chars[pos - 1], SCRIPT_HEBREW),
        0x30FB => chars.iter().any(|&ch| {
            ch != '\u{30FB}'
                && (in_script(ch, SCRIPT_HIRAGANA)
                    || in_script(ch, SCRIPT_KATAKANA)
                    || in_script(ch, SCRIPT_HAN))
        }),
        0x0660..=0x0669 => !chars
            .iter()
            .any(|&ch| ('\u{06F0}'..='\u{06F9}').contains(&ch)),
        0x06F0..=0x06F9 => !chars
            .iter()
            .any(|&ch| ('\u{0660}'..='\u{0669}').contains(&ch)),
        _ => false,
    }
}

fn check_bidi_2008(chars: &[char]) -> bool {
    let dirs: Vec<Bidi> = chars.iter().map(|&ch| bidi_class(ch)).collect();
    if !dirs
        .iter()
        .any(|d| matches!(d, Bidi::R | Bidi::Al | Bidi::An))
    {
        return true;
    }
    let rtl = match dirs[0] {
        Bidi::R | Bidi::Al => true,
        Bidi::L => false,
        _ => return false,
    };
    let mut valid_ending = false;
    let mut number_type: Option<Bidi> = None;
    for &d in &dirs {
        if rtl {
            if !matches!(
                d,
                Bidi::R
                    | Bidi::Al
                    | Bidi::An
                    | Bidi::En
                    | Bidi::Es
                    | Bidi::Cs
                    | Bidi::Et
                    | Bidi::On
                    | Bidi::Bn
                    | Bidi::Nsm
            ) {
                return false;
            }
            if matches!(d, Bidi::R | Bidi::Al | Bidi::En | Bidi::An) {
                valid_ending = true;
            } else if d != Bidi::Nsm {
                valid_ending = false;
            }
            if matches!(d, Bidi::An | Bidi::En) {
                match number_type {
                    None => number_type = Some(d),
                    Some(t) if t != d => return false,
                    _ => {}
                }
            }
        } else {
            if !matches!(
                d,
                Bidi::L
                    | Bidi::En
                    | Bidi::Es
                    | Bidi::Cs
                    | Bidi::Et
                    | Bidi::On
                    | Bidi::Bn
                    | Bidi::Nsm
            ) {
                return false;
            }
            if matches!(d, Bidi::L | Bidi::En) {
                valid_ending = true;
            } else if d != Bidi::Nsm {
                valid_ending = false;
            }
        }
    }
    valid_ending
}

fn check_label_2008(label: &str) -> bool {
    let chars: Vec<char> = label.chars().collect();
    if chars.len() > 1024 || chars.is_empty() || chars.len() > 254 {
        return false;
    }
    if !is_nfc(label) {
        return false;
    }
    if chars.len() >= 4 && chars[2] == '-' && chars[3] == '-' {
        return false;
    }
    if chars[0] == '-' || chars[chars.len() - 1] == '-' {
        return false;
    }
    if is_mark(chars[0]) {
        return false;
    }
    for (pos, &ch) in chars.iter().enumerate() {
        let cp = ch as u32;
        if in_ranges(cp, IDNA_PVALID) {
            continue;
        }
        if in_ranges(cp, IDNA_CONTEXTJ) {
            if !valid_contextj(&chars, pos) {
                return false;
            }
        } else if in_ranges(cp, IDNA_CONTEXTO) {
            if !valid_contexto(&chars, pos) {
                return false;
            }
        } else {
            return false;
        }
    }
    check_bidi_2008(&chars)
}

/// `idna.ulabel` validation for an ASCII label (already lowercased here):
/// an `xn--` label must punycode-decode to a valid label.
fn ulabel_ascii_valid(label: &str) -> bool {
    let lowered = label.to_ascii_lowercase();
    if let Some(rest) = lowered.strip_prefix("xn--") {
        if rest.is_empty() || rest.ends_with('-') {
            return false;
        }
        match punycode_decode(rest) {
            Some(decoded) => check_label_2008(&decoded),
            None => false,
        }
    } else {
        check_label_2008(&lowered)
    }
}

fn alabel_2008(label: &str) -> Option<String> {
    if label.chars().count() > 1024 {
        return None;
    }
    if label.is_ascii() {
        if !ulabel_ascii_valid(label) || label.len() > 63 {
            return None;
        }
        return Some(label.to_owned());
    }
    if !check_label_2008(label) {
        return None;
    }
    let encoded = format!("xn--{}", punycode_encode(label));
    (encoded.len() <= 63).then_some(encoded)
}

/// `idna.encode(s, strict=True, std3_rules=True)` from the reference
/// `idna` package (the `std3_rules` flag only affects its UTS46 path,
/// which urllib3 does not select).
fn idna2008_encode(s: &str) -> Option<String> {
    if s.chars().count() > 1024 || s.chars().count() > 254 || s.is_empty() {
        return None;
    }
    let mut labels: Vec<&str> = s.split('.').collect();
    let mut trailing = false;
    if labels.last().is_some_and(|l| l.is_empty()) {
        labels.pop();
        trailing = true;
    }
    let mut out_labels = Vec::with_capacity(labels.len());
    for label in labels {
        out_labels.push(alabel_2008(label)?);
    }
    let mut result = out_labels.join(".");
    if trailing {
        result.push('.');
    }
    let limit = if trailing { 254 } else { 253 };
    (result.len() <= limit).then_some(result)
}

#[cfg(test)]
#[path = "transport_behavior_tests.rs"]
mod behavior_tests;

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
    async fn plaintext_peer_on_https_is_a_tls_failure() {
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

    /// Throwaway synthetic CA and `provider.test` leaf, generated per run
    /// with the openssl CLI (no key material is committed).
    struct TestPki {
        dir: std::path::PathBuf,
        ca: rustls::pki_types::CertificateDer<'static>,
        leaf: rustls::pki_types::CertificateDer<'static>,
        key: Vec<u8>,
    }
    impl Drop for TestPki {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    fn test_pki() -> TestPki {
        let dir = std::env::temp_dir().join(format!("bth-tls-test-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir(&dir).unwrap();
        let run = |args: &[&str]| {
            let status = std::process::Command::new("openssl")
                .args(args)
                .current_dir(&dir)
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null())
                .status()
                .expect("openssl CLI is required for TLS tests");
            assert!(status.success(), "openssl {args:?}");
        };
        let ec = [
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
        ];
        run(&[
            &["req", "-x509"][..],
            &ec[..],
            &[
                "-days",
                "1",
                "-subj",
                "/CN=synthetic-test-ca",
                "-keyout",
                "ca.key",
                "-out",
                "ca.pem",
                "-addext",
                "basicConstraints=critical,CA:TRUE",
                "-addext",
                "keyUsage=critical,keyCertSign",
            ],
        ]
        .concat());
        run(&[
            &["req"][..],
            &ec[..],
            &[
                "-subj",
                "/CN=provider.test",
                "-keyout",
                "leaf.key",
                "-out",
                "leaf.csr",
            ],
        ]
        .concat());
        std::fs::write(
            dir.join("leaf.ext"),
            "subjectAltName=DNS:provider.test\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n",
        )
        .unwrap();
        run(&[
            "x509",
            "-req",
            "-in",
            "leaf.csr",
            "-CA",
            "ca.pem",
            "-CAkey",
            "ca.key",
            "-CAcreateserial",
            "-days",
            "1",
            "-extfile",
            "leaf.ext",
            "-out",
            "leaf.pem",
        ]);
        run(&["x509", "-in", "ca.pem", "-outform", "DER", "-out", "ca.der"]);
        run(&[
            "x509", "-in", "leaf.pem", "-outform", "DER", "-out", "leaf.der",
        ]);
        // `pkcs8 -topk8` writes PKCS#8 on every OpenSSL version; `pkey -outform DER`
        // emits SEC1 on some 3.0 builds, which `PrivateKeyDer::Pkcs8` rejects.
        run(&[
            "pkcs8",
            "-topk8",
            "-nocrypt",
            "-in",
            "leaf.key",
            "-outform",
            "DER",
            "-out",
            "leaf.key.der",
        ]);
        let read = |name: &str| std::fs::read(dir.join(name)).unwrap();
        TestPki {
            ca: read("ca.der").into(),
            leaf: read("leaf.der").into(),
            key: read("leaf.key.der"),
            dir,
        }
    }

    /// One TLS connection on loopback; returns the SNI name and request head.
    async fn serve_tls_once(pki: &TestPki) -> (u16, JoinHandle<Option<(String, String)>>) {
        #[allow(deprecated)]
        let provider = Arc::new(rustls::crypto::ring::default_provider());
        let key = rustls::pki_types::PrivateKeyDer::Pkcs8(pki.key.clone().into());
        let config = rustls::ServerConfig::builder_with_provider(provider)
            .with_safe_default_protocol_versions()
            .unwrap()
            .with_no_client_auth()
            .with_single_cert(vec![pki.leaf.clone()], key)
            .unwrap();
        let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(config));
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let task = tokio::spawn(async move {
            let (socket, _) = listener.accept().await.unwrap();
            let mut tls = acceptor.accept(socket).await.ok()?;
            let sni = tls.get_ref().1.server_name().unwrap_or_default().to_owned();
            let mut seen = Vec::new();
            let mut buf = [0u8; 4096];
            while !seen.windows(4).any(|w| w == b"\r\n\r\n") {
                let n = tls.read(&mut buf).await.ok()?;
                if n == 0 {
                    return None;
                }
                seen.extend_from_slice(&buf[..n]);
            }
            let _ = tls
                .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                .await;
            let _ = tls.flush().await;
            Some((sni, String::from_utf8_lossy(&seen).into_owned()))
        });
        (port, task)
    }

    async fn tls_post(
        host: &str,
        port: u16,
        roots: Option<&TestPki>,
    ) -> Result<UpstreamResponse, TransportError> {
        let endpoint = Endpoint::new(Scheme::Https, host, Some(port), "/v1/chat/completions");
        let b = budget(Duration::from_secs(5));
        let config = match roots {
            Some(pki) => {
                let mut store = rustls::RootCertStore::empty();
                store.add(pki.ca.clone()).unwrap();
                Arc::new(tls_config_with(store))
            }
            None => tls_config(),
        };
        // Pinned to loopback: the connection target is the vetted address,
        // while certificate and SNI checks still use the endpoint host name.
        post_with_tls(
            PostRequest {
                endpoint: &endpoint,
                headers: &[],
                body: Vec::new(),
                timeout: Duration::from_secs(2),
                budget: &b,
                pinned: Some(&["127.0.0.1".parse().unwrap()]),
            },
            config,
        )
        .await
    }

    #[tokio::test]
    async fn pinned_tls_verifies_the_endpoint_host_name() {
        let pki = test_pki();
        let (port, server) = serve_tls_once(&pki).await;
        let response = tls_post("provider.test", port, Some(&pki)).await.unwrap();
        assert_eq!(response.status, 200);
        let (sni, head) = server.await.unwrap().expect("TLS request served");
        assert_eq!(sni, "provider.test");
        assert!(
            head.to_ascii_lowercase()
                .contains(&format!("\r\nhost: provider.test:{port}\r\n")),
            "{head}"
        );
    }

    #[tokio::test]
    async fn host_name_mismatch_and_untrusted_roots_are_tls_failures() {
        let pki = test_pki();
        let (port, server) = serve_tls_once(&pki).await;
        let mismatch = tls_post("other.test", port, Some(&pki)).await;
        assert!(
            matches!(mismatch, Err(TransportError::Tls)),
            "{:?}",
            mismatch.err()
        );
        assert!(server.await.unwrap().is_none());
        // The bundled webpki roots do not trust the synthetic CA.
        let (port, server) = serve_tls_once(&pki).await;
        let untrusted = tls_post("provider.test", port, None).await;
        assert!(
            matches!(untrusted, Err(TransportError::Tls)),
            "{:?}",
            untrusted.err()
        );
        assert!(server.await.unwrap().is_none());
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

    /// Expected values recorded from the reference interpreter (3.11.15):
    /// the node name CPython's `socket.getaddrinfo` passes to libc (the
    /// stdlib `idna` codec), observed behind an `LD_PRELOAD` logger.
    #[test]
    fn idna2003_encoding_matches_python_getaddrinfo() {
        for (host, expected) in [
            (
                "\u{FF4C}\u{FF4F}\u{FF43}\u{FF41}\u{FF4C}\u{FF48}\u{FF4F}\u{FF53}\u{FF54}",
                Some("localhost"),
            ),
            ("münchen.example", Some("xn--mnchen-3ya.example")),
            ("faß.example", Some("fass.example")),
            ("straße.example", Some("strasse.example")),
            ("ς.example", Some("xn--4xa.example")),
            ("Σ.example", Some("xn--4xa.example")),
            ("ＭÜＮＣＨＥＮ.example", Some("xn--mnchen-3ya.example")),
            ("bücher.example", Some("xn--bcher-kva.example")),
            ("☃.example", Some("xn--n3h.example")),
            ("ﬀ.example", Some("ff.example")),
            ("local\u{301}host", Some("xn--locahost-7mb")),
            ("a\u{200D}b.example", Some("ab.example")),
            ("\u{200D}.example", None),
            ("EXAMPLE.COM", Some("EXAMPLE.COM")),
            ("EXAMPLE.münchen.com", Some("EXAMPLE.xn--mnchen-3ya.com")),
            ("a_b.example", Some("a_b.example")),
            ("-bad.example", Some("-bad.example")),
            ("a..b", None),
            ("example.com.", Some("example.com.")),
            ("example.com..", None),
            (".example.com", None),
            (
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.example",
                None,
            ),
            (
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.example",
                Some("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.example"),
            ),
            ("exa mple.com", Some("exa mple.com")),
            ("é", Some("xn--9ca")),
            ("\u{301}\u{61}bc.example", Some("xn--abc-jdc.example")),
            ("münchen\u{3002}example", Some("xn--mnchen-3ya.example")),
            ("münchen\u{FF0E}example", Some("xn--mnchen-3ya.example")),
            ("exam\u{AD}ple.com", Some("example.com")),
            ("fe80::1%lo", Some("fe80::1%lo")),
            ("::1", Some("::1")),
            ("xn--mnchen-3ya.example", Some("xn--mnchen-3ya.example")),
            ("", Some("")),
        ] {
            assert_eq!(
                idna2003_encode(host),
                expected.map(str::to_owned),
                "{host:?}"
            );
        }
    }

    /// Expected values recorded from `urllib3.util.url.parse_url`
    /// (urllib3 2.8.0, reference interpreter 3.11.15).
    #[test]
    fn wire_host_encoding_matches_urllib3() {
        for (host, expected) in [
            ("münchen.example", Some("xn--mnchen-3ya.example")),
            ("faß.example", Some("xn--fa-hia.example")),
            ("straße.example", Some("xn--strae-oqa.example")),
            ("ς.example", Some("xn--3xa.example")),
            ("Σ.example", Some("xn--4xa.example")),
            ("ΣΣ.example", Some("xn--3xab.example")),
            ("ΟΣ.example", Some("xn--0xag.example")),
            ("bücher.example", Some("xn--bcher-kva.example")),
            ("☃.example", None),
            ("ﬀ.example", None),
            ("ＭÜＮＣＨＥＮ.example", None),
            (
                "\u{FF4C}\u{FF4F}\u{FF43}\u{FF41}\u{FF4C}\u{FF48}\u{FF4F}\u{FF53}\u{FF54}",
                None,
            ),
            ("my_host.example", Some("my_host.example")),
            ("-bad.example", Some("-bad.example")),
            ("bad-.example", Some("bad-.example")),
            ("ab--cd.example", Some("ab--cd.example")),
            ("xn--invalid_puny.example", Some("xn--invalid_puny.example")),
            ("xn--.example", Some("xn--.example")),
            ("xn--a.example", Some("xn--a.example")),
            ("EXAMPLE.COM", Some("example.com")),
            ("example.com.", Some("example.com.")),
            ("example.com..", Some("example.com..")),
            ("a..b", Some("a..b")),
            (".example.com", Some(".example.com")),
            ("a%20b.example", Some("a%20b.example")),
            ("a%2fb.example", Some("a%2Fb.example")),
            ("a%41b.example", Some("aab.example")),
            ("a%zzb.example", None),
            ("a%.example", None),
            ("münchen\u{3002}example", None),
            (
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.example",
                Some("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.example"),
            ),
            ("010.0.0.1", Some("010.0.0.1")),
            ("999.999.999.999", Some("999.999.999.999")),
            ("1.2.3", Some("1.2.3")),
            ("1.2.3.4.5", Some("1.2.3.4.5")),
            ("exa mple.com", None),
            ("\u{301}abc.example", None),
            ("abc\u{301}.example", None),
            ("a\u{200D}.example", None),
            ("a\u{200C}b.example", None),
            ("l\u{B7}l.example", Some("xn--ll-0ea.example")),
            ("\u{5D0}\u{5F3}.example", Some("xn--4db4e.example")),
            ("\u{30A2}\u{30FB}.example", Some("xn--cckzj.example")),
            ("\u{212A}.example", Some("k.example")),
            ("xn--\u{212A}abc.example", None),
            ("İ.example", Some("xn--i-9bb.example")),
            ("faß.example.", Some("xn--fa-hia.example.")),
            ("fe80::1%25eth0", Some("fe80::1%eth0")),
            ("fe80::1%eth0", Some("fe80::1%eth0")),
            ("FE80::1%ETH0", Some("fe80::1%ETH0")),
            ("2001:DB8::7", Some("2001:db8::7")),
        ] {
            assert_eq!(
                wire_host_encode(host),
                expected.map(str::to_owned),
                "{host:?}"
            );
        }
    }

    #[tokio::test]
    async fn bounded_resolve_encodes_idna2003_hosts() {
        let slots = Arc::new(Semaphore::new(2));
        let addresses = bounded_resolve(
            "\u{FF4C}\u{FF4F}\u{FF43}\u{FF41}\u{FF4C}\u{FF48}\u{FF4F}\u{FF53}\u{FF54}",
            443,
            None,
            &slots,
        )
        .await
        .expect("fullwidth localhost resolves via the IDNA2003 encoding");
        assert!(
            addresses.contains(&"127.0.0.1".parse().unwrap()),
            "{addresses:?}"
        );
    }

    /// The pinned (custom-endpoint) path mirrors `deadline_http`: a host
    /// the wire encoding rewrites fails before any connection is made.
    #[tokio::test]
    async fn pinned_idna_host_fails_before_connecting() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let b = budget(Duration::from_secs(5));
        for host in ["münchen.example", "fe80::1%25eth0"] {
            let endpoint = Endpoint::new(Scheme::Https, host, Some(port), "/v1/chat/completions");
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
                matches!(result, Err(TransportError::Connect)),
                "{host}: {:?}",
                result.err()
            );
            assert!(
                tokio::time::timeout(Duration::from_millis(200), listener.accept())
                    .await
                    .is_err(),
                "{host} must not reach the connect step"
            );
        }
    }

    /// A host urllib3 cannot prepare fails as `InvalidUrl` before DNS.
    #[tokio::test]
    async fn unpreparable_wire_host_is_invalid_url() {
        let endpoint = Endpoint::new(Scheme::Http, "☃.example", Some(9), "/v1/chat/completions");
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
            matches!(result, Err(TransportError::InvalidUrl)),
            "{:?}",
            result.err()
        );
    }
}
