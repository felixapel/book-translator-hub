"""Universal one-container runtime contracts for CWA and Kavita."""

from __future__ import annotations

import http.client
import io
import signal
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from hub_runtime import (
    HubConfig,
    HubConfigError,
    _stop_processes,
    _validate_provider_environment,
    healthcheck,
    healthcheck_providers,
    prepare_runtime,
    process_specs,
    supervise,
)


ROOT = Path(__file__).resolve().parents[2]


def dual_reader_environment() -> dict[str, str]:
    return {
        "BT_ENABLE_CWA": "true",
        "BT_ENABLE_KAVITA": "true",
        "BT_CWA_PUBLIC_ORIGIN": "https://books.example.test",
        "BT_CWA_READER_UPSTREAM": "http://calibre-web:8083",
        "BT_CWA_READER_VERSION": "4.0.6",
        "BT_CWA_AUTH_PROFILE": "reader-session",
        "BT_CWA_READER_CONNECTOR_ID": "01234567-89ab-4cde-8123-0123456789ab",
        "BT_CWA_PUBLISHED_PORT": "8385",
        "BT_KAVITA_PUBLIC_ORIGIN": "https://kavita.example.test",
        "BT_KAVITA_READER_UPSTREAM": "http://kavita:5000",
        "BT_KAVITA_READER_VERSION": "0.9.0.2",
        "BT_KAVITA_AUTH_PROFILE": "reader-session",
        "BT_KAVITA_READER_CONNECTOR_ID": "11234567-89ab-4cde-8123-0123456789ab",
        "BT_KAVITA_PUBLISHED_PORT": "8386",
        "LLM_PROVIDER": "gemini",
        "LLM_MODEL": "gemini-3.5-flash-lite",
        "LLM_API_KEY": "shared-secret",
        "BT_KAVITA_LLM_PROVIDER": "local",
        "BT_KAVITA_LLM_MODEL": "gemma4-12b",
        "BT_KAVITA_LLM_API_KEY": "",
        "BT_KAVITA_LOCAL_URL": "http://host.docker.internal:8000/v1/chat/completions",
        "BT_MAX_CONCURRENT": "2",
        "BT_MAX_UPSTREAM_INFLIGHT": "2",
        "BT_BATCH_SIZE": "10",
        "BT_BATCH_SOURCE_TOKEN_BUDGET": "450",
        "BT_CLIENT_PREFETCH_GAP_MS": "1000",
        "PATH": "/usr/local/bin:/usr/bin:/bin",
    }



