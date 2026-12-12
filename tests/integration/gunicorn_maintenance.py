"""Rehearse the Python maintenance server on an inherited loopback socket."""

from contextlib import contextmanager
import http.client
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest


def app(environ, start_response):
    """Synthetic WSGI endpoint. Never loads operator or book data."""
    if environ["PATH_INFO"] == "/stream":
        start_response("200 OK", [("Content-Type", "text/event-stream")])
        yield b"data: start\n\n"
        deadline = time.monotonic() + 8
        while not Path("finish").exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("test did not release stream")
            time.sleep(0.01)
        yield b"data: done\n\n"
        return
    if environ["PATH_INFO"] == "/blocked":
        time.sleep(15)
    data = environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or "0"))
    body = environ["wsgi.url_scheme"].encode() + b":" + data
    start_response("200 OK", [("Content-Length", str(len(body))), ("X-Worker", str(os.getpid()))])
    yield body


@contextmanager
def worker(*, threads=8, timeout=120):
    with tempfile.TemporaryDirectory() as work, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        fd = listener.fileno()
        with open(Path(work, "server.log"), "w+") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "gunicorn", "--bind", f"fd://{fd}",
                 "--workers", "1", "--threads", str(threads), "--timeout", str(timeout),
                 "--graceful-timeout", "6", "gunicorn_maintenance:app"],
                cwd=work, pass_fds=(fd,), stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True,
                env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1",
                     "PYTHONPATH": str(Path(__file__).resolve().parent)},
            )
            try:
                yield listener.getsockname()[1], process, Path(work)
            except Exception:
                log.seek(0)
                print(log.read()[-2000:], file=sys.stderr)
                raise
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=3)
                        raise


class MaintenanceServerTests(unittest.TestCase):
    def test_proxy_framing_keepalive_and_admitted_stream_during_term(self):
        with worker() as (port, process, root):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            self.addCleanup(conn.close)
            payload = "Café 🌱".encode()
            conn.request("POST", "/", payload, {"X-Forwarded-Proto": "https"})
            first = conn.getresponse()
            self.assertEqual(first.read(), b"https:" + payload)
            keepalive = conn.sock
            self.assertIsNotNone(keepalive)
            conn.request("GET", "/")
            self.assertIs(conn.sock, keepalive)
            self.assertEqual(conn.getresponse().read(), b"http:")
            conn.request("GET", "/stream")
            stream = conn.getresponse()
            self.assertEqual(stream.getheader("Content-Type"), "text/event-stream")
            self.assertEqual(stream.readline(), b"data: start\n")
            process.terminate()
            time.sleep(0.2)
            self.assertIsNone(process.poll())
            (root / "finish").touch()
            self.assertEqual(stream.read(), b"\ndata: done\n\n")
            conn.close()
            self.assertEqual(process.wait(timeout=8), 0)

    def test_silent_worker_timeout_replaces_worker(self):
        # Sync workers stop heartbeating while blocked. In the production
        # threaded worker, request deadlines remain the app's responsibility.
        with worker(threads=1, timeout=2) as (port, process, _):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=9)
            self.addCleanup(conn.close)
            conn.request("GET", "/")
            response = conn.getresponse()
            original = response.getheader("X-Worker")
            self.assertEqual(response.read(), b"http:")
            conn.request("GET", "/blocked")
            try:
                failed = conn.getresponse()
            except (http.client.RemoteDisconnected, ConnectionResetError):
                pass
            else:
                self.assertGreaterEqual(failed.status, 500)
                failed.read()
            conn.close()
            self.assertIsNone(process.poll())
            conn.request("GET", "/")
            recovered = conn.getresponse()
            self.assertEqual(recovered.read(), b"http:")
            self.assertNotEqual(recovered.getheader("X-Worker"), original)


if __name__ == "__main__":
    unittest.main()
