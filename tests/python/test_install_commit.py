"""Inject faults at the state.json publication boundary, with no live Docker."""

import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from btctl_compose import ComposeInstaller, InstallError
from btctl_core import (
    ConfigError, DeploymentPlan, InstallAttemptStore, InstallConfig,
    ReleaseIdentity, StateStore,
)
from btctl_lifecycle import DeploymentDoctor, RuntimeUninstaller
from btctl_unraid import UnraidInstaller
from tests.python import test_btctl_compose as compose
from tests.python import test_btctl_unraid as unraid
from tests.python.install_faults import interrupt_publication
from tests.python.test_btctl_lifecycle import LifecycleDocker


class SplitCommitTests(unittest.TestCase):
    def fixture(self, root, profile):
        source = compose if profile == "compose-existing" else unraid
        values = source.values(root)
        values["BT_AUTH_PROFILE"] = "reader-session"
        config = InstallConfig.from_mapping(values, ReleaseIdentity("2.5.3", "a" * 40))
        plan = DeploymentPlan.from_config(config)
        if source is compose:
            docker = LifecycleDocker()
            installer = ComposeInstaller(docker)
        else:
            docker = unraid.FakeDocker()
            installer = UnraidInstaller(
                docker, prepare_data=lambda path: path.mkdir(mode=0o700, exist_ok=True)
            )
        return config, plan, docker, installer

    def test_published_state_protects_runtime_and_exact_retry_finishes_journal(self):
        for profile in ("compose-existing", "unraid"):
            for phase in ("replace", "fsync", "readback"):
                with self.subTest(profile=profile, phase=phase), tempfile.TemporaryDirectory() as d:
                    root = Path(d)
                    config, plan, docker, installer = self.fixture(root, profile)
                    store = StateStore(root / "state")
                    attempt = InstallAttemptStore(store.state_dir)
                    with interrupt_publication(store, phase), self.assertRaisesRegex(
                        InstallError, "doctor"
                    ):
                        installer.install(config, plan, root)
                    state = store.load()
                    self.assertEqual(attempt.load()["status"], "starting")
                    self.assertEqual(attempt.load()["install_id"], state.install_id)
                    key = root / "data" / "reader_session_key"
                    self.assertEqual(key.read_bytes(), b"s" * 32)
                    for role in ("api", "proxy"):
                        resource = state.resources[role]
                        self.assertEqual(docker.containers[resource["name"]]["Id"], resource["id"])
                        if profile == "unraid":
                            self.assertTrue(Path(state.resources[role + "_template"]["path"]).is_file())
                    if profile == "unraid" and os.geteuid() == 0:
                        # Model the UID/GID used by the real Unraid runtime.
                        os.chown(root / "data", 101, 102)
                        os.chown(key, 101, 102)
                    if profile == "unraid":
                        digest = state.resources["api_template"]["sha256"]
                        state.resources["api_template"]["sha256"] = "0" * 64
                        store.save(state)
                        with self.assertRaises(InstallError):
                            installer.install(config, plan, root)
                        self.assertTrue(attempt.path.exists())
                        state.resources["api_template"]["sha256"] = digest
                        store.save(state)
                    report = DeploymentDoctor(docker).run(config, plan)
                    self.assertTrue(report.ok, report.checks)
                    self.assertTrue(attempt.path.exists(), "doctor is read-only")
                    docker.calls.clear()
                    self.assertEqual(installer.install(config, plan, root), state)
                    self.assertFalse(attempt.path.exists())
                    self.assertEqual(key.read_bytes(), b"s" * 32)
                    self.assertFalse({"build_image", "compose_up", "compose_down", "create_container",
                                      "remove_container"} & {call[0] for call in docker.calls})

    def test_failed_replace_before_publication_still_cleans_and_allows_retry(self):
        for profile in ("compose-existing", "unraid"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                config, plan, docker, installer = self.fixture(root, profile)
                store = StateStore(root / "state")
                with interrupt_publication(store, "before"), self.assertRaisesRegex(OSError, "before replace"):
                    installer.install(config, plan, root)
                self.assertFalse(store.path.exists())
                self.assertEqual(InstallAttemptStore(store.state_dir).load()["status"], "cleaned")
                self.assertFalse((root / "data" / "reader_session_key").exists())
                self.assertNotIn(plan.resources["api"]["name"], docker.containers)
                self.assertEqual(installer.install(config, plan, root).status, "installed")

    def test_lost_publication_evidence_does_not_authorize_cleanup(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config, plan, docker, installer = self.fixture(root, "compose-existing")
            store = StateStore(root / "state")
            with interrupt_publication(store, "missing"), self.assertRaisesRegex(InstallError, "doctor"):
                installer.install(config, plan, root)
            self.assertEqual(InstallAttemptStore(store.state_dir).load()["status"], "starting")
            self.assertIn(plan.resources["api"]["name"], docker.containers)
            self.assertTrue((root / "data" / "reader_session_key").is_file())

    def test_pending_install_can_be_uninstalled_then_reinstalled(self):
        for profile in ("compose-existing", "unraid"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                config, plan, docker, installer = self.fixture(root, profile)
                store = StateStore(root / "state")
                attempts = InstallAttemptStore(store.state_dir)
                with interrupt_publication(store, "replace"), self.assertRaises(InstallError):
                    installer.install(config, plan, root)
                original = attempts.load()
                attempts.save({**original, "config_fingerprint": "0" * 64})
                uninstaller = RuntimeUninstaller(docker)
                with self.assertRaises(InstallError):
                    uninstaller.uninstall(config, plan)
                self.assertIn(plan.resources["api"]["name"], docker.containers)
                attempts.save(original)
                self.assertEqual(uninstaller.uninstall(config, plan).status, "uninstalled")
                self.assertFalse(attempts.path.exists())
                self.assertNotEqual(installer.install(config, plan, root).install_id, original["install_id"])

    def test_reinstall_before_replace_keeps_old_state_and_cleans_new_runtime(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config, plan, docker, installer = self.fixture(root, "compose-existing")
            store = StateStore(root / "state")
            installer.install(config, plan, root)
            previous = RuntimeUninstaller(docker).uninstall(config, plan)
            with interrupt_publication(store, "before"), self.assertRaisesRegex(OSError, "before replace"):
                installer.install(config, plan, root)
            self.assertEqual(store.load(), previous)
            self.assertNotIn(plan.resources["api"]["name"], docker.containers)
            self.assertEqual(InstallAttemptStore(store.state_dir).load()["status"], "cleaned")
            self.assertEqual(installer.install(config, plan, root).status, "installed")

    def test_retry_preserves_evidence_after_cleanup_or_verification_failure(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config, plan, docker, installer = self.fixture(root, "compose-existing")
            store = StateStore(root / "state")
            attempts = InstallAttemptStore(store.state_dir)
            with mock.patch.object(InstallAttemptStore, "remove", side_effect=ConfigError("busy")), \
                    self.assertRaisesRegex(InstallError, "cleanup failed"):
                installer.install(config, plan, root)
            state = store.load()
            original = attempts.load()
            docker.fail_probe = True
            with self.assertRaisesRegex(InstallError, "doctor"):
                installer.install(config, plan, root)
            docker.fail_probe = False
            with mock.patch("btctl_compose._fsync_directory", side_effect=ConfigError("busy")), \
                    self.assertRaisesRegex(InstallError, "doctor"):
                installer.install(config, plan, root)
            self.assertEqual(attempts.load(), original)
            attempts.path.write_text("invalid json")
            self.assertFalse(DeploymentDoctor(docker).run(config, plan).ok)
            with self.assertRaises(InstallError):
                installer.install(config, plan, root)
            self.assertEqual(attempts.path.read_text(), "invalid json")
            attempts.save(original)
            self.assertEqual(installer.install(config, plan, root), state)
            self.assertFalse(attempts.path.exists())

    def test_retry_rejects_mismatched_fingerprint_ids_and_live_ownership(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config, plan, docker, installer = self.fixture(root, "compose-existing")
            store = StateStore(root / "state")
            attempt = InstallAttemptStore(store.state_dir)
            with interrupt_publication(store, "replace"), self.assertRaises(InstallError):
                installer.install(config, plan, root)
            original = attempt.load()
            state = store.load()
            for field, value in (("config_fingerprint", "0" * 64),
                                 ("install_id", "00000000-0000-4000-8000-000000000001"),
                                 ("resources", {})):
                attempt.save({**original, field: value})
                with self.assertRaises(InstallError):
                    installer.install(config, plan, root)
                self.assertEqual(attempt.load()[field], value)
            attempt.save(original)
            store.save(replace(state, config_fingerprint="0" * 64))
            with self.assertRaises(InstallError):
                installer.install(config, plan, root)
            store.save(state)
            docker.containers[state.resources["api"]["name"]]["Id"] = "foreign-id"
            with self.assertRaises(InstallError):
                installer.install(config, plan, root)
            self.assertEqual(attempt.load(), original)
            self.assertTrue((root / "data" / "reader_session_key").exists())
            self.assertNotIn("compose_down", [call[0] for call in docker.calls])
