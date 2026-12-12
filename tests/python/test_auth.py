"""Authentication boundary contracts: fail closed, bounded, and tenant-safe."""

from __future__ import annotations

import threading
import time
import os
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import requests

from auth import (
    AuthConfigError,
    AuthRejected,
    AuthUnavailable,
    CwaSessionBinding,
    RequestAuthenticator,
    _ValidationCache,
)
from tests.python.test_cwa_strong_fixture import create_cwa_strong_app, session_cookie_from

os.environ.setdefault("BT_AUTH_MODE", "disabled")
os.environ.setdefault("BT_ALLOW_INSECURE_AUTH", "true")

import server


class FakeResponse:
    def __init__(
        self,
        status_code=200,
        content_type="application/json",
        body=b"[]",
        content_length=None,
    ):
        self.status_code = status_code
        self.headers = {"Content-Type": content_type}
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)
        self.body = body
        self.closed = False

    def iter_content(self, chunk_size=8192):
        for offset in range(0, len(self.body), chunk_size):
            yield self.body[offset : offset + chunk_size]

    def close(self):
        self.closed = True


class AuthenticationConfigTests(unittest.TestCase):
    def test_default_mode_is_fail_closed_token_auth(self):
        with self.assertRaises(AuthConfigError):
            RequestAuthenticator.from_environment({})

    def test_disabled_mode_must_be_explicit(self):
        with self.assertRaises(AuthConfigError):
            RequestAuthenticator.from_environment({"BT_AUTH_MODE": "disabled"})
        auth = RequestAuthenticator.from_environment({
            "BT_AUTH_MODE": "disabled",
            "BT_ALLOW_INSECURE_AUTH": "true",
        })
        identity = auth.authenticate({}, "127.0.0.1")
        self.assertEqual(identity.subject, "legacy-anonymous")
        self.assertEqual(auth.mode, "disabled")

    def test_invalid_mode_and_cwa_url_are_rejected_at_startup(self):
        with self.assertRaises(AuthConfigError):
            RequestAuthenticator.from_environment({"BT_AUTH_MODE": "magic"})
        with self.assertRaises(AuthConfigError):
            RequestAuthenticator.from_environment({
                "BT_AUTH_MODE": "cwa_session",
                "BT_CWA_AUTH_URL": "file:///etc/passwd",
            })
        for invalid_url in (
            "http://calibre-web:bad/ajax/emailstat",
            "http://calibre-web:8083/ping",
            "http://calibre-web:8083/ajax/emailstat?public=1",
        ):
            with self.subTest(invalid_url=invalid_url), self.assertRaises(AuthConfigError):
                RequestAuthenticator.from_environment({
                    "BT_AUTH_MODE": "cwa_session",
                    "BT_CWA_AUTH_URL": invalid_url,
                })
        with self.assertRaises(AuthConfigError):
            RequestAuthenticator.from_environment({
                "BT_AUTH_MODE": "cwa_session",
                "BT_CWA_AUTH_URL": "http://calibre-web:8083/ajax/emailstat",
                "BT_CWA_AUTH_MAX_RESPONSE_BYTES": "0",
            })
        with self.assertRaises(AuthConfigError):
            RequestAuthenticator.from_environment({
                "BT_AUTH_MODE": "cwa_session",
                "BT_CWA_AUTH_URL": "http://calibre-web:8083/ajax/emailstat",
                "BT_API_TOKEN": "unsafe operator token",
            })
        with self.assertRaises(AuthConfigError):
            RequestAuthenticator.from_environment({
                "BT_AUTH_MODE": "forwarded",
                "BT_IDENTITY_TRUSTED_PROXIES": "",
            })

    def test_startup_configuration_rejects_unsafe_or_malformed_values(self):
        cwa = "http://calibre-web:8083/ajax/emailstat"
        cases = (
            # Operator-supplied budgets must be finite positive numbers.
            ("BT_CWA_AUTH_TIMEOUT_SECONDS must be a finite positive number", lambda: (
                RequestAuthenticator(
                    mode="cwa_session", cwa_auth_url=cwa, cwa_timeout_seconds="soon"
                )
            )),
            ("BT_CWA_AUTH_TIMEOUT_SECONDS must be a finite positive number", lambda: (
                RequestAuthenticator(
                    mode="cwa_session", cwa_auth_url=cwa, cwa_timeout_seconds="0"
                )
            )),
            ("BT_CWA_AUTH_TIMEOUT_SECONDS must be a finite positive number", lambda: (
                RequestAuthenticator(
                    mode="cwa_session", cwa_auth_url=cwa, cwa_timeout_seconds="inf"
                )
            )),
            # Dirty authority URLs never reach a probe.
            ("BT_CWA_AUTH_URL must be a clean absolute URL", lambda: (
                RequestAuthenticator(mode="cwa_session", cwa_auth_url=f" {cwa}")
            )),
            ("BT_CWA_AUTH_URL must be a clean absolute URL", lambda: (
                RequestAuthenticator(mode="cwa_session", cwa_auth_url=f"{cwa}\n")
            )),
            # A short or non-binary tenant key cannot silently weaken tenants.
            ("CWA tenant key must contain at least 256 bits", lambda: (
                RequestAuthenticator(
                    mode="token", api_token="correct-horse", tenant_key=b"short"
                )
            )),
            ("CWA tenant key must contain at least 256 bits", lambda: (
                RequestAuthenticator(
                    mode="token", api_token="correct-horse", tenant_key="k" * 33
                )
            )),
            # reader_session without a broker is a startup error, not a fallback.
            ("reader_session mode requires a configured session broker", lambda: (
                RequestAuthenticator(mode="reader_session")
            )),
            ("BT_CWA_AUTH_URL is required in cwa_session mode", lambda: (
                RequestAuthenticator(mode="cwa_session")
            )),
            # Cookie names stay bounded and injectable-free.
            ("BT_CWA_AUTH_COOKIE_NAMES must contain 1-16 safe cookie names", lambda: (
                RequestAuthenticator(
                    mode="cwa_session", cwa_auth_url=cwa, cwa_cookie_names=()
                )
            )),
            ("BT_CWA_AUTH_COOKIE_NAMES must contain 1-16 safe cookie names", lambda: (
                RequestAuthenticator(
                    mode="cwa_session",
                    cwa_auth_url=cwa,
                    cwa_cookie_names=tuple(f"cookie-{index}" for index in range(17)),
                )
            )),
            ("BT_CWA_AUTH_COOKIE_NAMES must contain 1-16 safe cookie names", lambda: (
                RequestAuthenticator(
                    mode="cwa_session", cwa_auth_url=cwa, cwa_cookie_names=("bad name!",)
                )
            )),
            # Trusted-proxy networks must parse before any identity is honored.
            ("BT_IDENTITY_TRUSTED_PROXIES contains an invalid IP or CIDR", lambda: (
                RequestAuthenticator(
                    mode="token",
                    api_token="correct-horse",
                    identity_trusted_proxies=("not-an-ip",),
                )
            )),
            # Forwarded identity headers are bounded HTTP names.
            ("BT_FORWARDED_SUBJECT_HEADER must be a bounded HTTP header name", lambda: (
                RequestAuthenticator(
                    mode="token",
                    api_token="correct-horse",
                    forwarded_subject_header="Bad Header",
                )
            )),
            ("BT_FORWARDED_ROLES_HEADER must be empty or a bounded HTTP header name", lambda: (
                RequestAuthenticator(
                    mode="token",
                    api_token="correct-horse",
                    forwarded_roles_header="Bad Header",
                )
            )),
        )
        for fragment, construct in cases:
            with self.subTest(fragment=fragment), self.assertRaises(
                AuthConfigError
            ) as captured:
                construct()
            self.assertIn(fragment, str(captured.exception))

    def test_cors_configuration_accepts_only_exact_origins(self):
        self.assertEqual(
            server._validate_cors_origin("https://books.example.test:8443"),
            "https://books.example.test:8443",
        )
        for origin in (
            "*",
            "https://books.example.test/path",
            "https://user@books.example.test",
            "https://books.example.test?query=1",
            "https://books.example.test:bad",
        ):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                server._validate_cors_origin(origin)


class TokenAuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.auth = RequestAuthenticator(mode="token", api_token="correct-horse")

    def test_missing_and_wrong_tokens_are_rejected(self):
        with self.assertRaises(AuthRejected):
            self.auth.authenticate({}, "127.0.0.1")
        with self.assertRaises(AuthRejected):
            self.auth.authenticate({"X-BT-Token": "wrong"}, "127.0.0.1")
        with self.assertRaises(AuthRejected):
            self.auth.authenticate({"X-BT-Token": "snowman-☃"}, "127.0.0.1")

    def test_configured_token_must_be_an_ascii_header_value(self):
        for invalid in ("contains space", "snowman-☃", "line\nbreak"):
            with self.subTest(invalid=invalid), self.assertRaises(AuthConfigError):
                RequestAuthenticator(mode="token", api_token=invalid)
        self.assertFalse(server._token_matches("snowman-☃", "operator-token"))

    def test_token_identity_is_opaque(self):
        identity = self.auth.authenticate(
            {"X-BT-Token": "correct-horse"}, "127.0.0.1"
        )
        self.assertTrue(identity.subject.startswith("token:"))
        self.assertNotIn("correct-horse", identity.subject)
        self.assertEqual(identity.roles, frozenset({"operator"}))

    def test_header_names_are_matched_case_insensitively(self):
        identity = self.auth.authenticate({"x-bt-token": "correct-horse"}, "127.0.0.1")
        self.assertTrue(identity.subject.startswith("token:"))


class ForwardedIdentityTests(unittest.TestCase):
    def setUp(self):
        self.auth = RequestAuthenticator(
            mode="forwarded",
            identity_trusted_proxies=("10.42.8.9/32", "127.0.0.1/32"),
        )

    def test_forwarded_mode_requires_exact_single_peer_addresses(self):
        for peer in ("10.42.0.0/16", "2001:db8::/64"):
            with self.subTest(peer=peer), self.assertRaises(AuthConfigError):
                RequestAuthenticator(
                    mode="forwarded",
                    identity_trusted_proxies=(peer,),
                )

    def test_direct_client_cannot_forge_identity_headers(self):
        with self.assertRaises(AuthRejected):
            self.auth.authenticate(
                {"X-BT-Subject": "admin", "X-BT-Roles": "admin"},
                "192.168.1.77",
            )

    def test_trusted_proxy_sets_opaque_subject_and_bounded_roles(self):
        identity = self.auth.authenticate(
            {"X-BT-Subject": "user@example.test", "X-BT-Roles": "reader, admin"},
            "10.42.8.9",
        )
        self.assertTrue(identity.subject.startswith("forwarded:"))
        self.assertNotIn("user@example.test", identity.subject)
        self.assertEqual(identity.roles, frozenset({"reader", "admin"}))

    def test_configured_identity_header_is_used_and_roles_can_be_disabled(self):
        auth = RequestAuthenticator.from_environment({
            "BT_AUTH_MODE": "forwarded",
            "BT_IDENTITY_TRUSTED_PROXIES": "10.42.8.9/32",
            "BT_FORWARDED_SUBJECT_HEADER": "X-authentik-uid",
            "BT_FORWARDED_ROLES_HEADER": "",
        })

        identity = auth.authenticate(
            {
                "X-authentik-uid": "stable-user-id",
                "X-authentik-groups": "admin",
            },
            "10.42.8.9",
        )

        self.assertTrue(identity.subject.startswith("forwarded:"))
        self.assertEqual(identity.roles, frozenset())

    def test_forwarded_request_must_arrive_without_browser_cookies(self):
        with self.assertRaises(AuthRejected):
            self.auth.authenticate(
                {
                    "X-BT-Subject": "user@example.test",
                    "Cookie": "authentik_session=must-be-stripped-at-edge",
                },
                "10.42.8.9",
            )

    def test_missing_or_malformed_subject_and_roles_are_rejected(self):
        for headers in (
            {},
            {"X-BT-Subject": "x\nspoof"},
            {"X-BT-Subject": "user", "X-BT-Roles": "reader,not a role"},
        ):
            with self.subTest(headers=headers), self.assertRaises(AuthRejected):
                self.auth.authenticate(headers, "127.0.0.1")

    def test_unparseable_peer_and_oversized_roles_header_are_rejected(self):
        with self.assertRaises(AuthRejected):
            self.auth.authenticate({"X-BT-Subject": "user@example.test"}, "not-an-ip")
        with self.assertRaises(AuthRejected):
            self.auth.authenticate({"X-BT-Subject": "user@example.test"}, None)
        with self.assertRaises(AuthRejected):
            self.auth.authenticate(
                {"X-BT-Subject": "user@example.test", "X-BT-Roles": "r" * 2049},
                "10.42.8.9",
            )


