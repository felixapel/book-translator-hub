"""Authentik identity-edge configuration contracts."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from btctl_auth import render_authentik_edge
from btctl_core import ConfigError, DeploymentPlan, InstallConfig, ReleaseIdentity


def values(root: Path, reverse_proxy: str) -> dict[str, str]:
    return {
        "BT_INSTALL_PROFILE": "compose-existing",
        "BT_INSTALL_NAME": "cwa-translate-test",
        "BT_INGRESS_MODE": "docker-edge",
        "BT_PROXY_PORT": "",
        "BT_EDGE_NETWORK": "authentik_backend",
        "BT_AUTH_PROFILE": "authentik-forwarded",
        "BT_PUBLIC_ORIGIN": "https://books.example.test",
        "CWA_UPSTREAM": "http://calibre-web-automated:8083",
        "BT_CWA_CONTAINER": "calibre-web-automated",
        "BT_CWA_NETWORK": "cwa_default",
        "BT_CWA_VERSION": "4.0.6",
        "BT_STATE_DIR": str(root / "state"),
        "BT_DATA_DIR": str(root / "data"),
        "BT_BACKUP_DIR": str(root / "backups"),
        "BT_IDENTITY_PROXY_IP": "172.30.50.9/32",
        "BT_AUTHENTIK_VERSION": "2026.5.4",
        "BT_AUTHENTIK_OUTPOST_URL": "http://authentik-outpost:9000",
        "BT_REVERSE_PROXY": reverse_proxy,
        "LLM_PROVIDER": "local",
        "LLM_MODEL": "gemma4-12b",
        "BT_LOCAL_URL": "http://host.docker.internal:2819/v1/chat/completions",
        "LLM_API_KEY": "",
    }


class AuthentikEdgeConfigTests(unittest.TestCase):
    def setUp(self):
        self.identity = ReleaseIdentity.from_checkout(
            version="2.2.0", sha="f" * 40, clean=True
        )

    def test_forwarded_profile_requires_an_exact_outpost_origin(self):
        with tempfile.TemporaryDirectory() as directory:
            base = values(Path(directory), "nginx")
            for outpost in ("", "authentik:9000", "http://user:pass@authentik:9000"):
                with self.subTest(outpost=outpost), self.assertRaisesRegex(
                    ConfigError, "BT_AUTHENTIK_OUTPOST_URL"
                ):
                    InstallConfig.from_mapping(
                        {**base, "BT_AUTHENTIK_OUTPOST_URL": outpost}, self.identity
                    )

            for outpost in (
                "http://$http_host",
                "http://%24http_host",
                "http://authentik-outpost;evil:9000",
                "http://authentik-outpost\\evil:9000",
            ):
                with self.subTest(outpost=outpost), self.assertRaisesRegex(
                    ConfigError, "BT_AUTHENTIK_OUTPOST_URL"
                ):
                    InstallConfig.from_mapping(
                        {**base, "BT_AUTHENTIK_OUTPOST_URL": outpost}, self.identity
                    )

    def test_each_supported_edge_is_identity_overwriting_and_cookie_stripping(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for reverse_proxy in ("nginx", "traefik", "caddy"):
                with self.subTest(reverse_proxy=reverse_proxy):
                    config = InstallConfig.from_mapping(
                        values(root, reverse_proxy), self.identity
                    )
                    plan = DeploymentPlan.from_config(config)
                    artifact = render_authentik_edge(config, plan)
                    content = artifact.content

                    self.assertIn("http://cwa-translate-test-api:8390", content)
                    self.assertIn("authentik-uid", content.lower())
                    self.assertIn("Cookie", content)
                    self.assertIn("X-BT-Subject", content)
                    self.assertNotIn("LLM_API_KEY", content)
                    self.assertNotIn("authentik-groups", content.lower())
                    self.assertTrue(artifact.filename.startswith("authentik-edge."))
                    self.assertIn(
                        "/outpost.goauthentik.io/auth/", content
                    )

    def test_plan_declares_the_generated_edge_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = InstallConfig.from_mapping(values(root, "nginx"), self.identity)
            plan = DeploymentPlan.from_config(config)

            self.assertEqual(
                plan.resources["identity_edge_config"]["path"],
                str(root / "state" / "authentik-edge.nginx.conf"),
            )
            self.assertEqual(
                plan.resources["identity_edge_config"]["ownership"], "owned"
            )

    def test_nginx_edge_preserves_authentik_login_and_cookie_refresh_flow(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = InstallConfig.from_mapping(values(root, "nginx"), self.identity)
            content = render_authentik_edge(
                config, DeploymentPlan.from_config(config)
            ).content

            self.assertIn("error_page 401 = @goauthentik_proxy_signin;", content)
            self.assertIn(
                "auth_request_set $bt_auth_cookie $upstream_http_set_cookie;",
                content,
            )
            self.assertIn("add_header Set-Cookie $bt_auth_cookie;", content)
            self.assertNotIn('if ($bt_authentik_uid = "")', content)
            self.assertIn("proxy_set_header Host books.example.test;", content)
            self.assertIn(
                "proxy_set_header X-Original-URL https://books.example.test$request_uri;",
                content,
            )
            outpost_location = content.split(
                "location = /outpost.goauthentik.io/auth/nginx {", 1
            )[1]
            for header in ("X-authentik-uid", "X-BT-Subject", "X-BT-Roles"):
                clear = f'proxy_set_header {header} "";'
                self.assertIn(clear, outpost_location)
                self.assertLess(
                    outpost_location.index(clear),
                    outpost_location.index("proxy_pass "),
                )

    def test_nginx_requires_an_internal_http_outpost_origin(self):
        with tempfile.TemporaryDirectory() as directory:
            configured = values(Path(directory), "nginx")
            configured["BT_AUTHENTIK_OUTPOST_URL"] = "https://authentik-outpost:9443"

            with self.assertRaisesRegex(ConfigError, "Nginx.*http"):
                InstallConfig.from_mapping(configured, self.identity)

    def test_nginx_edge_strips_client_identity_headers_toward_api(self):
        with tempfile.TemporaryDirectory() as directory:
            config = InstallConfig.from_mapping(
                values(Path(directory), "nginx"), self.identity
            )
            content = render_authentik_edge(
                config, DeploymentPlan.from_config(config)
            ).content
            api_block = content.split("location ^~ /bt-api/ {", 1)[1].split(
                "\nlocation = ", 1
            )[0]
            self.assertIn(
                "proxy_pass http://cwa-translate-test-api:8390/;", api_block
            )
            clears = {
                "X-authentik-uid": (
                    "proxy_set_header X-authentik-uid $bt_authentik_uid;"
                ),
                "X-BT-Subject": 'proxy_set_header X-BT-Subject "";',
                "X-BT-Roles": 'proxy_set_header X-BT-Roles "";',
                "Forwarded": 'proxy_set_header Forwarded "";',
                "Cookie": 'proxy_set_header Cookie "";',
            }
            for header, token in clears.items():
                with self.subTest(header=header):
                    self.assertIn(token, api_block)
            # The uid reaching the API is the authenticated subrequest value,
            # never the client-supplied header.
            self.assertLess(
                api_block.index("auth_request_set $bt_authentik_uid"),
                api_block.index(clears["X-authentik-uid"]),
            )
            # The outpost location clears the identity headers before
            # proxying to Authentik; it forwards the caller's Cookie to
            # Authentik itself, so the Cookie clear above is API-scoped.
            outpost_block = content.split(
                "location = /outpost.goauthentik.io/auth/nginx {", 1
            )[1]
            for header in (
                "X-authentik-uid",
                "X-BT-Subject",
                "X-BT-Roles",
                "Forwarded",
            ):
                with self.subTest(outpost_header=header):
                    token = f'proxy_set_header {header} "";'
                    self.assertIn(token, outpost_block)
                    self.assertLess(
                        outpost_block.index(token),
                        outpost_block.index("proxy_pass "),
                    )

    def test_traefik_edge_strips_client_identity_headers_toward_api(self):
        with tempfile.TemporaryDirectory() as directory:
            config = InstallConfig.from_mapping(
                values(Path(directory), "traefik"), self.identity
            )
            prefix = config.install_name
            content = render_authentik_edge(
                config, DeploymentPlan.from_config(config)
            ).content
            # Execution order on the router: clear client identity, run
            # Authentik forward-auth, sanitize, then strip the prefix.
            order = [
                content.index(f"- {prefix}-{name}")
                for name in (
                    "clear-client-identity",
                    "authentik",
                    "sanitize-api",
                    "strip-prefix",
                )
            ]
            self.assertEqual(order, sorted(order))
            clear_block = content.split(
                f"{prefix}-clear-client-identity:\n", 1
            )[1].split(f"{prefix}-authentik:", 1)[0]
            authentik_block = content.split(f"{prefix}-authentik:\n", 1)[1].split(
                f"{prefix}-sanitize-api:", 1
            )[0]
            sanitize_block = content.split(f"{prefix}-sanitize-api:\n", 1)[1].split(
                f"{prefix}-strip-prefix:", 1
            )[0]
            for header in ("X-authentik-uid", "X-BT-Subject", "X-BT-Roles"):
                with self.subTest(location="clear-client-identity", header=header):
                    self.assertIn(f'{header}: ""', clear_block)
            with self.subTest(header="Forwarded"):
                self.assertTrue(
                    'Forwarded: ""' in clear_block
                    or 'Forwarded: ""' in sanitize_block,
                    "traefik template must strip the client Forwarded header",
                )
            # Only the authenticated uid is re-injected, from the
            # forward-auth response, never from the client.
            with self.subTest(header="X-authentik-uid", location="forward-auth"):
                self.assertIn("- X-authentik-uid", authentik_block)
                self.assertIn("trustForwardHeader: false", authentik_block)
            for header in ("Cookie", "X-BT-Subject", "X-BT-Roles"):
                with self.subTest(location="sanitize-api", header=header):
                    self.assertIn(f'{header}: ""', sanitize_block)
            self.assertIn('url: "http://cwa-translate-test-api:8390"', content)

    def test_caddy_edge_strips_client_identity_headers_toward_api(self):
        with tempfile.TemporaryDirectory() as directory:
            config = InstallConfig.from_mapping(
                values(Path(directory), "caddy"), self.identity
            )
            content = render_authentik_edge(
                config, DeploymentPlan.from_config(config)
            ).content
            pre_auth, rest = content.split("forward_auth ", 1)
            post_auth = rest.split("reverse_proxy ", 1)[0]
            for header in ("X-authentik-uid", "X-BT-Subject", "X-BT-Roles"):
                with self.subTest(location="pre-auth", header=header):
                    self.assertIn(f"request_header -{header}", pre_auth)
            # Only the authenticated uid is copied back, from forward-auth.
            with self.subTest(header="X-authentik-uid", location="forward-auth"):
                self.assertIn("copy_headers X-Authentik-Uid", rest)
            for header in ("Cookie", "X-BT-Subject", "X-BT-Roles", "Forwarded"):
                with self.subTest(location="post-auth", header=header):
                    self.assertIn(f"request_header -{header}", post_auth)
            self.assertIn(
                "reverse_proxy http://cwa-translate-test-api:8390", content
            )

    def test_authentik_version_security_floors(self):
        with tempfile.TemporaryDirectory() as directory:
            base = values(Path(directory), "nginx")
            for version in ("2026.2.4", "2026.5.3"):
                with self.subTest(version=version, accepted=False), (
                    self.assertRaisesRegex(ConfigError, "BT_AUTHENTIK_VERSION")
                ):
                    InstallConfig.from_mapping(
                        {**base, "BT_AUTHENTIK_VERSION": version}, self.identity
                    )
            for version in ("2026.2.5", "2026.5.4"):
                with self.subTest(version=version, accepted=True):
                    config = InstallConfig.from_mapping(
                        {**base, "BT_AUTHENTIK_VERSION": version}, self.identity
                    )
                    self.assertEqual(config.authentik_version, version)

    def test_https_outpost_is_rejected_only_for_nginx(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            https_outpost = "https://authentik-outpost:9443"
            with self.subTest(reverse_proxy="nginx"), self.assertRaisesRegex(
                ConfigError, "Nginx.*http"
            ):
                InstallConfig.from_mapping(
                    {
                        **values(root, "nginx"),
                        "BT_AUTHENTIK_OUTPOST_URL": https_outpost,
                    },
                    self.identity,
                )
            for reverse_proxy in ("traefik", "caddy"):
                with self.subTest(reverse_proxy=reverse_proxy):
                    config = InstallConfig.from_mapping(
                        {
                            **values(root, reverse_proxy),
                            "BT_AUTHENTIK_OUTPOST_URL": https_outpost,
                        },
                        self.identity,
                    )
                    content = render_authentik_edge(
                        config, DeploymentPlan.from_config(config)
                    ).content
                    self.assertIn(https_outpost, content)

    def test_render_authentik_edge_rejects_non_authentik_forwarded_profiles(self):
        with tempfile.TemporaryDirectory() as directory:
            config = InstallConfig.from_mapping(
                values(Path(directory), "nginx"), self.identity
            )
            plan = DeploymentPlan.from_config(config)
            for profile in ("cwa-session", "reader-session"):
                with self.subTest(auth_profile=profile), self.assertRaisesRegex(
                    ConfigError, "BT_AUTH_PROFILE=authentik-forwarded"
                ):
                    render_authentik_edge(
                        replace(config, auth_profile=profile), plan
                    )


if __name__ == "__main__":
    unittest.main(verbosity=2)
