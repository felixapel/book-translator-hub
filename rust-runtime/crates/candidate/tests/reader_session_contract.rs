//! The reader-session probe over the production authority transport. The
//! reference sends the probe through a proxy-isolated, redirect-free session
//! whose only request headers are `Accept`, the one credential,
//! `X-Forwarded-For` and (when present) `User-Agent`; `User-Agent` is omitted
//! rather than synthesized when the browser sent none. A loopback socket
//! stands in for the identity authority.
use axum::http::{HeaderMap, HeaderName, HeaderValue};
use bth_candidate::{
    auth::{Binding, HttpAuthority},
    config::Environment,
    reader_session::{Broker, BrokerError, BrokerSettings},
};
use std::sync::Arc;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
    task::JoinHandle,
};

const ORIGIN: &str = "https://books.example.test";

/// Serve `responses` one connection each and return the raw requests seen.
async fn authority(responses: Vec<Vec<u8>>) -> (u16, JoinHandle<Vec<String>>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let task = tokio::spawn(async move {
        let mut seen = Vec::new();
        for response in responses {
            let (mut socket, _) = listener.accept().await.unwrap();
            let mut request = Vec::new();
            let mut buffer = [0u8; 1024];
            while !request.windows(4).any(|w| w == b"\r\n\r\n") {
                let n = socket.read(&mut buffer).await.unwrap();
                if n == 0 {
                    break;
                }
                request.extend_from_slice(&buffer[..n]);
            }
            seen.push(String::from_utf8_lossy(&request).into_owned());
            socket.write_all(&response).await.unwrap();
            socket.shutdown().await.ok();
        }
        seen
    });
    (port, task)
}

fn json_response(status: &str, body: &str) -> Vec<u8> {
    format!(
        "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nSet-Cookie: must-not-be-forwarded=1\r\nConnection: close\r\n\r\n{body}",
        body.len()
    )
    .into_bytes()
}

fn broker(kind: &str, port: u16) -> Broker {
    let (url, version) = match kind {
        "kavita" => (format!("http://127.0.0.1:{port}/api/Account"), "0.9.0.2"),
        _ => (format!("http://127.0.0.1:{port}/ajax/emailstat"), "4.0.6"),
    };
    let env = Environment::from([
        ("BT_READER_TYPE".to_owned(), kind.to_owned()),
        ("BT_READER_AUTH_URL".to_owned(), url),
        ("BT_READER_VERSION".to_owned(), version.to_owned()),
        (
            "BT_READER_CONNECTOR_ID".to_owned(),
            "01234567-89ab-4cde-8123-0123456789ab".to_owned(),
        ),
        ("BT_PUBLIC_ORIGIN".to_owned(), ORIGIN.to_owned()),
        ("BT_READER_AUTH_TIMEOUT_SECONDS".to_owned(), "5".to_owned()),
    ]);
    Broker::new(
        BrokerSettings::parse(&env).unwrap(),
        [b's'; 32],
        [b's'; 32],
        Arc::new(HttpAuthority),
    )
}

fn headers(pairs: &[(&str, &str)]) -> HeaderMap {
    let mut map = HeaderMap::new();
    for (name, value) in pairs {
        map.append(
            HeaderName::from_bytes(name.as_bytes()).unwrap(),
            HeaderValue::from_bytes(value.as_bytes()).unwrap(),
        );
    }
    map
}

/// Request line plus lower-cased header names and values, minus the
/// transport-managed `host`, `connection` and `accept-encoding`.
fn parse(raw: &str) -> (String, Vec<(String, String)>) {
    let mut lines = raw.split("\r\n");
    let request_line = lines.next().unwrap().to_owned();
    let headers = lines
        .take_while(|line| !line.is_empty())
        .map(|line| {
            let (name, value) = line.split_once(':').unwrap();
            (name.to_ascii_lowercase(), value.trim().to_owned())
        })
        .filter(|(name, _)| !matches!(name.as_str(), "host" | "connection" | "accept-encoding"))
        .collect();
    (request_line, headers)
}

fn pairs(list: &[(&str, &str)]) -> Vec<(String, String)> {
    list.iter()
        .map(|(n, v)| ((*n).to_owned(), (*v).to_owned()))
        .collect()
}