class CWASessionAuthenticationTests(unittest.TestCase):
    def make_auth(self, get, **overrides):
        return RequestAuthenticator(
            mode="cwa_session",
            cwa_auth_url="http://calibre-web:8083/ajax/emailstat",
            cwa_cookie_names=("session", "remember_token"),
            cwa_timeout_seconds=overrides.get("cwa_timeout_seconds", 0.5),
            cwa_cache_ttl_seconds=10,
            cwa_cache_max_entries=2,
            cwa_max_inflight=4,
            cwa_max_response_bytes=overrides.get("cwa_max_response_bytes", 1024),
            http_get=get,
        )

    @staticmethod
    def authenticate(
        authenticator,
        headers,
        remote_addr="127.0.0.1",
        *,
        cwa_remote_addr=None,
        user_agent="Test-Browser/1.0",
    ):
        return authenticator.authenticate(
            headers,
            remote_addr,
            cwa_binding=CwaSessionBinding(
                cwa_remote_addr=cwa_remote_addr or remote_addr,
                user_agent=user_agent,
            ),
        )

    @staticmethod
    def fixture_transport(client, *, remote_addr="172.30.39.4"):
        def get(_url, *, headers, **_kwargs):
            response = client.get(
                "/ajax/emailstat",
                headers=headers,
                environ_base={"REMOTE_ADDR": remote_addr},
            )
            return FakeResponse(
                status_code=response.status_code,
                content_type=response.content_type,
                body=response.data,
            )

        return get

    def test_cwa_v406_strong_fixture_requires_address_and_user_agent(self):
        client = create_cwa_strong_app().test_client(use_cookies=False)
        browser_user_agent = "Regression-Browser/1.0"
        observed_peer = "198.51.100.7"
        login = client.get(
            "/fixture/login",
            headers={
                "User-Agent": browser_user_agent,
                "X-Forwarded-For": observed_peer,
            },
            environ_base={"REMOTE_ADDR": "172.30.39.3"},
        )
        cookie = session_cookie_from(login)

        no_context = client.get(
            "/ajax/emailstat",
            headers={"Cookie": cookie},
            environ_base={"REMOTE_ADDR": "172.30.39.4"},
        )
        matching = client.get(
            "/ajax/emailstat",
            headers={
                "Cookie": cookie,
                "User-Agent": browser_user_agent,
                "X-Forwarded-For": observed_peer,
            },
            environ_base={"REMOTE_ADDR": "172.30.39.4"},
        )
        user_agent_only = client.get(
            "/ajax/emailstat",
            headers={"Cookie": cookie, "User-Agent": browser_user_agent},
            environ_base={"REMOTE_ADDR": "172.30.39.4"},
        )

        self.assertEqual(no_context.content_type, "text/html; charset=utf-8")
        self.assertEqual(matching.content_type, "application/json")
        self.assertEqual(user_agent_only.content_type, "text/html; charset=utf-8")

    def test_authenticator_replays_the_strong_session_binding(self):
        client = create_cwa_strong_app().test_client(use_cookies=False)
        browser_user_agent = "Regression-Browser/1.0"
        observed_peer = "198.51.100.7"
        login = client.get(
            "/fixture/login",
            headers={
                "User-Agent": browser_user_agent,
                "X-Forwarded-For": observed_peer,
            },
            environ_base={"REMOTE_ADDR": "172.30.39.3"},
        )
        cookie = session_cookie_from(login)
        auth = self.make_auth(self.fixture_transport(client))

        identity = self.authenticate(
            auth,
            {"Cookie": cookie},
            "172.30.39.3",
            cwa_remote_addr=observed_peer,
            user_agent=browser_user_agent,
        )

        self.assertTrue(identity.subject.startswith("cwa-session:"))

    def test_valid_session_forwards_only_selected_cookies_without_redirects(self):
        response = FakeResponse()
        get = mock.Mock(return_value=response)
        auth = self.make_auth(get)

        identity = self.authenticate(
            auth,
            {"Cookie": "ignored=private; session=session-secret; remember_token=remember"},
            "172.18.0.4",
        )

        self.assertTrue(identity.subject.startswith("cwa-session:"))
        self.assertNotIn("session-secret", identity.subject)
        get.assert_called_once_with(
            "http://calibre-web:8083/ajax/emailstat",
            headers={
                "Accept": "application/json",
                "Cookie": "session=session-secret; remember_token=remember",
                "X-Forwarded-For": "172.18.0.4",
                "User-Agent": "Test-Browser/1.0",
            },
            timeout=0.5,
            allow_redirects=False,
            stream=True,
        )
        self.assertTrue(response.closed)

    def test_success_must_match_the_cwa_task_list_contract(self):
        invalid_responses = (
            FakeResponse(body=b'{"authenticated": true}'),
            FakeResponse(body=b'["not-a-task-object"]'),
            FakeResponse(body=b"not-json"),
            FakeResponse(content_type="text/html", body=b"[]"),
        )
        for response in invalid_responses:
            with self.subTest(body=response.body, content_type=response.headers["Content-Type"]):
                auth = self.make_auth(mock.Mock(return_value=response))
                with self.assertRaises(AuthRejected):
                    self.authenticate(auth, {"Cookie": "session=wrong-endpoint"})

    def test_success_body_is_bounded_before_json_parsing(self):
        response = FakeResponse(body=b"[{}]", content_length=2048)
        auth = self.make_auth(
            mock.Mock(return_value=response), cwa_max_response_bytes=1024
        )
        with self.assertRaises(AuthUnavailable):
            self.authenticate(auth, {"Cookie": "session=oversized"})
        self.assertTrue(response.closed)

        response = FakeResponse(body=b"[" + (b" " * 1024) + b"]")
        auth = self.make_auth(
            mock.Mock(return_value=response), cwa_max_response_bytes=1024
        )
        with self.assertRaises(AuthUnavailable):
            self.authenticate(auth, {"Cookie": "session=streamed-oversized"})
        self.assertTrue(response.closed)

    def test_garbled_content_length_is_an_unavailable_authority(self):
        response = FakeResponse()
        response.headers["Content-Length"] = "many"
        auth = self.make_auth(mock.Mock(return_value=response))
        with self.assertRaises(AuthUnavailable):
            self.authenticate(auth, {"Cookie": "session=garbled-length"})
        self.assertTrue(response.closed)

    def test_streamed_body_has_an_absolute_deadline(self):
        class SlowDripResponse(FakeResponse):
            def iter_content(self, chunk_size=8192):
                del chunk_size
                yield b"["
                time.sleep(0.05)
                yield b"]"

        response = SlowDripResponse()
        auth = self.make_auth(
            mock.Mock(return_value=response), cwa_timeout_seconds=0.01
        )

        with self.assertRaises(AuthUnavailable):
            self.authenticate(auth, {"Cookie": "session=slow-drip"})

        self.assertTrue(response.closed)

    def test_missing_cookie_and_login_redirect_are_unauthorized(self):
        get = mock.Mock(return_value=FakeResponse(status_code=302, content_type="text/html"))
        auth = self.make_auth(get)
        with self.assertRaises(AuthRejected):
            self.authenticate(auth, {})
        get.assert_not_called()
        with self.assertRaises(AuthRejected):
            self.authenticate(auth, {"Cookie": "session=expired"})

    def test_upstream_failures_are_sanitized_as_unavailable(self):
        def failed(*_args, **_kwargs):
            raise requests.exceptions.ConnectionError("private upstream detail")

        auth = self.make_auth(failed)
        with self.assertRaises(AuthUnavailable) as captured:
            self.authenticate(auth, {"Cookie": "session=secret"})
        self.assertNotIn("private upstream detail", str(captured.exception))

        auth = self.make_auth(lambda *_args, **_kwargs: FakeResponse(status_code=500))
        with self.assertRaises(AuthUnavailable):
            self.authenticate(auth, {"Cookie": "session=secret"})

    def test_validation_is_cached_but_distinct_sessions_stay_isolated(self):
        get = mock.Mock(return_value=FakeResponse())
        auth = self.make_auth(get)
        first = self.authenticate(auth, {"Cookie": "session=one"})
        repeat = self.authenticate(auth, {"Cookie": "session=one"})
        second = self.authenticate(auth, {"Cookie": "session=two"})
        self.assertEqual(first.subject, repeat.subject)
        self.assertNotEqual(first.subject, second.subject)
        self.assertEqual(get.call_count, 2)

        self.authenticate(auth, {"Cookie": "session=three"})
        self.assertLessEqual(auth.cache_entries, 2)

    def test_validation_cache_is_scoped_to_the_strong_session_context(self):
        def context_sensitive_get(_url, *, headers, **_kwargs):
            if (
                headers.get("User-Agent") == "Browser-A/1.0"
                and headers.get("X-Forwarded-For") == "198.51.100.7"
            ):
                return FakeResponse()
            return FakeResponse(status_code=302, content_type="text/html")

        expected_subject = None
        rejected_contexts = (
            ("198.51.100.7", "Browser-B/1.0"),
            ("198.51.100.8", "Browser-A/1.0"),
        )
        for rejected_addr, rejected_user_agent in rejected_contexts:
            with self.subTest(
                rejected_addr=rejected_addr,
                rejected_user_agent=rejected_user_agent,
            ):
                positive_first = mock.Mock(side_effect=context_sensitive_get)
                auth = self.make_auth(positive_first)
                accepted = self.authenticate(
                    auth,
                    {"Cookie": "session=shared"},
                    cwa_remote_addr="198.51.100.7",
                    user_agent="Browser-A/1.0",
                )
                with self.assertRaises(AuthRejected):
                    self.authenticate(
                        auth,
                        {"Cookie": "session=shared"},
                        cwa_remote_addr=rejected_addr,
                        user_agent=rejected_user_agent,
                    )
                self.assertEqual(positive_first.call_count, 2)

                negative_first = mock.Mock(side_effect=context_sensitive_get)
                auth = self.make_auth(negative_first)
                with self.assertRaises(AuthRejected):
                    self.authenticate(
                        auth,
                        {"Cookie": "session=shared"},
                        cwa_remote_addr=rejected_addr,
                        user_agent=rejected_user_agent,
                    )
                recovered = self.authenticate(
                    auth,
                    {"Cookie": "session=shared"},
                    cwa_remote_addr="198.51.100.7",
                    user_agent="Browser-A/1.0",
                )
                self.assertEqual(negative_first.call_count, 2)
                expected_subject = expected_subject or accepted.subject
                self.assertEqual(accepted.subject, expected_subject)
                self.assertEqual(recovered.subject, expected_subject)

    def test_absent_and_empty_user_agents_are_distinct_on_the_wire(self):
        observed_user_agents = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                observed_user_agents.append(self.headers.get("User-Agent"))
                body = b"[]"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        authority = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=authority.serve_forever, daemon=True)
        thread.start()
        try:
            auth = RequestAuthenticator(
                mode="cwa_session",
                cwa_auth_url=(
                    f"http://127.0.0.1:{authority.server_port}/ajax/emailstat"
                ),
                cwa_cache_ttl_seconds=10,
                http_get=None,
            )
            absent = self.authenticate(
                auth,
                {"Cookie": "session=shared"},
                user_agent=None,
            )
            empty = self.authenticate(
                auth,
                {"Cookie": "session=shared"},
                user_agent="",
            )
        finally:
            authority.shutdown()
            authority.server_close()
            thread.join(2)

        self.assertEqual(absent.subject, empty.subject)
        self.assertEqual(observed_user_agents, [None, ""])

    def test_singleflight_coalesces_only_identical_strong_session_contexts(self):
        lock = threading.Lock()
        two_contexts_entered = threading.Event()
        release = threading.Event()
        calls = []

        def slow_get(_url, *, headers, **_kwargs):
            with lock:
                calls.append(
                    (headers.get("X-Forwarded-For"), headers.get("User-Agent"))
                )
                if len(calls) == 2:
                    two_contexts_entered.set()
            release.wait(2)
            return FakeResponse()

        auth = self.make_auth(slow_get)
        identities = []
        errors = []

        def validate(remote_addr, user_agent):
            try:
                identities.append(
                    self.authenticate(
                        auth,
                        {"Cookie": "session=shared"},
                        cwa_remote_addr=remote_addr,
                        user_agent=user_agent,
                    )
                )
            except Exception as exc:  # pragma: no cover - assertion evidence
                errors.append(exc)

        threads = [
            threading.Thread(target=validate, args=("198.51.100.7", "Browser-A/1.0")),
            threading.Thread(target=validate, args=("198.51.100.8", "Browser-B/1.0")),
        ]
        for thread in threads:
            thread.start()
        both_entered = two_contexts_entered.wait(1)
        release.set()
        for thread in threads:
            thread.join(2)

        self.assertTrue(both_entered)
        self.assertFalse(errors)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len({identity.subject for identity in identities}), 1)

    def test_invalid_strong_session_bindings_fail_before_the_probe(self):
        get = mock.Mock(return_value=FakeResponse())
        auth = self.make_auth(get)
        invalid_bindings = (
            None,
            CwaSessionBinding("198.51.100.7, 203.0.113.8", "Browser/1.0"),
            CwaSessionBinding(" 198.51.100.7", "Browser/1.0"),
            CwaSessionBinding("not-an-ip", "Browser/1.0"),
            CwaSessionBinding("198.51.100.7", "Browser\rInjected"),
            CwaSessionBinding("198.51.100.7", "Browser-☃"),
            CwaSessionBinding("198.51.100.7", "A" * 4097),
        )

        for binding in invalid_bindings:
            with self.subTest(binding=binding), self.assertRaises(AuthRejected):
                auth.authenticate(
                    {"Cookie": "session=secret"},
                    "127.0.0.1",
                    cwa_binding=binding,
                )

        get.assert_not_called()

    def test_authority_transport_applies_remaining_time_to_buffered_reads(self):
        import socket
        from deadline_http import AuthorityDeadline, _DeadlineSocket

        reader, writer = socket.socketpair()
        self.addCleanup(reader.close)
        self.addCleanup(writer.close)
        clock = mock.Mock(return_value=4.75)
        wrapped = _DeadlineSocket(reader, AuthorityDeadline(5, clock), 2)
        with wrapped.makefile("rb") as stream:
            writer.sendall(b"ok")
            self.assertEqual(stream.read(2), b"ok")
            self.assertAlmostEqual(reader.gettimeout(), 0.25)
            clock.return_value = 5
            with self.assertRaises(TimeoutError):
                stream.read(1)

    def test_real_authority_clients_read_through_the_absolute_deadline(self):
        from deadline_http import _DeadlineSocket
        from reader_session import ReaderSessionBroker

        class Authority(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"id":7,"kavitaVersion":"0.9.0.2"}' if self.path == "/api/Account" else b"[]"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        authority = ThreadingHTTPServer(("127.0.0.1", 0), Authority)
        thread = threading.Thread(target=authority.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(authority.server_close)
        self.addCleanup(authority.shutdown)
        url = f"http://127.0.0.1:{authority.server_port}"
        legacy = RequestAuthenticator(mode="cwa_session", cwa_auth_url=url + "/ajax/emailstat",
                                      cwa_timeout_seconds=1)
        broker = ReaderSessionBroker(
            reader_type="kavita", reader_version="0.9.0.2", auth_url=url + "/api/Account",
            connector_id="01234567-89ab-4cde-8123-0123456789ab", secret_key=b"s" * 32,
            public_origin="https://books.example.test", timeout_seconds=1,
        )
        original = _DeadlineSocket._before_io
        timeouts = []

        def observe(sock):
            original(sock)
            timeouts.append(sock.gettimeout())

        for call in (
            lambda: self.authenticate(legacy, {"Cookie": "session=fixture"}),
            lambda: broker.exchange({"Origin": broker.public_origin, "Authorization": "Bearer fixture"},
                                    CwaSessionBinding("127.0.0.1", "fixture")),
        ):
            with self.subTest(call=call), mock.patch.object(_DeadlineSocket, "_before_io", observe):
                timeouts.clear()
                call()
                self.assertTrue(timeouts)
                self.assertTrue(all(0 < window < 1 for window in timeouts))
                self.assertEqual(timeouts, sorted(timeouts, reverse=True))

    def test_default_transport_ignores_environment_proxies_and_closes_session(self):
        response = FakeResponse()
        fake_session = mock.Mock()
        fake_session.trust_env = True
        fake_session.get.return_value = response
        auth = self.make_auth(None)

        with mock.patch.object(requests, "Session", return_value=fake_session):
            identity = self.authenticate(auth, {"Cookie": "session=direct-only"})

        self.assertTrue(identity.subject.startswith("cwa-session:"))
        self.assertFalse(fake_session.trust_env)
        fake_session.get.assert_called_once()
        fake_session.close.assert_called_once()
        self.assertTrue(response.closed)

    def test_concurrent_validation_is_coalesced(self):
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def slow_get(*_args, **_kwargs):
            calls.append(1)
            entered.set()
            release.wait(2)
            return FakeResponse()

        auth = self.make_auth(slow_get)
        identities = []
        errors = []

        def validate():
            try:
                identities.append(
                    self.authenticate(auth, {"Cookie": "session=same"})
                )
            except Exception as exc:  # pragma: no cover - assertion evidence
                errors.append(exc)

        threads = [threading.Thread(target=validate) for _ in range(8)]
        for thread in threads:
            thread.start()
        self.assertTrue(entered.wait(1))
        time.sleep(0.05)
        release.set()
        for thread in threads:
            thread.join(2)

        self.assertFalse(errors)
        self.assertEqual(len(identities), 8)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len({identity.subject for identity in identities}), 1)

    def test_cookie_header_without_a_selected_cookie_is_rejected_before_the_probe(self):
        get = mock.Mock(return_value=FakeResponse())
        auth = self.make_auth(get)
        with self.assertRaises(AuthRejected):
            self.authenticate(auth, {"Cookie": "unrelated=cookie"})
        get.assert_not_called()

    def test_absent_user_agent_probe_sends_no_user_agent_header(self):
        get = mock.Mock(return_value=FakeResponse())
        auth = self.make_auth(get)
        identity = self.authenticate(auth, {"Cookie": "session=no-ua"}, user_agent=None)
        self.assertTrue(identity.subject.startswith("cwa-session:"))
        self.assertNotIn("User-Agent", get.call_args.kwargs["headers"])

    def test_slow_authority_response_exceeds_the_probe_deadline(self):
        def slow_get(*_args, **_kwargs):
            time.sleep(0.35)
            return FakeResponse()

        auth = self.make_auth(slow_get, cwa_timeout_seconds=0.3)
        with self.assertRaises(AuthUnavailable):
            self.authenticate(auth, {"Cookie": "session=slow"})

    def test_streamed_chunks_are_validated_until_the_stream_completes(self):
        class EmptyChunkResponse(FakeResponse):
            def iter_content(self, chunk_size=8192):
                yield b"["
                yield b""
                yield b"]"

        response = EmptyChunkResponse()
        auth = self.make_auth(mock.Mock(return_value=response))
        identity = self.authenticate(auth, {"Cookie": "session=empty-chunk"})
        self.assertTrue(identity.subject.startswith("cwa-session:"))
        self.assertTrue(response.closed)

        class TextChunkResponse(FakeResponse):
            def iter_content(self, chunk_size=8192):
                yield b"["
                yield "not-bytes"

        response = TextChunkResponse()
        auth = self.make_auth(mock.Mock(return_value=response))
        with self.assertRaises(AuthUnavailable):
            self.authenticate(auth, {"Cookie": "session=text-chunk"})
        self.assertTrue(response.closed)

    def test_streaming_past_the_deadline_is_cut_off_after_the_last_chunk(self):
        class DanglingStreamResponse(FakeResponse):
            def iter_content(self, chunk_size=8192):
                yield b"[]"
                time.sleep(0.35)

        response = DanglingStreamResponse()
        auth = self.make_auth(mock.Mock(return_value=response), cwa_timeout_seconds=0.3)
        with self.assertRaises(AuthUnavailable):
            self.authenticate(auth, {"Cookie": "session=dangling-stream"})
        self.assertTrue(response.closed)

    def test_cleanup_failures_never_change_the_probe_outcome(self):
        class UnclosableResponse(FakeResponse):
            def close(self):
                raise RuntimeError("close failed")

        response = UnclosableResponse()
        auth = self.make_auth(mock.Mock(return_value=response))
        identity = self.authenticate(auth, {"Cookie": "session=unclosable"})
        self.assertTrue(identity.subject.startswith("cwa-session:"))

        fake_session = mock.Mock()
        fake_session.trust_env = True
        fake_session.get.return_value = FakeResponse()
        fake_session.close.side_effect = RuntimeError("close failed")
        auth = self.make_auth(None)
        with mock.patch.object(requests, "Session", return_value=fake_session):
            identity = self.authenticate(auth, {"Cookie": "session=direct"})
        self.assertTrue(identity.subject.startswith("cwa-session:"))

    def test_flight_layer_failures_surface_as_unavailable(self):
        from singleflight import SingleFlightCapacityError, SingleFlightTimeout

        for error in (
            SingleFlightTimeout("follower deadline expired"),
            SingleFlightCapacityError("flight table full"),
        ):
            with self.subTest(error=type(error).__name__):
                auth = self.make_auth(mock.Mock(return_value=FakeResponse()))
                auth._validation_flights = mock.Mock()
                auth._validation_flights.run.side_effect = error
                with self.assertRaises(AuthUnavailable):
                    self.authenticate(auth, {"Cookie": "session=flight-failure"})
                auth._http_get.assert_not_called()

    def test_expired_validation_decisions_require_a_fresh_probe(self):
        expired = _ValidationCache(ttl_seconds=0.0, max_entries=4)
        expired.put("decision", True)
        self.assertIsNone(expired.get("decision"))
        self.assertEqual(len(expired), 0)

        retained = _ValidationCache(ttl_seconds=60.0, max_entries=4)
        retained.put("decision", False)
        self.assertFalse(retained.get("decision"))
        self.assertEqual(len(retained), 1)


