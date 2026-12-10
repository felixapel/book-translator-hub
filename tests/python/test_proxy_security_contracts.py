"""Security contracts for proxy trust and header/cookie naming.

Covers ``proxy.edge_trust.parse_edge_trusted_proxies`` (bounded exact IPv4
peers, rejection messages that never echo the rejected input) and
``proxy.header_contract`` (session cookie naming against the public-origin
security boundary, and reader identity headers that cannot alias managed
proxy headers). Stdlib ``unittest`` only; no network or Docker.
"""

from __future__ import annotations

import unittest

from proxy import header_contract
from proxy.edge_trust import parse_edge_trusted_proxies
from proxy.header_contract import (
    COOKIE_NAME_RE,
    session_cookie_name,
    validate_reader_identity_header,
)

EDGE_ERROR = (
    "BT_EDGE_TRUSTED_PROXIES must be a bounded list of at most 32 exact IPv4 peers"
)
COOKIE_INVALID = "BT_SESSION_COOKIE_NAME is invalid"
COOKIE_BOUNDARY = (
    "BT_SESSION_COOKIE_NAME must match the public origin security boundary"
)
HEADER_FORMAT = "BT_CWA_IDENTITY_HEADER must be one bounded HTTP header name"
HEADER_CONFLICT = (
    "BT_CWA_IDENTITY_HEADER conflicts with a proxy-managed security header"
)


class EdgeTrustTests(unittest.TestCase):
    def assertRejected(self, value):
        with self.assertRaises(ValueError) as error:
            parse_edge_trusted_proxies(value)
        self.assertEqual(str(error.exception), EDGE_ERROR)
        return error.exception

    def test_empty_value_means_no_trusted_peers(self):
        self.assertEqual(parse_edge_trusted_proxies(""), ())

    def test_single_bare_and_slash32_peers_canonicalize_identically(self):
        self.assertEqual(parse_edge_trusted_proxies("10.0.0.1"), ("10.0.0.1",))
        self.assertEqual(parse_edge_trusted_proxies("10.0.0.1/32"), ("10.0.0.1",))

    def test_peers_are_sorted_and_deduped_across_spellings(self):
        self.assertEqual(
            parse_edge_trusted_proxies("10.0.0.2,10.0.0.1/32,10.0.0.2"),
            ("10.0.0.1", "10.0.0.2"),
        )
        self.assertEqual(
            parse_edge_trusted_proxies("10.0.0.2, 10.0.0.10,10.0.0.1"),
            ("10.0.0.1", "10.0.0.10", "10.0.0.2"),
        )

    def test_exactly_32_peers_are_accepted(self):
        value = ",".join(f"10.0.{index}.1" for index in range(32))
        result = parse_edge_trusted_proxies(value)
        self.assertEqual(len(result), 32)
        self.assertEqual(result, tuple(sorted(set(result))))

    def test_33_peers_are_rejected(self):
        value = ",".join(f"10.0.{index}.1" for index in range(33))
        self.assertRejected(value)

    def test_more_than_4096_characters_is_rejected(self):
        value = ",".join(["198.51.100.1"] * 400)
        self.assertGreater(len(value), 4096)
        error = self.assertRejected(value)
        self.assertNotIn("198.51.100.1", str(error))

    def test_ipv6_peers_are_rejected(self):
        for value in ("::1", "2001:db8::1", "0:0:0:0:0:0:0:1", "::1/128"):
            with self.subTest(value=value):
                self.assertRejected(value)

    def test_cidr_prefixes_other_than_32_are_rejected(self):
        for value in (
            "10.0.0.0/24",
            "10.0.0.1/0",
            "10.0.0.1/33",
            "10.0.0.1/",
            "10.0.0.1/032",
        ):
            with self.subTest(value=value):
                self.assertRejected(value)

    def test_unspecified_and_multicast_peers_are_rejected(self):
        for value in ("0.0.0.0", "0.0.0.0/32", "224.0.0.1", "239.255.0.1"):
            with self.subTest(value=value):
                self.assertRejected(value)

    def test_zone_ids_are_rejected(self):
        for value in ("10.0.0.1%25eth0", "fe80::1%eth0"):
            with self.subTest(value=value):
                self.assertRejected(value)

    def test_leading_or_trailing_whitespace_is_rejected(self):
        for value in (
            " 10.0.0.1",
            "10.0.0.1 ",
            " 10.0.0.1,10.0.0.2",
            "10.0.0.1,10.0.0.2 ",
            "\t10.0.0.1",
            " ",
        ):
            with self.subTest(value=repr(value)):
                self.assertRejected(value)

    def test_non_ascii_and_control_characters_are_rejected(self):
        for value in (
            "10.0.0.1,é.example",
            "１０.0.0.1",
            "10.0.0.1\n10.0.0.2",
            "10.0.0.1\x7f",
        ):
            with self.subTest(value=repr(value)):
                self.assertRejected(value)

    def test_malformed_peers_are_rejected(self):
        for value in (
            "not-an-ip",
            "10.0.0.999",
            "10.0.0",
            "010.0.0.1",
            "10.0.0.1,,10.0.0.2",
            "10.0.0.1,",
            ",",
        ):
            with self.subTest(value=value):
                self.assertRejected(value)

    def test_non_string_values_are_rejected(self):
        for value in (None, 32, ["10.0.0.1"], b"10.0.0.1"):
            with self.subTest(value=repr(value)):
                self.assertRejected(value)

    def test_rejection_message_never_echoes_rejected_input(self):
        cases = (
            ("198.51.100.77/24", "198.51.100.77"),
            ("203.0.113.9%25eth0", "203.0.113.9"),
            ("198.51.100.99,198.51.100.100/24", "198.51.100.99"),
            ("secret-marker-peer", "secret-marker-peer"),
        )
        for value, marker in cases:
            with self.subTest(value=value):
                error = self.assertRejected(value)
                self.assertNotIn(marker, str(error))
                self.assertNotIn(value, str(error))


