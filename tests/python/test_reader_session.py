"""Reader-session broker contracts for CWA and pinned Kavita."""

from __future__ import annotations

import base64
import json
import os
import re
import stat
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

import requests
from urllib3.util import SKIP_HEADER

from auth import CwaSessionBinding, RequestAuthenticator
from reader_session import (
    BrokerConfigError,
    BrokerRejected,
    BrokerUnavailable,
    ReaderSessionBroker,
    broker_from_environment,
    load_or_create_session_key,
)

os.environ.setdefault("BT_AUTH_MODE", "disabled")
os.environ.setdefault("BT_ALLOW_INSECURE_AUTH", "true")


class FakeResponse:
    def __init__(self, body, *, status=200, content_type="application/json"):
        self.status_code = status
        self.headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(body)),
            "Set-Cookie": "must-not-be-forwarded=1",
        }
        self.body = body
        self.closed = False

    def iter_content(self, chunk_size=8192):
        for offset in range(0, len(self.body), chunk_size):
            yield self.body[offset : offset + chunk_size]

    def close(self):
        self.closed = True


class Clock:
    def __init__(self):
        self.value = 100.0

    def __call__(self):
        return self.value


class ReaderSessionBrokerTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.calls = []
        self.tokens = iter(tuple(letter * 43 for letter in "ABCDEF"))

    def transport(self, body, *, status=200, content_type="application/json"):
        def get(url, **kwargs):
            self.calls.append((url, kwargs))
            return FakeResponse(body, status=status, content_type=content_type)

        return get

    def broker(
        self,
        *,
        reader_type="kavita",
        reader_version="0.9.0.2",
        transport=None,
        cookie_name=None,
    ):
        return ReaderSessionBroker(
            reader_type=reader_type,
            auth_url=(
                "http://kavita:5000/api/Account"
                if reader_type == "kavita"
                else "http://calibre-web:8083/ajax/emailstat"
            ),
            reader_version=reader_version if reader_type == "kavita" else "4.0.6",
            connector_id="01234567-89ab-4cde-8123-0123456789ab",
            public_origin="https://books.example.test",
            cookie_name=cookie_name,
            secret_key=b"s" * 32,
            http_get=transport
            or self.transport(json.dumps({"id": 7, "kavitaVersion": reader_version}).encode()),
            clock=self.clock,
            token_factory=lambda: next(self.tokens),
        )

    def test_reader_specific_cookie_name_is_used_for_issue_and_authentication(self):
        broker = self.broker(cookie_name="__Host-bt-kavita-session")

        issue = broker.exchange(
            {
                "Origin": "https://books.example.test",
                "Authorization": "Bearer access-token",
            },
            self.binding(),
        )

        self.assertIn("__Host-bt-kavita-session=", issue.set_cookie)
        self.assertEqual(
            broker.authenticate(
                {"Cookie": f"__Host-bt-kavita-session={issue.token}"},
                self.binding(),
            ),
            issue.subject,
        )
        with self.assertRaises(BrokerRejected):
            broker.authenticate(
                {"Cookie": f"__Host-bt-session={issue.token}"}, self.binding()
            )

    def test_cookie_with_punctuation_survives_exchange_and_authentication(self):
        broker = self.broker(cookie_name="__Host-bt+session")
        issue = broker.exchange(
            {"Origin": "https://books.example.test", "Authorization": "Bearer access-token"},
            self.binding(),
        )
        cookie = issue.set_cookie.split(";", 1)[0]
        self.assertTrue(cookie.startswith("__Host-bt+session="))
        self.assertEqual(broker.authenticate({"Cookie": cookie}, self.binding()), issue.subject)

    def test_secure_reader_cookie_name_must_keep_host_prefix(self):
        with self.assertRaisesRegex(BrokerConfigError, "BT_SESSION_COOKIE_NAME"):
            self.broker(cookie_name="bt-kavita-session")

    @staticmethod
    def binding():
        return CwaSessionBinding("203.0.113.9", "Reader/1.0")

    def test_native_kavita_exchange_forwards_only_access_jwt(self):
        broker = self.broker()

        issue = broker.exchange(
            {
                "Origin": "https://books.example.test",
                "Authorization": "Bearer access-token",
                "Cookie": "__Host-bt-session=old-token",
            },
            self.binding(),
        )

        self.assertEqual(issue.token, "A" * 43)
        self.assertIn("__Host-bt-session=", issue.set_cookie)
        self.assertIn("Secure", issue.set_cookie)
        self.assertIn("HttpOnly", issue.set_cookie)
        self.assertIn("SameSite=Strict", issue.set_cookie)
        _, kwargs = self.calls[0]
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer access-token")
        self.assertNotIn("Cookie", kwargs["headers"])
        self.assertNotIn("refresh", repr(self.calls).lower())
        self.assertFalse(kwargs["allow_redirects"])

    def test_native_kavita_certified_versions_bearer_exchange_use_their_exact_contract(self):
        for reader_version, prefix in (("0.9.1.4", "A"), ("0.9.2.0", "B")):
            with self.subTest(reader_version=reader_version):
                self.calls.clear()
                broker = self.broker(reader_version=reader_version)

                issue = broker.exchange(
                    {
                        "Origin": "https://books.example.test",
                        "Authorization": "Bearer access-token",
                    },
                    self.binding(),
                )

                self.assertEqual(issue.token, prefix * 43)
                self.assertEqual(
                    self.calls[0][1]["headers"]["Authorization"],
                    "Bearer access-token",
                )

    def test_native_kavita_certified_versions_reject_other_account_versions(self):
        certified = ("0.9.0.2", "0.9.1.4", "0.9.2.0")
        for reader_version in certified:
            for account_version in certified:
                if account_version == reader_version:
                    continue
                with self.subTest(
                    reader_version=reader_version,
                    account_version=account_version,
                ), self.assertRaises(BrokerRejected):
                    self.broker(
                        reader_version=reader_version,
                        transport=self.transport(
                            json.dumps(
                                {"id": 7, "kavitaVersion": account_version}
                            ).encode()
                        ),
                    ).exchange(
                        {
                            "Origin": "https://books.example.test",
                            "Authorization": "Bearer access-token",
                        },
                        self.binding(),
                    )

    def test_oidc_chunks_are_exact_bounded_and_never_mixed_with_jwt(self):
        broker = self.broker()
        cookie = (
            ".AspNetCore.Cookies=chunks-2; "
            ".AspNetCore.CookiesC1=first; .AspNetCore.CookiesC2=second"
        )

        broker.exchange(
            {"Origin": "https://books.example.test", "Cookie": cookie},
            self.binding(),
        )

        self.assertEqual(self.calls[0][1]["headers"]["Cookie"], cookie)
        for invalid in (
            cookie + "; .AspNetCore.CookiesC3=extra",
            ".AspNetCore.Cookies=chunks-2; .AspNetCore.CookiesC1=missing-two",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(BrokerRejected):
                self.broker().exchange(
                    {"Origin": "https://books.example.test", "Cookie": invalid},
                    self.binding(),
                )
        with self.assertRaises(BrokerRejected):
            self.broker().exchange(
                {
                    "Origin": "https://books.example.test",
                    "Authorization": "Bearer access-token",
                    "Cookie": ".AspNetCore.Cookies=value",
                },
                self.binding(),
            )

    def test_kavita_exchange_discards_unrelated_ambient_cookies(self):
        single_oidc_broker = self.broker()
        single_oidc_broker.exchange(
            {
                "Origin": "https://books.example.test",
                "Cookie": "theme=dark; .AspNetCore.Cookies=single; stale-plugin=value",
            },
            self.binding(),
        )
        self.assertEqual(
            self.calls[0][1]["headers"]["Cookie"],
            ".AspNetCore.Cookies=single",
        )

        chunked_oidc_broker = self.broker()
        chunked_oidc_broker.exchange(
            {
                "Origin": "https://books.example.test",
                "Cookie": (
                    "theme=dark; .AspNetCore.Cookies=chunks-2; "
                    ".AspNetCore.CookiesC1=first; "
                    ".AspNetCore.CookiesC2=second; stale-plugin=value"
                ),
            },
            self.binding(),
        )

        self.assertEqual(
            self.calls[1][1]["headers"]["Cookie"],
            ".AspNetCore.Cookies=chunks-2; "
            ".AspNetCore.CookiesC1=first; .AspNetCore.CookiesC2=second",
        )

        native_broker = self.broker()
        native_broker.exchange(
            {
                "Origin": "https://books.example.test",
                "Authorization": "Bearer access-token",
                "Cookie": "theme=dark; stale-plugin=value",
            },
            self.binding(),
        )

        self.assertEqual(
            self.calls[2][1]["headers"],
            {
                "Accept": "application/json",
                "Authorization": "Bearer access-token",
                "X-Forwarded-For": "203.0.113.9",
                "User-Agent": "Reader/1.0",
            },
        )

        calls_before_rejections = len(self.calls)
        for headers in (
            {
                "Origin": "https://books.example.test",
                "Cookie": "theme=dark; stale-plugin=value",
            },
            {
                "Origin": "https://books.example.test",
                "Authorization": "Bearer access-token",
                "Cookie": ".AspNetCore.CookiesC1=orphan; theme=dark",
            },
        ):
            with self.subTest(headers=headers), self.assertRaises(BrokerRejected):
                self.broker().exchange(headers, self.binding())
        self.assertEqual(len(self.calls), calls_before_rejections)

    def test_cwa_exchange_handles_ambient_cookies_with_trailing_semicolons_and_whitespace(self):
        cwa_broker = self.broker(
            reader_type="cwa",
            transport=self.transport(b'[{"status": 1}]'),
        )
        cwa_broker.exchange(
            {
                "Origin": "https://books.example.test",
                "Cookie": (
                    "ambient_flag; empty=; theme=dark; "
                    "session=\"session-secret\"; "
                    "remember_token=remember; "
                ),
            },
            self.binding(),
        )
        self.assertEqual(
            self.calls[-1][1]["headers"]["Cookie"],
            "session=session-secret; remember_token=remember",
        )

    def test_normal_requests_accept_only_bound_short_lived_plugin_cookie(self):
        broker = self.broker()
        issue = broker.exchange(
            {
                "Origin": "https://books.example.test",
                "Authorization": "Bearer access-token",
            },
            self.binding(),
        )

        subject = broker.authenticate(
            {"Cookie": f"__Host-bt-session={issue.token}"}, self.binding()
        )

        self.assertTrue(subject.startswith("reader-session:kavita:"))
        with self.assertRaises(BrokerRejected):
            broker.authenticate(
                {
                    "Authorization": "Bearer leaked",
                    "Cookie": f"__Host-bt-session={issue.token}",
                },
                self.binding(),
            )
        with self.assertRaises(BrokerRejected):
            broker.authenticate(
                {"Cookie": f"__Host-bt-session={issue.token}; other=value"},
                self.binding(),
            )
        with self.assertRaises(BrokerRejected):
            broker.authenticate(
                {"Cookie": f"__Host-bt-session={issue.token}"},
                CwaSessionBinding("203.0.113.10", "Reader/1.0"),
            )
        self.clock.value += 301
        with self.assertRaises(BrokerRejected):
            broker.authenticate(
                {"Cookie": f"__Host-bt-session={issue.token}"}, self.binding()
            )

    def test_rotation_revokes_old_token_and_delete_is_idempotent(self):
        broker = self.broker()
        first = broker.exchange(
            {
                "Origin": "https://books.example.test",
                "Authorization": "Bearer access-token",
            },
            self.binding(),
        )
        second = broker.exchange(
            {
                "Origin": "https://books.example.test",
                "Authorization": "Bearer access-token",
                "Cookie": f"__Host-bt-session={first.token}",
            },
            self.binding(),
        )

        with self.assertRaises(BrokerRejected):
            broker.authenticate(
                {"Cookie": f"__Host-bt-session={first.token}"}, self.binding()
            )
        broker.revoke(
            {"Cookie": f"__Host-bt-session={second.token}"}, self.binding()
        )
        broker.revoke({}, self.binding())
        with self.assertRaises(BrokerRejected):
            broker.authenticate(
                {"Cookie": f"__Host-bt-session={second.token}"}, self.binding()
            )

    def test_exact_origin_version_and_response_shape_fail_closed(self):
        for origin in ("", "null", "https://other.example.test"):
            with self.subTest(origin=origin), self.assertRaises(BrokerRejected):
                self.broker().exchange(
                    {"Origin": origin, "Authorization": "Bearer access-token"},
                    self.binding(),
                )
        cases = (
            (b'{"id":7,"kavitaVersion":"0.9.0.1"}', BrokerRejected),
            (b'{"id":0,"kavitaVersion":"0.9.0.2"}', BrokerRejected),
            (b'not-json', BrokerRejected),
        )
        for body, error in cases:
            with self.subTest(body=body), self.assertRaises(error):
                self.broker(transport=self.transport(body)).exchange(
                    {
                        "Origin": "https://books.example.test",
                        "Authorization": "Bearer access-token",
                    },
                    self.binding(),
                )
        with self.assertRaises(BrokerRejected):
            self.broker(
                transport=self.transport(b"{}", status=302)
            ).exchange(
                {
                    "Origin": "https://books.example.test",
                    "Authorization": "Bearer access-token",
                },
                self.binding(),
            )
        with self.assertRaises(BrokerUnavailable):
            self.broker(
                transport=self.transport(b"x" * 300_000)
            ).exchange(
                {
                    "Origin": "https://books.example.test",
                    "Authorization": "Bearer access-token",
                },
                self.binding(),
            )

    def test_cwa_exchange_forwards_only_allowlisted_cookies(self):
        broker = self.broker(
            reader_type="cwa", transport=self.transport(b"[]")
        )

        issue = broker.exchange(
            {
                "Origin": "https://books.example.test",
                "Cookie": "cf_clearance=cloudflare; remember_token=two; session=one",
            },
            self.binding(),
        )

        self.assertEqual(issue.token, "A" * 43)
        self.assertEqual(
            self.calls[0][1]["headers"]["Cookie"],
            "session=one; remember_token=two",
        )
        calls_before_rejections = len(self.calls)
        with self.assertRaises(BrokerRejected):
            broker.exchange(
                {
                    "Origin": "https://books.example.test",
                    "Cookie": "cf_clearance=cloudflare",
                },
                self.binding(),
            )
        with self.assertRaises(BrokerRejected):
            broker.exchange(
                {
                    "Origin": "https://books.example.test",
                    "Authorization": "Bearer leaked",
                    "Cookie": "session=one",
                },
                self.binding(),
            )
        with self.assertRaises(BrokerRejected):
            broker.exchange(
                {
                    "Origin": "https://books.example.test",
                    "Cookie": "__Host-bt-kavita-session=foreign",
                },
                self.binding(),
            )
        self.assertEqual(len(self.calls), calls_before_rejections)

        rotated = broker.exchange(
            {
                "Origin": "https://books.example.test",
                "Cookie": (
                    f"__Host-bt-session={issue.token}; "
                    "__Host-bt-kavita-session=foreign; session=three"
                ),
            },
            self.binding(),
        )

        self.assertEqual(rotated.token, "B" * 43)
        self.assertEqual(self.calls[1][1]["headers"]["Cookie"], "session=three")
        with self.assertRaises(BrokerRejected):
            broker.authenticate(
                {"Cookie": f"__Host-bt-session={issue.token}"}, self.binding()
            )

    def test_configuration_enforces_https_except_loopback_development(self):
        common = dict(
            reader_type="kavita",
            auth_url="http://kavita:5000/api/Account",
            reader_version="0.9.0.2",
            connector_id="01234567-89ab-4cde-8123-0123456789ab",
            secret_key=b"s" * 32,
        )
        with self.assertRaises(BrokerConfigError):
            ReaderSessionBroker(
                **common, public_origin="http://books.example.test"
            )
        local = ReaderSessionBroker(
            **common, public_origin="http://127.0.0.1:8385"
        )
        self.assertEqual(local.cookie_name, "bt-session")

    def test_persistent_session_key_is_private_stable_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reader_session_key"

            first = load_or_create_session_key(path)
            second = load_or_create_session_key(path)

            self.assertEqual(first, second)
            self.assertEqual(len(first), 32)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                path.chmod(0o644)
                with self.assertRaises(BrokerConfigError):
                    load_or_create_session_key(path)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)

    def test_public_origin_rejects_dirty_ambiguous_or_non_http_authorities(self):
        common = dict(
            reader_type="kavita",
            auth_url="http://kavita:5000/api/Account",
            reader_version="0.9.0.2",
            connector_id="01234567-89ab-4cde-8123-0123456789ab",
            secret_key=b"s" * 32,
        )
        cases = (
            ("one clean origin", " http://127.0.0.1:8385"),
            ("one clean origin", "http://127.0.0.1:8385\n"),
            ("one clean origin", "http://127.0.0.1:8385é"),
            ("one http(s) origin", "http://[::1:8385"),
            ("one http(s) origin", "http://127.0.0.1:notaport"),
            ("one http(s) origin", "ftp://127.0.0.1:8385"),
            ("one http(s) origin", "//127.0.0.1:8385"),
            ("one http(s) origin", "http://127.0.0.1:8385/path"),
            ("one http(s) origin", "http://127.0.0.1:8385?query=1"),
            ("one exact authority", "http://127.0.0.1:08385"),
        )
        for fragment, origin in cases:
            with self.subTest(origin=origin), self.assertRaisesRegex(
                BrokerConfigError, re.escape(fragment)
            ):
                ReaderSessionBroker(**common, public_origin=origin)

    def test_reader_auth_url_must_target_the_exact_reader_endpoint(self):
        common = dict(
            reader_type="cwa",
            reader_version="4.0.6",
            connector_id="01234567-89ab-4cde-8123-0123456789ab",
            public_origin="https://books.example.test",
            secret_key=b"s" * 32,
        )
        cases = (
            ("BT_READER_AUTH_URL is invalid", "http://[::1:8083/ajax/emailstat"),
            ("BT_READER_AUTH_URL is invalid", "http://calibre-web:bad/ajax/emailstat"),
            ("must target exact /ajax/emailstat", " http://calibre-web:8083/ajax/emailstat"),
            ("must target exact /ajax/emailstat", "http://calibre-web:8083/wrong"),
            ("must target exact /ajax/emailstat", "ftp://calibre-web:8083/ajax/emailstat"),
            (
                "must target exact /ajax/emailstat",
                "http://user:pass@calibre-web:8083/ajax/emailstat",
            ),
        )
        for fragment, auth_url in cases:
            with self.subTest(auth_url=auth_url), self.assertRaisesRegex(
                BrokerConfigError, re.escape(fragment)
            ):
                ReaderSessionBroker(**common, auth_url=auth_url)

    def test_broker_configuration_is_bounded_and_fail_closed(self):
        kavita = dict(
            reader_type="kavita",
            auth_url="http://kavita:5000/api/Account",
            reader_version="0.9.0.2",
            connector_id="01234567-89ab-4cde-8123-0123456789ab",
            public_origin="https://books.example.test",
            secret_key=b"s" * 32,
        )
        cwa = dict(
            reader_type="cwa",
            auth_url="http://calibre-web:8083/ajax/emailstat",
            reader_version="4.0.6",
            connector_id="01234567-89ab-4cde-8123-0123456789ab",
            public_origin="https://books.example.test",
            secret_key=b"s" * 32,
        )
        cases = (
            (kavita, "BT_READER_TYPE must be cwa or kavita", dict(reader_type="unknown")),
            (kavita, "not certified", dict(reader_version="0.9.9.9")),
            (cwa, "BT_READER_VERSION is required", dict(reader_version="")),
            (kavita, "BT_READER_CONNECTOR_ID must be a canonical UUID", dict(connector_id="not-a-uuid")),
            (kavita, "session key must contain at least 256 bits", dict(secret_key=b"s" * 31)),
            (kavita, "reader tenant key must contain at least 256 bits", dict(tenant_key=b"t" * 31)),
            (kavita, "BT_SESSION_TTL_SECONDS must be a positive integer", dict(ttl_seconds="soon")),
            (kavita, "must not exceed 300", dict(ttl_seconds=301)),
            (kavita, "BT_SESSION_MAX_ENTRIES must be a positive integer", dict(max_entries="many")),
            (kavita, "BT_READER_AUTH_TIMEOUT_SECONDS must be finite and positive", dict(timeout_seconds="soon")),
            (kavita, "BT_READER_AUTH_TIMEOUT_SECONDS must be finite and positive", dict(timeout_seconds="0")),
            (kavita, "BT_READER_AUTH_MAX_RESPONSE_BYTES must be a positive integer", dict(max_response_bytes="big")),
            (kavita, "BT_SESSION_COOKIE_NAME is invalid", dict(cookie_name="bad name")),
        )
        for base, fragment, overrides in cases:
            with self.subTest(fragment=fragment, overrides=overrides), \
                    self.assertRaisesRegex(BrokerConfigError, re.escape(fragment)):
                ReaderSessionBroker(**{**base, **overrides})

    def test_hostile_request_bindings_fail_before_the_upstream_probe(self):
        broker = self.broker()
        headers = {"Origin": "https://books.example.test", "Authorization": "Bearer access-token"}
        hostile = (
            CwaSessionBinding("", "Reader/1.0"),
            CwaSessionBinding(" 203.0.113.9", "Reader/1.0"),
            CwaSessionBinding("203.0.113.9, 198.51.100.7", "Reader/1.0"),
            CwaSessionBinding("203.0.113.9%", "Reader/1.0"),
            CwaSessionBinding("not-an-ip", "Reader/1.0"),
            CwaSessionBinding("203.0.113.9", "Reader\rInjected"),
            CwaSessionBinding("203.0.113.9", "Reader-☃"),
            CwaSessionBinding("203.0.113.9", "A" * 4097),
        )
        for binding in hostile:
            with self.subTest(binding=binding), self.assertRaises(BrokerRejected):
                broker.exchange(headers, binding)
        self.assertEqual(self.calls, [])

    def test_binding_without_a_user_agent_is_accepted_and_bound(self):
        broker = self.broker()
        issue = broker.exchange(
            {"Origin": "https://books.example.test", "Authorization": "Bearer access-token"},
            CwaSessionBinding("203.0.113.9", None),
        )
        # An absent user agent must stay absent on the wire, never synthesized.
        self.assertEqual(self.calls[0][1]["headers"]["User-Agent"], SKIP_HEADER)
        self.assertEqual(
            broker.authenticate(
                {"Cookie": f"__Host-bt-session={issue.token}"},
                CwaSessionBinding("203.0.113.9", None),
            ),
            issue.subject,
        )
        with self.assertRaises(BrokerRejected):
            broker.authenticate(
                {"Cookie": f"__Host-bt-session={issue.token}"},
                CwaSessionBinding("203.0.113.9", "Reader/1.0"),
            )

    def test_bearer_and_chunked_credentials_are_validated_before_the_probe(self):
        origin = {"Origin": "https://books.example.test"}
        calls_before = len(self.calls)
        # Cross-site browser contexts never reach the reader.
        with self.assertRaises(BrokerRejected):
            self.broker().exchange(
                {
                    **origin,
                    "Sec-Fetch-Site": "cross-site",
                    "Authorization": "Bearer access-token",
                },
                self.binding(),
            )
        # Malformed bearer headers are rejected without a probe.
        for authorization in (
            "Basic credentials",
            "Bearer  spaced",
            "Bearer ",
            "Bearer bad\x7f",
        ):
            with self.subTest(authorization=authorization), self.assertRaises(BrokerRejected):
                self.broker().exchange({**origin, "Authorization": authorization}, self.binding())
        # Chunked OIDC cookies must be exactly bounded.
        for cookie in (
            ".AspNetCore.Cookies=chunks-17",
            ".AspNetCore.Cookies=plain; .AspNetCore.CookiesC1=orphan",
        ):
            with self.subTest(cookie=cookie), self.assertRaises(BrokerRejected):
                self.broker().exchange({**origin, "Cookie": cookie}, self.binding())
        self.assertEqual(len(self.calls), calls_before)

    def test_cookie_header_parsing_is_bounded_and_skips_hostile_entries(self):
        origin = {"Origin": "https://books.example.test"}
        # Hostile raw headers are rejected outright.
        for cookie in ("session=one\x7f", "session=" + "a" * 16_400):
            with self.subTest(cookie=cookie[:24]), self.assertRaises(BrokerRejected):
                self.broker().exchange({**origin, "Cookie": cookie}, self.binding())
        # Invalid cookie names and duplicate names are skipped; the
        # well-formed credential still forwards alone.
        cwa_broker = self.broker(
            reader_type="cwa", transport=self.transport(b"[]")
        )
        cwa_broker.exchange(
            {
                **origin,
                "Cookie": "bad name!=skipped; session=two; session=one",
            },
            self.binding(),
        )
        self.assertEqual(
            self.calls[-1][1]["headers"]["Cookie"], "session=two"
        )

    def test_authority_response_body_is_validated_and_bounded(self):
        headers = {"Origin": "https://books.example.test", "Authorization": "Bearer access-token"}
        # A non-JSON authority response proves nothing about credentials.
        with self.assertRaises(BrokerRejected):
            self.broker(transport=self.transport(b"<html>", content_type="text/html")).exchange(
                headers, self.binding()
            )
        # A non-integer Content-Length is an unavailable authority.
        def garbled(url, **kwargs):
            self.calls.append((url, kwargs))
            response = FakeResponse(b"{}")
            response.headers["Content-Length"] = "many"
            return response

        with self.assertRaises(BrokerUnavailable):
            self.broker(transport=garbled).exchange(headers, self.binding())

        # No Content-Length at all still streams the bounded body.
        def unspecified(url, **kwargs):
            self.calls.append((url, kwargs))
            response = FakeResponse(
                json.dumps({"id": 7, "kavitaVersion": "0.9.0.2"}).encode()
            )
            del response.headers["Content-Length"]
            return response

        issue = self.broker(transport=unspecified).exchange(headers, self.binding())
        self.assertEqual(issue.token, "A" * 43)

        # Streaming past the deadline is cut off mid-body.
        def slow(url, **kwargs):
            self.calls.append((url, kwargs))
            response = FakeResponse(
                json.dumps({"id": 7, "kavitaVersion": "0.9.0.2"}).encode()
            )

            def dripping(chunk_size=8192):
                yield b'{"id'
                self.clock.value = 103.0  # the probe deadline was 102.0
                yield b': 7, "kavitaVersion": "0.9.0.2"}'

            response.iter_content = dripping
            return response

        with self.assertRaises(BrokerUnavailable):
            self.broker(transport=slow).exchange(headers, self.binding())

        # Non-bytes chunks are an unavailable authority, never a parsed body.
        def poisoned(url, **kwargs):
            self.calls.append((url, kwargs))
            response = FakeResponse(b'{"id": 7}')
            response.iter_content = lambda chunk_size=8192: iter([b'{"id', "not-bytes"])
            return response

        with self.assertRaises(BrokerUnavailable):
            self.broker(transport=poisoned).exchange(headers, self.binding())

    def test_authority_that_answers_after_the_deadline_is_unavailable(self):
        def late(url, **kwargs):
            self.calls.append((url, kwargs))
            self.clock.value = 103.0  # the probe deadline was 102.0
            return FakeResponse(json.dumps({"id": 7, "kavitaVersion": "0.9.0.2"}).encode())

        with self.assertRaises(BrokerUnavailable):
            self.broker(transport=late).exchange(
                {"Origin": "https://books.example.test", "Authorization": "Bearer access-token"},
                self.binding(),
            )
        self.assertEqual(len(self.calls), 1)

    def test_authority_payload_shape_is_the_identity_contract(self):
        # CWA answers with a task list, never a bare object.
        with self.assertRaises(BrokerRejected):
            self.broker(
                reader_type="cwa", transport=self.transport(b'{"authenticated": true}')
            ).exchange(
                {"Origin": "https://books.example.test", "Cookie": "session=opaque"},
                self.binding(),
            )
        # Kavita answers with an account object, never a list.
        with self.assertRaises(BrokerRejected):
            self.broker(transport=self.transport(b"[7]")).exchange(
                {"Origin": "https://books.example.test", "Authorization": "Bearer access-token"},
                self.binding(),
            )

    def test_probe_failures_are_sanitized_as_unavailable(self):
        def broken(*_args, **_kwargs):
            raise RuntimeError("private authority detail")

        with self.assertRaises(BrokerUnavailable) as captured:
            self.broker(transport=broken).exchange(
                {"Origin": "https://books.example.test", "Authorization": "Bearer access-token"},
                self.binding(),
            )
        self.assertNotIn("private authority detail", str(captured.exception))

    def test_cleanup_failures_never_change_the_probe_outcome(self):
        class UnclosableResponse(FakeResponse):
            def close(self):
                raise RuntimeError("close failed")

        issue = self.broker(
            transport=lambda url, **kwargs: UnclosableResponse(
                json.dumps({"id": 7, "kavitaVersion": "0.9.0.2"}).encode()
            )
        ).exchange(
            {"Origin": "https://books.example.test", "Authorization": "Bearer access-token"},
            self.binding(),
        )
        self.assertEqual(issue.token, "A" * 43)

        fake_session = mock.Mock()
        fake_session.trust_env = True
        fake_session.get.return_value = FakeResponse(
            json.dumps({"id": 7, "kavitaVersion": "0.9.0.2"}).encode()
        )
        fake_session.close.side_effect = RuntimeError("close failed")
        broker = ReaderSessionBroker(
            reader_type="kavita",
            auth_url="http://kavita:5000/api/Account",
            reader_version="0.9.0.2",
            connector_id="01234567-89ab-4cde-8123-0123456789ab",
            public_origin="https://books.example.test",
            secret_key=b"s" * 32,
            http_get=None,
            clock=self.clock,
            token_factory=lambda: next(self.tokens),
        )
        with mock.patch.object(requests, "Session", return_value=fake_session):
            issue = broker.exchange(
                {
                    "Origin": "https://books.example.test",
                    "Authorization": "Bearer access-token",
                },
                self.binding(),
            )
        self.assertEqual(issue.token, "B" * 43)

    def test_default_transport_is_proxy_isolated_and_user_agent_honest(self):
        fake_session = mock.Mock()
        fake_session.trust_env = True
        fake_session.get.return_value = FakeResponse(
            json.dumps({"id": 7, "kavitaVersion": "0.9.0.2"}).encode()
        )
        broker = ReaderSessionBroker(
            reader_type="kavita",
            auth_url="http://kavita:5000/api/Account",
            reader_version="0.9.0.2",
            connector_id="01234567-89ab-4cde-8123-0123456789ab",
            public_origin="https://books.example.test",
            secret_key=b"s" * 32,
            http_get=None,
            clock=self.clock,
            token_factory=lambda: next(self.tokens),
        )
        with mock.patch.object(requests, "Session", return_value=fake_session):
            issue = broker.exchange(
                {
                    "Origin": "https://books.example.test",
                    "Authorization": "Bearer access-token",
                },
                CwaSessionBinding("203.0.113.9", None),
            )
        self.assertFalse(fake_session.trust_env)
        self.assertEqual(
            fake_session.get.call_args.kwargs["headers"],
            {
                "Accept": "application/json",
                "Authorization": "Bearer access-token",
                "X-Forwarded-For": "203.0.113.9",
                "User-Agent": SKIP_HEADER,
            },
        )
        fake_session.close.assert_called()
        self.assertEqual(issue.token, "A" * 43)

    def test_generated_session_token_must_match_the_wire_contract(self):
        weak = ReaderSessionBroker(
            reader_type="kavita",
            auth_url="http://kavita:5000/api/Account",
            reader_version="0.9.0.2",
            connector_id="01234567-89ab-4cde-8123-0123456789ab",
            public_origin="https://books.example.test",
            secret_key=b"s" * 32,
            http_get=self.transport(
                json.dumps({"id": 7, "kavitaVersion": "0.9.0.2"}).encode()
            ),
            clock=self.clock,
            token_factory=lambda: "short",
        )
        with self.assertRaisesRegex(
            BrokerUnavailable, "session credential generation failed"
        ):
            weak.exchange(
                {"Origin": "https://books.example.test", "Authorization": "Bearer access-token"},
                self.binding(),
            )

    def test_session_store_evicts_expired_and_overflow_records(self):
        headers = {"Origin": "https://books.example.test", "Authorization": "Bearer access-token"}
        broker = self.broker()
        first = broker.exchange(headers, self.binding())
        self.clock.value += 301
        second = broker.exchange(headers, self.binding())
        # The expired session is gone for good: its token never
        # authenticates again, while the newest one still works.
        with self.assertRaises(BrokerRejected):
            broker.authenticate(
                {"Cookie": f"__Host-bt-session={first.token}"}, self.binding()
            )
        self.assertEqual(
            broker.authenticate(
                {"Cookie": f"__Host-bt-session={second.token}"}, self.binding()
            ),
            second.subject,
        )

        bounded = ReaderSessionBroker(
            reader_type="kavita",
            auth_url="http://kavita:5000/api/Account",
            reader_version="0.9.0.2",
            connector_id="01234567-89ab-4cde-8123-0123456789ab",
            public_origin="https://books.example.test",
            secret_key=b"s" * 32,
            max_entries=2,
            http_get=self.transport(
                json.dumps({"id": 7, "kavitaVersion": "0.9.0.2"}).encode()
            ),
            clock=self.clock,
            token_factory=lambda: next(self.tokens),
        )
        first = bounded.exchange(headers, self.binding())
        bounded.exchange(headers, self.binding())
        third = bounded.exchange(headers, self.binding())
        with self.assertRaises(BrokerRejected):
            bounded.authenticate(
                {"Cookie": f"__Host-bt-session={first.token}"}, self.binding()
            )
        self.assertEqual(
            bounded.authenticate(
                {"Cookie": f"__Host-bt-session={third.token}"}, self.binding()
            ),
            third.subject,
        )

    def test_loopback_development_cookie_contract(self):
        local = ReaderSessionBroker(
            reader_type="kavita",
            auth_url="http://kavita:5000/api/Account",
            reader_version="0.9.0.2",
            connector_id="01234567-89ab-4cde-8123-0123456789ab",
            public_origin="http://127.0.0.1:8385",
            secret_key=b"s" * 32,
            http_get=self.transport(
                json.dumps({"id": 7, "kavitaVersion": "0.9.0.2"}).encode()
            ),
            clock=self.clock,
            token_factory=lambda: next(self.tokens),
        )
        self.assertEqual(local.cookie_name, "bt-session")
        issue = local.exchange(
            {"Origin": "http://127.0.0.1:8385", "Authorization": "Bearer access-token"},
            self.binding(),
        )
        self.assertIn("bt-session=", issue.set_cookie)
        self.assertNotIn("Secure", issue.set_cookie)
        self.assertIn("HttpOnly", issue.set_cookie)
        self.assertIn("SameSite=Strict", issue.set_cookie)
        # clear_cookie mirrors the issue flags for logout.
        clear = local.clear_cookie
        self.assertTrue(clear.startswith("bt-session="))
        self.assertIn("Max-Age=0", clear)
        self.assertIn("HttpOnly", clear)
        self.assertIn("SameSite=Strict", clear)
        self.assertNotIn("Secure", clear)
        secure_clear = self.broker().clear_cookie
        self.assertTrue(secure_clear.startswith("__Host-bt-session="))
        self.assertIn("Secure", secure_clear)
        self.assertIn("Max-Age=0", secure_clear)
        # Malformed tokens never authenticate.
        with self.assertRaises(BrokerRejected):
            local.authenticate({"Cookie": "bt-session=short"}, self.binding())
        # A malformed revoke cookie is a silent no-op and destroys nothing.
        local.revoke({"Cookie": "bt-session=garbage"}, self.binding())
        self.assertEqual(
            local.authenticate(
                {"Cookie": f"bt-session={issue.token}"}, self.binding()
            ),
            issue.subject,
        )
        # Revoking with a foreign cookie set is rejected outright.
        with self.assertRaises(BrokerRejected):
            local.revoke({"Cookie": "theme=dark"}, self.binding())

    @unittest.skipIf(os.name == "nt", "POSIX symlinks")
    def test_session_key_loading_rejects_symlinks_and_unwritable_parents(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            real = root / "real-key"
            real.write_bytes(b"k" * 32)
            os.chmod(real, 0o600)
            link = root / "linked-key"
            os.symlink(real, link)
            with self.assertRaisesRegex(BrokerConfigError, "symbolic link"):
                load_or_create_session_key(link)

            real_dir = root / "real-dir"
            real_dir.mkdir()
            linked_dir = root / "linked-dir"
            os.symlink(real_dir, linked_dir)
            with self.assertRaisesRegex(BrokerConfigError, "symbolic link"):
                load_or_create_session_key(linked_dir / "key")

            blocker = root / "blocker"
            blocker.write_text("regular file", encoding="utf-8")
            with self.assertRaisesRegex(BrokerConfigError, "unavailable"):
                load_or_create_session_key(blocker / "key")

    def test_key_creation_survives_directory_fsync_failure_and_cleans_up_after_write_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key = root / "reader_session_key"
            # The directory fsync is best-effort: its failure must not fail startup.
            with mock.patch("os.fsync", side_effect=[None, OSError("no dir fsync")]):
                load_or_create_session_key(key)
            self.assertEqual(len(key.read_bytes()), 32)
            # A failed write never leaves a partial key behind.
            key.unlink()
            with mock.patch("os.fsync", side_effect=OSError("disk full")), \
                    self.assertRaisesRegex(BrokerConfigError, "unavailable"):
                load_or_create_session_key(key)
            self.assertFalse(key.exists())
            self.assertEqual(list(root.iterdir()), [])


class TenantKeyTests(unittest.TestCase):
    """Cache and glossary tenants must survive reinstall/upgrade."""

    ENV = {
        "BT_READER_TYPE": "kavita",
        "BT_READER_AUTH_URL": "http://kavita:5000/api/Account",
        "BT_READER_VERSION": "0.9.1.4",
        "BT_READER_CONNECTOR_ID": "01234567-89ab-4cde-8123-0123456789ab",
        "BT_PUBLIC_ORIGIN": "https://books.example.test",
    }

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        self.session_key = self.data / "reader_session_key"
        self.tenant_key = self.data / "tenant_key"

    def broker(self):
        return broker_from_environment(
            {**self.ENV, "BT_SESSION_KEY_PATH": str(self.session_key)}
        )

    def test_uninstall_regenerating_the_session_key_keeps_tenants(self):
        first = self.broker()
        session_before = self.session_key.read_bytes()
        self.session_key.unlink()  # btctl uninstall removes only this file

        second = self.broker()

        self.assertNotEqual(self.session_key.read_bytes(), session_before)
        self.assertEqual(first._subject("7"), second._subject("7"))
        self.assertNotEqual(first._subject("7"), first._subject("8"))
        # A fresh install never reuses session-key bytes for its tenant key.
        self.assertNotEqual(self.tenant_key.read_bytes(), session_before)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.tenant_key.stat().st_mode), 0o600)

    def test_split_reinstall_with_a_new_connector_id_keeps_tenants(self):
        first = self.broker()
        self.session_key.unlink()
        reinstalled = broker_from_environment({
            **self.ENV,
            "BT_SESSION_KEY_PATH": str(self.session_key),
            # Split and Unraid installs regenerate the connector id.
            "BT_READER_CONNECTOR_ID": "fedcba98-7654-4321-8fed-cba987654321",
        })

        self.assertEqual(first._subject("7"), reinstalled._subject("7"))

    def test_retained_data_pointed_at_another_reader_gets_new_tenants(self):
        first = self.broker()
        self.session_key.unlink()
        other_reader = broker_from_environment({
            **self.ENV,
            "BT_SESSION_KEY_PATH": str(self.session_key),
            "BT_READER_AUTH_URL": "http://kavita-b:5000/api/Account",
        })

        self.assertNotEqual(first._subject("7"), other_reader._subject("7"))

    def test_equivalent_authority_spellings_share_tenants(self):
        first = self.broker()
        for spelling in (
            "http://KAVITA:5000/api/Account",
            "HTTP://kavita:05000/api/Account",
        ):
            with self.subTest(spelling=spelling):
                same = broker_from_environment({
                    **self.ENV,
                    "BT_SESSION_KEY_PATH": str(self.session_key),
                    "BT_READER_AUTH_URL": spelling,
                })
                self.assertEqual(first._subject("7"), same._subject("7"))
        default_port = broker_from_environment({
            **self.ENV,
            "BT_SESSION_KEY_PATH": str(self.session_key),
            "BT_READER_AUTH_URL": "http://kavita/api/Account",
        })
        self.assertEqual(
            default_port._subject("7"),
            broker_from_environment({
                **self.ENV,
                "BT_SESSION_KEY_PATH": str(self.session_key),
                "BT_READER_AUTH_URL": "http://kavita:80/api/Account",
            })._subject("7"),
        )

    def test_ipv6_authorities_keep_one_bracketed_tenant_identity(self):
        common = dict(
            reader_type="kavita",
            reader_version="0.9.1.4",
            connector_id="01234567-89ab-4cde-8123-0123456789ab",
            public_origin="https://books.example.test",
            secret_key=b"s" * 32,
        )
        explicit = ReaderSessionBroker(
            auth_url="http://[2001:db8::7]:80/api/Account", **common
        )
        implicit = ReaderSessionBroker(
            auth_url="http://[2001:db8::7]/api/Account", **common
        )
        self.assertEqual(explicit._subject("7"), implicit._subject("7"))

    def test_installs_with_separate_data_keep_separate_tenants(self):
        with tempfile.TemporaryDirectory() as other:
            other_install = broker_from_environment({
                **self.ENV,
                "BT_SESSION_KEY_PATH": str(Path(other) / "reader_session_key"),
            })
            self.assertNotEqual(self.broker()._subject("7"), other_install._subject("7"))

    def test_operator_group_installs_create_a_manifest_readable_tenant_key(self):
        if os.name == "nt":
            self.skipTest("POSIX modes")
        broker_from_environment({
            **self.ENV,
            "BT_SESSION_KEY_PATH": str(self.session_key),
            "BT_CACHE_OPERATOR_GROUP_ACCESS": "true",
        })

        # btctl reads every split data file for migration manifests.
        self.assertEqual(stat.S_IMODE(self.tenant_key.stat().st_mode), 0o640)
        self.assertEqual(stat.S_IMODE(self.session_key.stat().st_mode), 0o600)

    def test_tenant_key_accepts_operator_group_read_but_nothing_wider(self):
        first = self.broker()
        if os.name == "nt":
            self.skipTest("POSIX modes")
        # Split data preparation re-modes retained files 0640 for manifests.
        self.tenant_key.chmod(0o640)
        self.assertEqual(self.broker()._subject("7"), first._subject("7"))
        for mode in (0o644, 0o660, 0o602):
            with self.subTest(mode=oct(mode)):
                self.tenant_key.chmod(mode)
                with self.assertRaises(BrokerConfigError):
                    self.broker()
        # The session key itself still requires exactly 0600.
        self.tenant_key.chmod(0o600)
        self.session_key.chmod(0o640)
        with self.assertRaises(BrokerConfigError):
            self.broker()

    def test_invalid_seed_is_rejected(self):
        with self.assertRaises(BrokerConfigError):
            load_or_create_session_key(self.tenant_key, initial=b"short")
        self.assertFalse(self.tenant_key.exists())

    def test_existing_install_keeps_its_current_tenants_on_first_start(self):
        legacy_secret = load_or_create_session_key(self.session_key)
        legacy = ReaderSessionBroker(
            reader_type="kavita",
            auth_url=self.ENV["BT_READER_AUTH_URL"],
            reader_version="0.9.1.4",
            connector_id=self.ENV["BT_READER_CONNECTOR_ID"],
            public_origin=self.ENV["BT_PUBLIC_ORIGIN"],
            secret_key=legacy_secret,
        )

        upgraded = self.broker()

        self.assertEqual(self.tenant_key.read_bytes(), legacy_secret)
        self.assertEqual(upgraded._subject("7"), legacy._subject("7"))

    def test_session_tokens_still_use_the_ephemeral_session_key(self):
        self.tenant_key.write_bytes(b"t" * 32)
        self.tenant_key.chmod(0o600)

        broker = self.broker()

        self.assertNotEqual(self.session_key.read_bytes(), b"t" * 32)
        self.assertEqual(broker._secret, self.session_key.read_bytes())
        self.assertNotEqual(broker._token_digest("A" * 43), hmac_digest(b"t" * 32))

    def test_unsafe_tenant_key_fails_closed(self):
        self.tenant_key.write_bytes(b"short")
        self.tenant_key.chmod(0o600)

        with self.assertRaises(BrokerConfigError):
            self.broker()


