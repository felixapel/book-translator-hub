"""Schema-3 lifecycle contracts for the universal reader hub."""

from __future__ import annotations

import copy
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from itertools import product
from pathlib import Path
from unittest import mock

from btctl_compose import InstallError
from btctl_core import (
    ConfigError,
    DeploymentPlan,
    DeploymentState,
    InstallAttemptStore,
    InstallConfig,
    OperationLock,
    ReleaseIdentity,
    StateStore,
)
from btctl_hub import (
    HUB_STATE_ALLOWED_FILES,
    HUB_STATE_SCHEMA_VERSION,
    HubDoctor,
    HubInstallConfig,
    HubInstaller,
    HubPlan,
    HubState,
    HubStateStore,
    HubTopologyMigration,
    HubUninstaller,
    _hub_removal_matches,
    _write_private_environment,
    _write_private_json,
    render_hub_compose,
)
from tests.python.test_btctl_compose import values as split_values
from scripts.engine_smoke_tools import topology_journal_check
from tests.python.install_faults import interrupt_publication


IDENTITY = ReleaseIdentity(
    version="2.2.0",
    sha="0123456789abcdef0123456789abcdef01234567",
)
V3_IDENTITY = ReleaseIdentity(
    version="3.0.0",
    sha="0123456789abcdef0123456789abcdef01234567",
)


def hub_values(root: Path) -> dict[str, str]:
    return {
        "BT_TOPOLOGY": "hub",
        "BT_INSTALL_PROFILE": "compose-existing",
        "BT_INSTALL_NAME": "book-translator-hub",
        "BT_STATE_DIR": str(root / "state"),
        "BT_DATA_DIR": str(root / "data"),
        "BT_BACKUP_DIR": str(root / "backup"),
        "BT_ENABLE_CWA": "true",
        "BT_CWA_PUBLIC_ORIGIN": "https://books.example.test",
        "BT_CWA_READER_UPSTREAM": "http://calibre-web:8083",
        "BT_CWA_READER_CONTAINER": "calibre-web",
        "BT_CWA_READER_NETWORK": "cwa_default",
        "BT_CWA_READER_VERSION": "4.0.6",
        "BT_CWA_AUTH_PROFILE": "reader-session",
        "BT_CWA_READER_CONNECTOR_ID": "01234567-89ab-4cde-8123-0123456789ab",
        "BT_CWA_PUBLISHED_PORT": "8385",
        "BT_ENABLE_KAVITA": "true",
        "BT_KAVITA_PUBLIC_ORIGIN": "https://kavita.example.test",
        "BT_KAVITA_READER_UPSTREAM": "http://kavita:5000",
        "BT_KAVITA_READER_CONTAINER": "kavita",
        "BT_KAVITA_READER_NETWORK": "kavita_default",
        "BT_KAVITA_READER_VERSION": "0.9.0.2",
        "BT_KAVITA_AUTH_PROFILE": "reader-session",
        "BT_KAVITA_READER_CONNECTOR_ID": "11234567-89ab-4cde-8123-0123456789ab",
        "BT_KAVITA_PUBLISHED_PORT": "8386",
        "LLM_PROVIDER": "gemini",
        "LLM_MODEL": "gemini-2.5-flash",
        "LLM_API_KEY": "fake-test-secret",
        "BT_MAX_CONCURRENT": "2",
        "BT_MAX_UPSTREAM_INFLIGHT": "2",
    }


class TopologyDocker:
    """Small exact-runtime fake for split-to-hub transaction tests."""

    def __init__(self):
        self.containers: dict[str, dict[str, object]] = {}
        self.calls: list[tuple[object, ...]] = []

    def inspect_container(self, name):
        return self.containers.get(name)

    def stop_container(self, name, timeout_seconds=30):
        self.__dict__.setdefault("stop_budgets", {})[name] = timeout_seconds
        self.calls.append(("stop", name))
        self.containers[name]["State"]["Status"] = "exited"

    def start_container(self, name):
        self.calls.append(("start", name))
        self.containers[name]["State"]["Status"] = "running"

    def wait_healthy(self, names, timeout):
        self.calls.append(("healthy", tuple(names), timeout))


def split_source(
    root: Path,
    reader: str,
    docker: TopologyDocker,
    *,
    api_status: str = "running",
    identity: ReleaseIdentity = IDENTITY,
) -> Path:
    source_root = root / f"split-{reader}"
    config = InstallConfig.from_mapping(
        split_values(source_root, reader=reader), identity
    )
    plan = DeploymentPlan.from_config(config)
    resources = copy.deepcopy(plan.resources)
    for role in ("api", "proxy"):
        name = str(resources[role]["name"])
        identifier = f"{reader}-{role}-id"
        resources[role]["id"] = identifier
        docker.containers[name] = {
            "Id": identifier,
            "State": {"Status": api_status if role == "api" else "running"},
        }
    state = replace(
        DeploymentState.new(
            install_id=(
                "31234567-89ab-4cde-8123-0123456789ab"
                if reader == "cwa"
                else "41234567-89ab-4cde-8123-0123456789ab"
            ),
            plan=plan,
        ),
        resources=resources,
    )
    StateStore(Path(config.state_dir)).save(state)
    data_dir = Path(config.data_dir)
    data_dir.mkdir(mode=0o700, parents=True)
    with closing(sqlite3.connect(data_dir / "translations.db")) as database:
        database.execute("CREATE TABLE translations (key TEXT PRIMARY KEY, value TEXT)")
        database.execute("INSERT INTO translations VALUES (?, ?)", (reader, reader))
        database.commit()
    (data_dir / f"{reader}.marker").write_text(reader, encoding="utf-8")
    key = data_dir / "reader_session_key"
    key.write_bytes((reader.encode("ascii") * 32)[:32])
    key.chmod(0o600)
    return Path(config.state_dir)