class SessionCookieNameTests(unittest.TestCase):
    def test_defaults_follow_the_security_boundary(self):
        self.assertEqual(
            session_cookie_name(None, secure=True), "__Host-bt-session"
        )
        self.assertEqual(session_cookie_name(None, secure=False), "bt-session")
        self.assertEqual(
            session_cookie_name("", secure=True), "__Host-bt-session"
        )
        self.assertEqual(session_cookie_name("", secure=False), "bt-session")

    def test_valid_custom_names_are_accepted(self):
        cases = (
            ("__Host-bt-session-v2", True),
            ("__Host-x", True),
            ("bt-session", False),
            ("custom_name-1.2+3", False),
            ("a" * 128, False),
            ("__Host-" + "a" * 121, True),
        )
        for value, secure in cases:
            with self.subTest(value=value, secure=secure):
                self.assertEqual(session_cookie_name(value, secure=secure), value)

    def test_host_prefix_on_http_is_rejected(self):
        for value in ("__Host-bt-session", "__Host-custom"):
            with self.subTest(value=value), self.assertRaises(ValueError) as error:
                session_cookie_name(value, secure=False)
            self.assertEqual(str(error.exception), COOKIE_BOUNDARY)

    def test_missing_host_prefix_on_https_is_rejected(self):
        for value in ("bt-session", "custom"):
            with self.subTest(value=value), self.assertRaises(ValueError) as error:
                session_cookie_name(value, secure=True)
            self.assertEqual(str(error.exception), COOKIE_BOUNDARY)

    def test_host_prefix_matching_is_case_sensitive(self):
        with self.assertRaises(ValueError) as error:
            session_cookie_name("__host-custom", secure=True)
        self.assertEqual(str(error.exception), COOKIE_BOUNDARY)
        self.assertEqual(
            session_cookie_name("__host-custom", secure=False), "__host-custom"
        )

    def test_illegal_characters_are_rejected(self):
        for value in (
            "bad name",
            "bad;name",
            "bad=name",
            "bad,name",
            "bad/name",
            "bad(name)",
            "bad\tname",
            "bäd-name",
        ):
            with self.subTest(value=repr(value)):
                with self.assertRaises(ValueError) as error:
                    session_cookie_name(value, secure=False)
                self.assertEqual(str(error.exception), COOKIE_INVALID)

    def test_names_longer_than_128_characters_are_rejected(self):
        for value, secure in (("a" * 129, False), ("__Host-" + "a" * 122, True)):
            with self.subTest(length=len(value), secure=secure):
                with self.assertRaises(ValueError) as error:
                    session_cookie_name(value, secure=secure)
                self.assertEqual(str(error.exception), COOKIE_INVALID)

    def test_non_string_names_are_rejected(self):
        for value in (123, b"bt-session"):
            with self.subTest(value=repr(value)):
                with self.assertRaises(ValueError) as error:
                    session_cookie_name(value, secure=False)
                self.assertEqual(str(error.exception), COOKIE_INVALID)

    def test_cookie_name_regex_bounds(self):
        self.assertIsNotNone(COOKIE_NAME_RE.fullmatch("__Host-bt-session"))
        self.assertIsNone(COOKIE_NAME_RE.fullmatch("a" * 129))
        self.assertIsNone(COOKIE_NAME_RE.fullmatch("bad name"))