class CWASessionStableTenantTests(unittest.TestCase):
    """CWA re-signs its session on every response; the tenant must not move."""

    USER_AGENT = "Regression-Browser/1.0"
    PEER = "198.51.100.7"

    def setUp(self):
        self.app = create_cwa_strong_app()
        self.client = self.app.test_client(use_cookies=False)
        self.probes = []

    def login(self, user):
        response = self.client.get(
            f"/fixture/login?user={user}",
            headers={"User-Agent": self.USER_AGENT, "X-Forwarded-For": self.PEER},
            environ_base={"REMOTE_ADDR": "172.30.39.3"},
        )
        return session_cookie_from(response)

    def transport(self, _url, *, headers, **_kwargs):
        self.probes.append(headers["Cookie"])
        response = self.client.get(
            "/ajax/emailstat",
            headers=headers,
            environ_base={"REMOTE_ADDR": "172.30.39.4"},
        )
        return FakeResponse(
            status_code=response.status_code,
            content_type=response.content_type,
            body=response.data,
        )

    def authenticator(self, **overrides):
        return RequestAuthenticator(
            mode="cwa_session",
            cwa_auth_url="http://calibre-web:8083/ajax/emailstat",
            http_get=self.transport,
            tenant_key=overrides.get("tenant_key", b"k" * 32),
        )

    def subject(self, authenticator, cookie):
        return authenticator.authenticate(
            {"Cookie": cookie},
            "127.0.0.1",
            cwa_binding=CwaSessionBinding(self.PEER, self.USER_AGENT),
        ).subject

    def test_rotated_real_flask_sessions_of_one_user_share_one_tenant(self):
        auth = self.authenticator()
        first = self.login(7)
        time.sleep(1.1)  # itsdangerous timestamps have one-second resolution
        rotated = self.login(7)
        self.assertNotEqual(first, rotated)

        subjects = {self.subject(auth, first), self.subject(auth, rotated)}
        other = self.subject(auth, self.login(8))

        self.assertEqual(len(subjects), 1)
        self.assertNotIn(other, subjects)
        self.assertTrue(next(iter(subjects)).startswith("cwa-user:"))
        # The opaque digest never embeds the raw CWA user id.
        self.assertNotEqual(next(iter(subjects)), "cwa-user:7")

    def test_identifying_cookie_is_probed_alone(self):
        auth = self.authenticator()
        session_cookie = self.login(7)

        self.subject(auth, f"{session_cookie}; remember_token=opaque")

        self.assertEqual(self.probes, [session_cookie])

    def test_opaque_cookies_keep_the_per_credential_tenant(self):
        auth = self.authenticator()
        legacy_cookie = self.login("fixture-user")

        subject = self.subject(auth, legacy_cookie)

        self.assertTrue(subject.startswith("cwa-session:"))
        self.assertEqual(self.probes, [legacy_cookie])

    def test_rejected_identifying_session_is_not_widened(self):
        session_cookie = self.login(7)
        auth_with_wrong_agent = RequestAuthenticator(
            mode="cwa_session",
            cwa_auth_url="http://calibre-web:8083/ajax/emailstat",
            http_get=self.transport,
            tenant_key=b"k" * 32,
        )

        with self.assertRaises(AuthRejected):
            auth_with_wrong_agent.authenticate(
                {"Cookie": session_cookie},
                "127.0.0.1",
                cwa_binding=CwaSessionBinding(self.PEER, "Other-Browser/1.0"),
            )
        self.assertEqual(self.probes, [session_cookie])

    def test_tenant_key_scopes_and_persists_subjects(self):
        session_cookie = self.login(7)
        same = {
            self.subject(self.authenticator(tenant_key=b"k" * 32), session_cookie)
            for _ in range(2)
        }
        other = self.subject(self.authenticator(tenant_key=b"j" * 32), session_cookie)

        self.assertEqual(len(same), 1)
        self.assertNotIn(other, same)

    def test_environment_keeps_one_private_tenant_key_beside_the_cache(self):
        import tempfile
        import stat
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            env = {
                "BT_AUTH_MODE": "cwa_session",
                "BT_CWA_AUTH_URL": "http://calibre-web:8083/ajax/emailstat",
                "DB_PATH": str(Path(directory) / "translations.db"),
            }
            session_cookie = self.login(7)
            first = RequestAuthenticator.from_environment(env, http_get=self.transport)
            second = RequestAuthenticator.from_environment(env, http_get=self.transport)
            key = Path(directory) / "cwa_tenant_key"

            self.assertEqual(
                self.subject(first, session_cookie), self.subject(second, session_cookie)
            )
            self.assertEqual(key.stat().st_size, 32)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
            self.assertFalse((Path(directory) / "tenant_key").exists())

    def test_cwa_url_scopes_the_subject(self):
        session_cookie = self.login(7)
        other_cwa = RequestAuthenticator(
            mode="cwa_session",
            cwa_auth_url="http://calibre-web-2:8083/ajax/emailstat",
            http_get=self.transport,
            tenant_key=b"k" * 32,
        )

        self.assertNotEqual(
            self.subject(self.authenticator(), session_cookie),
            self.subject(other_cwa, session_cookie),
        )

    def test_invalid_configuration_writes_no_tenant_key(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(AuthConfigError):
                RequestAuthenticator.from_environment({
                    "BT_AUTH_MODE": "cwa_session",
                    "BT_CWA_AUTH_URL": "http://calibre-web:8083/ping",
                    "DB_PATH": str(Path(directory) / "translations.db"),
                })
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_unwritable_data_directory_fails_closed_without_a_tenant_key(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            blocker = Path(directory) / "blocker"
            blocker.write_text("regular file", encoding="utf-8")
            with self.assertRaisesRegex(
                AuthConfigError, "CWA tenant key is unavailable"
            ):
                RequestAuthenticator.from_environment({
                    "BT_AUTH_MODE": "cwa_session",
                    "BT_CWA_AUTH_URL": "http://calibre-web:8083/ajax/emailstat",
                    "DB_PATH": str(blocker / "translations.db"),
                })
            self.assertEqual(list(Path(directory).iterdir()), [blocker])

    @unittest.skipIf(os.name == "nt", "POSIX modes")
    def test_operator_group_access_creates_a_group_readable_key(self):
        import tempfile
        import stat
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            env = {
                "BT_AUTH_MODE": "cwa_session",
                "BT_CWA_AUTH_URL": "http://calibre-web:8083/ajax/emailstat",
                "BT_CACHE_OPERATOR_GROUP_ACCESS": "true",
                "DB_PATH": str(Path(directory) / "translations.db"),
            }
            RequestAuthenticator.from_environment(env, http_get=self.transport)
            key = Path(directory) / "cwa_tenant_key"
            self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o640)
            # A key prepared group-readable stays accepted without the flag.
            del env["BT_CACHE_OPERATOR_GROUP_ACCESS"]
            RequestAuthenticator.from_environment(env, http_get=self.transport)


def _cwa_cookie(payload):
    """Build an itsdangerous-shaped cookie value; the signature is opaque."""
    import base64
    import json

    raw = json.dumps(payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode() + ".ZZ0001.signature"


class CWASessionProbeSelectionTests(unittest.TestCase):
    """Which cookies are probed alone, and when the combined probe is used."""

    BINDING = CwaSessionBinding("198.51.100.7", "Regression-Browser/1.0")

    def setUp(self):
        self.probes = []
        self.accept = lambda cookie: True

    def transport(self, _url, *, headers, **_kwargs):
        cookie = headers["Cookie"]
        self.probes.append(cookie)
        if self.accept(cookie):
            return FakeResponse(body=b'[{"error": null}]')
        return FakeResponse(content_type="text/html", body=b"<title>Login</title>")

    def authenticate(self, cookie, **options):
        auth = RequestAuthenticator(
            mode="cwa_session",
            cwa_auth_url="http://calibre-web:8083/ajax/emailstat",
            http_get=self.transport,
            tenant_key=b"k" * 32,
            **options,
        )
        return auth.authenticate(
            {"Cookie": cookie}, "127.0.0.1", cwa_binding=self.BINDING
        ).subject

    def test_both_identifying_cookies_rejected_makes_no_combined_probe(self):
        session = f"session={_cwa_cookie({'_user_id': '3'})}"
        remember = f"remember_token={_cwa_cookie({'user': 3, 'random': 'r'})}"
        self.accept = lambda cookie: False

        with self.assertRaises(AuthRejected):
            self.authenticate(f"{session}; {remember}")
        self.assertEqual(self.probes, [session, remember])

    def test_rejected_session_falls_back_to_the_remember_token_subject(self):
        session = f"session={_cwa_cookie({'_user_id': '3'})}"
        remember = f"remember_token={_cwa_cookie({'user': 3, 'random': 'r'})}"
        self.accept = lambda cookie: cookie == remember

        via_remember = self.authenticate(f"{session}; {remember}")
        self.accept = lambda cookie: True
        via_session = self.authenticate(session)

        self.assertEqual(via_remember, via_session)
        self.assertTrue(via_remember.startswith("cwa-user:"))

    def test_rejected_session_with_opaque_remember_uses_the_combined_probe(self):
        session = f"session={_cwa_cookie({'_user_id': '3'})}"
        combined = f"{session}; remember_token=opaque"
        self.accept = lambda cookie: cookie == combined

        subject = self.authenticate(combined)

        self.assertTrue(subject.startswith("cwa-session:"))
        self.assertEqual(self.probes, [session, combined])

    def test_quoted_cookie_values_stay_opaque(self):
        value = _cwa_cookie({"_user_id": "3"})
        quoted = f'session="{value}"'

        subject = self.authenticate(quoted)

        self.assertTrue(subject.startswith("cwa-session:"))
        self.assertEqual(self.probes, [quoted])

    def test_custom_cookie_names_are_never_identifying(self):
        custom = f"cwa_sid={_cwa_cookie({'_user_id': '3', 'user': 3})}"

        subject = self.authenticate(custom, cwa_cookie_names=("cwa_sid",))

        self.assertTrue(subject.startswith("cwa-session:"))
        self.assertEqual(self.probes, [custom])


class ReaderSessionModeTests(unittest.TestCase):
    """The reader-session broker's outcomes define the API identity contract."""

    READER_ENV = {
        "BT_AUTH_MODE": "reader_session",
        "BT_READER_TYPE": "cwa",
        "BT_READER_AUTH_URL": "http://calibre-web:8083/ajax/emailstat",
        "BT_READER_VERSION": "4.0.6",
        "BT_READER_CONNECTOR_ID": "01234567-89ab-4cde-8123-0123456789ab",
        "BT_PUBLIC_ORIGIN": "https://books.example.test",
    }

    def test_broker_outcomes_map_to_opaque_identities_or_fail_closed(self):
        from reader_session import BrokerRejected, BrokerUnavailable

        class StubBroker:
            def __init__(self, outcome):
                self.outcome = outcome

            def authenticate(self, _headers, _binding):
                if self.outcome == "rejected":
                    raise BrokerRejected("private reader detail")
                if self.outcome == "unavailable":
                    raise BrokerUnavailable("private authority detail")
                return "reader-session:cwa:opaque"

        accepted = RequestAuthenticator(
            mode="reader_session", reader_session_broker=StubBroker("accepted")
        )
        identity = accepted.authenticate({"Cookie": "bt-session=token"}, "127.0.0.1")
        self.assertEqual(identity.subject, "reader-session:cwa:opaque")
        self.assertEqual(identity.roles, frozenset())
        self.assertEqual(identity.mode, "reader_session")

        rejected = RequestAuthenticator(
            mode="reader_session", reader_session_broker=StubBroker("rejected")
        )
        with self.assertRaisesRegex(
            AuthRejected, "authentication rejected"
        ) as captured:
            rejected.authenticate({}, "127.0.0.1")
        self.assertNotIn("private reader detail", str(captured.exception))

        unavailable = RequestAuthenticator(
            mode="reader_session", reader_session_broker=StubBroker("unavailable")
        )
        with self.assertRaises(AuthUnavailable):
            unavailable.authenticate({}, "127.0.0.1")

    def test_environment_wires_a_real_broker_or_fails_closed_as_config(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            env = {
                **self.READER_ENV,
                "BT_SESSION_KEY_PATH": str(Path(directory) / "reader_session_key"),
            }
            authenticator = RequestAuthenticator.from_environment(env)
            self.assertEqual(authenticator.mode, "reader_session")
            self.assertIsNotNone(authenticator.reader_session_broker)

            with self.assertRaisesRegex(AuthConfigError, "BT_READER_TYPE"):
                RequestAuthenticator.from_environment({
                    **env,
                    "BT_READER_TYPE": "unsupported",
                })


class ServerAuthenticationIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.original_authenticator = server.AUTHENTICATOR
        self.original_auth_limit = server.BT_AUTH_RATE_LIMIT_PER_MINUTE
        self.original_auth_inflight_limit = server.BT_AUTH_MAX_INFLIGHT_PER_CLIENT
        self.original_api_rate_limit = server.RATE_LIMIT_MAX
        self.original_rate_client_cap = server.BT_RATE_LIMIT_MAX_CLIENTS
        self.original_origins = server.ALLOWED_ORIGINS
        self.original_public_origin = server.BT_PUBLIC_ORIGIN
        server.BT_PUBLIC_ORIGIN = "https://books.example.test"
        server._auth_rate_limit_store.clear()
        server._auth_inflight_store.clear()
        server._rate_limit_store.clear()
        self.client = server.app.test_client()
        self.client.environ_base["HTTP_ORIGIN"] = server.BT_PUBLIC_ORIGIN

    def tearDown(self):
        server.AUTHENTICATOR = self.original_authenticator
        server.BT_AUTH_RATE_LIMIT_PER_MINUTE = self.original_auth_limit
        server.BT_AUTH_MAX_INFLIGHT_PER_CLIENT = self.original_auth_inflight_limit
        server.RATE_LIMIT_MAX = self.original_api_rate_limit
        server.BT_RATE_LIMIT_MAX_CLIENTS = self.original_rate_client_cap
        server.ALLOWED_ORIGINS = self.original_origins
        server.BT_PUBLIC_ORIGIN = self.original_public_origin
        server._auth_rate_limit_store.clear()
        server._auth_inflight_store.clear()
        server._rate_limit_store.clear()

    def test_protected_route_rejects_before_translation_or_cache_work(self):
        server.AUTHENTICATOR = RequestAuthenticator(
            mode="token", api_token="integration-secret"
        )
        with mock.patch.object(server, "_cache_lookup") as cache_lookup, mock.patch.object(
            server, "translate_text"
        ) as translate_text:
            response = self.client.post("/translate", json={"text": "private text"})

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json()["error"], "unauthorized")
        cache_lookup.assert_not_called()
        translate_text.assert_not_called()

    def test_authenticated_subject_owns_cache_namespace(self):
        authenticator = RequestAuthenticator(
            mode="token", api_token="integration-secret"
        )
        server.AUTHENTICATOR = authenticator
        expected_subject = authenticator.authenticate(
            {"X-BT-Token": "integration-secret"}, "127.0.0.1"
        ).subject

        with mock.patch.object(server, "_cache_lookup", return_value="hola") as lookup:
            response = self.client.post(
                "/translate",
                headers={"X-BT-Token": "integration-secret"},
                json={
                    "text": "hello",
                    "book_id": "book-1",
                    "chapter_id": "chapter-2",
                    "tenant": "client-spoof",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(lookup.call_args.kwargs["tenant"], expected_subject)
        self.assertNotEqual(lookup.call_args.kwargs["tenant"], "client-spoof")

    def test_shallow_health_is_independent_of_auth_authority(self):
        unavailable = mock.Mock(mode="cwa_session")
        unavailable.authenticate.side_effect = AuthUnavailable(
            "private authority detail"
        )
        server.AUTHENTICATOR = unavailable

        self.assertEqual(self.client.get("/health").status_code, 200)
        protected = self.client.get("/metrics")
        self.assertEqual(protected.status_code, 503)
        self.assertEqual(protected.get_json()["error"], "authentication_unavailable")
        self.assertNotIn("private authority detail", protected.get_data(as_text=True))

    def test_authentication_attempts_have_a_separate_rate_limit(self):
        authenticator = mock.Mock(mode="token")
        authenticator.authenticate.side_effect = AuthRejected("invalid")
        server.AUTHENTICATOR = authenticator
        server.BT_AUTH_RATE_LIMIT_PER_MINUTE = 1

        first = self.client.get("/metrics", environ_base={"REMOTE_ADDR": "198.51.100.9"})
        second = self.client.get("/metrics", environ_base={"REMOTE_ADDR": "198.51.100.9"})
        self.assertEqual(first.status_code, 401)
        self.assertEqual(second.status_code, 429)
        self.assertEqual(second.get_json()["error"], "rate_limited")
        self.assertEqual(authenticator.authenticate.call_count, 1)

    def test_rejected_proxy_client_cannot_exhaust_an_authenticated_subject(self):
        server.AUTHENTICATOR = RequestAuthenticator(
            mode="token", api_token="integration-secret"
        )
        server.BT_AUTH_RATE_LIMIT_PER_MINUTE = 2
        peer = {"REMOTE_ADDR": "172.30.39.3"}

        rejected = self.client.get("/metrics", environ_base=peer)
        accepted = self.client.get(
            "/metrics",
            headers={"X-BT-Token": "integration-secret"},
            environ_base=peer,
        )

        self.assertEqual(rejected.status_code, 401)
        self.assertEqual(accepted.status_code, 200)

    def test_distinct_authenticated_subjects_behind_one_proxy_have_separate_budgets(self):
        authenticator = mock.Mock(mode="forwarded")

        def authenticate(headers, _peer):
            return mock.Mock(
                subject=f"forwarded:{headers['X-Test-Subject']}",
                roles=frozenset(),
            )

        authenticator.authenticate.side_effect = authenticate
        server.AUTHENTICATOR = authenticator
        server.BT_AUTH_RATE_LIMIT_PER_MINUTE = 10
        server.RATE_LIMIT_MAX = 1
        peer = {"REMOTE_ADDR": "172.30.39.3"}
        payload = {
            "text": "hello",
            "source_lang": "English",
            "target_lang": "English",
            "provider_policy": {
                **server.provider_policy(),
                "generation": server.PROVIDER_POLICY_GENERATION,
            },
        }

        alice = self.client.post(
            "/translate",
            headers={"X-Test-Subject": "alice"},
            json=payload,
            environ_base=peer,
        )
        bob = self.client.post(
            "/translate",
            headers={"X-Test-Subject": "bob"},
            json=payload,
            environ_base=peer,
        )
        alice_again = self.client.post(
            "/translate",
            headers={"X-Test-Subject": "alice"},
            json=payload,
            environ_base=peer,
        )

        self.assertEqual(alice.status_code, 200)
        self.assertEqual(bob.status_code, 200)
        self.assertEqual(alice_again.status_code, 429)

    def test_auth_rate_limit_identity_map_is_bounded_fail_closed(self):
        server.AUTHENTICATOR = RequestAuthenticator(
            mode="token", api_token="integration-secret"
        )
        server.BT_RATE_LIMIT_MAX_CLIENTS = 1

        first = self.client.get("/metrics", environ_base={"REMOTE_ADDR": "198.51.100.10"})
        new_identity = self.client.get(
            "/metrics", environ_base={"REMOTE_ADDR": "198.51.100.11"}
        )
        self.assertEqual(first.status_code, 401)
        self.assertEqual(new_identity.status_code, 429)
        self.assertLessEqual(len(server._auth_rate_limit_store), 1)

    def test_authentication_inflight_is_bounded_before_authority_work(self):
        entered = threading.Event()
        release = threading.Event()
        authenticator = mock.Mock(mode="cwa_session")

        def authenticate(_headers, _peer, **_kwargs):
            entered.set()
            if not release.wait(2):
                raise AssertionError("test did not release authentication")
            return mock.Mock(subject="cwa-session:test", roles=frozenset())

        authenticator.authenticate.side_effect = authenticate
        server.AUTHENTICATOR = authenticator
        server.BT_AUTH_MAX_INFLIGHT_PER_CLIENT = 1
        first_result = {}

        def first_request():
            client = server.app.test_client()
            first_result["response"] = client.get(
                "/provider-policy", environ_base={"REMOTE_ADDR": "198.51.100.12"}
            )

        thread = threading.Thread(target=first_request)
        thread.start()
        try:
            self.assertTrue(entered.wait(1))
            second = self.client.get(
                "/provider-policy", environ_base={"REMOTE_ADDR": "198.51.100.12"}
            )
            self.assertEqual(second.status_code, 429)
            self.assertEqual(second.get_json()["error"], "rate_limited")
            self.assertEqual(authenticator.authenticate.call_count, 1)
        finally:
            release.set()
            thread.join(2)

        self.assertFalse(thread.is_alive())
        self.assertEqual(first_result["response"].status_code, 200)
        self.assertEqual(server._auth_inflight_store, {})

    def test_managed_proxy_alias_is_the_only_dns_peer_allowed_to_supply_xff(self):
        trusted = server.ipaddress.ip_address("172.30.39.3")
        with mock.patch.object(server, "BT_TRUSTED_PROXY_HOST", "translator-proxy"), \
             mock.patch.object(server, "BT_TRUSTED_PROXIES", ""), \
             mock.patch.object(server, "_TRUSTED_PROXY_NETS", ()), \
             mock.patch.object(
                 server, "_resolved_trusted_proxy_addresses", return_value=frozenset({trusted})
             ):
            with server.app.test_request_context(
                "/provider-policy",
                headers={"X-Forwarded-For": "203.0.113.9, 198.51.100.7"},
                environ_base={"REMOTE_ADDR": "172.30.39.3"},
            ):
                self.assertEqual(server._client_ip(), "198.51.100.7")
            with server.app.test_request_context(
                "/provider-policy",
                headers={"X-Forwarded-For": "198.51.100.8"},
                environ_base={"REMOTE_ADDR": "172.30.39.4"},
            ):
                self.assertEqual(server._client_ip(), "172.30.39.4")

    @staticmethod
    def successful_cwa_authenticator():
        authenticator = mock.Mock(mode="cwa_session")
        authenticator.authenticate.return_value = mock.Mock(
            subject="cwa-session:test",
            roles=frozenset(),
        )
        return authenticator

    def test_cwa_session_binding_uses_the_managed_proxy_observed_peer(self):
        authenticator = self.successful_cwa_authenticator()
        server.AUTHENTICATOR = authenticator
        trusted_peer = server.ipaddress.ip_address("172.30.39.3")

        with mock.patch.object(server, "BT_TRUSTED_PROXY_HOST", "translator-proxy"), \
             mock.patch.object(server, "BT_TRUSTED_PROXIES", frozenset()), \
             mock.patch.object(server, "_TRUSTED_PROXY_NETS", ()), \
             mock.patch.object(
                 server,
                 "_resolved_trusted_proxy_addresses",
                 return_value=frozenset({trusted_peer}),
             ):
            response = self.client.get(
                "/provider-policy",
                headers={
                    "Cookie": "session=secret",
                    "User-Agent": "Regression-Browser/1.0",
                    "X-Forwarded-For": "198.51.100.7",
                },
                environ_base={"REMOTE_ADDR": "172.30.39.3"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            authenticator.authenticate.call_args.kwargs["cwa_binding"],
            CwaSessionBinding(
                cwa_remote_addr="198.51.100.7",
                user_agent="Regression-Browser/1.0",
            ),
        )

    def test_cwa_session_binding_allows_an_exact_trusted_proxy_address(self):
        authenticator = self.successful_cwa_authenticator()
        server.AUTHENTICATOR = authenticator
        exact_network = server.ipaddress.ip_network("172.30.39.3/32")

        with mock.patch.object(server, "BT_TRUSTED_PROXY_HOST", ""), \
             mock.patch.object(
                 server, "BT_TRUSTED_PROXIES", frozenset({"172.30.39.3/32"})
             ), \
             mock.patch.object(server, "_TRUSTED_PROXY_NETS", (exact_network,)):
            response = self.client.get(
                "/provider-policy",
                headers={
                    "User-Agent": "Regression-Browser/1.0",
                    "X-Forwarded-For": "198.51.100.7",
                },
                environ_base={"REMOTE_ADDR": "172.30.39.3"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            authenticator.authenticate.call_args.kwargs["cwa_binding"].cwa_remote_addr,
            "198.51.100.7",
        )

    def test_cwa_session_direct_binding_rejects_spoofed_xff_and_legacy_trust(self):
        authenticator = self.successful_cwa_authenticator()
        server.AUTHENTICATOR = authenticator

        with mock.patch.object(server, "BT_TRUSTED_PROXY_HOST", ""), \
             mock.patch.object(server, "BT_TRUSTED_PROXIES", frozenset()), \
             mock.patch.object(server, "_TRUSTED_PROXY_NETS", ()), \
             mock.patch.object(server, "BT_TRUST_PROXY", True):
            response = self.client.get(
                "/provider-policy",
                headers={"X-Forwarded-For": "203.0.113.99"},
                environ_base={"REMOTE_ADDR": "198.51.100.55"},
            )

        self.assertEqual(response.status_code, 401)
        authenticator.authenticate.assert_not_called()

    def test_cwa_session_rejects_a_broad_rate_limit_cidr_as_auth_authority(self):
        authenticator = self.successful_cwa_authenticator()
        server.AUTHENTICATOR = authenticator
        broad_network = server.ipaddress.ip_network("172.30.0.0/16")

        with mock.patch.object(server, "BT_TRUSTED_PROXY_HOST", ""), \
             mock.patch.object(
                 server, "BT_TRUSTED_PROXIES", frozenset({"172.30.0.0/16"})
             ), \
             mock.patch.object(server, "_TRUSTED_PROXY_NETS", (broad_network,)):
            response = self.client.get(
                "/provider-policy",
                headers={"X-Forwarded-For": "198.51.100.7"},
                environ_base={"REMOTE_ADDR": "172.30.39.3"},
            )

        self.assertEqual(response.status_code, 401)
        authenticator.authenticate.assert_not_called()

    def test_cwa_session_direct_binding_uses_the_socket_peer_without_xff(self):
        authenticator = self.successful_cwa_authenticator()
        server.AUTHENTICATOR = authenticator

        with mock.patch.object(server, "BT_TRUSTED_PROXY_HOST", ""), \
             mock.patch.object(server, "BT_TRUSTED_PROXIES", frozenset()), \
             mock.patch.object(server, "_TRUSTED_PROXY_NETS", ()), \
             mock.patch.object(server, "BT_TRUST_PROXY", True):
            response = self.client.get(
                "/provider-policy",
                headers={"User-Agent": "Direct-Browser/1.0"},
                environ_base={"REMOTE_ADDR": "198.51.100.55"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            authenticator.authenticate.call_args.kwargs["cwa_binding"],
            CwaSessionBinding(
                cwa_remote_addr="198.51.100.55",
                user_agent="Direct-Browser/1.0",
            ),
        )

    def test_cwa_session_managed_proxy_path_fails_closed_without_clean_xff(self):
        trusted_peer = server.ipaddress.ip_address("172.30.39.3")
        for xff in (None, "198.51.100.7, 203.0.113.8", "not-an-ip"):
            with self.subTest(xff=xff):
                authenticator = self.successful_cwa_authenticator()
                server.AUTHENTICATOR = authenticator
                headers = {"User-Agent": "Regression-Browser/1.0"}
                if xff is not None:
                    headers["X-Forwarded-For"] = xff
                with mock.patch.object(
                    server, "BT_TRUSTED_PROXY_HOST", "translator-proxy"
                ), mock.patch.object(
                    server, "BT_TRUSTED_PROXIES", frozenset()
                ), mock.patch.object(
                    server, "_TRUSTED_PROXY_NETS", ()
                ), mock.patch.object(
                    server,
                    "_resolved_trusted_proxy_addresses",
                    return_value=frozenset({trusted_peer}),
                ):
                    response = self.client.get(
                        "/provider-policy",
                        headers=headers,
                        environ_base={"REMOTE_ADDR": "172.30.39.3"},
                    )

                self.assertEqual(response.status_code, 401)
                authenticator.authenticate.assert_not_called()

    def test_cwa_cookie_cors_requires_an_exact_origin(self):
        server.AUTHENTICATOR = RequestAuthenticator(
            mode="cwa_session",
            cwa_auth_url="http://calibre-web:8083/ajax/emailstat",
            http_get=lambda *_args, **_kwargs: FakeResponse(),
        )
        server.ALLOWED_ORIGINS = frozenset({"https://books.example.test"})

        exact = self.client.get(
            "/ping", headers={"Origin": "https://books.example.test"}
        )
        broad_private = self.client.get(
            "/ping", headers={"Origin": "http://192.168.1.10:8083"}
        )
        self.assertEqual(
            exact.headers.get("Access-Control-Allow-Origin"),
            "https://books.example.test",
        )
        self.assertEqual(exact.headers.get("Access-Control-Allow-Credentials"), "true")
        self.assertIn("Origin", exact.headers.get("Vary", ""))
        self.assertIsNone(broad_private.headers.get("Access-Control-Allow-Origin"))

    def test_cookie_authenticated_writes_require_the_exact_public_origin(self):
        authenticator = self.successful_cwa_authenticator()
        authenticator.mode = "reader_session"
        server.AUTHENTICATOR = authenticator
        server.BT_PUBLIC_ORIGIN = "https://books.example.test"
        before_rejections = server._metrics["outcomes"]["csrf_rejected"]

        missing = server.app.test_client().post("/feedback", json={})
        wrong = self.client.post(
            "/feedback",
            json={},
            headers={"Origin": "https://evil.example.test"},
        )
        exact = self.client.post(
            "/feedback",
            json={},
            headers={"Origin": "https://books.example.test"},
        )

        self.assertEqual(missing.status_code, 403)
        self.assertEqual(wrong.status_code, 403)
        self.assertEqual(exact.status_code, 400)
        self.assertEqual(authenticator.authenticate.call_count, 1)
        self.assertEqual(
            server._metrics["outcomes"]["csrf_rejected"], before_rejections + 2
        )

    def test_cookie_authenticated_write_rejects_malformed_non_ascii_origin(self):
        authenticator = self.successful_cwa_authenticator()
        authenticator.mode = "reader_session"
        server.AUTHENTICATOR = authenticator
        server.BT_PUBLIC_ORIGIN = "https://books.example.test"

        response = self.client.post(
            "/feedback",
            json={},
            headers={"Origin": "https://books.example.t\u00e9st"},
        )

        self.assertEqual(response.status_code, 403)
        authenticator.authenticate.assert_not_called()

    def test_cookie_authenticated_delete_requires_the_exact_public_origin(self):
        authenticator = self.successful_cwa_authenticator()
        authenticator.mode = "reader_session"
        server.AUTHENTICATOR = authenticator
        server.BT_PUBLIC_ORIGIN = "https://books.example.test"

        rejected = self.client.delete(
            "/glossary",
            json={"source": "term"},
            headers={"Origin": "https://evil.example.test"},
        )

        self.assertEqual(rejected.status_code, 403)
        authenticator.authenticate.assert_not_called()

    def test_token_authenticated_write_keeps_non_browser_client_compatibility(self):
        authenticator = mock.Mock(mode="token")
        authenticator.authenticate.return_value = mock.Mock(
            subject="token:test", roles=frozenset({"operator"})
        )
        server.AUTHENTICATOR = authenticator

        response = self.client.post("/feedback", json={})

        self.assertEqual(response.status_code, 400)
        authenticator.authenticate.assert_called_once()

    def test_cookie_preflight_advertises_delete_only_for_an_exact_origin(self):
        server.AUTHENTICATOR = mock.Mock(mode="reader_session")
        server.ALLOWED_ORIGINS = frozenset({"https://books.example.test"})

        exact = self.client.options(
            "/glossary",
            headers={
                "Origin": "https://books.example.test",
                "Access-Control-Request-Method": "DELETE",
            },
        )
        other = self.client.options(
            "/glossary",
            headers={
                "Origin": "https://evil.example.test",
                "Access-Control-Request-Method": "DELETE",
            },
        )

        self.assertEqual(exact.status_code, 200)
        self.assertIn("DELETE", exact.headers.get("Access-Control-Allow-Methods", ""))
        self.assertEqual(exact.headers.get("Access-Control-Allow-Credentials"), "true")
        self.assertIn("Origin", exact.headers.get("Vary", ""))
        self.assertIsNone(other.headers.get("Access-Control-Allow-Origin"))


if __name__ == "__main__":
    unittest.main()