class HubBtctlTests(unittest.TestCase):
    def setUp(self):
        self.root_patch = mock.patch("btctl_hub._effective_uid", return_value=0)
        self.root_patch.start()

    def tearDown(self):
        self.root_patch.stop()

    def test_empty_edge_trust_preserves_retained_environment_and_fingerprint(self):
        with tempfile.TemporaryDirectory() as directory:
            values = hub_values(Path(directory))
            original = HubInstallConfig.from_mapping(values, IDENTITY)
            values["BT_EDGE_TRUSTED_PROXIES"] = ""
            configured = HubInstallConfig.from_mapping(values, IDENTITY)
            self.assertEqual(configured.environment, original.environment)
            self.assertEqual(
                HubPlan.from_config(configured).config_fingerprint,
                HubPlan.from_config(original).config_fingerprint,
            )
            self.assertNotIn("BT_EDGE_TRUSTED_PROXIES", configured.environment)

    def test_custom_reader_identity_header_survives_retained_hub_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            values = hub_values(Path(directory))
            original = HubInstallConfig.from_mapping(values, IDENTITY)
            values["BT_CWA_IDENTITY_HEADER"] = "X-Reader-Login"
            configured = HubInstallConfig.from_mapping(values, IDENTITY)
            self.assertEqual(configured.environment["BT_CWA_IDENTITY_HEADER"], "X-Reader-Login")
            restored = type(configured.runtime).from_environment(configured.environment)
            for reader in restored.readers:
                self.assertEqual(reader.proxy_environment["BT_CWA_IDENTITY_HEADER"], "X-Reader-Login")
                self.assertNotIn("BT_CWA_IDENTITY_HEADER", reader.environment)
            self.assertNotEqual(
                HubPlan.from_config(configured).config_fingerprint,
                HubPlan.from_config(original).config_fingerprint,
            )
            values["BT_CWA_IDENTITY_HEADER"] = "Remote-User"
            self.assertEqual(
                HubInstallConfig.from_mapping(values, IDENTITY).environment,
                original.environment,
            )

    def test_edge_trust_is_canonical_in_retained_hub_environment_and_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            values = hub_values(Path(directory))
            baseline = HubPlan.from_config(HubInstallConfig.from_mapping(values, IDENTITY))
            plans = []
            for peers in ("198.51.100.8/32, 192.0.2.8/32", "192.0.2.8,198.51.100.8"):
                values["BT_EDGE_TRUSTED_PROXIES"] = peers
                config = HubInstallConfig.from_mapping(values, IDENTITY)
                self.assertEqual(
                    config.environment["BT_EDGE_TRUSTED_PROXIES"],
                    "192.0.2.8,198.51.100.8",
                )
                plans.append(HubPlan.from_config(config))
            self.assertEqual(plans[0].config_fingerprint, plans[1].config_fingerprint)
            self.assertNotEqual(plans[0].config_fingerprint, baseline.config_fingerprint)
            self.assertEqual(
                plans[0].to_dict()["environment"]["BT_EDGE_TRUSTED_PROXIES"],
                "192.0.2.8,198.51.100.8",
            )

    def test_plan_is_schema_three_and_never_contains_provider_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            config = HubInstallConfig.from_mapping(hub_values(Path(directory)), IDENTITY)
            payload = HubPlan.from_config(config).to_dict()

        self.assertEqual(payload["schema_version"], HUB_STATE_SCHEMA_VERSION)
        self.assertEqual(payload["topology"], "hub")
        self.assertEqual(set(payload["readers"]), {"cwa", "kavita"})
        self.assertNotIn("fake-test-secret", json.dumps(payload))
        self.assertEqual(payload["resources"]["hub"]["published_ports"], [8385, 8386])

    def test_kavita_certified_versions_hub_plan_keep_their_exact_contract(self):
        for version, contract in (
            ("0.9.1.4", "kavita-0.9.1.4-epub-v1"),
            ("0.9.2.0", "kavita-0.9.2.0-epub-v1"),
        ):
            with tempfile.TemporaryDirectory() as directory:
                values = hub_values(Path(directory))
                values["BT_KAVITA_READER_VERSION"] = version
                plan = HubPlan.from_config(
                    HubInstallConfig.from_mapping(values, IDENTITY)
                )

            self.assertEqual(plan.readers["kavita"]["version"], version)
            self.assertEqual(
                plan.readers["kavita"]["contract"], contract
            )

    def test_reader_upstream_must_match_declared_external_container(self):
        with tempfile.TemporaryDirectory() as directory:
            values = hub_values(Path(directory))
            values["BT_KAVITA_READER_CONTAINER"] = "not-kavita"
            with self.assertRaisesRegex(ConfigError, "UPSTREAM.*container"):
                HubInstallConfig.from_mapping(values, IDENTITY)

    def test_compose_has_one_container_and_no_secret_in_labels(self):
        with tempfile.TemporaryDirectory() as directory:
            config = HubInstallConfig.from_mapping(hub_values(Path(directory)), IDENTITY)
            plan = HubPlan.from_config(config)
            document = render_hub_compose(
                config,
                plan,
                "21234567-89ab-4cde-8123-0123456789ab",
            )

        self.assertEqual(set(document["services"]), {"hub"})
        service = document["services"]["hub"]
        self.assertEqual(service["stop_grace_period"], "270s")
        self.assertNotIn("environment", service)
        self.assertEqual(
            service["env_file"],
            [{
                "path": str(Path(config.state_dir) / "hub.env"),
                "required": True,
                "format": "raw",
            }],
        )
        self.assertNotIn("fake-test-secret", json.dumps(document))
        self.assertEqual(
            service["ports"],
            [
                {"target": 8080, "published": 8385, "protocol": "tcp"},
                {"target": 8081, "published": 8386, "protocol": "tcp"},
            ],
        )
        self.assertEqual(set(service["networks"]), {"reader_cwa", "reader_kavita"})
        self.assertNotIn("fake-test-secret", json.dumps(service["labels"]))

    def test_schema_three_state_is_private_atomic_and_round_trips(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            plan = HubPlan.from_config(config)
            state = HubState.new(
                install_id="21234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )
            store = HubStateStore(Path(config.state_dir))
            store.save(state)
            loaded = store.load()

            self.assertEqual(loaded, state)
            self.assertEqual(store.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(Path(config.state_dir).stat().st_mode & 0o777, 0o700)

    def test_hub_state_store_save_refuses_unknown_entry_in_uninitialized_dir(self):
        self.assertEqual(
            HUB_STATE_ALLOWED_FILES,
            frozenset(
                {
                    "deployment.hub.compose.json",
                    "hub.env",
                    "install-attempt.json",
                    "topology-migration.json",
                }
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            plan = HubPlan.from_config(config)
            state = HubState.new(
                install_id="21234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )
            state_dir = Path(config.state_dir)
            state_dir.mkdir(parents=True)
            state_dir.chmod(0o700)
            stray = state_dir / "stray.txt"
            stray.write_text("stray", encoding="utf-8")
            stray.chmod(0o600)

            with self.assertRaisesRegex(ConfigError, "unknown entries"):
                HubStateStore(state_dir).save(state)

            self.assertFalse((state_dir / "state.json").exists())

    def test_hub_state_store_save_refuses_symlinked_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            plan = HubPlan.from_config(config)
            state = HubState.new(
                install_id="21234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )
            real_dir = root / "real-state"
            real_dir.mkdir()
            real_dir.chmod(0o700)
            link_dir = root / "state-link"
            link_dir.symlink_to(real_dir, target_is_directory=True)

            with self.assertRaisesRegex(ConfigError, "symbolic link"):
                HubStateStore(link_dir).save(state)
            self.assertFalse((real_dir / "state.json").exists())

            state_file_link = real_dir / "state.json"
            outside = root / "outside.json"
            outside.write_text("{}", encoding="utf-8")
            state_file_link.symlink_to(outside)
            with self.assertRaisesRegex(ConfigError, "symbolic link"):
                HubStateStore(real_dir).save(state)

    def test_hub_state_store_save_refuses_non_private_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            plan = HubPlan.from_config(config)
            state = HubState.new(
                install_id="21234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )
            state_dir = Path(config.state_dir)
            state_dir.mkdir(parents=True)
            state_dir.chmod(0o755)

            with self.assertRaisesRegex(ConfigError, "mode 0700"):
                HubStateStore(state_dir).save(state)

            self.assertFalse((state_dir / "state.json").exists())
            self.assertEqual(state_dir.stat().st_mode & 0o777, 0o755)

    def test_hub_profile_rejects_the_split_only_authentik_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            values = hub_values(Path(directory))
            values["BT_ENABLE_KAVITA"] = "false"
            values["BT_CWA_AUTH_PROFILE"] = "authentik-forwarded"
            with self.assertRaisesRegex(ConfigError, "unsupported"):
                HubInstallConfig.from_mapping(values, IDENTITY)

    @staticmethod
    def _hub_docker():
        class Docker:
            def __init__(self):
                self.image = None
                self.hub = None
                self.document = None
                self.calls = []

            def require_available(self):
                self.calls.append("available")

            def inspect_container(self, name):
                if name == "calibre-web":
                    return {
                        "State": {"Status": "running"},
                        "Config": {"Image": "reader:4.0.6"},
                        "NetworkSettings": {"Networks": {"cwa_default": {}}},
                    }
                if name == "kavita":
                    return {
                        "State": {"Status": "running"},
                        "Config": {"Image": "reader:0.9.0.2"},
                        "NetworkSettings": {"Networks": {"kavita_default": {}}},
                    }
                return self.hub

            def build_image(self, _repository, image, labels):
                self.calls.append("build")
                self.image = {
                    "Id": "sha256:" + "a" * 64,
                    "Config": {"Labels": labels},
                }

            def inspect_image(self, _name):
                return self.image

            def prepare_hub_data_directory(self, _image, path, readers):
                self.calls.append("data")
                path.chmod(0o700)
                self.calls.append(("data-readers", tuple(readers)))
                self.keys = {reader: path / reader / "reader_session_key" for reader in readers}
                for key in self.keys.values():
                    key.parent.mkdir(mode=0o700, exist_ok=True)

            def inspect_hub_data_credentials(self, _image, _path, readers):
                self.calls.append("inspect-credentials")
                return {reader: self.keys[reader].is_file() for reader in readers}

            def compose_validate(self, document, _project):
                self.calls.append("validate")
                self.document = json.loads(document.read_text(encoding="utf-8"))

            def compose_up(self, _document, _project):
                self.calls.append("up")
                service = self.document["services"]["hub"]
                for reader in ("cwa", "kavita"):
                    (Path(service["volumes"][0]["source"]) / reader).mkdir(exist_ok=True)
                for key in self.keys.values():
                    if not key.exists():
                        key.write_bytes(b"s" * 32)
                        key.chmod(0o600)
                environment = {}
                env_path = Path(service["env_file"][0]["path"])
                for line in env_path.read_text(encoding="utf-8").splitlines():
                    key, value = line.split("=", 1)
                    environment[key] = value
                self.hub = {
                    "Id": "hub-container-id",
                    "Image": self.image["Id"],
                    "State": {"Status": "running", "Health": {"Status": "healthy"}},
                    "Config": {
                        "Labels": service["labels"],
                        "User": "101:102",
                        "Env": [
                            f"{key}={value}"
                            for key, value in environment.items()
                        ],
                    },
                    "HostConfig": {
                        "ReadonlyRootfs": True,
                        "Privileged": False,
                        "CapDrop": ["ALL"],
                        "SecurityOpt": ["no-new-privileges:true"],
                        "Tmpfs": {
                            "/tmp": service["tmpfs"][0].split(":", 1)[1]
                        },
                        "PidsLimit": 384,
                        "Memory": 2 * 1024 * 1024 * 1024,
                        "NanoCpus": 2_500_000_000,
                        "PortBindings": {
                            "8080/tcp": [{"HostPort": "8385"}],
                            "8081/tcp": [{"HostPort": "8386"}],
                        },
                    },
                    "Mounts": [{
                        "Type": "bind",
                        "Source": service["volumes"][0]["source"],
                        "Destination": "/app/data",
                        "RW": True,
                    }],
                    "NetworkSettings": {
                        "Networks": {"cwa_default": {}, "kavita_default": {}}
                    },
                }

            def create_hub_container(self, spec):
                self.document = {"services": {"hub": {
                    "env_file": [{"path": str(spec.env_file)}],
                    "labels": spec.labels,
                    "volumes": [{"source": str(spec.data_dir)}],
                    "tmpfs": ["/tmp:rw,noexec,nosuid,size=128m,uid=101,gid=102,mode=700"],
                }}}
                self.compose_up(None, None)

            def connect_network(self, network, name):
                self.calls.append(("connect", network, name))

            def start_container(self, name):
                self.calls.append(("start", name))

            def wait_healthy(self, names, _timeout):
                self.calls.append(("healthy", tuple(names)))

            def probe_http(self, _container, _url):
                self.calls.append("http")

            def probe_reader_auth(self, _container, reader, _url):
                self.calls.append(("reader-auth", reader))

            def probe_sqlite(self, _container, _path):
                self.calls.append("sqlite")

            def compose_down(self, _document, _project, _timeout_seconds=20):
                self.calls.append("down")
                self.hub = None

            def remove_container(self, _name):
                self.calls.append("down")
                self.hub = None

            def remove_hub_data_credentials(self, _image, _path, readers):
                self.calls.append("remove-credentials")
                for reader in readers:
                    self.keys[reader].unlink()

            def verify_hub_data_directory(self, _image, _path, readers):
                self.calls.append("verify-data")
                if not all(self.keys[reader].is_file() for reader in readers):
                    raise InstallError("missing test session key")

        return Docker()

    def test_hub_pending_publication_preserves_runtime_until_verified_retry(self):
        profiles = ("compose-existing", "unraid")
        for profile, phase in product(profiles, ("replace", "fsync", "readback")):
            with self.subTest(profile=profile, phase=phase), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                values = {**hub_values(root), "BT_INSTALL_PROFILE": profile}
                config = HubInstallConfig.from_mapping(values, IDENTITY)
                plan = HubPlan.from_config(config)
                docker = self._hub_docker()
                installer = HubInstaller(docker)
                store = HubStateStore(Path(config.state_dir))
                attempt = InstallAttemptStore(store.state_dir)
                with interrupt_publication(store, phase), self.assertRaisesRegex(
                    InstallError, "doctor"
                ):
                    installer.install(config, plan, root)
                state = store.load()
                self.assertEqual(attempt.load()["status"], "starting")
                self.assertEqual(attempt.load()["install_id"], state.install_id)
                self.assertEqual(docker.hub["Id"], state.resources["hub"]["id"])
                self.assertNotIn("down", docker.calls)
                self.assertNotIn("remove-credentials", docker.calls)
                report = HubDoctor(docker).run(config, plan)
                self.assertTrue(report.ok, report.checks)
                self.assertTrue(attempt.path.exists())
                docker.calls.clear()
                state.resources["hub"]["id"] = ""
                store.save(state)
                self.assertFalse(HubDoctor(docker).run(config, plan).ok)
                state.resources["hub"]["id"] = docker.hub["Id"]
                store.save(state)
                docker.hub["Id"] = "foreign-container"
                with self.assertRaises(InstallError):
                    installer.install(config, plan, root)
                with self.assertRaisesRegex(InstallError, "identity"):
                    HubUninstaller(docker).uninstall(config, plan)
                self.assertTrue(attempt.path.exists())
                docker.hub["Id"] = state.resources["hub"]["id"]
                self.assertEqual(installer.install(config, plan, root), state)
                self.assertFalse(attempt.path.exists())
                for key in docker.keys.values():
                    self.assertEqual(key.read_bytes(), b"s" * 32)
                self.assertFalse({"build", "up", "down", "data", "remove-credentials"}
                                 .intersection(docker.calls))

    def test_compose_install_builds_one_hub_and_commits_verified_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            docker = self._hub_docker()
            state = HubInstaller(docker).install(
                config,
                HubPlan.from_config(config),
                root,
            )

            self.assertEqual(state.schema_version, 3)
            self.assertEqual(state.status, "installed")
            self.assertEqual(state.resources["hub"]["id"], "hub-container-id")
            self.assertEqual(HubStateStore(Path(config.state_dir)).load(), state)
            compose_path = Path(config.state_dir) / "deployment.hub.compose.json"
            environment_path = Path(config.state_dir) / "hub.env"
            self.assertEqual(compose_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(environment_path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(
                "fake-test-secret",
                compose_path.read_text(encoding="utf-8"),
            )
            self.assertIn(
                "fake-test-secret",
                environment_path.read_text(encoding="utf-8"),
            )
            self.assertEqual(
                docker.calls[:6],
                [
                    "available",
                    "build",
                    "data",
                    ("data-readers", ("cwa", "kavita")),
                    "inspect-credentials",
                    "validate",
                ],
            )
            self.assertEqual(docker.calls.count("http"), 4)
            self.assertEqual(
                [call for call in docker.calls if isinstance(call, tuple) and call[0] == "reader-auth"],
                [("reader-auth", "cwa"), ("reader-auth", "kavita")],
            )
            self.assertEqual(docker.calls.count("sqlite"), 2)

            hub_tmpfs = docker.hub["HostConfig"]["Tmpfs"]
            hub_tmpfs["/tmp"] = "rw,noexec,nosuid,size=128m,uid=101,gid=102,mode=700"
            self.assertEqual(
                HubInstaller(docker)._verify_hub(
                    config,
                    state.install_id,
                    require_healthy=True,
                    expected_image_id=docker.image["Id"],
                )["Id"],
                "hub-container-id",
            )
            for tmpfs in (
                "rw,noexec,nosuid,size=64m,uid=101,gid=102,mode=700",
                "rw,noexec,nosuid,size=256m,uid=101,gid=102,mode=700",
                "rw,noexec,nosuid,uid=101,gid=102,mode=700",
                "rw,noexec,nosuid,size=128m,uid=101,gid=102,mode=700,exec",
            ):
                with self.subTest(tmpfs=tmpfs):
                    hub_tmpfs["/tmp"] = tmpfs
                    with self.assertRaisesRegex(
                        InstallError, "hub container sandbox does not match"
                    ):
                        HubInstaller(docker)._verify_hub(
                            config,
                            state.install_id,
                            require_healthy=True,
                            expected_image_id=docker.image["Id"],
                        )

            hub_tmpfs["/tmp"] = "rw,noexec,nosuid,size=128m,uid=101,gid=102,mode=700"
            docker.hub["State"] = {
                "Status": "exited",
                "Health": {"Status": "unhealthy"},
            }
            removed = HubUninstaller(docker).uninstall(
                config, HubPlan.from_config(config)
            )
            self.assertEqual(removed.status, "uninstalled")
            self.assertIsNone(docker.hub)
            self.assertIn("remove-credentials", docker.calls)

    def test_failed_hub_cleanup_is_recorded_and_reported(self):
        class Docker:
            def __init__(self, plan, failure):
                self.plan = plan
                self.image = None
                self.failure = failure
                self.data_path = None

            def require_available(self):
                pass

            def inspect_container(self, name):
                for reader, evidence in self.plan.readers.items():
                    if name == evidence["container"]:
                        return {
                            "State": {"Status": "running"},
                            "Config": {"Image": f"reader:{evidence['version']}"},
                            "NetworkSettings": {
                                "Networks": {evidence["network"]: {}}
                            },
                        }
                return None

            def build_image(self, _repository, _image, labels):
                self.image = {
                    "Id": "sha256:" + "a" * 64,
                    "Config": {"Labels": labels},
                }

            def inspect_image(self, _name):
                return self.image

            def prepare_hub_data_directory(self, _image, path, readers):
                path.mkdir(parents=True, exist_ok=True)
                self.data_path = path
                for reader in readers:
                    (path / reader).mkdir(exist_ok=True)

            def inspect_hub_data_credentials(self, _image, _path, readers):
                return {reader: (self.data_path / reader / "reader_session_key").exists() for reader in readers}

            def compose_validate(self, _document, _project):
                pass

            def compose_up(self, _document, _project):
                for reader in self.plan.readers:
                    key = self.data_path / reader / "reader_session_key"
                    key.write_bytes(b"x" * 32)
                    key.chmod(0o600)
                raise RuntimeError("synthetic start failure")

            def compose_down(self, _document, _project, _timeout_seconds=20):
                if self.failure == "compose":
                    raise RuntimeError("synthetic cleanup failure")

            def remove_hub_data_credentials(self, _image, _path, _readers):
                raise RuntimeError("synthetic cleanup failure")

        for failure in ("compose", "reader session credential"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
                plan = HubPlan.from_config(config)

                with self.assertRaisesRegex(
                    InstallError, f"cleanup failed: {failure}: synthetic cleanup failure"
                ):
                    HubInstaller(Docker(plan, failure)).install(config, plan, root)

                attempt = InstallAttemptStore(Path(config.state_dir)).load()
                self.assertEqual(attempt["status"], "cleanup-failed")
                self.assertEqual(attempt["cleanup_errors"], [f"{failure}: synthetic cleanup failure"])
                for reader in plan.readers:
                    self.assertTrue((Path(config.data_dir) / reader / "reader_session_key").exists())

    def test_cleaned_hub_attempt_allows_exact_retry_with_retained_data(self):
        class Docker:
            def __init__(self, plan):
                self.plan = plan
                self.image = None
                self.fail_once = True
                self.hub = None

            def require_available(self):
                pass

            def inspect_container(self, name):
                for reader, evidence in self.plan.readers.items():
                    if name == evidence["container"]:
                        return {
                            "State": {"Status": "running"},
                            "Config": {"Image": f"reader:{evidence['version']}"},
                            "NetworkSettings": {
                                "Networks": {evidence["network"]: {}}
                            },
                        }
                return self.hub

            def build_image(self, _repository, _image, labels):
                self.image = {
                    "Id": "sha256:" + "a" * 64,
                    "Config": {"Labels": labels},
                }

            def inspect_image(self, _name):
                return self.image

            def prepare_hub_data_directory(self, _image, path, readers):
                path.mkdir(parents=True, exist_ok=True)
                for reader in readers:
                    child = path / reader
                    child.mkdir(exist_ok=True)
                    (child / "translations.db").touch()

            def inspect_hub_data_credentials(self, _image, _path, readers):
                return {
                    reader: (Path(config.data_dir) / reader / "reader_session_key").exists()
                    for reader in readers
                }

            def compose_validate(self, _document, _project):
                pass

            def compose_up(self, _document, _project):
                self.hub = {"Id": "hub-container-id"}
                for reader in self.plan.readers:
                    key = Path(config.data_dir) / reader / "reader_session_key"
                    key.write_bytes(b"x" * 32)
                    key.chmod(0o600)

            def compose_down(self, _document, _project, _timeout_seconds=20):
                self.hub = None

            def remove_data_credential(self, _image, path, filename):
                (path / filename).unlink()

            def remove_hub_data_credentials(self, _image, path, readers):
                for reader in readers:
                    (path / reader / "reader_session_key").unlink()

            def wait_healthy(self, _names, _timeout):
                if self.fail_once:
                    self.fail_once = False
                    raise RuntimeError("synthetic health failure")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            plan = HubPlan.from_config(config)
            docker = Docker(plan)
            installer = HubInstaller(docker)
            verified = {
                "Id": "hub-container-id",
                "State": {"Status": "running", "Health": {"Status": "healthy"}},
            }

            with (
                mock.patch.object(installer, "_probe"),
                mock.patch.object(installer, "_verify_hub", return_value=verified),
            ):
                attempt_store = InstallAttemptStore(Path(config.state_dir))
                with mock.patch.object(docker, "build_image", side_effect=InstallError("pre-runtime build failed")):
                    with self.assertRaisesRegex(InstallError, "pre-runtime build failed"):
                        installer.install(config, plan, root)
                self.assertFalse(attempt_store.path.exists())
                with self.assertRaisesRegex(RuntimeError, "synthetic health failure"):
                    installer.install(config, plan, root)
                attempt = attempt_store.load()
                self.assertEqual(attempt["status"], "cleaned")
                for reader in plan.readers:
                    self.assertFalse(
                        (Path(config.data_dir) / reader / "reader_session_key").exists()
                    )
                    self.assertTrue(
                        (Path(config.data_dir) / reader / "translations.db").exists()
                    )
                with mock.patch.object(docker, "build_image", side_effect=InstallError("retry build failed")):
                    with self.assertRaisesRegex(InstallError, "retry build failed"):
                        installer.install(config, plan, root)
                self.assertEqual(attempt_store.load(), attempt)
                with mock.patch.object(docker, "build_image") as build:
                    changed = replace(plan, config_fingerprint="0" * 64)
                    with self.assertRaisesRegex(InstallError, "not exact completed cleanup evidence"):
                        installer.install(config, changed, root)
                    build.assert_not_called()
                self.assertEqual(attempt_store.load(), attempt)
                state = installer.install(config, plan, root)

                # Reinstall must archive the exact completed prior state,
                # preserving both databases rather than touching an empty file.
                for reader in plan.readers:
                    database = Path(config.data_dir) / reader / "translations.db"
                    with closing(sqlite3.connect(database)) as db:
                        db.execute("CREATE TABLE translations_v2 (text TEXT)")
                        db.execute("INSERT INTO translations_v2 VALUES (?)", (reader,))
                        db.commit()
                with mock.patch.object(HubInstaller, "_verify_hub", return_value=verified):
                    removed = HubUninstaller(docker).uninstall(config, plan)
                replacement = installer.install(config, plan, root)
                archive = Path(config.state_dir) / "history" / f"{removed.install_id}-uninstalled.json"
                self.assertEqual(json.loads(archive.read_text()), removed.to_dict())
                self.assertNotEqual(replacement.install_id, state.install_id)
                for reader in plan.readers:
                    database = Path(config.data_dir) / reader / "translations.db"
                    with closing(sqlite3.connect(database)) as db:
                        self.assertEqual(db.execute("SELECT text FROM translations_v2").fetchall(), [(reader,)])

            self.assertEqual(state.status, "installed")
            self.assertFalse(InstallAttemptStore(Path(config.state_dir)).path.exists())

    def test_unraid_hub_network_attachment_failure_can_retry_exact_install(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping({**hub_values(root), "BT_INSTALL_PROFILE": "unraid"}, IDENTITY)
            plan = HubPlan.from_config(config)
            docker = mock.Mock()
            container = None
            fail_once = True

            def create(spec):
                nonlocal container
                self.assertEqual(spec.name, config.install_name)
                self.assertEqual(spec.primary_network, "cwa_default")
                container = {"Id": "hub-id"}

            def connect(network, name):
                nonlocal fail_once
                self.assertEqual((network, name), ("kavita_default", config.install_name))
                if fail_once:
                    fail_once = False
                    raise InstallError("synthetic second network attachment failure")

            def remove(_name):
                nonlocal container
                container = None

            def prepare(_image, path, readers):
                for reader in readers:
                    (path / reader).mkdir(parents=True, exist_ok=True)

            docker.inspect_container.side_effect = lambda _name: container
            docker.create_hub_container.side_effect = create
            docker.connect_network.side_effect = connect
            docker.remove_container.side_effect = remove
            docker.prepare_hub_data_directory.side_effect = prepare
            docker.inspect_hub_data_credentials.side_effect = lambda _image, _path, readers: {reader: False for reader in readers}
            installer = HubInstaller(docker)
            with (mock.patch.object(installer, "_verify_readers"),
                  mock.patch.object(installer, "_verify_image", return_value="sha256:" + "a" * 64),
                  mock.patch.object(installer, "_probe"),
                  mock.patch.object(installer, "_verify_hub", side_effect=lambda *args, **kwargs: container)):
                with self.assertRaisesRegex(InstallError, "second network attachment failure"):
                    installer.install(config, plan, root)
                attempt = InstallAttemptStore(Path(config.state_dir)).load()
                self.assertEqual(attempt["status"], "cleaned")
                self.assertIsNone(container)
                docker.start_container.assert_not_called()
                docker.remove_container.assert_called_once_with(config.install_name)
                # Cleanup stops gracefully (nested hub budget) before removal.
                docker.stop_container.assert_called_once_with(config.install_name, 270)
                installed = installer.install(config, plan, root)
            self.assertEqual(installed.status, "installed")
            self.assertEqual(docker.create_hub_container.call_count, 2)
            self.assertEqual(docker.connect_network.call_count, 2)
            docker.start_container.assert_called_once_with(config.install_name)
            self.assertFalse(InstallAttemptStore(Path(config.state_dir)).path.exists())

    def test_hub_cleanup_preserves_preexisting_reader_session_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            config = HubInstallConfig.from_mapping(
                hub_values(Path(directory)), IDENTITY
            )
            original = b"p" * 32
            for reader in config.runtime.readers:
                child = Path(config.data_dir) / reader.name
                child.mkdir(parents=True)
                key = child / "reader_session_key"
                key.write_bytes(original)
                key.chmod(0o600)
            docker = mock.Mock()
            docker.inspect_hub_data_credentials.return_value = {
                reader.name: True for reader in config.runtime.readers
            }

            HubInstaller(docker)._remove_new_session_keys(
                config, {reader.name: True for reader in config.runtime.readers}
            )

            docker.remove_data_credential.assert_not_called()
            for reader in config.runtime.readers:
                self.assertEqual(
                    (Path(config.data_dir) / reader.name / "reader_session_key").read_bytes(),
                    original,
                )

    def test_hub_key_cleanup_never_requires_host_tree_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            config = HubInstallConfig.from_mapping(
                hub_values(Path(directory)), IDENTITY
            )
            readers = tuple(reader.name for reader in config.runtime.readers)
            docker = mock.Mock()
            docker.inspect_hub_data_credentials.side_effect = [
                {reader: True for reader in readers},
                {reader: False for reader in readers},
            ]
            installer = HubInstaller(docker)

            with mock.patch(
                "pathlib.Path.lstat",
                side_effect=PermissionError("synthetic host EACCES"),
            ):
                installer._remove_new_session_keys(
                    config, {reader: False for reader in readers}
                )

            docker.remove_hub_data_credentials.assert_called_once_with(
                config.image, Path(config.data_dir), readers
            )

    def test_hub_install_journal_accepts_exact_topology_migration_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            plan = HubPlan.from_config(config)
            state_dir = Path(config.state_dir)
            state_dir.mkdir(parents=True)
            state_dir.chmod(0o700)
            _write_private_json(
                state_dir / "topology-migration.json",
                {"schema_version": 1, "status": "copying"},
            )
            docker = mock.Mock()
            readers_by_container = {
                evidence["container"]: evidence
                for evidence in plan.readers.values()
            }
            docker.inspect_container.side_effect = lambda name: (
                {
                    "State": {"Status": "running"},
                    "Config": {
                        "Image": f"reader:{readers_by_container[name]['version']}"
                    },
                    "NetworkSettings": {
                        "Networks": {readers_by_container[name]["network"]: {}}
                    },
                }
                if name in readers_by_container
                else None
            )
            docker.build_image.side_effect = RuntimeError("journal accepted")
            docker.inspect_hub_data_credentials.return_value = {
                reader.name: False for reader in config.runtime.readers
            }

            with self.assertRaisesRegex(RuntimeError, "journal accepted"):
                HubInstaller(docker).install(
                    config, plan, root, allow_existing_data=True
                )

            attempt_store = InstallAttemptStore(
                state_dir,
                additional_allowed_files=frozenset(
                    {
                        "deployment.hub.compose.json",
                        "hub.env",
                        "topology-migration.json",
                    }
                ),
            )
            # Pre-runtime failure must leave the topology recovery evidence
            # intact, without inventing an independent cleaned install.
            self.assertFalse(attempt_store.path.exists())
            self.assertEqual(json.loads((state_dir / "topology-migration.json").read_text()),
                             {"schema_version": 1, "status": "copying"})

    def test_hub_dependency_probe_fails_when_one_reader_auth_boundary_is_down(self):
        class Docker:
            def __init__(self):
                self.calls = []

            def probe_http(self, _container, url):
                self.calls.append(("http", url))

            def probe_reader_auth(self, _container, reader, url):
                self.calls.append(("auth", reader, url))
                if reader == "kavita":
                    raise InstallError("kavita auth unavailable")

            def probe_sqlite(self, _container, path):
                self.calls.append(("sqlite", path))

        with tempfile.TemporaryDirectory() as directory:
            config = HubInstallConfig.from_mapping(
                hub_values(Path(directory)), IDENTITY
            )
            docker = Docker()

            with self.assertRaisesRegex(InstallError, "kavita auth unavailable"):
                HubInstaller(docker)._probe(config)

            self.assertIn(
                ("http", "http://calibre-web:8083/"), docker.calls
            )
            self.assertIn(
                ("auth", "kavita", "http://kavita:5000/api/Account"),
                docker.calls,
            )

    def test_hub_doctor_probes_an_admin_abi_runtime_through_bt_admin(self):
        """A Python-free runtime (after an engine switch) is never sent python -c."""
        from btctl_docker import ADMIN_COMMAND, DockerCLI

        image_id = "sha256:" + "b" * 64
        with tempfile.TemporaryDirectory() as directory:
            config = HubInstallConfig.from_mapping(
                hub_values(Path(directory)), IDENTITY
            )
            plan = HubPlan.from_config(config)
            state = HubState.new(
                install_id="21234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )
            state.resources["hub"]["image_id"] = image_id
            state_dir = Path(config.state_dir)
            state_dir.mkdir(parents=True)
            state_dir.chmod(0o700)
            _write_private_environment(state_dir / "hub.env", dict(config.environment))
            _write_private_json(
                state_dir / "deployment.hub.compose.json",
                render_hub_compose(config, plan, state.install_id),
            )
            calls = []

            def docker_run(arguments, **_kwargs):
                calls.append(arguments)
                if arguments[1:3] == ["image", "inspect"]:
                    # Only the recorded ID resolves; the configured tag does
                    # not, so inspecting the tag instead cannot pass.
                    if arguments[3] != image_id:
                        return mock.Mock(
                            returncode=1, stdout="",
                            stderr=f"Error: No such image: {arguments[3]}",
                        )
                    payload = {"Id": image_id, "Config": {"Labels": {
                        "io.book-translator.engine": "rust",
                        "io.book-translator.admin-abi": "1",
                    }}}
                elif arguments[1:3] == ["container", "inspect"]:
                    payload = {"Id": "c" * 64, "Image": image_id}
                else:
                    return mock.Mock(returncode=0, stdout="", stderr="")
                return mock.Mock(returncode=0, stdout=json.dumps([payload]), stderr="")

            docker = DockerCLI()

            def verify_hub(_self, config, *_args, **_kwargs):
                docker.inspect_container(config.install_name)

            with (
                mock.patch.object(HubStateStore, "load", return_value=state),
                mock.patch.object(HubInstaller, "_verify_readers"),
                mock.patch.object(HubInstaller, "_verify_hub", verify_hub),
                mock.patch("subprocess.run", side_effect=docker_run),
            ):
                report = HubDoctor(docker).run(config, plan, deep=True)

            self.assertTrue(report.ok, report.to_dict())
            self.assertEqual(report.checks[-1]["name"], "providers")
            first_run = list(calls)

            tampered = copy.deepcopy(state)
            tampered.resources["hub"]["image_id"] = "--privileged"
            before = len(calls)
            with (
                mock.patch.object(HubStateStore, "load", return_value=tampered),
                mock.patch.object(HubInstaller, "_verify_readers"),
                mock.patch.object(HubInstaller, "_verify_hub", verify_hub),
                mock.patch("subprocess.run", side_effect=docker_run),
            ):
                refused = HubDoctor(DockerCLI()).run(config, plan)
            failed = {item["name"]: item["detail"] for item in refused.checks if item["status"] == "failed"}
            self.assertEqual(failed.get("runtime"), "hub state image identity is invalid")
            self.assertEqual(failed.get("data-isolation"), "hub state image identity is invalid")
            self.assertFalse(any("--privileged" in call for call in calls[before:]))
            probes = [call for call in first_run if call[1] in {"exec", "run"}]
            self.assertTrue(any("probe-hub-providers" in call for call in probes))
            for call in probes:
                self.assertNotIn("python", call)
            self.assertTrue(all(ADMIN_COMMAND in call for call in probes))
            verify = [call for call in probes if "verify-hub-data" in call]
            self.assertEqual(len(verify), 1)
            self.assertIn(image_id, verify[0])

    def test_hub_doctor_deep_probes_only_after_structural_success(self):
        class Docker:
            def __init__(self):
                self.calls = []

            def require_available(self):
                self.calls.append(("available",))

            def inspect_image(self, name):
                self.calls.append(("inspect_image", name))
                return None

            def probe_hub_providers(self, container):
                self.calls.append(("probe_hub_providers", container))

            def verify_hub_data_directory(self, _image, _path, _readers):
                self.calls.append(("verify_hub_data_directory",))

        with tempfile.TemporaryDirectory() as directory:
            config = HubInstallConfig.from_mapping(
                hub_values(Path(directory)), IDENTITY
            )
            plan = HubPlan.from_config(config)
            state = HubState.new(
                install_id="21234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )
            state_dir = Path(config.state_dir)
            state_dir.mkdir(parents=True)
            state_dir.chmod(0o700)
            _write_private_environment(
                state_dir / "hub.env",
                {
                    key: value
                    for key, value in config.environment.items()
                },
            )
            _write_private_json(
                state_dir / "deployment.hub.compose.json",
                render_hub_compose(config, plan, state.install_id),
            )
            docker = Docker()
            doctor = HubDoctor(docker)
            with (
                mock.patch.object(HubStateStore, "load", return_value=state),
                mock.patch.object(HubInstaller, "_verify_readers"),
                mock.patch.object(HubInstaller, "_verify_hub"),
                mock.patch.object(HubInstaller, "_probe"),
                mock.patch.object(docker, "verify_hub_data_directory"),
            ):
                ordinary = doctor.run(config, plan)
                deep = doctor.run(config, plan, deep=True)

            self.assertTrue(ordinary.ok, ordinary.to_dict())
            self.assertTrue(deep.ok, deep.to_dict())
            self.assertEqual(
                [call for call in docker.calls if call[0] == "probe_hub_providers"],
                [("probe_hub_providers", config.install_name)],
            )

            with (
                mock.patch.object(HubStateStore, "load", return_value=state),
                mock.patch.object(HubInstaller, "_verify_readers"),
                mock.patch.object(HubInstaller, "_verify_hub"),
                mock.patch.object(HubInstaller, "_probe"),
                mock.patch.object(
                    docker,
                    "verify_hub_data_directory",
                    side_effect=InstallError("structural drift"),
                ),
            ):
                failed = doctor.run(config, plan, deep=True)

            self.assertFalse(failed.ok)
            self.assertEqual(
                [call for call in docker.calls if call[0] == "probe_hub_providers"],
                [("probe_hub_providers", config.install_name)],
            )

    def test_hub_doctor_fails_closed_when_lock_held_and_succeeds_when_released(self):
        class Docker:
            def require_available(self):
                pass

            def inspect_image(self, _name):
                return None

            def verify_hub_data_directory(self, _image, _path, _readers):
                pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            plan = HubPlan.from_config(config)
            state = HubState.new(
                install_id="21234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )
            state_dir = Path(config.state_dir)
            state_dir.mkdir(parents=True)
            state_dir.chmod(0o700)
            _write_private_environment(
                state_dir / "hub.env", dict(config.environment)
            )
            _write_private_json(
                state_dir / "deployment.hub.compose.json",
                render_hub_compose(config, plan, state.install_id),
            )
            doctor = HubDoctor(Docker())
            with (
                mock.patch.object(HubStateStore, "load", return_value=state),
                mock.patch.object(HubInstaller, "_verify_readers"),
                mock.patch.object(HubInstaller, "_verify_hub"),
                mock.patch.object(HubInstaller, "_probe"),
            ):
                with OperationLock(state_dir):
                    with self.assertRaisesRegex(ConfigError, "already in progress"):
                        doctor.run(config, plan)
                report = doctor.run(config, plan)

            self.assertTrue(report.ok, report.to_dict())

    def test_hub_doctor_operation_locked_flag_skips_lock_acquisition(self):
        class Docker:
            def require_available(self):
                pass

            def inspect_image(self, _name):
                return None

            def verify_hub_data_directory(self, _image, _path, _readers):
                pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            plan = HubPlan.from_config(config)
            state = HubState.new(
                install_id="21234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )
            state_dir = Path(config.state_dir)
            state_dir.mkdir(parents=True)
            state_dir.chmod(0o700)
            _write_private_environment(
                state_dir / "hub.env", dict(config.environment)
            )
            _write_private_json(
                state_dir / "deployment.hub.compose.json",
                render_hub_compose(config, plan, state.install_id),
            )
            with (
                mock.patch.object(HubStateStore, "load", return_value=state),
                mock.patch.object(HubInstaller, "_verify_readers"),
                mock.patch.object(HubInstaller, "_verify_hub"),
                mock.patch.object(HubInstaller, "_probe"),
            ):
                with OperationLock(state_dir):
                    report = HubDoctor(Docker()).run(
                        config, plan, _operation_locked=True
                    )

            self.assertTrue(report.ok, report.to_dict())

    def test_source_lock_rejects_profile_change_during_lock_acquisition(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root / "hub"), IDENTITY)
            docker = TopologyDocker()
            source = split_source(root, "cwa", docker)
            state = StateStore(source).load()
            changed = replace(state, install_profile="unraid" if state.install_profile == "compose-existing" else "compose-existing")
            migration = HubTopologyMigration(docker)
            with mock.patch.object(StateStore, "load", side_effect=[state, changed]), \
                    mock.patch("btctl_hub._TopologyLocks"), \
                    self.assertRaisesRegex(InstallError, "profiles changed during locking"):
                with migration._source_locks(config, [source]):
                    self.fail("migration must not proceed after a profile change")

    def test_topology_rollback_contends_with_each_mixed_profile_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root / "hub"), IDENTITY)
            plan = HubPlan.from_config(config)
            docker = TopologyDocker()
            compose_source = split_source(root, "cwa", docker)
            unraid_source = split_source(root, "kavita", docker)
            store = StateStore(unraid_source)
            store.save(replace(store.load(), install_profile="unraid"))
            native_lock = root / "native-lock"
            native_lock.mkdir()
            journal = {"status": "committed", "sources": {
                "cwa": {"state_dir": str(compose_source)},
                "kavita": {"state_dir": str(unraid_source)},
            }}
            migration = HubTopologyMigration(docker)
            with mock.patch("btctl_core.unraid_lock_directory", return_value=native_lock), \
                    mock.patch.object(migration, "_load_journal", return_value=journal), \
                    mock.patch("btctl_hub.HubUninstaller.uninstall") as uninstall:
                for source, native in ((compose_source, False), (unraid_source, True)):
                    with self.subTest(source=source), mock.patch.dict(os.environ, {
                        "BTCTL_LOCK_DIRECTORY": str(native_lock) if native else "",
                    }):
                        with OperationLock(source), self.assertRaisesRegex(ConfigError, "already in progress"):
                            migration.rollback(config, plan)
                uninstall.assert_not_called()

    def test_topology_migration_rejects_overlapping_source_before_stopping(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            plan = HubPlan.from_config(config)
            docker = TopologyDocker()
            migration = HubTopologyMigration(docker)
            overlapping_data = Path(config.data_dir)
            overlapping_data.mkdir(parents=True)
            with closing(sqlite3.connect(overlapping_data / "translations.db")):
                pass
            sources = {
                "cwa": {
                    "reader": "cwa",
                    "state_dir": str(root / "split-cwa-state"),
                    "install_id": "31234567-89ab-4cde-8123-0123456789ab",
                    "api_name": "cwa-api",
                    "api_id": "cwa-api-id",
                    "proxy_name": "cwa-proxy",
                    "proxy_id": "cwa-proxy-id",
                    "data_dir": config.data_dir,
                },
                "kavita": {
                    "reader": "kavita",
                    "state_dir": str(root / "split-kavita-state"),
                    "install_id": "41234567-89ab-4cde-8123-0123456789ab",
                    "api_name": "kavita-api",
                    "api_id": "kavita-api-id",
                    "proxy_name": "kavita-proxy",
                    "proxy_id": "kavita-proxy-id",
                    "data_dir": str(root / "split-kavita-data"),
                },
            }
            statuses = {
                reader: {"api": "running", "proxy": "running"}
                for reader in sources
            }

            source_paths = [split_source(root, reader, docker) for reader in sources]
            with mock.patch.object(migration, "_sources", return_value=sources), \
                    mock.patch.object(
                        migration, "_verify_source_containers", return_value=statuses
                    ), self.assertRaisesRegex(InstallError, "overlap"):
                migration.migrate(
                    config,
                    plan,
                    root,
                    source_paths,
                )

            self.assertFalse([call for call in docker.calls if call[0] == "stop"])
            self.assertFalse(migration._journal_path(config).exists())

    def test_topology_migration_requires_rust_source_to_return_to_python_first(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            docker = TopologyDocker()
            source_paths = [split_source(root, reader, docker) for reader in ("cwa", "kavita")]
            store = StateStore(source_paths[0])
            state = store.load()
            store.save(replace(state, image=state.image + "-rust"))
            with self.assertRaisesRegex(InstallError, "run rollback-engine first"):
                HubTopologyMigration(docker)._sources(config, source_paths)
            self.assertFalse([call for call in docker.calls if call[0] == "stop"])

    def test_v3_topology_migration_accepts_fresh_v3_rust_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), V3_IDENTITY)
            docker = TopologyDocker()
            source_paths = [
                split_source(root, reader, docker, identity=V3_IDENTITY)
                for reader in ("cwa", "kavita")
            ]
            for path in source_paths:
                self.assertTrue(StateStore(path).load().image.endswith("-rust"))

            sources = HubTopologyMigration(docker)._sources(config, source_paths)

            self.assertEqual(set(sources), {"cwa", "kavita"})
            self.assertFalse([call for call in docker.calls if call[0] == "stop"])

    def test_v3_topology_migration_refuses_a_rust_source_with_a_foreign_image_tag(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), V3_IDENTITY)
            docker = TopologyDocker()
            source_paths = [
                split_source(root, reader, docker, identity=V3_IDENTITY)
                for reader in ("cwa", "kavita")
            ]
            store = StateStore(source_paths[0])
            state = store.load()
            store.save(replace(state, image="local/other-translate:3.0.0-rust"))
            with self.assertRaisesRegex(InstallError, "run rollback-engine first"):
                HubTopologyMigration(docker)._sources(config, source_paths)

    def test_v3_topology_migration_refuses_rust_source_with_an_engine_journal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), V3_IDENTITY)
            docker = TopologyDocker()
            source_paths = [
                split_source(root, reader, docker, identity=V3_IDENTITY)
                for reader in ("cwa", "kavita")
            ]
            # An unreadable journal could be the source's switch record: fail closed.
            journal = Path(config.backup_dir) / "engine-switch" / "cwa-translate-test" / "journal.json"
            journal.parent.mkdir(parents=True)
            journal.write_text("{", encoding="utf-8")
            journal.chmod(0o600)

            with self.assertRaisesRegex(InstallError, "run rollback-engine first"):
                HubTopologyMigration(docker)._sources(config, source_paths)
            self.assertFalse([call for call in docker.calls if call[0] == "stop"])

    def test_topology_migration_rejects_unrelated_target_data_before_stopping(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root / "hub"), IDENTITY)
            plan = HubPlan.from_config(config)
            docker = TopologyDocker()
            cwa_state = split_source(root, "cwa", docker)
            kavita_state = split_source(root, "kavita", docker)
            target = Path(config.data_dir)
            target.mkdir(parents=True)
            (target / "unrelated.txt").write_text("do not mutate", encoding="utf-8")

            with self.assertRaisesRegex(InstallError, "empty|unexpected"):
                HubTopologyMigration(docker).migrate(
                    config, plan, root, [cwa_state, kavita_state]
                )

            self.assertFalse([call for call in docker.calls if call[0] == "stop"])
            self.assertEqual((target / "unrelated.txt").read_text(), "do not mutate")

    def test_topology_migration_requires_root_before_private_source_access(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root / "hub"), IDENTITY)
            plan = HubPlan.from_config(config)
            docker = TopologyDocker()
            cwa_state = split_source(root, "cwa", docker)
            kavita_state = split_source(root, "kavita", docker)

            with mock.patch(
                "btctl_hub._effective_uid", return_value=1000
            ), self.assertRaisesRegex(InstallError, "must run as root"):
                HubTopologyMigration(docker).migrate(
                    config, plan, root, [cwa_state, kavita_state]
                )

            self.assertFalse([call for call in docker.calls if call[0] == "stop"])
            self.assertFalse(Path(config.state_dir).exists())
            self.assertFalse(Path(config.data_dir).exists())

    def test_topology_migration_recovers_published_and_complete_partial_copies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root / "hub"), IDENTITY)
            plan = HubPlan.from_config(config)
            docker = TopologyDocker()
            cwa_state = split_source(root, "cwa", docker)
            kavita_state = split_source(root, "kavita", docker)
            migration = HubTopologyMigration(docker)
            sources = migration._sources(config, [cwa_state, kavita_state])
            statuses = migration._verify_source_containers(sources)
            Path(config.state_dir).mkdir(parents=True)
            migration._save_journal(
                config,
                {
                    "status": "copying",
                    "migration_id": "61234567-89ab-4cde-8123-0123456789ab",
                    "hub_fingerprint": plan.config_fingerprint,
                    "sources": sources,
                    "initial_statuses": statuses,
                    "copied": {},
                },
            )
            target_root = Path(config.data_dir)
            target_root.mkdir(parents=True)
            shutil.copytree(Path(str(sources["cwa"]["data_dir"])), target_root / "cwa")
            shutil.copytree(
                Path(str(sources["kavita"]["data_dir"])),
                target_root / ".kavita.migration.partial",
            )
            for source in sources.values():
                for role in ("api", "proxy"):
                    docker.containers[str(source[f"{role}_name"])]["State"][
                        "Status"
                    ] = "exited"
            installed = HubState.new(
                install_id="71234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )

            def commit_hub(*_args, **_kwargs):
                HubStateStore(Path(config.state_dir)).save(installed)
                return installed

            with mock.patch(
                "btctl_hub.HubInstaller.install", side_effect=commit_hub
            ):
                result = migration.migrate(
                    config, plan, root, [kavita_state, cwa_state]
                )

            self.assertEqual(result, installed)
            journal = migration._load_journal(config)
            self.assertEqual(set(journal["copied"]), {"cwa", "kavita"})
            self.assertFalse((target_root / ".kavita.migration.partial").exists())
            self.assertTrue((target_root / "kavita" / "kavita.marker").is_file())
            self.assertEqual(
                (target_root / "cwa" / "reader_session_key").stat().st_mode
                & 0o777,
                0o600,
            )

    def test_topology_migration_failure_restores_only_initially_running_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root / "hub"), IDENTITY)
            plan = HubPlan.from_config(config)
            docker = TopologyDocker()
            cwa_state = split_source(root, "cwa", docker)
            kavita_state = split_source(root, "kavita", docker, api_status="exited")
            migration = HubTopologyMigration(docker)

            with mock.patch(
                "btctl_hub.HubInstaller.install",
                side_effect=InstallError("synthetic hub failure"),
            ), self.assertRaisesRegex(InstallError, "synthetic hub failure"):
                migration.migrate(
                    config, plan, root, [cwa_state, kavita_state]
                )

            journal = migration._load_journal(config)
            self.assertEqual(journal["status"], "failed")
            self.assertEqual(
                docker.containers["cwa-translate-test-api"]["State"]["Status"],
                "running",
            )
            self.assertEqual(
                docker.containers["kavita-translate-test-api"]["State"]["Status"],
                "exited",
            )
            self.assertIn(("start", "cwa-translate-test-api"), docker.calls)
            self.assertNotIn(("start", "kavita-translate-test-api"), docker.calls)

    def test_retry_after_interruption_at_every_precommit_topology_journal_write(self):
        for interrupt in (1, 2, 3, 4):
            with self.subTest(interrupt=interrupt), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                config = HubInstallConfig.from_mapping(hub_values(root / "hub"), IDENTITY)
                plan = HubPlan.from_config(config)
                docker = TopologyDocker()
                paths = [split_source(root, reader, docker) for reader in ("cwa", "kavita")]
                migration = HubTopologyMigration(docker)
                original = migration._save_journal
                count = 0

                def fail_after_save(save_config, payload, original=original, interrupt=interrupt):
                    nonlocal count
                    original(save_config, payload)
                    count += 1
                    if count == interrupt:
                        raise InstallError("journal interrupted")

                with mock.patch.object(migration, "_save_journal", side_effect=fail_after_save):
                    with self.assertRaisesRegex(InstallError, "journal interrupted"):
                        migration.migrate(config, plan, root, paths)
                for name, container in docker.containers.items():
                    if name.endswith(("-api", "-proxy")):
                        self.assertEqual(container["State"]["Status"], "running")
                installed = HubState.new(install_id="51234567-89ab-4cde-8123-0123456789ab", plan=plan)
                with mock.patch("btctl_hub.HubInstaller.install", return_value=installed):
                    self.assertEqual(migration.migrate(config, plan, root, paths), installed)
                journal = migration._load_journal(config)
                self.assertEqual(journal["status"], "committed")
                self.assertEqual(set(journal["copied"]), {"cwa", "kavita"})

    def test_post_stop_journal_failure_restarts_all_original_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root / "hub"), IDENTITY)
            plan = HubPlan.from_config(config)
            docker = TopologyDocker()
            cwa_state = split_source(root, "cwa", docker)
            kavita_state = split_source(root, "kavita", docker)
            migration = HubTopologyMigration(docker)
            original_save = migration._save_journal
            save_count = 0

            def fail_first_copy_evidence(save_config, journal):
                nonlocal save_count
                save_count += 1
                if save_count == 3:
                    raise InstallError("synthetic journal write failure")
                return original_save(save_config, journal)

            with mock.patch.object(
                migration, "_save_journal", side_effect=fail_first_copy_evidence
            ), self.assertRaisesRegex(InstallError, "journal write failure"):
                migration.migrate(
                    config, plan, root, [cwa_state, kavita_state]
                )

            self.assertEqual(migration._load_journal(config)["status"], "failed")
            self.assertEqual(
                {
                    name
                    for name, container in docker.containers.items()
                    if name.endswith(("-api", "-proxy"))
                    and container["State"]["Status"] == "running"
                },
                {
                    "cwa-translate-test-api",
                    "cwa-translate-test-proxy",
                    "kavita-translate-test-api",
                    "kavita-translate-test-proxy",
                },
            )

    def test_final_journal_failure_leaves_verified_hub_resumable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root / "hub"), IDENTITY)
            plan = HubPlan.from_config(config)
            docker = TopologyDocker()
            cwa_state = split_source(root, "cwa", docker)
            kavita_state = split_source(root, "kavita", docker)
            migration = HubTopologyMigration(docker)
            installed = HubState.new(
                install_id="71234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )
            original_save = migration._save_journal

            def commit_hub(*_args, **_kwargs):
                HubStateStore(Path(config.state_dir)).save(installed)
                return installed

            def fail_committed_save(save_config, journal):
                if journal.get("status") == "committed":
                    raise InstallError("synthetic final journal failure")
                return original_save(save_config, journal)

            with mock.patch(
                "btctl_hub.HubInstaller.install", side_effect=commit_hub
            ), mock.patch.object(
                migration, "_save_journal", side_effect=fail_committed_save
            ), self.assertRaisesRegex(InstallError, "journal commit is pending"):
                migration.migrate(
                    config, plan, root, [cwa_state, kavita_state]
                )

            self.assertEqual(migration._load_journal(config)["status"], "copying")
            self.assertEqual(
                HubStateStore(Path(config.state_dir)).load().status, "installed"
            )
            self.assertTrue(
                (Path(config.data_dir) / "cwa" / "reader_session_key").is_file()
            )
            self.assertTrue(
                (Path(config.data_dir) / "kavita" / "reader_session_key").is_file()
            )
            self.assertFalse([call for call in docker.calls if call[0] == "start"])

            with mock.patch("btctl_hub.HubInstaller._verify_hub"):
                resumed = migration.migrate(
                    config, plan, root, [kavita_state, cwa_state]
                )

            self.assertEqual(resumed, installed)
            self.assertEqual(migration._load_journal(config)["status"], "committed")
            self.assertFalse([call for call in docker.calls if call[0] == "start"])

    def test_pending_hub_publication_keeps_migration_sources_stopped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root / "hub"), IDENTITY)
            plan = HubPlan.from_config(config)
            sources = TopologyDocker()
            paths = [split_source(root, reader, sources) for reader in ("cwa", "kavita")]
            docker = self._hub_docker()
            inspect_hub = docker.inspect_container
            docker.inspect_container = lambda name: sources.inspect_container(name) or inspect_hub(name)
            docker.stop_container = sources.stop_container
            docker.start_container = sources.start_container
            migration = HubTopologyMigration(docker)
            store = HubStateStore(Path(config.state_dir))
            with interrupt_publication(store, "replace"), self.assertRaisesRegex(
                InstallError, "doctor"
            ):
                migration.migrate(config, plan, root, paths)
            self.assertEqual(migration._load_journal(config)["status"], "copying")
            self.assertTrue(all(c["State"]["Status"] == "exited" for c in sources.containers.values()))
            self.assertTrue(InstallAttemptStore(store.state_dir).path.exists())
            self.assertEqual(migration.migrate(config, plan, root, paths), store.load())
            self.assertEqual(migration._load_journal(config)["status"], "committed")
            self.assertFalse(InstallAttemptStore(store.state_dir).path.exists())
            self.assertFalse([call for call in sources.calls if call[0] == "start"])
            self.assertEqual(docker.calls.count("up"), 1)

            original_save = HubStateStore.save

            def interrupt_rollback(instance, state):
                if state.status == "rolled_back":
                    with interrupt_publication(instance, "replace"):
                        return original_save(instance, state)
                return original_save(instance, state)

            with mock.patch.object(HubStateStore, "save", interrupt_rollback), \
                    self.assertRaises((ConfigError, OSError)):
                migration.rollback(config, plan)
            self.assertEqual(store.load().status, "rolled_back")
            self.assertEqual(migration._load_journal(config)["status"], "committed")
            self.assertEqual(migration.rollback(config, plan).status, "rolled_back")
            self.assertEqual(migration._load_journal(config)["status"], "rolled_back")
            self.assertEqual(docker.calls.count("down"), 1)
            self.assertEqual(docker.calls.count("remove-credentials"), 1)

    def test_topology_migration_fails_closed_when_partial_hub_survives(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root / "hub"), IDENTITY)
            plan = HubPlan.from_config(config)
            docker = TopologyDocker()
            cwa_state = split_source(root, "cwa", docker)
            kavita_state = split_source(root, "kavita", docker)
            migration = HubTopologyMigration(docker)

            def leave_partial_hub(*_args, **_kwargs):
                docker.containers[config.install_name] = {
                    "Id": "partial-hub-id",
                    "State": {"Status": "running"},
                }
                raise InstallError("synthetic partial hub failure")

            with mock.patch(
                "btctl_hub.HubInstaller.install", side_effect=leave_partial_hub
            ), self.assertRaisesRegex(InstallError, "cleanup is incomplete"):
                migration.migrate(
                    config, plan, root, [cwa_state, kavita_state]
                )

            journal = migration._load_journal(config)
            self.assertEqual(journal["status"], "failed")
            self.assertEqual(journal["hub_cleanup"], "failed")
            self.assertFalse([call for call in docker.calls if call[0] == "start"])

    def test_committed_topology_migration_copies_both_readers_and_rolls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root / "hub"), IDENTITY)
            plan = HubPlan.from_config(config)
            docker = TopologyDocker()
            cwa_state = split_source(root, "cwa", docker)
            kavita_state = split_source(root, "kavita", docker)
            for container in docker.containers.values():
                if container["Id"].endswith("-api-id"):
                    container["Config"] = {"Env": ["BT_REQUEST_DEADLINE_SECONDS=6e2"]}
            migration = HubTopologyMigration(docker)
            installed = HubState.new(
                install_id="51234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )

            def commit_hub(*_args, **_kwargs):
                HubStateStore(Path(config.state_dir)).save(installed)
                return installed

            with mock.patch(
                "btctl_hub.HubInstaller.install", side_effect=commit_hub
            ):
                result = migration.migrate(
                    config, plan, root, [kavita_state, cwa_state]
                )

            self.assertEqual(result, installed)
            self.assertEqual(sorted(docker.stop_budgets.values()), [270, 270, 780, 780])
            self.assertEqual(
                (Path(config.data_dir) / "cwa" / "cwa.marker").read_text(), "cwa"
            )
            self.assertEqual(
                (Path(config.data_dir) / "kavita" / "kavita.marker").read_text(),
                "kavita",
            )
            self.assertEqual(
                (Path(config.data_dir) / "kavita" / "reader_session_key").stat().st_mode
                & 0o777,
                0o600,
            )
            self.assertEqual(migration._load_journal(config)["status"], "committed")
            self.assertFalse([call for call in docker.calls if call[0] == "start"])

            completed_resources = copy.deepcopy(installed.resources)
            for role in ("hub", "session_key_cwa", "session_key_kavita"):
                completed_resources[role]["removed"] = True
            uninstalled = replace(installed, status="uninstalled", resources=completed_resources)
            with mock.patch(
                "btctl_hub.HubUninstaller.uninstall", return_value=uninstalled
            ):
                rolled_back = migration.rollback(config, plan)

            self.assertEqual(rolled_back.status, "rolled_back")
            self.assertEqual(migration._load_journal(config)["status"], "rolled_back")
            self.assertEqual(
                {
                    call[1]
                    for call in docker.calls
                    if call[0] == "start"
                },
                {
                    "cwa-translate-test-api",
                    "cwa-translate-test-proxy",
                    "kavita-translate-test-api",
                    "kavita-translate-test-proxy",
                },
            )

    def test_topology_rollback_resumes_after_each_finalization_interruption(self):
        for interrupted in ("source-restart", "partial-source-restart", "state-save", "journal-save"):
            with self.subTest(interrupted=interrupted), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                config = HubInstallConfig.from_mapping(hub_values(root / "hub"), IDENTITY)
                plan = HubPlan.from_config(config)
                docker = TopologyDocker()
                # Exercise both partial progress and a source that was already
                # stopped before the original migration.
                initially_stopped = interrupted == "partial-source-restart"
                paths = [split_source(root, "cwa", docker), split_source(
                    root, "kavita", docker, api_status="exited" if initially_stopped else "running"
                )]
                migration = HubTopologyMigration(docker)
                store = HubStateStore(Path(config.state_dir))
                installed = HubState.new(install_id="51234567-89ab-4cde-8123-0123456789ab", plan=plan)

                def commit(*args, **kwargs):
                    store.save(installed)
                    return installed

                with mock.patch("btctl_hub.HubInstaller.install", side_effect=commit):
                    migration.migrate(config, plan, root, paths)
                committed_journal = migration._load_journal(config)
                topology_journal_check(committed_journal, store.load().to_dict(), "committed")
                resources = copy.deepcopy(installed.resources)
                for name in ("hub", "session_key_cwa", "session_key_kavita"):
                    resources[name]["removed"] = True
                uninstalled = replace(installed, status="uninstalled", resources=resources)

                # Refuse an unavailable original source before removing the hub.
                source_name = "cwa-translate-test-api"
                original = docker.containers.pop(source_name)
                with mock.patch("btctl_hub.HubUninstaller.uninstall") as removal:
                    with self.assertRaisesRegex(InstallError, "migration source container identity drifted"):
                        migration.rollback(config, plan)
                    removal.assert_not_called()
                self.assertEqual(store.load(), installed)
                docker.containers[source_name] = original

                def uninstall(*args, **kwargs):
                    current = store.load()
                    if current.status == "uninstalled":
                        return current
                    if current.status != "installed":
                        raise InstallError("hub deployment is not active")
                    store.save(uninstalled)
                    return uninstalled

                restart = migration._restart_sources
                start_container = docker.start_container
                save_state = HubStateStore.save
                save_journal = migration._save_journal
                interrupted_once = False

                def fail_once(stage):
                    nonlocal interrupted_once
                    if interrupted == stage and not interrupted_once:
                        interrupted_once = True
                        raise OSError("synthetic rollback interruption")

                def restart_sources(journal):
                    fail_once("source-restart")
                    return restart(journal)

                def start_source(name):
                    if any(call[0] == "start" for call in docker.calls):
                        fail_once("partial-source-restart")
                    return start_container(name)

                def save(store_, state):
                    if state.status == "rolled_back":
                        fail_once("state-save")
                    return save_state(store_, state)

                def journal_save(config_, journal):
                    if journal.get("status") == "rolled_back":
                        fail_once("journal-save")
                    return save_journal(config_, journal)

                with (mock.patch("btctl_hub.HubUninstaller.uninstall", side_effect=uninstall),
                      mock.patch.object(migration, "_restart_sources", side_effect=restart_sources),
                      mock.patch.object(docker, "start_container", side_effect=start_source),
                      mock.patch.object(HubStateStore, "save", save),
                      mock.patch.object(migration, "_save_journal", side_effect=journal_save)):
                    with self.assertRaisesRegex(OSError, "synthetic rollback interruption"):
                        migration.rollback(config, plan)
                    self.assertEqual(migration._load_journal(config)["status"], "committed")
                    self.assertEqual(store.load().status, "rolled_back" if interrupted == "journal-save" else "uninstalled")
                    if interrupted == "partial-source-restart":
                        self.assertEqual(len([call for call in docker.calls if call[0] == "start"]), 1)
                    completed = migration.rollback(config, plan)
                    self.assertEqual(completed.status, "rolled_back")
                    # Completion must not undo a later deliberate stop.
                    docker.stop_container(source_name)
                    calls = list(docker.calls)
                    self.assertEqual(migration.rollback(config, plan), completed)
                    self.assertEqual(docker.calls, calls)
                self.assertEqual(migration._load_journal(config)["status"], "rolled_back")
                self.assertEqual(store.load(), completed)
                topology_journal_check(migration._load_journal(config), completed.to_dict(),
                                       "rolled_back", prior=committed_journal)
                self.assertEqual(len([call for call in docker.calls if call[0] == "start"]), 3 if initially_stopped else 4)
                self.assertEqual(docker.containers["kavita-translate-test-api"]["State"]["Status"],
                                 "exited" if initially_stopped else "running")
                # A later managed reinstall is a different generation; an
                # old rollback journal cannot act on it.
                replacement = replace(installed, install_id="61234567-89ab-4cde-8123-0123456789ab")
                store.save(replacement)
                calls = list(docker.calls)
                with self.assertRaisesRegex(InstallError, "journal does not match the hub deployment"):
                    migration.rollback(config, plan)
                self.assertEqual(store.load(), replacement)
                self.assertEqual(docker.calls, calls)

    def test_hub_uninstall_removes_only_managed_reader_keys_and_is_retry_safe(self):
        class Docker:
            def __init__(self):
                self.calls = []

            def inspect_container(self, _name):
                return None

            def inspect_image(self, name):
                self.calls.append(("inspect_image", name))
                return None

            def remove_hub_data_credentials(self, _image, path, readers):
                self.calls.append(tuple(readers))
                for reader in readers:
                    key = Path(path) / reader / "reader_session_key"
                    if key.exists():
                        self.assert_private_key(key)
                        key.unlink()

            @staticmethod
            def assert_private_key(path):
                if path.stat().st_mode & 0o777 != 0o600 or path.stat().st_size != 32:
                    raise AssertionError("test fixture key was not private")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            plan = HubPlan.from_config(config)
            state = HubState.new(
                install_id="81234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )
            HubStateStore(Path(config.state_dir)).save(state)
            for reader in ("cwa", "kavita"):
                data = Path(config.data_dir) / reader
                data.mkdir(parents=True)
                (data / "keep.marker").write_text(reader, encoding="utf-8")
                key = data / "reader_session_key"
                key.write_bytes(b"k" * 32)
                key.chmod(0o600)
            docker = Docker()

            removed = HubUninstaller(docker).uninstall(config, plan)
            repeated = HubUninstaller(docker).uninstall(config, plan)

            self.assertEqual(removed.status, "uninstalled")
            self.assertEqual(repeated, removed)
            # The image is inspected first so an admin-ABI (Rust) runtime is
            # served through bt-admin rather than python -c.
            self.assertEqual(
                docker.calls, [("inspect_image", config.image), ("cwa", "kavita")]
            )
            for reader in ("cwa", "kavita"):
                self.assertFalse(
                    (Path(config.data_dir) / reader / "reader_session_key").exists()
                )
                self.assertTrue(
                    (Path(config.data_dir) / reader / "keep.marker").is_file()
                )
                self.assertTrue(removed.resources[f"session_key_{reader}"]["removed"])

    def test_non_compose_hub_uninstall_stops_before_forced_removal(self):
        # H12: the direct (non-Compose) removal path must gracefully stop
        # the hub container with the nested docker budget before the
        # forced removal, never SIGKILL-first via `rm --force`.
        class Docker:
            def __init__(self):
                self.calls = []
                self.container = {"Id": "hub-id"}

            def inspect_container(self, _name):
                return self.container

            def stop_container(self, name, timeout_seconds=30):
                self.calls.append(("stop", name, timeout_seconds))

            def remove_container(self, name):
                self.calls.append(("remove", name))
                self.container = None

            def inspect_image(self, name):
                self.calls.append(("inspect_image", name))
                return None

            def remove_hub_data_credentials(self, _image, path, readers):
                self.calls.append(("remove_credentials", tuple(readers)))
                for reader in readers:
                    key = Path(path) / reader / "reader_session_key"
                    if key.exists():
                        key.unlink()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            values = {**hub_values(root), "BT_INSTALL_PROFILE": "unraid"}
            config = HubInstallConfig.from_mapping(values, IDENTITY)
            plan = HubPlan.from_config(config)
            state = HubState.new(
                install_id="81234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )
            HubStateStore(Path(config.state_dir)).save(state)
            for reader in ("cwa", "kavita"):
                data = Path(config.data_dir) / reader
                data.mkdir(parents=True)
                (data / "reader_session_key").write_bytes(b"k" * 32)
                (data / "reader_session_key").chmod(0o600)
            docker = Docker()

            with mock.patch.object(
                HubInstaller, "_verify_hub", return_value={"Id": "hub-id"}
            ):
                removed = HubUninstaller(docker).uninstall(config, plan)

            self.assertEqual(removed.status, "uninstalled")
            operations = [call[0] for call in docker.calls]
            self.assertIn("stop", operations)
            self.assertIn("remove", operations)
            self.assertLess(operations.index("stop"), operations.index("remove"))
            stop_call = next(call for call in docker.calls if call[0] == "stop")
            self.assertEqual(stop_call[1], config.install_name)
            self.assertEqual(stop_call[2], 270)

    def test_hub_uninstall_retries_partial_key_removal_and_state_write_failure(self):
        # A crash after unlinking one key, or after unlinking both but before
        # the state commit, must not discard either reader's retained data.
        for failure in ("key-removal", "state-write"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                config = HubInstallConfig.from_mapping(hub_values(Path(directory)), IDENTITY)
                plan = HubPlan.from_config(config)
                store = HubStateStore(Path(config.state_dir))
                store.save(HubState.new(install_id="81234567-89ab-4cde-8123-0123456789ab", plan=plan))
                readers = ("cwa", "kavita")
                for reader in readers:
                    data = Path(config.data_dir) / reader
                    data.mkdir(parents=True)
                    with closing(sqlite3.connect(data / "translations.db")) as db:
                        db.execute("CREATE TABLE translations_v2 (text TEXT)")
                        db.execute("INSERT INTO translations_v2 VALUES (?)", (reader,))
                        db.commit()
                    for name, value in (("reader_session_key", b"s" * 32), ("tenant_key", b"t" * 32)):
                        key = data / name
                        key.write_bytes(value)
                        key.chmod(0o600)
                docker = mock.Mock()
                docker.inspect_container.return_value = None
                docker.inspect_image.return_value = None
                failed = False

                def remove(_image, path, names):
                    nonlocal failed
                    for reader in names:
                        (path / reader / "reader_session_key").unlink(missing_ok=True)
                        if failure == "key-removal" and not failed:
                            failed = True
                            raise InstallError("synthetic interrupted key removal")

                original_save = HubStateStore.save

                def save(state_store, state):
                    nonlocal failed
                    if failure == "state-write" and state.status == "uninstalled" and not failed:
                        failed = True
                        raise OSError("synthetic interrupted final state write")
                    return original_save(state_store, state)

                docker.remove_hub_data_credentials.side_effect = remove
                docker.inspect_hub_data_credentials.side_effect = lambda _image, path, names: {
                    reader: (path / reader / "reader_session_key").exists() for reader in names
                }
                uninstall = HubUninstaller(docker)
                with mock.patch.object(HubStateStore, "save", save):
                    with self.assertRaisesRegex((InstallError, OSError), "synthetic interrupted"):
                        uninstall.uninstall(config, plan)
                    self.assertEqual(store.load().status, "uninstalling")
                    self.assertFalse((Path(config.data_dir) / "cwa" / "reader_session_key").exists())
                    self.assertEqual((Path(config.data_dir) / "kavita" / "reader_session_key").exists(),
                                     failure == "key-removal")
                    # A retained volume may be temporarily unavailable. An
                    # interrupted operation cannot infer successful removal
                    # from the replacement empty reader directories.
                    data = Path(config.data_dir)
                    retained = data.with_name("retained-data")
                    data.rename(retained)
                    with self.assertRaisesRegex(InstallError, "data directory is unavailable"):
                        uninstall.uninstall(config, plan)
                    self.assertEqual(docker.remove_hub_data_credentials.call_count, 1)
                    for reader in readers:
                        (data / reader).mkdir(parents=True)
                    try:
                        with self.assertRaisesRegex(InstallError, "data directory identity changed"):
                            uninstall.uninstall(config, plan)
                        self.assertEqual(store.load().status, "uninstalling")
                        self.assertEqual(docker.remove_hub_data_credentials.call_count, 1)
                    finally:
                        data.rename(data.with_name("empty-mount"))
                        retained.rename(data)
                    completed = uninstall.uninstall(config, plan)
                self.assertEqual(completed.status, "uninstalled")
                self.assertEqual(store.load(), completed)
                self.assertEqual(uninstall.uninstall(config, plan), completed)
                self.assertEqual(docker.remove_hub_data_credentials.call_count, 2)
                for reader in readers:
                    data = Path(config.data_dir) / reader
                    self.assertFalse((data / "reader_session_key").exists())
                    self.assertEqual((data / "tenant_key").read_bytes(), b"t" * 32)
                    with closing(sqlite3.connect(data / "translations.db")) as db:
                        self.assertEqual(db.execute("SELECT text FROM translations_v2").fetchall(), [(reader,)])
                    self.assertTrue(completed.resources[f"session_key_{reader}"]["removed"])
                    self.assertNotIn("removal_data_identity", completed.resources[f"session_key_{reader}"])

    def test_hub_remount_evidence_requires_unchanged_directory_and_database_metadata(self):
        original = {"removal_data_identity": [1, 10, 1, 11, 101, 101],
                    "removal_database_identity": [12, 4096, 123, 101, 0o600]}
        remounted = {**original, "removal_data_identity": [2, 10, 2, 11, 101, 101]}
        self.assertTrue(_hub_removal_matches(original, remounted))
        self.assertFalse(_hub_removal_matches(original, {**remounted, "removal_database_identity": None}))
        self.assertFalse(_hub_removal_matches(original, {**remounted, "removal_database_identity": [12, 4097, 123, 101, 0o600]}))
        self.assertFalse(_hub_removal_matches(original, {**remounted, "removal_data_identity": [2, 10, 2, 99, 101, 101]}))
        self.assertFalse(_hub_removal_matches(original, {**remounted, "removal_data_identity": [2, 99, 2, 11, 101, 101]}))
        self.assertFalse(_hub_removal_matches(original, {**remounted, "removal_data_identity": [2, 10, 2, 11, 101, 102]}))

    def test_hub_retry_reverifies_present_keys_on_restored_volume(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            plan = HubPlan.from_config(config)
            store = HubStateStore(Path(config.state_dir))
            store.save(HubState.new(install_id="81234567-89ab-4cde-8123-0123456789ab", plan=plan))
            data = Path(config.data_dir)
            for reader in plan.readers:
                child = data / reader
                child.mkdir(parents=True)
                key = child / "reader_session_key"
                key.write_bytes(b"k" * 32)
                key.chmod(0o600)
            docker = mock.Mock()
            docker.inspect_container.return_value = None
            docker.inspect_image.return_value = None
            docker.remove_hub_data_credentials.side_effect = InstallError("synthetic interruption before unlink")
            uninstall = HubUninstaller(docker)
            with self.assertRaisesRegex(InstallError, "interruption before unlink"):
                uninstall.uninstall(config, plan)
            previous = data.with_name("original-volume")
            data.rename(previous)
            shutil.copytree(previous, data)
            docker.inspect_hub_data_credentials.return_value = {reader: True for reader in plan.readers}

            def remove(_image, path, readers):
                for reader in readers:
                    (path / reader / "reader_session_key").unlink()

            docker.remove_hub_data_credentials.side_effect = remove
            completed = uninstall.uninstall(config, plan)
            docker.inspect_hub_data_credentials.assert_called_once_with(config.image, data, tuple(plan.readers))
            self.assertEqual(completed.status, "uninstalled")
            for reader in plan.readers:
                self.assertFalse((data / reader / "reader_session_key").exists())
                self.assertTrue(completed.resources[f"session_key_{reader}"]["removed"])

    def test_legacy_hub_uninstall_retry_without_identity_still_reconciles_existing_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            config = HubInstallConfig.from_mapping(hub_values(Path(directory)), IDENTITY)
            plan = HubPlan.from_config(config)
            store = HubStateStore(Path(config.state_dir))
            state = HubState.new(install_id="81234567-89ab-4cde-8123-0123456789ab", plan=plan)
            store.save(replace(state, status="uninstalling"))
            for reader in plan.readers:
                (Path(config.data_dir) / reader).mkdir(parents=True)
            docker = mock.Mock()
            docker.inspect_container.return_value = None
            docker.inspect_image.return_value = None
            completed = HubUninstaller(docker).uninstall(config, plan)
            self.assertEqual(completed.status, "uninstalled")
            docker.inspect_hub_data_credentials.assert_not_called()
            docker.remove_hub_data_credentials.assert_called_once()

    def test_hub_reinstall_requires_complete_prior_removal_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            config = HubInstallConfig.from_mapping(hub_values(Path(directory)), IDENTITY)
            plan = HubPlan.from_config(config)
            store = HubStateStore(Path(config.state_dir))
            docker = mock.Mock()
            docker.inspect_container.return_value = None
            installer = HubInstaller(docker)
            # The dependency probes are covered separately. This test is
            # specifically about the retained ownership-state boundary.
            with mock.patch.object(installer, "_verify_readers"):
                for status in ("uninstalled", "rolled_back"):
                    initial = HubState.new(install_id="81234567-89ab-4cde-8123-0123456789ab", plan=plan)
                    resources = copy.deepcopy(initial.resources)
                    roles = ("hub", "session_key_cwa", "session_key_kavita")
                    for role in roles:
                        resources[role]["removed"] = True
                    completed = replace(initial, status=status, resources=resources)
                    store.save(completed)
                    self.assertEqual(installer._preflight(config, allow_existing_data=False), completed)
                    for role in roles:
                        with self.subTest(status=status, role=role):
                            incomplete = copy.deepcopy(resources)
                            incomplete[role].pop("removed")
                            store.save(replace(completed, resources=incomplete))
                            with self.assertRaisesRegex(InstallError, "incomplete removal evidence"):
                                installer._preflight(config, allow_existing_data=False)
            docker.build_image.assert_not_called()

    def test_hub_uninstall_removes_keys_from_the_recorded_image_id(self):
        class Docker:
            def __init__(self):
                self.calls = []

            def inspect_container(self, _name):
                return None

            def inspect_image(self, name):
                self.calls.append(("inspect_image", name))
                return None

            def remove_hub_data_credentials(self, image, _path, readers):
                self.calls.append(("remove", image, tuple(readers)))

        image_id = "sha256:" + "d" * 64
        for recorded, expected in ((image_id, None), ("--privileged", "image identity is invalid")):
            with self.subTest(recorded=recorded), tempfile.TemporaryDirectory() as directory:
                config = HubInstallConfig.from_mapping(hub_values(Path(directory)), IDENTITY)
                plan = HubPlan.from_config(config)
                state = HubState.new(
                    install_id="91234567-89ab-4cde-8123-0123456789ab", plan=plan
                )
                state.resources["hub"]["image_id"] = recorded
                HubStateStore(Path(config.state_dir)).save(state)
                for reader in plan.readers:
                    (Path(config.data_dir) / reader).mkdir(parents=True)
                docker = Docker()
                if expected:
                    with self.assertRaisesRegex(InstallError, expected):
                        HubUninstaller(docker).uninstall(config, plan)
                    self.assertEqual(docker.calls, [])
                    continue
                HubUninstaller(docker).uninstall(config, plan)
                self.assertEqual(
                    docker.calls,
                    [("inspect_image", image_id), ("remove", image_id, ("cwa", "kavita"))],
                )

    def test_hub_uninstall_reconciles_only_exact_committed_install_attempt(self):
        class Docker:
            def inspect_container(self, _name):
                return None

            def inspect_image(self, _name):
                return None

            def remove_hub_data_credentials(self, _image, _path, _readers):
                pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            plan = HubPlan.from_config(config)
            state = HubState.new(
                install_id="91234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )
            HubStateStore(Path(config.state_dir)).save(state)
            for reader in plan.readers:
                (Path(config.data_dir) / reader).mkdir(parents=True)
            attempt_store = InstallAttemptStore(
                Path(config.state_dir),
                additional_allowed_files=frozenset(
                    {
                        "deployment.hub.compose.json",
                        "hub.env",
                        "topology-migration.json",
                    }
                ),
            )
            attempt_store.save(
                {
                    "install_id": state.install_id,
                    "status": "starting",
                    "version": plan.version,
                    "revision": plan.revision,
                    "image": plan.image,
                    "config_fingerprint": plan.config_fingerprint,
                    "install_profile": plan.install_profile,
                    "resources": plan.resources,
                    "cleanup_errors": [],
                }
            )

            completed = HubUninstaller(Docker()).uninstall(config, plan)

            self.assertEqual(completed.status, "uninstalled")
            self.assertFalse(attempt_store.path.exists())

    def test_hub_uninstall_rejects_mismatched_install_attempt(self):
        class Docker:
            def inspect_container(self, _name):
                return None

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            plan = HubPlan.from_config(config)
            state = HubState.new(
                install_id="a1234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )
            HubStateStore(Path(config.state_dir)).save(state)
            attempt_store = InstallAttemptStore(
                Path(config.state_dir),
                additional_allowed_files=frozenset(
                    {
                        "deployment.hub.compose.json",
                        "hub.env",
                        "topology-migration.json",
                    }
                ),
            )
            attempt_store.save(
                {
                    "install_id": "b1234567-89ab-4cde-8123-0123456789ab",
                    "status": "starting",
                    "version": plan.version,
                    "revision": plan.revision,
                    "image": plan.image,
                    "config_fingerprint": plan.config_fingerprint,
                    "install_profile": plan.install_profile,
                    "resources": plan.resources,
                    "cleanup_errors": [],
                }
            )

            with self.assertRaisesRegex(
                InstallError, "does not match committed state"
            ):
                HubUninstaller(Docker()).uninstall(config, plan)

            self.assertEqual(
                HubStateStore(Path(config.state_dir)).load().status,
                "installed",
            )
            self.assertTrue(attempt_store.path.exists())

    def test_repeated_hub_uninstall_retries_committed_attempt_cleanup(self):
        class Docker:
            def require_available(self):
                pass

            def inspect_container(self, name):
                for evidence in plan.readers.values():
                    if name == evidence["container"]:
                        return {
                            "State": {"Status": "running"},
                            "Config": {"Image": f"reader:{evidence['version']}"},
                            "NetworkSettings": {
                                "Networks": {evidence["network"]: {}}
                            },
                        }
                return None

            def inspect_image(self, _name):
                return None

            def remove_hub_data_credentials(self, _image, _path, _readers):
                pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), IDENTITY)
            plan = HubPlan.from_config(config)
            state = HubState.new(
                install_id="c1234567-89ab-4cde-8123-0123456789ab",
                plan=plan,
            )
            HubStateStore(Path(config.state_dir)).save(state)
            for reader in plan.readers:
                (Path(config.data_dir) / reader).mkdir(parents=True)
            attempt_store = InstallAttemptStore(
                Path(config.state_dir),
                additional_allowed_files=frozenset(
                    {
                        "deployment.hub.compose.json",
                        "hub.env",
                        "topology-migration.json",
                    }
                ),
            )
            attempt_store.save(
                {
                    "install_id": state.install_id,
                    "status": "starting",
                    "version": plan.version,
                    "revision": plan.revision,
                    "image": plan.image,
                    "config_fingerprint": plan.config_fingerprint,
                    "install_profile": plan.install_profile,
                    "resources": plan.resources,
                    "cleanup_errors": [],
                }
            )
            original_remove = InstallAttemptStore.remove
            failures = 1

            def fail_once(store):
                nonlocal failures
                if failures:
                    failures -= 1
                    raise ConfigError("synthetic unlink failure")
                return original_remove(store)

            with mock.patch.object(InstallAttemptStore, "remove", fail_once):
                with self.assertRaisesRegex(
                    InstallError, "reconciliation failed"
                ):
                    HubUninstaller(Docker()).uninstall(config, plan)
                self.assertEqual(
                    HubStateStore(Path(config.state_dir)).load().status,
                    "uninstalled",
                )
                self.assertTrue(attempt_store.path.exists())
                repeated = HubUninstaller(Docker()).uninstall(config, plan)

            self.assertEqual(repeated.status, "uninstalled")
            self.assertFalse(attempt_store.path.exists())
            self.assertEqual(
                HubInstaller(Docker())._preflight(
                    config, allow_existing_data=False
                ),
                repeated,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