def _mixed_case_spellings(header):
    alternating = "".join(
        character.upper() if index % 2 else character
        for index, character in enumerate(header)
    )
    return (header, header.upper(), header.swapcase(), header.capitalize(), alternating)


class ReaderIdentityHeaderTests(unittest.TestCase):
    def test_valid_headers_are_returned_unchanged(self):
        for value in (
            "X-Reader-Identity",
            "x-custom-identity",
            "X-CuStOm",
            "a",
            "0",
            "1reader",
            "A" * 64,
            "X-Bad-",
        ):
            with self.subTest(value=value):
                self.assertEqual(validate_reader_identity_header(value), value)

    def test_all_managed_headers_are_rejected_in_mixed_case(self):
        managed = header_contract._MANAGED_HEADERS
        self.assertEqual(len(managed), 18)
        for header in sorted(managed):
            for spelling in _mixed_case_spellings(header):
                with self.subTest(header=header, spelling=spelling):
                    with self.assertRaises(ValueError) as error:
                        validate_reader_identity_header(spelling)
                    self.assertEqual(str(error.exception), HEADER_CONFLICT)

    def test_malformed_headers_are_rejected(self):
        for value in (
            "-leading-hyphen",
            "-",
            "has space",
            " leading",
            "trailing ",
            "under_score",
            "bad.header",
            "bad:name",
            "",
        ):
            with self.subTest(value=repr(value)):
                with self.assertRaises(ValueError) as error:
                    validate_reader_identity_header(value)
                self.assertEqual(str(error.exception), HEADER_FORMAT)

    def test_non_ascii_headers_are_rejected(self):
        for value in ("X-Bäd", "é-header", "X-Identïty"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as error:
                    validate_reader_identity_header(value)
                self.assertEqual(str(error.exception), HEADER_FORMAT)

    def test_headers_longer_than_64_characters_are_rejected(self):
        for value in ("a" * 65, "x-" + "a" * 70):
            with self.subTest(length=len(value)):
                with self.assertRaises(ValueError) as error:
                    validate_reader_identity_header(value)
                self.assertEqual(str(error.exception), HEADER_FORMAT)
        self.assertEqual(validate_reader_identity_header("a" * 64), "a" * 64)

    def test_non_string_headers_are_rejected(self):
        for value in (None, 42, b"X-Reader-Identity"):
            with self.subTest(value=repr(value)):
                with self.assertRaises(ValueError) as error:
                    validate_reader_identity_header(value)
                self.assertEqual(str(error.exception), HEADER_FORMAT)


if __name__ == "__main__":
    unittest.main()
