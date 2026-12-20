"""Fail-closed rendering contracts for the nginx injection proxy."""

from __future__ import annotations

import contextlib
import io
import os
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
RENDERER = ROOT / "proxy" / "render_config.py"
TEMPLATE = ROOT / "proxy" / "nginx.conf.template"
UI_VERSION = "2.1.4"


class ProxyConfigRendererTests(unittest.TestCase):
    def render(self, overrides: dict[str, str | None] | None = None, *, existing=False):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        output = Path(temporary.name) / "proxy.conf"
        browser_output = Path(temporary.name) / "browser-config.json"
        if existing:
            output.write_text("retained nginx configuration", encoding="utf-8")
            browser_output.write_text("retained browser configuration", encoding="utf-8")
        env = os.environ.copy()
        env.update({
            "CWA_UPSTREAM": "http://calibre-web:8083",
            "BT_API_UPSTREAM": "http://book-translator-api:8390",
            "BT_PROXY_PORT": "8080",
            "BT_UI_VERSION": UI_VERSION,
            "BT_PUBLIC_ORIGIN": "https://books.example.test:8443",
            "BT_CWA_MAX_BODY_SIZE": "2g",
            "BT_CWA_IDENTITY_HEADER": "Remote-User",
            "BT_BROWSER_AUTH_MODE": "cwa_session",
            "BT_BROWSER_CREDENTIALS": "same-origin",
            "BT_BATCH_SIZE": "5",
            "BT_CLIENT_PREFETCH_GAP_MS": "0",
        })
        for name, value in (overrides or {}).items():
            if value is None:
                env.pop(name, None)
            else:
                env[name] = value
        result = subprocess.run(
            [
                sys.executable,
                str(RENDERER),
                str(TEMPLATE),
                str(output),
                str(browser_output),
            ],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
        return result, output, browser_output

    def test_empty_edge_trust_keeps_socket_peer_forwarding(self):
        for value in (None, ""):
            with self.subTest(value=value):
                result, output, _ = self.render({"BT_EDGE_TRUSTED_PROXIES": value})
                self.assertEqual(result.returncode, 0, result.stderr)
                rendered = output.read_text()
                self.assertNotIn("set_real_ip_from", rendered)
                self.assertNotIn("real_ip_header", rendered)
                self.assertEqual(
                    rendered.count("proxy_set_header X-Forwarded-For $remote_addr;"),
                    3,
                )

    def test_exact_edge_peers_are_canonicalized_without_changing_api_authority(self):
        result, output, _ = self.render({
            "BT_EDGE_TRUSTED_PROXIES":
                "198.51.100.2/32, 192.0.2.8/32,192.0.2.8",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        rendered = output.read_text()
        self.assertIn("set_real_ip_from 192.0.2.8;", rendered)
        self.assertIn("set_real_ip_from 198.51.100.2;", rendered)
        self.assertEqual(rendered.count("set_real_ip_from"), 2)
        self.assertIn("real_ip_header X-Forwarded-For;", rendered)
        self.assertIn("real_ip_recursive off;", rendered)
        self.assertEqual(rendered.count("proxy_set_header X-Real-IP $remote_addr;"), 3)
        self.assertEqual(rendered.count("proxy_set_header User-Agent $http_user_agent;"), 3)
        self.assertEqual(rendered.count('proxy_set_header Forwarded "";'), 3)

    def test_edge_trust_rejects_ambiguous_or_unbounded_authority_before_writes(self):
        invalid = (
            "0.0.0.0/0", "192.0.2.0/24", "2001:db8::/64", "*",
            "edge.example.test", "unix:/tmp/edge.sock", "fe80::1%eth0",
            "192.0.2.1,", ",192.0.2.1", "192.0.2.1,,192.0.2.2",
            "192.0.2.1\ninclude /tmp/evil;", "192.0.2.1\t", "192.0.2.1\x7f",
            "192.0.2.1; include /tmp/evil;", "192.0.2.1:8080", " 192.0.2.1",
            # Never an immediate TCP peer of the IPv4-only listener.
            "0.0.0.0", "0.0.0.0/32", "::", "224.0.0.1", "ff02::1",
            "::ffff:192.0.2.1", "2001:db8::8", "2001:db8::8/128", "::1",
            ",".join(f"192.0.2.{i}" for i in range(1, 34)),
            "192.0.2.1," * 500,
        )
        for value in invalid:
            with self.subTest(value=value):
                result, output, browser_output = self.render({
                    "BT_EDGE_TRUSTED_PROXIES": value,
                })
                self.assertEqual(result.returncode, 78)
                self.assertIn("BT_EDGE_TRUSTED_PROXIES", result.stderr)
                self.assertNotIn(value, result.stderr)
                self.assertFalse(output.exists())
                self.assertFalse(browser_output.exists())

    def test_whitespace_edge_trust_is_not_the_empty_default(self):
        result, output, browser_output = self.render({"BT_EDGE_TRUSTED_PROXIES": " "})
        self.assertEqual(result.returncode, 78)
        self.assertFalse(output.exists())
        self.assertFalse(browser_output.exists())

    def test_forwarded_identity_is_stripped_on_all_three_upstream_routes(self):
        result, output, _ = self.render({"BT_CWA_IDENTITY_HEADER": "X-Reader-Login"})
        self.assertEqual(result.returncode, 0, result.stderr)
        for header in (
            "X-Reader-Login", "X-BT-Subject", "X-BT-Roles",
            "X-authentik-uid", "X-authentik-groups",
        ):
            self.assertEqual(output.read_text().count(f'proxy_set_header {header} "";'), 3)

    def test_identity_header_cannot_collide_with_managed_context_or_credentials(self):
        for header in (
            "User-Agent", "uSeR-aGeNt", "Host", "Cookie", "Authorization",
            "X-Forwarded-For", "X-Real-IP", "X-BT-Subject", "Connection",
        ):
            with self.subTest(header=header):
                result, output, browser_output = self.render({"BT_CWA_IDENTITY_HEADER": header})
                self.assertEqual(result.returncode, 78)
                self.assertIn("BT_CWA_IDENTITY_HEADER", result.stderr)
                self.assertFalse(output.exists())
                self.assertFalse(browser_output.exists())

    def test_maximum_exact_edge_set_accepts_duplicate_host_forms(self):
        peers = [f"192.0.2.{index}" for index in range(1, 33)]
        result, output, _ = self.render({
            "BT_EDGE_TRUSTED_PROXIES": ",".join(peers + [peers[0] + "/32"]),
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.read_text().count("set_real_ip_from"), 32)

    def test_invalid_security_settings_preserve_existing_outputs(self):
        for overrides in (
            {"BT_EDGE_TRUSTED_PROXIES": "192.0.2.0/24"},
            {"BT_CWA_IDENTITY_HEADER": "User-Agent"},
        ):
            with self.subTest(overrides=overrides):
                result, output, browser_output = self.render(overrides, existing=True)
                self.assertEqual(result.returncode, 78)
                self.assertEqual(output.read_text(), "retained nginx configuration")
                self.assertEqual(browser_output.read_text(), "retained browser configuration")

    def test_proxy_verifies_upstream_tls_and_streams_reader_uploads(self):
        result, output, _ = self.render({"CWA_UPSTREAM": "https://reader.example.test"})
        self.assertEqual(result.returncode, 0, result.stderr)
        rendered = output.read_text()
        self.assertIn("proxy_ssl_verify on;", rendered)
        self.assertIn("proxy_ssl_trusted_certificate /etc/ssl/certs/ca-certificates.crt;", rendered)
        self.assertIn("proxy_request_buffering off;", rendered.split("location / {")[1])
        self.assertIn("client_body_timeout 30s;", rendered.split("location / {")[1])

    def test_custom_cookie_name_is_a_literal_match(self):
        result, output, _ = self.render({"BT_SESSION_COOKIE_NAME": "__Host-bt+session"})
        self.assertEqual(result.returncode, 0, result.stderr)
        rendered = output.read_text()
        self.assertNotIn("(__Host-bt+session=", rendered)
        # nginx unescapes the doubled backslashes in its quoted regex.
        pattern = next(line.strip().split('"', 2)[1][1:]
                       for line in rendered.splitlines() if line.strip().startswith('"~(?:^|;'))
        regex = re.compile(pattern.replace(chr(92) * 2, chr(92)).replace("[[:space:]]", chr(92) + "s"))
        self.assertEqual(regex.search("other=abc; __Host-bt+session=example").group(1),
                         "__Host-bt+session=example")
        self.assertIsNone(regex.search("other=abc; __Host-btsession=example"))

    def test_valid_contract_renders_only_validated_values(self):
        result, output, browser_output = self.render()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rendered = output.read_text()
        self.assertEqual(rendered.count("proxy_set_header Host books.example.test:8443;"), 3)
        self.assertEqual(rendered.count("proxy_set_header X-Forwarded-Proto https;"), 3)
        self.assertEqual(rendered.count("proxy_set_header X-Forwarded-For $remote_addr;"), 3)
        self.assertEqual(rendered.count("proxy_set_header User-Agent $http_user_agent;"), 3)
        self.assertNotIn("$proxy_add_x_forwarded_for", rendered)
        self.assertNotIn("$http_x_forwarded_for", rendered)
        self.assertIn("client_max_body_size 2g;", rendered)
        self.assertIn("absolute_redirect off;", rendered)
        self.assertIn("listen 8080;", rendered)
        # The reader upstream is re-resolved through the container's own DNS
        # so a recreated reader container (new IP) never leaves nginx on a
        # stale address. The exact servers come from /etc/resolv.conf.
        self.assertRegex(rendered, r"\n        resolver \S+(?: \S+)* valid=10s ipv6=off;\n")
        self.assertNotIn("resolver 127.0.0.11 valid", TEMPLATE.read_text())
        self.assertIn("set $bt_reader_upstream http://calibre-web:8083;", rendered)
        self.assertIn("proxy_pass $bt_reader_upstream;", rendered)
        self.assertNotIn("proxy_pass http://calibre-web:8083;", rendered)
        self.assertIn("proxy_pass http://book-translator-api:8390/;", rendered)
        self.assertEqual(rendered.count("proxy_set_header Cookie $http_cookie;"), 1)
        self.assertIn(
            "proxy_set_header Cookie $bt_session_route_cookie;", rendered
        )
        self.assertNotIn("proxy_set_header Cookie $bt_session_cookie;", rendered)
        self.assertIn('proxy_set_header Remote-User "";', rendered)
        self.assertNotIn("$http_x_forwarded_proto", rendered)
        self.assertNotRegex(rendered, r"\$\{(?:BT_|CWA_)")
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            json.loads(browser_output.read_text()),
            {
                "apiUrl": "/bt-api",
                "authMode": "cwa_session",
                "credentials": "same-origin",
                "batchSize": 5,
                "prefetchGapMs": 0,
            },
        )
        self.assertEqual(browser_output.stat().st_mode & 0o777, 0o600)
        self.assertIn("location = /bt-config.json", rendered)
        self.assertIn('add_header Cache-Control "no-store" always;', rendered)
        for header in (
            "X-BT-Subject",
            "X-BT-Roles",
            "X-authentik-uid",
            "X-authentik-groups",
        ):
            self.assertIn(f'proxy_set_header {header} "";', rendered)

    def test_via_bearing_clients_still_get_proxied_compression(self):
        result, output, _ = self.render()
        self.assertEqual(result.returncode, 0, result.stderr)
        rendered = output.read_text()
        # Clients behind an edge proxy send Via, and stock nginx refuses to
        # compress proxied requests unless gzip_proxied explicitly allows
        # it, so the injected reader assets would transit uncompressed.
        self.assertIn("gzip_proxied any;", [line.strip() for line in rendered.splitlines()])

    def test_compressed_responses_advertise_accept_encoding_in_vary(self):
        result, output, _ = self.render()
        self.assertEqual(result.returncode, 0, result.stderr)
        rendered = output.read_text()
        # /bt-static/ responses are immutable for a year, so a shared cache
        # must never serve a compressed representation to a client that
        # cannot decode it.
        self.assertIn("gzip_vary on;", [line.strip() for line in rendered.splitlines()])

    def test_gzip_types_cover_reader_asset_mime_types(self):
        result, output, _ = self.render()
        self.assertEqual(result.returncode, 0, result.stderr)
        rendered = output.read_text()
        types_lines = [
            line for line in rendered.splitlines()
            if line.strip().startswith("gzip_types")
        ]
        self.assertEqual(len(types_lines), 1, rendered)
        types_line = types_lines[0]
        # Kavita serves its JS bundle as text/javascript and its icons as
        # image/svg+xml; the readers serve wasm. Already-compressed web
        # fonts must stay out of the list: "woff" is the common stem, so
        # its absence also rejects woff2.
        for mime_type in (
            "text/css",
            "application/javascript",
            "text/javascript",
            "application/json",
            "application/wasm",
            "image/svg+xml",
        ):
            self.assertIn(mime_type, types_line)
        self.assertNotIn("woff", types_line)

    def test_injected_loader_script_defers_until_dom_is_parsed(self):
        result, output, _ = self.render()
        self.assertEqual(result.returncode, 0, result.stderr)
        rendered = output.read_text()
        # loader.js reads document.currentScript (still set for deferred
        # classic scripts) and defers its own DOM work, so the injected tag
        # must not block HTML parsing (docs/operations/troubleshooting.md).
        self.assertIn(
            "sub_filter '</head>' "
            f"'<script src=\"/bt-static/loader.js?v={UI_VERSION}\" defer></script></head>';",
            rendered,
        )

    def test_forwarded_browser_contract_sends_cookie_only_to_identity_edge(self):
        result, output, browser_output = self.render({
            "BT_BROWSER_AUTH_MODE": "forwarded",
            "BT_BROWSER_CREDENTIALS": "include",
        })

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rendered = output.read_text(encoding="utf-8")
        self.assertNotIn("proxy_set_header Cookie $http_cookie;", rendered)
        self.assertIn("POST $http_cookie;", rendered)
        self.assertNotIn("default $http_cookie;", rendered)
        self.assertIn(
            "proxy_set_header Cookie $bt_session_route_cookie;", rendered
        )
        self.assertIn('proxy_set_header Cookie "";', rendered)
        self.assertEqual(
            json.loads(browser_output.read_text()),
            {
                "apiUrl": "/bt-api",
                "authMode": "forwarded",
                "credentials": "include",
                "batchSize": 5,
                "prefetchGapMs": 0,
            },
        )

    def test_reader_session_proxy_contains_raw_credentials_to_exchange_only(self):
        result, output, browser_output = self.render({
            "BT_READER_TYPE": "kavita",
            "BT_READER_UPSTREAM": "http://kavita:5000",
            "CWA_UPSTREAM": None,
            "BT_CWA_IDENTITY_HEADER": "Remote-User",
            "BT_READER_VERSION": "0.9.0.2",
            "BT_READER_CONTRACT_VERSION": "kavita-0.9.0.2-epub-v1",
            "BT_BROWSER_AUTH_MODE": "reader_session",
            "BT_BROWSER_CREDENTIALS": "same-origin",
        })

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rendered = output.read_text(encoding="utf-8")
        self.assertIn("set $bt_reader_upstream http://kavita:5000;", rendered)
        self.assertIn("proxy_pass $bt_reader_upstream;", rendered)
        self.assertIn('default "";', rendered)
        self.assertIn("POST $http_cookie;", rendered)
        self.assertNotIn("default $http_cookie;", rendered)
        self.assertIn("DELETE $bt_session_cookie;", rendered)
        self.assertIn("POST $http_authorization;", rendered)
        self.assertNotIn("default $http_authorization;", rendered)
        self.assertIn(
            "proxy_set_header Cookie $bt_session_route_cookie;", rendered
        )
        self.assertIn(
            "proxy_set_header Authorization $bt_session_route_authorization;",
            rendered,
        )
        self.assertIn("proxy_set_header Cookie $bt_session_cookie;", rendered)
        self.assertIn('proxy_set_header Authorization "";', rendered)
        self.assertEqual(
            json.loads(browser_output.read_text()),
            {
                "apiUrl": "/bt-api",
                "authMode": "reader_session",
                "credentials": "same-origin",
                "readerType": "kavita",
                "readerVersion": "0.9.0.2",
                "readerContractVersion": "kavita-0.9.0.2-epub-v1",
                "batchSize": 5,
                "prefetchGapMs": 0,
            },
        )

    def test_kavita_certified_versions_require_and_render_their_exact_contract(self):
        for version, contract, wrong_contract in (
            ("0.9.1.4", "kavita-0.9.1.4-epub-v1", "kavita-0.9.0.2-epub-v1"),
            ("0.9.2.0", "kavita-0.9.2.0-epub-v1", "kavita-0.9.1.4-epub-v1"),
        ):
            with self.subTest(version=version):
                result, _, browser_output = self.render({
                    "BT_READER_TYPE": "kavita",
                    "BT_READER_UPSTREAM": "http://kavita:5000",
                    "CWA_UPSTREAM": None,
                    "BT_READER_VERSION": version,
                    "BT_READER_CONTRACT_VERSION": contract,
                    "BT_BROWSER_AUTH_MODE": "reader_session",
                    "BT_BROWSER_CREDENTIALS": "same-origin",
                })

                self.assertEqual(result.returncode, 0, result.stderr)
                config = json.loads(browser_output.read_text())
                self.assertEqual(config["readerVersion"], version)
                self.assertEqual(config["readerContractVersion"], contract)

                rejected, output, config_output = self.render({
                    "BT_READER_TYPE": "kavita",
                    "BT_READER_UPSTREAM": "http://kavita:5000",
                    "CWA_UPSTREAM": None,
                    "BT_READER_VERSION": version,
                    "BT_READER_CONTRACT_VERSION": wrong_contract,
                    "BT_BROWSER_AUTH_MODE": "reader_session",
                    "BT_BROWSER_CREDENTIALS": "same-origin",
                })
                self.assertEqual(rejected.returncode, 78)
                self.assertFalse(output.exists())
                self.assertFalse(config_output.exists())

    def test_browser_batch_controls_are_bounded_and_render_as_numbers(self):
        result, _, browser_output = self.render({
            "BT_BATCH_SIZE": "10",
            "BT_CLIENT_PREFETCH_GAP_MS": "1000",
        })

        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(browser_output.read_text())
        self.assertEqual(config["batchSize"], 10)
        self.assertEqual(config["prefetchGapMs"], 1000)

        for name, value in (
            ("BT_BATCH_SIZE", "0"),
            ("BT_BATCH_SIZE", "51"),
            ("BT_BATCH_SIZE", "1.5"),
            ("BT_CLIENT_PREFETCH_GAP_MS", "-1"),
            ("BT_CLIENT_PREFETCH_GAP_MS", "10001"),
            ("BT_CLIENT_PREFETCH_GAP_MS", "1.5"),
        ):
            with self.subTest(name=name, value=value):
                failed, output, config_output = self.render({name: value})
                self.assertEqual(failed.returncode, 78)
                self.assertFalse(output.exists())
                self.assertFalse(config_output.exists())

    def test_reader_specific_session_cookie_is_rendered_without_cross_reader_alias(self):
        result, output, _ = self.render({
            "BT_READER_TYPE": "kavita",
            "BT_READER_UPSTREAM": "http://kavita:5000",
            "CWA_UPSTREAM": None,
            "BT_READER_VERSION": "0.9.0.2",
            "BT_READER_CONTRACT_VERSION": "kavita-0.9.0.2-epub-v1",
            "BT_BROWSER_AUTH_MODE": "reader_session",
            "BT_BROWSER_CREDENTIALS": "same-origin",
            "BT_SESSION_COOKIE_NAME": "__Host-bt-kavita-session",
            "BT_PROXY_NAMESPACE": "kavita",
            "BT_BROWSER_CONFIG_PATH": "/tmp/nginx/browser-config-kavita.json",
        })

        self.assertEqual(result.returncode, 0, result.stderr)
        rendered = output.read_text(encoding="utf-8")
        self.assertIn("__Host-bt-kavita-session=", rendered)
        self.assertNotIn("__Host-bt-session=", rendered)
        self.assertIn("$bt_kavita_session_cookie", rendered)
        self.assertIn(
            "proxy_set_header Cookie $bt_kavita_session_cookie;", rendered
        )
        self.assertNotIn("proxy_set_header Cookie $bt_session_cookie;", rendered)
        self.assertIn(
            "alias /tmp/nginx/browser-config-kavita.json;", rendered
        )

    def test_proxy_namespace_and_browser_config_path_reject_nginx_injection(self):
        for name, value in (
            ("BT_PROXY_NAMESPACE", "kavita; include /tmp/evil"),
            ("BT_BROWSER_CONFIG_PATH", "/etc/passwd"),
            ("BT_BROWSER_CONFIG_PATH", "/tmp/nginx/config.json; include /tmp/evil"),
        ):
            with self.subTest(name=name):
                result, output, browser_output = self.render({name: value})
                self.assertEqual(result.returncode, 78)
                self.assertFalse(output.exists())
                self.assertFalse(browser_output.exists())
                self.assertIn(name, result.stderr)

    def test_reader_session_requires_exact_reader_contract(self):
        base = {
            "BT_READER_TYPE": "kavita",
            "BT_READER_UPSTREAM": "http://kavita:5000",
            "CWA_UPSTREAM": None,
            "BT_CWA_IDENTITY_HEADER": "Remote-User",
            "BT_READER_VERSION": "0.9.0.2",
            "BT_READER_CONTRACT_VERSION": "kavita-0.9.0.2-epub-v1",
            "BT_BROWSER_AUTH_MODE": "reader_session",
            "BT_BROWSER_CREDENTIALS": "same-origin",
        }
        for name, value in (
            ("BT_READER_TYPE", "unknown"),
            ("BT_READER_VERSION", "0.9.0.1"),
            ("BT_READER_CONTRACT_VERSION", "kavita-latest"),
        ):
            with self.subTest(name=name):
                result, output, browser_output = self.render(
                    {**base, name: value}
                )
                self.assertEqual(result.returncode, 78)
                self.assertFalse(output.exists())
                self.assertFalse(browser_output.exists())

    def test_browser_auth_and_credentials_must_be_a_supported_pair(self):
        for auth_mode, credentials in (
            ("forwarded", "omit"),
            ("forwarded", "same-origin"),
            ("cwa_session", "include"),
            ("token", "omit"),
        ):
            with self.subTest(auth_mode=auth_mode, credentials=credentials):
                result, output, browser_output = self.render({
                    "BT_BROWSER_AUTH_MODE": auth_mode,
                    "BT_BROWSER_CREDENTIALS": credentials,
                })
                self.assertEqual(result.returncode, 78)
                self.assertFalse(output.exists())
                self.assertFalse(browser_output.exists())
                self.assertIn("BT_BROWSER", result.stderr)

    def test_public_origin_is_required_and_must_be_an_exact_http_origin(self):
        for value in (
            None,
            "",
            "books.example.test",
            "file://books.example.test",
            "https://user:pass@books.example.test",
            "https://books.example.test/path",
            "https://books.example.test?query=1",
            "https://books.example.test#fragment",
            "https://books.example.test\nserver { listen 9000; }",
        ):
            with self.subTest(value=value):
                result, output, browser_output = self.render({"BT_PUBLIC_ORIGIN": value})
                self.assertEqual(result.returncode, 78)
                self.assertFalse(output.exists())
                self.assertFalse(browser_output.exists())
                self.assertIn("BT_PUBLIC_ORIGIN", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_upstream_urls_reject_credentials_paths_and_non_http_schemes(self):
        cases = (
            ("CWA_UPSTREAM", "file:///etc/passwd"),
            ("CWA_UPSTREAM", "http://calibre-web:8083/admin"),
            ("CWA_UPSTREAM", "http://user:secret@calibre-web:8083"),
            ("BT_API_UPSTREAM", "http://api:8390/translate"),
            ("BT_API_UPSTREAM", "http://api:bad"),
            ("BT_API_UPSTREAM", "http://api:8390\ninclude /tmp/evil.conf"),
        )
        for name, value in cases:
            with self.subTest(name=name, value=value):
                result, output, browser_output = self.render({name: value})
                self.assertEqual(result.returncode, 78)
                self.assertFalse(output.exists())
                self.assertFalse(browser_output.exists())
                self.assertIn(name, result.stderr)
                self.assertNotIn("secret", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_port_size_and_ui_version_are_bounded_tokens(self):
        cases = (
            ("BT_PROXY_PORT", "0"),
            ("BT_PROXY_PORT", "65536"),
            ("BT_PROXY_PORT", "8080; include /tmp/evil"),
            ("BT_CWA_MAX_BODY_SIZE", "0"),
            ("BT_CWA_MAX_BODY_SIZE", "unlimited"),
            ("BT_CWA_MAX_BODY_SIZE", "2g; include /tmp/evil"),
            ("BT_UI_VERSION", "../../secret"),
            ("BT_UI_VERSION", "v1\nscript"),
            ("BT_CWA_IDENTITY_HEADER", "Remote_User"),
            ("BT_CWA_IDENTITY_HEADER", "Remote-User; include"),
        )
        for name, value in cases:
            with self.subTest(name=name, value=value):
                result, output, browser_output = self.render({name: value})
                self.assertEqual(result.returncode, 78)
                self.assertFalse(output.exists())
                self.assertFalse(browser_output.exists())
                self.assertIn(name, result.stderr)
                self.assertNotIn("Traceback", result.stderr)


class ReaderUpstreamRoutingTests(unittest.TestCase):
    """nginx's runtime resolver ignores /etc/hosts and needs a reachable DNS."""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        from proxy import render_config

        self.render_config = render_config
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def routing(self, upstream, *, resolv="nameserver 127.0.0.11\n", hosts=""):
        resolv_conf = self.directory / "resolv.conf"
        hosts_file = self.directory / "hosts"
        resolv_conf.write_text(resolv)
        hosts_file.write_text(hosts)
        return self.render_config._reader_upstream_routing(
            upstream, "_cwa", resolv_conf=resolv_conf, hosts_file=hosts_file
        )

    def test_container_names_re_resolve_through_the_configured_dns(self):
        self.assertEqual(
            self.routing("http://calibre-web:8083"),
            "resolver 127.0.0.11 valid=10s ipv6=off;\n"
            "        set $bt_cwa_reader_upstream http://calibre-web:8083;\n"
            "        proxy_pass $bt_cwa_reader_upstream;",
        )

    def test_default_bridge_uses_the_host_nameservers(self):
        routing = self.routing(
            "https://books.example.test",
            resolv=(
                "# generated by Docker\nsearch lan\n"
                "nameserver 192.168.0.1 ; router\n"
                "nameserver 2001:db8::53\n"
                "nameserver fe80::1%eth0\n"
                "nameserver not-an-address\n"
                "options ndots:0\n"
            ),
        )
        self.assertTrue(
            routing.startswith("resolver 192.168.0.1 [2001:db8::53] valid=10s")
        )

    def test_hosts_file_names_and_literals_keep_a_static_proxy_pass(self):
        hosts = (
            "127.0.0.1\tlocalhost\n"
            "172.17.0.1 host.docker.internal # extra_hosts\n"
            "# 10.0.0.9 commented.example\n"
        )
        for upstream in (
            "http://host.docker.internal:8083",
            "http://HOST.docker.internal:8083",
            "http://172.17.0.1:8083",
            "http://[2001:db8::7]:8083",
        ):
            with self.subTest(upstream=upstream):
                self.assertEqual(
                    self.routing(upstream, hosts=hosts),
                    f"proxy_pass {upstream};",
                )
        self.assertTrue(
            self.routing("http://commented.example", hosts=hosts).startswith(
                "resolver "
            )
        )

    def test_missing_or_unusable_dns_falls_back_to_startup_resolution(self):
        self.assertEqual(
            self.routing("http://kavita:5000", resolv="search lan\n"),
            "proxy_pass http://kavita:5000;",
        )
        resolv_conf = self.directory / "absent-resolv.conf"
        self.assertEqual(
            self.render_config._reader_upstream_routing(
                "http://kavita:5000",
                "_kavita",
                resolv_conf=resolv_conf,
                hosts_file=self.directory / "absent-hosts",
            ),
            "proxy_pass http://kavita:5000;",
        )


class EdgeGatewayTrustTests(unittest.TestCase):
    """Trusting the network gateway trusts every connection Docker relays."""

    # /proc/net/route stores addresses as little-endian hex: 172.25.0.1.
    ROUTES = (
        "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
        "eth0\t00000000\t010019AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
        "eth0\t000019AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
    )

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        from proxy import render_config

        self.render_config = render_config
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.routes = self.directory / "route"
        self.routes.write_text(self.ROUTES)

    def test_trusting_the_default_gateway_is_reported_without_the_value(self):
        warning = self.render_config._edge_gateway_warning(
            ("192.0.2.8", "172.25.0.1"), route_file=self.routes
        )
        self.assertIn("BT_EDGE_TRUSTED_PROXIES", warning)
        self.assertIn("gateway", warning)
        self.assertNotIn("172.25.0.1", warning)

    def test_other_peers_and_unreadable_routes_stay_quiet(self):
        self.assertIsNone(self.render_config._edge_gateway_warning(
            ("172.25.0.5", "2001:db8::1"), route_file=self.routes
        ))
        self.assertIsNone(self.render_config._edge_gateway_warning(
            ("172.25.0.1",), route_file=self.directory / "missing"
        ))

    def test_route_table_without_a_default_route_has_no_gateway(self):
        header_only = self.directory / "header-only"
        header_only.write_text(self.ROUTES.splitlines(keepends=True)[0])
        self.assertEqual(self.render_config._default_gateways(header_only), set())

    def test_malformed_gateway_entries_are_skipped(self):
        malformed = self.directory / "malformed-route"
        malformed.write_text(
            "Iface\tDestination\tGateway\tFlags\n"
            "eth0\t00000000\tNOTHEX\t0003\n"
            "eth0\t00000000\t010019ACAC\t0003\n"
            "eth0\t00000000\t010019AC\t0003\n"
        )
        self.assertEqual(
            self.render_config._default_gateways(malformed), {"172.25.0.1"}
        )

    def test_render_warns_but_still_writes_the_configuration(self):
        output = self.directory / "proxy.conf"
        env = {
            "CWA_UPSTREAM": "http://127.0.0.1:8083",
            "BT_API_UPSTREAM": "http://127.0.0.1:8390",
            "BT_PROXY_PORT": "8080",
            "BT_UI_VERSION": "2.4.2",
            "BT_PUBLIC_ORIGIN": "https://books.example.test",
            "BT_CWA_MAX_BODY_SIZE": "2g",
            "BT_CWA_IDENTITY_HEADER": "Remote-User",
            "BT_BROWSER_AUTH_MODE": "cwa_session",
            "BT_BROWSER_CREDENTIALS": "same-origin",
            "BT_EDGE_TRUSTED_PROXIES": "172.25.0.1",
        }
        stderr = io.StringIO()
        with (
            mock.patch.object(self.render_config, "ROUTE_FILE", self.routes),
            contextlib.redirect_stderr(stderr),
        ):
            self.render_config.render(TEMPLATE, output, env)
        self.assertIn("set_real_ip_from 172.25.0.1;", output.read_text())
        self.assertIn("[proxy-config] WARNING:", stderr.getvalue())


class RenderConfigValidationTests(unittest.TestCase):
    """Every operator input fails closed before any file is written."""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        from proxy import render_config

        self.render_config = render_config
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.output = self.directory / "proxy.conf"

    def environment(self, overrides=None):
        env = {
            "CWA_UPSTREAM": "http://calibre-web:8083",
            "BT_API_UPSTREAM": "http://book-translator-api:8390",
            "BT_PROXY_PORT": "8080",
            "BT_UI_VERSION": "2.1.4",
            "BT_PUBLIC_ORIGIN": "https://books.example.test:8443",
            "BT_CWA_MAX_BODY_SIZE": "2g",
            "BT_CWA_IDENTITY_HEADER": "Remote-User",
            "BT_BROWSER_AUTH_MODE": "cwa_session",
            "BT_BROWSER_CREDENTIALS": "same-origin",
        }
        for name, value in (overrides or {}).items():
            if value is None:
                env.pop(name, None)
            else:
                env[name] = value
        return env

    def render(self, overrides=None, *, template=TEMPLATE):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.render_config.render(
                template, self.output, self.environment(overrides)
            )
        return self.output.read_text(encoding="utf-8")

    def assert_rejected(self, overrides, fragment, *, template=TEMPLATE):
        output = self.directory / "rejected.conf"
        output.unlink(missing_ok=True)
        with self.assertRaisesRegex(
            self.render_config.ProxyConfigError, re.escape(fragment)
        ), contextlib.redirect_stderr(io.StringIO()):
            self.render_config.render(
                template, output, self.environment(overrides)
            )
        self.assertFalse(output.exists())

    def test_required_values_must_be_clean_non_empty_ascii(self):
        cases = (
            ({"BT_PROXY_PORT": None}, "BT_PROXY_PORT must be a clean non-empty ASCII value"),
            (
                {"BT_BROWSER_AUTH_MODE": " "},
                "BT_BROWSER_AUTH_MODE must be a clean non-empty ASCII value",
            ),
            (
                {"CWA_UPSTREAM": "http://calibre-web:8083\n"},
                "CWA_UPSTREAM must be a clean non-empty ASCII value",
            ),
        )
        for overrides, fragment in cases:
            with self.subTest(fragment=fragment):
                self.assert_rejected(overrides, fragment)

    def test_authorities_must_be_exact_http_origins(self):
        cases = (
            (
                {"BT_API_UPSTREAM": "http://api:bad"},
                "BT_API_UPSTREAM must be an exact http(s) origin",
            ),
            (
                {"BT_API_UPSTREAM": "http://[::1"},
                "BT_API_UPSTREAM must be an exact http(s) origin",
            ),
            (
                {"BT_PUBLIC_ORIGIN": "https://books.example.test:bad"},
                "BT_PUBLIC_ORIGIN must be an exact http(s) origin",
            ),
            (
                {"CWA_UPSTREAM": "ftp://calibre-web:8083"},
                "CWA_UPSTREAM must be an exact http(s) origin",
            ),
            (
                {"CWA_UPSTREAM": "http://calibre-web:8083/admin"},
                "CWA_UPSTREAM must be an exact http(s) origin",
            ),
            (
                {"CWA_UPSTREAM": "http://calibre~web:8083/"},
                "CWA_UPSTREAM contains an invalid hostname",
            ),
            (
                {"CWA_UPSTREAM": "http://calibre-web:0"},
                "CWA_UPSTREAM contains an invalid port",
            ),
            (
                {"CWA_UPSTREAM": "http://calibre-web:"},
                "CWA_UPSTREAM must contain only a host and optional port",
            ),
        )
        for overrides, fragment in cases:
            with self.subTest(fragment=fragment):
                self.assert_rejected(overrides, fragment)

    def test_tokens_are_bounded_against_nginx_injection(self):
        cases = (
            (
                {"BT_PROXY_PORT": "8080.5"},
                "BT_PROXY_PORT must be an integer from 1 to 65535",
            ),
            ({"BT_PROXY_PORT": "65536"}, "BT_PROXY_PORT must be an integer from 1 to 65535"),
            (
                {"BT_CWA_MAX_BODY_SIZE": "unlimited"},
                "BT_CWA_MAX_BODY_SIZE must be a finite positive nginx size",
            ),
            ({"BT_UI_VERSION": "../secret"}, "BT_UI_VERSION must be a bounded version token"),
            ({"BT_CWA_IDENTITY_HEADER": "Remote_User"}, "BT_CWA_IDENTITY_HEADER"),
            (
                {"BT_SESSION_COOKIE_NAME": "bt-session"},
                "BT_SESSION_COOKIE_NAME must match the public origin security boundary",
            ),
            (
                {"BT_PROXY_NAMESPACE": "kavita; include"},
                "BT_PROXY_NAMESPACE must be a bounded lowercase token",
            ),
            (
                {"BT_BROWSER_CONFIG_PATH": "/etc/passwd"},
                "BT_BROWSER_CONFIG_PATH is outside the runtime directory",
            ),
            (
                {"BT_BROWSER_CONFIG_PATH": "/tmp/nginx/browser-config.json; include"},
                "BT_BROWSER_CONFIG_PATH is outside the runtime directory",
            ),
        )
        for overrides, fragment in cases:
            with self.subTest(fragment=fragment):
                self.assert_rejected(overrides, fragment)

    def test_browser_contract_pairs_and_bounds_fail_closed(self):
        cases = (
            (
                {"BT_BROWSER_AUTH_MODE": "token", "BT_BROWSER_CREDENTIALS": "omit"},
                "BT_BROWSER_AUTH_MODE and BT_BROWSER_CREDENTIALS are not a supported pair",
            ),
            ({"BT_BATCH_SIZE": "1.5"}, "BT_BATCH_SIZE must be an integer from 1 to 50"),
            ({"BT_BATCH_SIZE": "51"}, "BT_BATCH_SIZE must be an integer from 1 to 50"),
            (
                {"BT_CLIENT_PREFETCH_GAP_MS": "-1"},
                "BT_CLIENT_PREFETCH_GAP_MS must be an integer from 0 to 10000",
            ),
            (
                {"BT_CLIENT_PREFETCH_GAP_MS": "10001"},
                "BT_CLIENT_PREFETCH_GAP_MS must be an integer from 0 to 10000",
            ),
        )
        for overrides, fragment in cases:
            with self.subTest(fragment=fragment):
                self.assert_rejected(overrides, fragment)

    def test_reader_session_contract_is_pinned_to_certified_readers(self):
        reader_env = {
            "BT_READER_TYPE": "kavita",
            "BT_READER_UPSTREAM": "http://kavita:5000",
            "CWA_UPSTREAM": None,
            "BT_READER_VERSION": "0.9.0.2",
            "BT_READER_CONTRACT_VERSION": "kavita-0.9.0.2-epub-v1",
            "BT_BROWSER_AUTH_MODE": "reader_session",
            "BT_BROWSER_CREDENTIALS": "same-origin",
        }
        cases = (
            ({**reader_env, "BT_READER_TYPE": "unknown"}, "BT_READER_TYPE is unsupported"),
            (
                {**reader_env, "BT_READER_VERSION": "0.9.9.9"},
                "BT_READER_VERSION is not certified for Kavita",
            ),
            (
                {**reader_env, "BT_READER_CONTRACT_VERSION": "kavita-latest"},
                "BT_READER_CONTRACT_VERSION is unsupported",
            ),
            (
                {
                    **reader_env,
                    "BT_READER_TYPE": "cwa",
                    "BT_READER_VERSION": "4.0.6",
                    "BT_READER_CONTRACT_VERSION": "wrong",
                },
                "BT_READER_CONTRACT_VERSION is unsupported",
            ),
            (
                {
                    **reader_env,
                    "BT_READER_TYPE": "cwa",
                    "BT_READER_VERSION": "3.0.0",
                    "BT_READER_CONTRACT_VERSION": "cwa-epub-v1",
                },
                "BT_READER_VERSION is unsupported for CWA",
            ),
        )
        for overrides, fragment in cases:
            with self.subTest(fragment=fragment):
                self.assert_rejected(overrides, fragment)

    def test_reader_upstream_aliases_resolve_legacy_names_and_conflicts_fail(self):
        kavita_env = {
            "BT_READER_TYPE": "kavita",
            "BT_READER_VERSION": "0.9.0.2",
            "BT_READER_CONTRACT_VERSION": "kavita-0.9.0.2-epub-v1",
            "BT_BROWSER_AUTH_MODE": "reader_session",
            "BT_BROWSER_CREDENTIALS": "same-origin",
        }
        # KAVITA_URL keeps legacy installs rendering without a generic name.
        rendered = self.render({
            **kavita_env,
            "BT_READER_UPSTREAM": None,
            "CWA_UPSTREAM": None,
            "KAVITA_URL": "http://kavita-legacy:5000",
        })
        self.assertIn("http://kavita-legacy:5000", rendered)

        # CWA_URL is a reader fallback for installs predating BT_READER_UPSTREAM.
        rendered = self.render({
            "BT_READER_UPSTREAM": None,
            "CWA_UPSTREAM": None,
            "CWA_URL": "http://calibre-web-legacy:8083",
        })
        self.assertIn("http://calibre-web-legacy:8083", rendered)

        # Conflicting names never render a guess.
        self.assert_rejected(
            {**kavita_env, "BT_READER_UPSTREAM": None, "CWA_UPSTREAM": "http://calibre-web:8083"},
            "CWA_UPSTREAM is forbidden for Kavita",
        )
        self.assert_rejected(
            {
                "BT_READER_UPSTREAM": "http://calibre-web-a:8083",
                "CWA_UPSTREAM": "http://calibre-web-b:8083",
            },
            "BT_READER_UPSTREAM conflicts with CWA_UPSTREAM",
        )
        self.assert_rejected({"BT_READER_TYPE": "unknown"}, "BT_READER_TYPE is unsupported")

    def test_edge_trust_failures_map_to_config_errors_and_quiet_peers_render(self):
        self.assert_rejected(
            {"BT_EDGE_TRUSTED_PROXIES": "192.0.2.0/24"}, "BT_EDGE_TRUSTED_PROXIES"
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.render_config.render(
                TEMPLATE,
                self.output,
                self.environment({"BT_EDGE_TRUSTED_PROXIES": "192.0.2.8"}),
            )
        rendered = self.output.read_text(encoding="utf-8")
        self.assertIn("set_real_ip_from 192.0.2.8;", rendered)
        self.assertNotIn("WARNING", stderr.getvalue())

    def test_template_contract_is_enforced_fail_closed(self):
        placeholders = (
            "${BT_EDGE_REAL_IP_DIRECTIVES}",
            "${BT_PROXY_NAMESPACE}",
            "${BT_BROWSER_CONFIG_PATH}",
            "${BT_READER_UPSTREAM_ROUTING}",
            "${BT_READER_UPSTREAM}",
            "${BT_API_UPSTREAM}",
            "${BT_PROXY_PORT}",
            "${BT_UI_VERSION}",
            "${BT_CWA_IDENTITY_HEADER}",
            "${BT_PUBLIC_SCHEME}",
            "${BT_PUBLIC_HOST}",
            "${BT_SESSION_COOKIE_NAME}",
            "${BT_API_COOKIE_SOURCE}",
            "${BT_CWA_MAX_BODY_SIZE}",
        )
        templates = self.directory / "templates"
        templates.mkdir()
        complete = templates / "complete.conf"
        complete.write_text("\n".join(placeholders), encoding="utf-8")
        rendered = self.render(template=complete)
        self.assertIn("http://calibre-web:8083", rendered)
        self.assertNotRegex(rendered, r"\$\{")

        missing = templates / "missing.conf"
        missing.write_text(
            "\n".join(p for p in placeholders if p != "${BT_PROXY_PORT}"),
            encoding="utf-8",
        )
        self.assert_rejected(
            {}, "proxy template is missing ${BT_PROXY_PORT}", template=missing
        )

        unresolved = templates / "unresolved.conf"
        unresolved.write_text(
            "\n".join([*placeholders, "${BT_BOGUS_PLACEHOLDER}"]),
            encoding="utf-8",
        )
        self.assert_rejected(
            {},
            "proxy template contains an unresolved placeholder",
            template=unresolved,
        )

    def test_failed_writes_leave_no_temporary_files_behind(self):
        blocked = self.directory / "blocked"
        blocked.mkdir()
        with self.assertRaises(OSError):
            self.render_config._atomic_write(blocked, "rendered configuration")
        self.assertEqual(list(self.directory.glob(".blocked.*")), [])
        self.assertTrue(blocked.is_dir())


class RenderConfigEntryTests(unittest.TestCase):
    """The proxy entrypoint speaks exit codes and never environment values."""

    ENVIRONMENT = {
        "CWA_UPSTREAM": "http://calibre-web:8083",
        "BT_API_UPSTREAM": "http://book-translator-api:8390",
        "BT_PROXY_PORT": "8080",
        "BT_UI_VERSION": "2.1.4",
        "BT_PUBLIC_ORIGIN": "https://books.example.test:8443",
        "BT_CWA_MAX_BODY_SIZE": "2g",
        "BT_CWA_IDENTITY_HEADER": "Remote-User",
        "BT_BROWSER_AUTH_MODE": "cwa_session",
        "BT_BROWSER_CREDENTIALS": "same-origin",
    }

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        from proxy import render_config

        self.render_config = render_config
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.output = self.directory / "proxy.conf"
        self.browser_output = self.directory / "browser-config.json"

    def test_main_reports_usage_configuration_and_success_by_exit_code(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(self.render_config.main(["render_config.py"]), 64)
        self.assertIn("usage", stderr.getvalue())

        # A configuration failure names the variable, never its value.
        broken = {**self.ENVIRONMENT, "BT_PROXY_PORT": "seventeen"}
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, broken, clear=True), \
                contextlib.redirect_stderr(stderr):
            self.assertEqual(
                self.render_config.main([
                    "render_config.py",
                    str(TEMPLATE),
                    str(self.output),
                    str(self.browser_output),
                ]),
                78,
            )
        self.assertIn("[proxy-config] ERROR:", stderr.getvalue())
        self.assertIn("BT_PROXY_PORT", stderr.getvalue())
        self.assertNotIn("seventeen", stderr.getvalue())
        self.assertFalse(self.output.exists())

        # A write failure reports a generic reason; upstream names stay private.
        blocker = self.directory / "blocker"
        blocker.write_text("regular file", encoding="utf-8")
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, self.ENVIRONMENT, clear=True), \
                contextlib.redirect_stderr(stderr):
            self.assertEqual(
                self.render_config.main([
                    "render_config.py",
                    str(TEMPLATE),
                    str(blocker / "proxy.conf"),
                    str(blocker / "browser.json"),
                ]),
                78,
            )
        self.assertIn("proxy configuration could not be written", stderr.getvalue())
        self.assertNotIn("calibre-web", stderr.getvalue())

        with mock.patch.dict(os.environ, self.ENVIRONMENT, clear=True):
            self.assertEqual(
                self.render_config.main([
                    "render_config.py",
                    str(TEMPLATE),
                    str(self.output),
                    str(self.browser_output),
                ]),
                0,
            )
        self.assertIn("listen 8080;", self.output.read_text(encoding="utf-8"))
        self.assertEqual(
            json.loads(self.browser_output.read_text(encoding="utf-8")),
            {
                "apiUrl": "/bt-api",
                "authMode": "cwa_session",
                "credentials": "same-origin",
                "batchSize": 5,
                "prefetchGapMs": 0,
            },
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