class HubConfigTests(unittest.TestCase):
    def test_both_readers_receive_glossary_and_feedback_limits(self):
        limits = {name: "7" for name in (
            "BT_GLOSSARY_MAX_ENTRIES", "BT_GLOSSARY_MAX_TENANT_ENTRIES",
            "BT_GLOSSARY_MAX_TERM_CHARS", "BT_GLOSSARY_MAX_TERMS_IN_PROMPT",
            "BT_FEEDBACK_MAX_ENTRIES", "BT_FEEDBACK_MAX_TENANT_ENTRIES", "BT_FEEDBACK_MAX_KEY_CHARS",
        )}
        cfg = HubConfig.from_environment({**dual_reader_environment(), **limits})
        for reader in cfg.readers:
            self.assertEqual({key: reader.environment.get(key) for key in limits}, limits)

    def test_empty_edge_trust_preserves_each_reader_environment(self):
        values = dual_reader_environment()
        original = HubConfig.from_environment(values)
        values["BT_EDGE_TRUSTED_PROXIES"] = ""
        self.assertEqual(HubConfig.from_environment(values), original)
        for reader in original.readers:
            self.assertNotIn("BT_EDGE_TRUSTED_PROXIES", reader.environment)
            self.assertNotIn("BT_EDGE_TRUSTED_PROXIES", reader.proxy_environment)

    def test_exact_edge_trust_reaches_both_proxies_without_api_authority(self):
        values = dual_reader_environment()
        original = HubConfig.from_environment(values)
        values["BT_EDGE_TRUSTED_PROXIES"] = (
            "198.51.100.8/32, 192.0.2.8/32,192.0.2.8"
        )
        configured = HubConfig.from_environment(values)
        for reader, baseline in zip(configured.readers, original.readers):
            self.assertEqual(reader.environment, baseline.environment)
            self.assertEqual(reader.environment["BT_TRUSTED_PROXIES"], "127.0.0.1/32")
            self.assertEqual(
                reader.proxy_environment["BT_EDGE_TRUSTED_PROXIES"],
                "192.0.2.8,198.51.100.8",
            )

    def test_invalid_edge_trust_fails_before_hub_runtime_preparation(self):
        for value in (
            "192.0.2.0/24", "edge.example.test", "127.0.0.1\ninclude evil;",
            "2001:db8::8", "0.0.0.0",
        ):
            with self.subTest(value=value):
                values = dual_reader_environment()
                values["BT_EDGE_TRUSTED_PROXIES"] = value
                with self.assertRaisesRegex(HubConfigError, "BT_EDGE_TRUSTED_PROXIES") as error:
                    HubConfig.from_environment(values)
                self.assertNotIn(value, str(error.exception))

    def test_hub_rejects_identity_header_context_collisions_before_startup(self):
        for header in ("User-Agent", "uSeR-aGeNt", "Cookie", "X-Forwarded-For"):
            with self.subTest(header=header):
                values = dual_reader_environment()
                values["BT_CWA_IDENTITY_HEADER"] = header
                with self.assertRaisesRegex(HubConfigError, "BT_CWA_IDENTITY_HEADER"):
                    HubConfig.from_environment(values)

    def test_at_least_one_reader_must_be_enabled(self):
        with self.assertRaisesRegex(HubConfigError, "at least one"):
            HubConfig.from_environment({
                "BT_ENABLE_CWA": "false",
                "BT_ENABLE_KAVITA": "false",
            })

    def test_ipv6_lan_grant_is_validated_and_scoped_to_one_reader(self):
        env = dual_reader_environment()
        env["BT_KAVITA_LOCAL_ALLOWED_IPV6"] = "2a01:4f8::1"
        cwa, kavita = HubConfig.from_environment(env).readers
        self.assertNotIn("BT_LOCAL_ALLOWED_IPV6", cwa.environment)
        self.assertEqual(kavita.environment["BT_LOCAL_ALLOWED_IPV6"], "2a01:4f8::1")
        env["BT_KAVITA_LOCAL_ALLOWED_IPV6"] = "2a01:4f8::/32"
        with self.assertRaises(HubConfigError):
            HubConfig.from_environment(env)

    def test_dual_reader_contract_has_distinct_loopback_and_persistent_state(self):
        config = HubConfig.from_environment(dual_reader_environment())

        self.assertEqual(tuple(reader.name for reader in config.readers), ("cwa", "kavita"))
        cwa, kavita = config.readers
        self.assertEqual(cwa.api_port, 8391)
        self.assertEqual(kavita.api_port, 8392)
        self.assertEqual(cwa.proxy_port, 8080)
        self.assertEqual(kavita.proxy_port, 8081)
        self.assertEqual(cwa.environment["DB_PATH"], "/app/data/cwa/translations.db")
        self.assertEqual(kavita.environment["DB_PATH"], "/app/data/kavita/translations.db")
        self.assertEqual(cwa.environment["BT_SESSION_COOKIE_NAME"], "__Host-bt-cwa-session")
        self.assertEqual(
            kavita.environment["BT_SESSION_COOKIE_NAME"],
            "__Host-bt-kavita-session",
        )
        self.assertEqual(
            kavita.environment["BT_ALLOWED_ORIGINS"], "https://kavita.example.test"
        )

    def test_kavita_certified_versions_use_their_exact_api_and_browser_contract(self):
        for version, contract in (
            ("0.9.1.4", "kavita-0.9.1.4-epub-v1"),
            ("0.9.2.0", "kavita-0.9.2.0-epub-v1"),
        ):
            with self.subTest(version=version):
                environment = dual_reader_environment()
                environment["BT_KAVITA_READER_VERSION"] = version

                config = HubConfig.from_environment(environment)
                kavita = next(reader for reader in config.readers if reader.name == "kavita")

                self.assertEqual(
                    kavita.environment["BT_READER_CONTRACT_VERSION"],
                    contract,
                )
                self.assertEqual(
                    kavita.proxy_environment["BT_READER_CONTRACT_VERSION"],
                    contract,
                )

    def test_shared_provider_is_inherited_and_present_empty_override_clears_secret(self):
        config = HubConfig.from_environment(dual_reader_environment())
        cwa, kavita = config.readers

        self.assertEqual(cwa.environment["LLM_PROVIDER"], "gemini")
        self.assertEqual(cwa.environment["LLM_API_KEY"], "shared-secret")
        self.assertEqual(kavita.environment["LLM_PROVIDER"], "local")
        self.assertEqual(kavita.environment["LLM_API_KEY"], "")
        self.assertEqual(kavita.environment["LLM_MODEL"], "gemma4-12b")
        self.assertNotIn("BT_KAVITA_LLM_API_KEY", cwa.environment)
        self.assertNotIn("BT_CWA_LLM_API_KEY", kavita.environment)

    def test_reader_session_security_controls_reach_every_enabled_api(self):
        env = dual_reader_environment()
        env.update(
            {
                "BT_SESSION_TTL_SECONDS": "60",
                "BT_SESSION_MAX_ENTRIES": "2500",
                "BT_READER_AUTH_TIMEOUT_SECONDS": "4",
                "BT_READER_AUTH_MAX_RESPONSE_BYTES": "131072",
            }
        )

        config = HubConfig.from_environment(env)

        for reader in config.readers:
            self.assertEqual(reader.environment["BT_SESSION_TTL_SECONDS"], "60")
            self.assertEqual(reader.environment["BT_SESSION_MAX_ENTRIES"], "2500")
            self.assertEqual(
                reader.environment["BT_READER_AUTH_TIMEOUT_SECONDS"], "4"
            )
            self.assertEqual(
                reader.environment["BT_READER_AUTH_MAX_RESPONSE_BYTES"], "131072"
            )

    def test_batch_controls_reach_api_and_browser_without_reader_secrets(self):
        config = HubConfig.from_environment(dual_reader_environment())

        for reader in config.readers:
            self.assertEqual(reader.environment["BT_BATCH_SIZE"], "10")
            self.assertEqual(
                reader.environment["BT_BATCH_SOURCE_TOKEN_BUDGET"], "450"
            )
            self.assertEqual(reader.proxy_environment["BT_BATCH_SIZE"], "10")
            self.assertEqual(
                reader.proxy_environment["BT_CLIENT_PREFETCH_GAP_MS"], "1000"
            )
            self.assertNotIn("LLM_API_KEY", reader.proxy_environment)

    def test_browser_batch_cannot_exceed_api_batch_limit(self):
        env = dual_reader_environment()
        env["BT_MAX_BATCH_PARAGRAPHS"] = "5"

        with self.assertRaisesRegex(
            HubConfigError,
            "BT_BATCH_SIZE must not exceed BT_MAX_BATCH_PARAGRAPHS",
        ):
            HubConfig.from_environment(env)

    def test_remote_provider_without_key_fails_during_plan_not_after_start(self):
        env = dual_reader_environment()
        env["LLM_API_KEY"] = ""

        with self.assertRaisesRegex(HubConfigError, "remote provider requires"):
            HubConfig.from_environment(env)

    def test_total_concurrency_is_split_without_oversubscription(self):
        config = HubConfig.from_environment(dual_reader_environment())

        self.assertEqual(
            sum(int(reader.environment["BT_MAX_CONCURRENT"]) for reader in config.readers),
            2,
        )
        self.assertEqual(
            sum(
                int(reader.environment["BT_MAX_UPSTREAM_INFLIGHT"])
                for reader in config.readers
            ),
            2,
        )

    def test_published_ports_must_not_collide(self):
        env = dual_reader_environment()
        env["BT_KAVITA_PUBLISHED_PORT"] = env["BT_CWA_PUBLISHED_PORT"]

        with self.assertRaisesRegex(HubConfigError, "published ports"):
            HubConfig.from_environment(env)

    def test_single_reader_receives_the_whole_concurrency_budget(self):
        env = dual_reader_environment()
        env["BT_ENABLE_KAVITA"] = "false"

        config = HubConfig.from_environment(env)

        self.assertEqual(len(config.readers), 1)
        self.assertEqual(config.readers[0].environment["BT_MAX_CONCURRENT"], "2")
        self.assertEqual(
            config.readers[0].environment["BT_MAX_UPSTREAM_INFLIGHT"], "2"
        )

    def test_hub_rejects_forwarded_auth_that_requires_a_separate_identity_edge(self):
        env = dual_reader_environment()
        env["BT_ENABLE_KAVITA"] = "false"
        env["BT_CWA_AUTH_PROFILE"] = "authentik-forwarded"

        with self.assertRaisesRegex(HubConfigError, "AUTH_PROFILE is unsupported"):
            HubConfig.from_environment(env)

    def test_process_specs_bind_apis_to_loopback_and_start_one_nginx(self):
        specs = process_specs(HubConfig.from_environment(dual_reader_environment()))

        self.assertEqual(tuple(spec.name for spec in specs), ("api-cwa", "api-kavita", "nginx"))
        self.assertIn("127.0.0.1:8391", specs[0].argv)
        self.assertIn("127.0.0.1:8392", specs[1].argv)
        self.assertEqual(specs[0].environment["BT_READER_TYPE"], "cwa")
        self.assertEqual(specs[1].environment["BT_READER_TYPE"], "kavita")
        self.assertNotIn("BT_KAVITA_LLM_API_KEY", specs[0].environment)

    def test_process_specs_derive_gunicorn_timeout_from_the_request_deadline(self):
        specs = process_specs(HubConfig.from_environment(dual_reader_environment()))
        for spec in specs[:2]:
            timeout = spec.argv[spec.argv.index("--timeout") + 1]
            self.assertEqual(timeout, "120", spec.name)

        raised = dual_reader_environment()
        raised["BT_REQUEST_DEADLINE_SECONDS"] = "300"
        specs = process_specs(HubConfig.from_environment(raised))
        for spec in specs[:2]:
            timeout = spec.argv[spec.argv.index("--timeout") + 1]
            self.assertEqual(timeout, "330", spec.name)

    def test_healthcheck_maps_http_framing_fault_to_unhealthy(self):
        config = HubConfig.from_environment(dual_reader_environment())
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=http.client.BadStatusLine("bad"),
        ):
            self.assertEqual(healthcheck(config), 1)

    def test_local_provider_url_rejects_userinfo(self):
        environment = {
            "LLM_PROVIDER": "local",
            "LLM_MODEL": "gemma4-12b",
            "BT_LOCAL_URL": (
                "http://user:pass@host.docker.internal:8000/v1/chat/completions"
            ),
        }
        with self.assertRaises(HubConfigError):
            _validate_provider_environment(environment, "cwa")

    def test_custom_provider_endpoint_rejects_userinfo(self):
        environment = {
            "LLM_PROVIDER": "openai-compatible",
            "LLM_MODEL": "custom-model",
            "LLM_CUSTOM_ENDPOINT": (
                "https://user@api.example.test/v1/chat/completions"
            ),
            "LLM_CUSTOM_API_KEY": "secret",
        }
        with self.assertRaises(HubConfigError):
            _validate_provider_environment(environment, "cwa")

    def test_blank_custom_api_key_is_stripped_before_requirement_check(self):
        environment = {
            "LLM_PROVIDER": "openai-compatible",
            "LLM_MODEL": "custom-model",
            "LLM_CUSTOM_ENDPOINT": "https://api.example.test/v1/chat/completions",
            "LLM_CUSTOM_API_KEY": "   ",
        }
        with self.assertRaisesRegex(HubConfigError, "dedicated key"):
            _validate_provider_environment(environment, "cwa")

    def test_provider_healthcheck_uses_isolated_reader_env_and_fixed_argv(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append((tuple(argv), kwargs))
            return subprocess.CompletedProcess(argv, 0)

        result = healthcheck_providers(
            HubConfig.from_environment(dual_reader_environment()),
            runner=runner,
        )

        self.assertEqual(result, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], calls[1][0])
        self.assertNotIn("shared-secret", " ".join(calls[0][0]))
        # Provider probes run concurrently, so completion order is not
        # deterministic: match invocations by their isolated reader env.
        by_provider = {call[1]["env"]["LLM_PROVIDER"]: call for call in calls}
        self.assertEqual(set(by_provider), {"gemini", "local"})
        for call in calls:
            self.assertLessEqual(call[1]["timeout"], 120)

    def test_prepare_runtime_renders_both_readers_and_preflights_before_start(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append((tuple(argv), kwargs))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "data"
            runtime = root / "nginx"
            data.mkdir(mode=0o700)

            prepare_runtime(
                HubConfig.from_environment(dual_reader_environment()),
                data_root=data,
                runtime_dir=runtime,
                template_path=ROOT / "proxy" / "nginx.conf.template",
                runner=runner,
            )

            self.assertTrue((runtime / "proxy-cwa.conf").is_file())
            self.assertTrue((runtime / "proxy-kavita.conf").is_file())
            self.assertTrue((runtime / "browser-config-cwa.json").is_file())
            self.assertTrue((runtime / "browser-config-kavita.json").is_file())
            self.assertEqual(stat.S_IMODE((data / "cwa").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((data / "kavita").stat().st_mode), 0o700)
            self.assertEqual(len(calls), 3)
            self.assertEqual(calls[-1][0][:2], ("nginx", "-t"))

    def test_prepare_runtime_accepts_private_operator_group_data_root(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "data"
            runtime = Path(directory) / "nginx"
            data.mkdir()
            data.chmod(0o2750)

            prepare_runtime(
                HubConfig.from_environment(dual_reader_environment()),
                data_root=data,
                runtime_dir=runtime,
                template_path=ROOT / "proxy" / "nginx.conf.template",
                runner=lambda *_args, **_kwargs: None,
            )

            self.assertEqual(stat.S_IMODE(data.stat().st_mode), 0o2750)

    def test_supervisor_terminates_every_child_when_one_exits(self):
        processes = []
        received = []

        class FakeProcess:
            def __init__(self, name):
                self.name = name
                self.terminated = False
                self.waited = False

            def poll(self):
                return 7 if self.name == "api-cwa" else None

            def terminate(self):
                received.append((self.name, signal.SIGTERM))
                self.terminated = True

            def send_signal(self, sig):
                received.append((self.name, sig))
                self.terminated = True

            def wait(self, timeout=None):
                self.waited = True
                return 7 if self.name == "api-cwa" else 0

            def kill(self):
                self.terminated = True

        def popen(argv, *, env):
            name = ("api-cwa", "api-kavita", "nginx")[len(processes)]
            process = FakeProcess(name)
            processes.append(process)
            return process

        result = supervise(
            HubConfig.from_environment(dual_reader_environment()),
            popen_factory=popen,
            sleep=lambda _: None,
            install_signal_handlers=False,
        )

        self.assertEqual(result, 7)
        self.assertEqual(len(processes), 3)
        self.assertTrue(all(process.terminated for process in processes))
        self.assertTrue(all(process.waited for process in processes))
        # gunicorn children drain on SIGTERM; nginx gets SIGQUIT so proxied
        # responses are not cut at the front door while the APIs drain.
        self.assertEqual(
            received,
            [
                ("api-cwa", signal.SIGTERM),
                ("api-kavita", signal.SIGTERM),
                ("nginx", signal.SIGQUIT),
            ],
        )

    def test_shutdown_budgets_nest_strictly(self):
        # H12: request deadline < gunicorn worker timeout < graceful
        # timeout < supervisor stop budget < docker stop budget.
        from hub_runtime import (
            _worker_timeout,
            docker_stop_seconds,
            graceful_timeout_seconds,
            supervisor_stop_seconds,
        )

        for deadline in ("90", "600", "600.5", "0600", "6e2"):
            env = {"BT_REQUEST_DEADLINE_SECONDS": deadline}
            worker = _worker_timeout(env)
            graceful = graceful_timeout_seconds(env)
            supervisor = supervisor_stop_seconds(env)
            docker = docker_stop_seconds(env)
            self.assertLess(worker, graceful)
            self.assertGreater(supervisor, graceful + 30 + 10 + 10)
            self.assertLess(supervisor, docker)
        default = {}
        self.assertEqual(graceful_timeout_seconds(default), 180)
        self.assertEqual(supervisor_stop_seconds(default), 240)
        self.assertEqual(docker_stop_seconds(default), 270)

    def test_process_specs_carry_the_graceful_timeout(self):
        specs = process_specs(HubConfig.from_environment(dual_reader_environment()))
        api = next(spec for spec in specs if spec.name == "api-cwa")
        argv = list(api.argv)
        self.assertIn("--graceful-timeout", argv)
        graceful = int(argv[argv.index("--graceful-timeout") + 1])
        worker = int(argv[argv.index("--timeout") + 1])
        self.assertEqual(worker, 120)
        self.assertEqual(graceful, 180)
        self.assertGreater(graceful, worker)

    def test_stop_processes_forces_after_budget_and_logs_it(self):
        class StubbornProcess:
            def __init__(self):
                self.killed = False
                self.signals = []

            def send_signal(self, signum):
                self.signals.append(signum)

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                if not self.killed:
                    raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
                return -9

        process = StubbornProcess()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            _stop_processes([process], [signal.SIGTERM])
        self.assertEqual(process.signals, [signal.SIGTERM])
        self.assertTrue(process.killed)
        self.assertIn("event=forced_kill", stderr.getvalue())

    def test_supervise_busy_child_is_forced_after_budget_and_logged(self):
        processes = []

        class StubbornProcess:
            name = "api-kavita"

            def __init__(self):
                self.killed = False

            def poll(self):
                return None

            def send_signal(self, _signum):
                pass

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                if not self.killed:
                    raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
                return -9

        class ExitingProcess:
            name = "api-cwa"

            def poll(self):
                return 7

            def send_signal(self, _signum):
                pass

            def kill(self):
                raise AssertionError("exited child must not be killed")

            def wait(self, timeout=None):
                return 7

        class DrainingProcess:
            name = "nginx"

            def poll(self):
                return None

            def send_signal(self, _signum):
                pass

            def kill(self):
                raise AssertionError("drained child must not be killed")

            def wait(self, timeout=None):
                return 0

        def popen(argv, *, env):
            process = (ExitingProcess(), StubbornProcess(), DrainingProcess())[
                len(processes)
            ]
            processes.append(process)
            return process

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            result = supervise(
                HubConfig.from_environment(dual_reader_environment()),
                popen_factory=popen,
                sleep=lambda _: None,
                install_signal_handlers=False,
            )
        self.assertEqual(result, 7)
        self.assertTrue(processes[1].killed)
        self.assertIn("event=forced_kill", stderr.getvalue())
        self.assertIn("name=api-kavita", stderr.getvalue())

    def test_process_specs_rejects_a_malformed_request_deadline(self):
        for value in ("abc", "-5", "nan", "inf", ""):
            with self.subTest(deadline=value):
                env = dual_reader_environment()
                env["BT_REQUEST_DEADLINE_SECONDS"] = value
                with self.assertRaisesRegex(
                    HubConfigError,
                    "BT_REQUEST_DEADLINE_SECONDS must be a number greater than zero",
                ):
                    process_specs(HubConfig.from_environment(env))


if __name__ == "__main__":
    unittest.main(verbosity=2)