def hmac_digest(key):
    import hmac as _hmac

    return _hmac.digest(key, b"token\x00" + b"A" * 43, "sha256")


def _signed_cookie(payload, *, stamp="ZZ0001", compressed=False):
    """Build an itsdangerous-shaped cookie; the signature is opaque here."""
    raw = json.dumps(payload, separators=(",", ":")).encode()
    if compressed:
        raw = zlib.compress(raw)
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    return ("." if compressed else "") + f"{body}.{stamp}.signature-{stamp}"


class CwaStableIdentityTests(unittest.TestCase):
    """CWA re-signs its session cookie on every request; tenants must not."""

    ORIGIN = "https://books.example.test"

    def setUp(self):
        self.calls = []
        self.tokens = (f"{letter}" * 43 for letter in "ABCDEFGH")

    def broker(self, accepts):
        def get(url, **kwargs):
            cookie = kwargs["headers"]["Cookie"]
            self.calls.append(cookie)
            if accepts(cookie):
                return FakeResponse(b"[]")
            return FakeResponse(b"", status=401)

        return ReaderSessionBroker(
            reader_type="cwa",
            auth_url="http://calibre-web:8083/ajax/emailstat",
            reader_version="4.0.6",
            connector_id="01234567-89ab-4cde-8123-0123456789ab",
            public_origin=self.ORIGIN,
            secret_key=b"s" * 32,
            http_get=get,
            clock=Clock(),
            token_factory=lambda: next(self.tokens),
        )

    def exchange(self, broker, cookie):
        issue = broker.exchange(
            {"Origin": self.ORIGIN, "Cookie": cookie},
            CwaSessionBinding("203.0.113.9", "Reader/1.0"),
        )
        return issue.subject

    def test_rotated_session_cookies_of_one_user_share_one_tenant(self):
        broker = self.broker(lambda cookie: True)
        first = _signed_cookie({"_user_id": "3", "_random": "r1"}, stamp="AAAA")
        rotated = _signed_cookie(
            {"_user_id": "3", "_random": "r1", "magic_shelf_counts": {}},
            stamp="AAAB",
            compressed=True,
        )
        other_user = _signed_cookie({"_user_id": "4"}, stamp="AAAA")

        subjects = [
            self.exchange(broker, f"session={first}"),
            self.exchange(broker, f"session={rotated}; remember_token=opaque"),
            self.exchange(broker, f"session={other_user}"),
        ]

        self.assertEqual(subjects[0], subjects[1])
        self.assertNotEqual(subjects[0], subjects[2])
        # The probe carries exactly the credential the user id was read from.
        self.assertEqual(
            self.calls,
            [f"session={first}", f"session={rotated}", f"session={other_user}"],
        )

    def test_rejected_session_falls_back_to_a_remember_token_only_probe(self):
        session = _signed_cookie({"_user_id": "3"}, stamp="AAAA")
        remember = _signed_cookie({"user": 3, "random": "r1"}, stamp="BBBB")
        broker = self.broker(lambda cookie: cookie.startswith("remember_token="))

        via_remember = self.exchange(
            broker, f"session={session}; remember_token={remember}"
        )
        via_session = self.exchange(
            self.broker(lambda cookie: True), f"session={session}"
        )

        self.assertEqual(
            self.calls,
            [f"session={session}", f"remember_token={remember}", f"session={session}"],
        )
        self.assertEqual(via_remember, via_session)

    def test_single_cookie_probes_keep_the_browser_binding(self):
        headers = []
        broker = self.broker(lambda cookie: True)
        original = broker._http_get
        broker._http_get = lambda url, **kwargs: (
            headers.append(kwargs["headers"]) or original(url, **kwargs)
        )

        self.exchange(broker, f"session={_signed_cookie({'_user_id': '3'})}")

        self.assertEqual(headers[0]["X-Forwarded-For"], "203.0.113.9")
        self.assertEqual(headers[0]["User-Agent"], "Reader/1.0")

    def test_both_identifying_cookies_rejected_stops_after_two_probes(self):
        session = _signed_cookie({"_user_id": "3"})
        remember = _signed_cookie({"user": 3, "random": "r1"})

        def redirect_to_login(url, **kwargs):
            self.calls.append(kwargs["headers"]["Cookie"])
            return FakeResponse(b"", status=302, content_type="text/html")

        broker = self.broker(lambda cookie: False)
        broker._http_get = redirect_to_login
        with self.assertRaises(BrokerRejected):
            self.exchange(broker, f"session={session}; remember_token={remember}")
        self.assertEqual(
            self.calls, [f"session={session}", f"remember_token={remember}"]
        )

    def test_unavailable_authority_fails_closed_without_fallback(self):
        session = _signed_cookie({"_user_id": "3"})
        remember = _signed_cookie({"user": 3, "random": "r1"})
        broker = self.broker(lambda cookie: False)
        broker._http_get = lambda url, **kwargs: (
            self.calls.append(kwargs["headers"]["Cookie"])
            or FakeResponse(b"", status=503)
        )

        with self.assertRaises(BrokerUnavailable):
            self.exchange(broker, f"session={session}; remember_token={remember}")
        self.assertEqual(self.calls, [f"session={session}"])

    def test_large_compressed_session_still_identifies_its_user(self):
        shelves = {str(index): [index, "x" * 40] for index in range(400)}
        session = _signed_cookie(
            {"_user_id": "3", "magic_shelf_counts": shelves}, compressed=True
        )
        broker = self.broker(lambda cookie: True)

        self.assertEqual(
            self.exchange(broker, f"session={session}"),
            self.exchange(broker, f"session={_signed_cookie({'_user_id': '3'})}"),
        )

    def test_rejected_identifying_cookies_never_fall_back_to_a_wider_probe(self):
        session = _signed_cookie({"_user_id": "3"})
        broker = self.broker(lambda cookie: False)

        with self.assertRaises(BrokerRejected):
            self.exchange(broker, f"session={session}")
        self.assertEqual(self.calls, [f"session={session}"])

    def test_undecodable_cookie_still_gets_the_combined_legacy_probe(self):
        session = _signed_cookie({"_user_id": "3"})
        broker = self.broker(lambda cookie: "remember_token=" in cookie)

        subject = self.exchange(broker, f"session={session}; remember_token=opaque")

        self.assertEqual(
            self.calls,
            [f"session={session}", f"session={session}; remember_token=opaque"],
        )
        self.assertTrue(subject.startswith("reader-session:cwa:"))

    def test_malformed_or_hostile_payloads_are_not_identities(self):
        bomb = zlib.compress(b"[" + b" " * 5_000_000 + b"]")
        hostile = [
            "." + base64.urlsafe_b64encode(bomb).rstrip(b"=").decode() + ".t.s",
            _signed_cookie({"_user_id": "0"}),
            _signed_cookie({"_user_id": "3x"}),
            _signed_cookie({"_user_id": True}),
            _signed_cookie({"_user_id": ["3"]}),
            _signed_cookie(["_user_id", "3"]),
            "not-base64!.t.s",
        ]
        for value in hostile:
            with self.subTest(value=value[:24]):
                self.calls.clear()
                broker = self.broker(lambda cookie: True)
                self.exchange(broker, f"session={value}")
                # No user id was extracted, so only the legacy probe ran.
                self.assertEqual(self.calls, [f"session={value}"])

    def test_empty_compressed_cookie_payload_stays_opaque(self):
        self.calls.clear()
        broker = self.broker(lambda cookie: True)
        # "." marks a compressed cookie with an empty payload segment.
        self.exchange(broker, "session=.")
        # Nothing decodes to a user, so only the combined probe ran.
        self.assertEqual(self.calls, ["session=."])


