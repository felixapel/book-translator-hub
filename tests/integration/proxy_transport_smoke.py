"""Run inside the release image with a disposable CA bundle mounted by the smoke gate."""
import hashlib
import http.client
import ssl
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess

from edge_trust_smoke import start_thread_server, stop_process, wait_listener


class Upstream(BaseHTTPRequestHandler):
    def do_GET(self):
        self._reply(self.headers.get("Cookie", "").encode())

    def do_POST(self):
        remaining = int(self.headers["Content-Length"])
        digest = hashlib.sha256()
        while remaining:
            block = self.rfile.read(min(remaining, 64 * 1024))
            if not block:
                raise EOFError("incomplete reader upload")
            digest.update(block)
            remaining -= len(block)
        self._reply(digest.hexdigest().encode())

    def _reply(self, body):
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def request(path, **kwargs):
    conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=15)
    try:
        conn.request(kwargs.pop("method", "GET"), path, **kwargs)
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def run():
    from proxy.render_config import render_outputs

    nginx = Path("/tmp/nginx")
    for folder in ("client_temp", "proxy_temp", "fastcgi_temp", "uwsgi_temp", "scgi_temp"):
        (nginx / folder).mkdir(parents=True, exist_ok=True)
    env = {
        "BT_BROWSER_AUTH_MODE": "reader_session", "BT_BROWSER_CREDENTIALS": "same-origin",
        "BT_READER_TYPE": "cwa", "BT_READER_VERSION": "4.0.6",
        "BT_READER_CONTRACT_VERSION": "cwa-epub-v1", "BT_PROXY_PORT": "8080",
        "BT_UI_VERSION": "1.0", "BT_CWA_MAX_BODY_SIZE": "2g",
        "BT_CWA_IDENTITY_HEADER": "Remote-User", "BT_PUBLIC_ORIGIN": "https://books.test",
        "BT_SESSION_COOKIE_NAME": "__Host-bt+session",
    }
    for cert, host, status in (
        ("trusted", "reader.test", 200), ("untrusted", "reader.test", 502),
        ("trusted", "127.0.0.1", 502),
    ):
        with ExitStack() as stack:
            server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(f"/fixture-certs/{cert}.crt", f"/fixture-certs/{cert}.key")
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
            start_thread_server(stack, server)
            url = f"https://{host}:{server.server_port}"
            render_outputs(Path("/app/proxy/nginx.conf.template"), nginx / "proxy.conf",
                           nginx / "browser-config.json",
                           {**env, "BT_READER_UPSTREAM": url, "BT_API_UPSTREAM": url})
            proxy = subprocess.Popen(["nginx", "-c", "/app/proxy/nginx-main.conf",
                                      "-e", "/dev/stderr", "-g", "daemon off;"])
            stack.callback(stop_process, proxy)
            wait_listener(8080, proxy)
            assert request("/")[0] == status, (cert, host, "reader")
            code, body = request("/bt-api/check", headers={
                "Cookie": "other=ignore; __Host-bt+session=example"
            })
            assert code == status, (cert, host, "API", code)
            if code == 200:
                assert body == b"__Host-bt+session=example", body
                # One MiB above the standard split proxy's entire tmpfs.
                block = b"u" * (1024 * 1024)
                digest = hashlib.sha256()
                def upload():
                    for _ in range(65):
                        digest.update(block)
                        yield block
                code, body = request("/upload", method="POST", body=upload(),
                                     headers={"Content-Length": str(65 * len(block))})
                assert (code, body) == (200, digest.hexdigest().encode()), code
    print("TLS trust, upstream names, literal session cookies and 65 MiB upload passed")


if __name__ == "__main__":
    run()