#[tokio::test]
async fn kavita_probe_sends_only_accept_credential_binding_and_present_user_agent() {
    let body = r#"{"id":7,"kavitaVersion":"0.9.0.2"}"#;
    let (port, task) = authority(vec![
        json_response("200 OK", body),
        json_response("200 OK", body),
    ])
    .await;
    let broker = broker("kavita", port);
    let origin = ("origin", ORIGIN);
    let ambient = ("cookie", "theme=dark; __Host-bt-session=old-token");
    let bearer = ("authorization", "Bearer access-token");
    let with_agent = Binding {
        remote_addr: "2001:DB8:0:0:0:0:0:7".into(),
        user_agent: Some("Reader/1.0".into()),
    };
    let without_agent = Binding {
        remote_addr: "203.0.113.9".into(),
        user_agent: None,
    };
    broker
        .exchange(&headers(&[origin, bearer, ambient]), &with_agent)
        .await
        .unwrap();
    broker
        .exchange(&headers(&[origin, bearer, ambient]), &without_agent)
        .await
        .unwrap();
    let seen = task.await.unwrap();
    let (line, first) = parse(&seen[0]);
    assert_eq!(line, "GET /api/Account HTTP/1.1");
    assert_eq!(
        first,
        pairs(&[
            ("accept", "application/json"),
            ("authorization", "Bearer access-token"),
            ("x-forwarded-for", "2001:db8::7"),
            ("user-agent", "Reader/1.0"),
        ])
    );
    let (line, second) = parse(&seen[1]);
    assert_eq!(line, "GET /api/Account HTTP/1.1");
    assert_eq!(
        second,
        pairs(&[
            ("accept", "application/json"),
            ("authorization", "Bearer access-token"),
            ("x-forwarded-for", "203.0.113.9"),
        ])
    );
}

#[tokio::test]
async fn cwa_probe_forwards_only_the_allowlisted_cookies() {
    let (port, task) = authority(vec![json_response("200 OK", "[]")]).await;
    let broker = broker("cwa", port);
    broker
        .exchange(
            &headers(&[
                ("origin", ORIGIN),
                (
                    "cookie",
                    "cf_clearance=cloudflare; remember_token=two; session=one",
                ),
            ]),
            &Binding {
                remote_addr: "203.0.113.9".into(),
                user_agent: Some("Reader/1.0".into()),
            },
        )
        .await
        .unwrap();
    let seen = task.await.unwrap();
    let (line, request) = parse(&seen[0]);
    assert_eq!(line, "GET /ajax/emailstat HTTP/1.1");
    assert_eq!(
        request,
        pairs(&[
            ("accept", "application/json"),
            ("cookie", "session=one; remember_token=two"),
            ("x-forwarded-for", "203.0.113.9"),
            ("user-agent", "Reader/1.0"),
        ])
    );
}

#[tokio::test]
async fn authority_redirects_are_rejections_and_are_never_followed() {
    let redirect =
        b"HTTP/1.1 302 Found\r\nLocation: /login\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            .to_vec();
    // Only one connection is served: following the redirect would hang.
    let (port, task) = authority(vec![redirect]).await;
    let broker = broker("kavita", port);
    let result = broker
        .exchange(
            &headers(&[("origin", ORIGIN), ("authorization", "Bearer access-token")]),
            &Binding {
                remote_addr: "203.0.113.9".into(),
                user_agent: Some("Reader/1.0".into()),
            },
        )
        .await;
    assert_eq!(result.err(), Some(BrokerError::Rejected));
    assert_eq!(task.await.unwrap().len(), 1);
}

#[tokio::test]
async fn unreachable_authority_is_a_sanitized_unavailable() {
    // Bind then drop to learn a closed loopback port.
    let port = {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        listener.local_addr().unwrap().port()
    };
    let broker = broker("kavita", port);
    let result = broker
        .exchange(
            &headers(&[("origin", ORIGIN), ("authorization", "Bearer access-token")]),
            &Binding {
                remote_addr: "203.0.113.9".into(),
                user_agent: Some("Reader/1.0".into()),
            },
        )
        .await;
    assert_eq!(result.err(), Some(BrokerError::Unavailable));
}