class ReaderSessionEndpointTests(unittest.TestCase):
    def setUp(self):
        import server

        self.server = server
        self.original_authenticator = server.AUTHENTICATOR
        self.original_public_origin = server.BT_PUBLIC_ORIGIN
        server.BT_PUBLIC_ORIGIN = "https://books.example.test"
        with server._rate_limit_lock:
            server._rate_limit_store.clear()
            server._auth_rate_limit_store.clear()
            server._auth_inflight_store.clear()

    def tearDown(self):
        self.server.AUTHENTICATOR = self.original_authenticator
        self.server.BT_PUBLIC_ORIGIN = self.original_public_origin

    def test_exchange_then_translation_uses_only_broker_identity(self):
        calls = []

        def get(url, **kwargs):
            calls.append((url, kwargs))
            return FakeResponse(b'{"id":7,"kavitaVersion":"0.9.0.2"}')

        broker = ReaderSessionBroker(
            reader_type="kavita",
            auth_url="http://kavita:5000/api/Account",
            reader_version="0.9.0.2",
            connector_id="01234567-89ab-4cde-8123-0123456789ab",
            public_origin="https://books.example.test",
            secret_key=b"s" * 32,
            http_get=get,
            token_factory=lambda: "A" * 43,
        )
        self.server.AUTHENTICATOR = RequestAuthenticator(
            mode="reader_session", reader_session_broker=broker
        )
        client = self.server.app.test_client()
        client.environ_base["HTTP_ORIGIN"] = "https://books.example.test"

        exchange = client.post(
            "/session",
            headers={
                "Origin": "https://books.example.test",
                "Authorization": "Bearer access-token",
                "User-Agent": "Reader/1.0",
            },
        )
        translated = client.post(
            "/translate",
            json={
                "text": "same",
                "source_lang": "English",
                "target_lang": "English",
                "provider_policy": {
                    **self.server.provider_policy(),
                    "generation": self.server.PROVIDER_POLICY_GENERATION,
                },
            },
            headers={"User-Agent": "Reader/1.0"},
        )

        self.assertEqual(exchange.status_code, 200, exchange.get_json())
        self.assertEqual(exchange.get_json()["expires_in"], 300)
        self.assertIn("__Host-bt-session=", exchange.headers["Set-Cookie"])
        self.assertEqual(translated.status_code, 200, translated.get_json())
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["headers"]["Authorization"], "Bearer access-token")

    def test_exchange_rejects_body_and_wrong_origin_without_upstream_call(self):
        calls = []

        def get(*args, **kwargs):
            calls.append((args, kwargs))
            return FakeResponse(b'{}')

        broker = ReaderSessionBroker(
            reader_type="kavita",
            auth_url="http://kavita:5000/api/Account",
            reader_version="0.9.0.2",
            connector_id="01234567-89ab-4cde-8123-0123456789ab",
            public_origin="https://books.example.test",
            secret_key=b"s" * 32,
            http_get=get,
        )
        self.server.AUTHENTICATOR = RequestAuthenticator(
            mode="reader_session", reader_session_broker=broker
        )
        client = self.server.app.test_client()

        body = client.post(
            "/session",
            data=b"{}",
            headers={
                "Origin": "https://books.example.test",
                "Authorization": "Bearer access-token",
            },
        )
        wrong_origin = client.post(
            "/session",
            headers={
                "Origin": "https://evil.example.test",
                "Authorization": "Bearer access-token",
            },
        )

        self.assertEqual(body.status_code, 400)
        self.assertEqual(wrong_origin.status_code, 403)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
