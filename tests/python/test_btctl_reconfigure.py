"""Transactional provider-only runtime reconfiguration contracts."""

from __future__ import annotations

import tempfile
import unittest
import copy
import json
import hashlib
from pathlib import Path
from unittest import mock

from btctl_core import ConfigError, DeploymentPlan, InstallConfig, ReleaseIdentity, StateStore
from btctl_engine import EngineJournalStore
from btctl_lifecycle import DeploymentDoctor
from btctl_reconfigure import ProviderReconfigurer
from btctl_unraid import InstallError, UnraidInstaller
from btctl_unraid import _environment_text, _write_private
from tests.python.test_btctl_unraid import FakeDocker, values
from btctl_compose import ComposeInstaller
from btctl_compose import _write_private_json
from tests.python.test_btctl_compose import FakeDocker as ComposeFakeDocker
from tests.python.test_btctl_compose import values as compose_values


class ReconfigureDocker(FakeDocker):
    def __init__(self, *, fail_first_provider_probe: bool = False):
        super().__init__()
        self.fail_first_provider_probe = fail_first_provider_probe
        self.provider_probes = 0

    def probe_providers(self, container):
        self.calls.append(("probe_providers", container))
        self.provider_probes += 1
        if self.fail_first_provider_probe and self.provider_probes == 1:
            raise InstallError("configured provider probe failed")


class UniqueIdReconfigureDocker(ReconfigureDocker):
    def create_container(self, spec):
        super().create_container(spec)
        self.containers[spec.name]["Id"] += f"-{len(self.calls)}"


class ReconfigureComposeDocker(ComposeFakeDocker):
    def probe_providers(self, container):
        self.calls.append(("probe_providers", container))

    def compose_recreate_service(self, document, project, service):
        self.calls.append(("compose_recreate_service", str(document), project, service))
        payload = json.loads(Path(document).read_text(encoding="utf-8"))
        proxy_name = payload["services"]["proxy"]["container_name"]
        proxy = copy.deepcopy(self.containers[proxy_name])
        self.compose_up(document, project)
        self.containers[proxy_name] = proxy


class CleanupFailReconfigurer(ProviderReconfigurer):
    def __init__(self, docker):
        super().__init__(docker)
        self.fail_cleanup = True

    def _cleanup(self, paths):
        if self.fail_cleanup:
            self.fail_cleanup = False
            raise OSError("synthetic crash after state commit")
        super()._cleanup(paths)


class PartialCleanupFailReconfigurer(ProviderReconfigurer):
    def __init__(self, docker, *, delete_count: int):
        super().__init__(docker)
        self.delete_count = delete_count

    def _cleanup(self, paths):
        for key in ("old", "new")[: self.delete_count]:
            try:
                paths[key].unlink()
            except FileNotFoundError:
                pass
        raise OSError("synthetic interruption during snapshot cleanup")


class ProviderReconfigureTests(unittest.TestCase):
    def setUp(self):
        self.identity = ReleaseIdentity.from_checkout(
            version="2.3.0-rc.1", sha="e" * 40, clean=True
        )

    def installed(
        self,
        root: Path,
        docker: ReconfigureDocker,
        *,
        old_key: str = "old-openai-secret",
    ):
        old_values = values(root, reader="kavita")
        old_values.update(
            {
                "LLM_PROVIDER": "openai",
                "LLM_MODEL": "gpt-4.1-mini",
                "LLM_API_KEY": old_key,
                "BT_LOCAL_URL": "",
            }
        )
        old_config = InstallConfig.from_mapping(old_values, self.identity)
        old_plan = DeploymentPlan.from_config(old_config)
        def prepare(path: Path):
            path.mkdir(parents=True, exist_ok=True)
            path.chmod(0o700)

        state = UnraidInstaller(docker, prepare_data=prepare).install(
            old_config, old_plan, root
        )
        return old_values, old_config, old_plan, state

    def new_config(self, old_values: dict[str, str]):
        new_values = {
            **old_values,
            "LLM_PROVIDER": "gemini",
            "LLM_MODEL": "gemini-3.5-flash-lite",
            "LLM_API_KEY": "new-gemini-secret",
            "LLM_FALLBACK_PROVIDER": "local",
            "LLM_FALLBACK_MODEL": "gemma4-12b",
            "BT_LOCAL_URL": "http://host.docker.internal:2819/v1/chat/completions",
        }
        config = InstallConfig.from_mapping(new_values, self.identity)
        return config, DeploymentPlan.from_config(config)

    def rotated_key_config(self, old_values: dict[str, str]):
        new_values = {**old_values, "LLM_API_KEY": "rotated-openai-secret"}
        config = InstallConfig.from_mapping(new_values, self.identity)
        return config, DeploymentPlan.from_config(config)

    def seed_engine_journal(self, config, state, status):
        state_path = Path(config.state_dir) / "state.json"
        state_sha256 = hashlib.sha256(state_path.read_bytes()).hexdigest()
        EngineJournalStore.for_config(config).save(
            {
                "install_name": config.install_name,
                "install_id": state.install_id,
                "topology": "split",
                "install_profile": config.install_profile,
                "attempt": 1,
                "status": status,
                "phase": "prepared",
                "prior": {
                    "engine": "python",
                    "version": state.version,
                    "revision": state.revision,
                    "image": state.image,
                    "image_id": "sha256:" + "a" * 64,
                    "state_sha256": state_sha256,
                },
                "target": {
                    "engine": "rust",
                    "version": config.identity.version,
                    "revision": config.identity.sha,
                    "image": config.image,
                    "image_id": "",
                    "state_sha256": "",
                },
                "artifacts": {
                    "state.json": {"path": str(state_path), "sha256": state_sha256}
                },
                "snapshots": {},
                "error": "",
            }
        )

    @staticmethod
    def seed_key_rotation_journal(reconfigurer, config, plan, old_state, status):
        (
            _state,
            api,
            _proxy,
            _current,
            target,
            paths,
        ) = reconfigurer._load_current(config, plan)
        old_text = paths["active"].read_text(encoding="utf-8")
        new_text = _environment_text(target)
        _write_private(paths["old"], old_text)
        _write_private(paths["new"], new_text)
        reconfigurer._save_journal(
            paths["journal"],
            {
                "schema_version": 1,
                "status": status,
                "install_id": old_state.install_id,
                "old_config_fingerprint": old_state.config_fingerprint,
                "new_config_fingerprint": plan.config_fingerprint,
                "old_snapshot_sha256": hashlib.sha256(
                    old_text.encode("utf-8")
                ).hexdigest(),
                "new_snapshot_sha256": hashlib.sha256(
                    new_text.encode("utf-8")
                ).hexdigest(),
                "role": "api",
                "credentials_changed": True,
                "custom_endpoint_changed": False,
                "old_api_id": api["Id"],
                "new_api_id": None,
            },
        )
        return paths

    def test_preview_is_provider_only_and_never_discloses_credentials_or_urls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = ReconfigureDocker()
            old_values, _old_config, _old_plan, _state = self.installed(root, docker)
            config, plan = self.new_config(old_values)

            preview = ProviderReconfigurer(docker).preview(config, plan)

            encoded = repr(preview)
            self.assertEqual(preview["role"], "api")
            self.assertEqual(preview["from"]["provider"], "openai")
            self.assertEqual(preview["to"]["provider"], "gemini")
            self.assertNotIn("old-openai-secret", encoded)
            self.assertNotIn("new-gemini-secret", encoded)
            self.assertNotIn("host.docker.internal", encoded)

            changed = {**old_values, "BT_PROXY_PORT": "8399"}
            invalid = InstallConfig.from_mapping(changed, self.identity)
            with self.assertRaisesRegex(ConfigError, "provider-only"):
                ProviderReconfigurer(docker).preview(
                    invalid, DeploymentPlan.from_config(invalid)
                )

    def test_unraid_reconfigure_replaces_only_api_and_commits_new_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = ReconfigureDocker()
            old_values, _old_config, _old_plan, old_state = self.installed(root, docker)
            config, plan = self.new_config(old_values)
            proxy_name = str(plan.resources["proxy"]["name"])
            proxy_id = docker.containers[proxy_name]["Id"]

            state = ProviderReconfigurer(docker).reconfigure(config, plan)

            self.assertEqual(state.install_id, old_state.install_id)
            self.assertEqual(state.config_fingerprint, plan.config_fingerprint)
            self.assertEqual(docker.containers[proxy_name]["Id"], proxy_id)
            api_env = (Path(config.state_dir) / "api.env").read_text(encoding="utf-8")
            self.assertIn("LLM_PROVIDER=gemini", api_env)
            self.assertIn("LLM_FALLBACK_PROVIDER=local", api_env)
            self.assertNotIn("old-openai-secret", api_env)
            self.assertGreaterEqual(docker.provider_probes, 1)
            for filename in (
                "reconfigure.json",
                "api.env.reconfigure-old",
                "api.env.reconfigure-new",
            ):
                self.assertFalse((Path(config.state_dir) / filename).exists())

    def test_reconfigure_without_ipv6_grant_leaves_doctor_artifacts_current(self):
        # Optional provider keys absent from the desired environment must stay
        # absent: install and doctor never write an empty BT_LOCAL_ALLOWED_IPV6.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = ReconfigureDocker()
            old_values, _old_config, _old_plan, _state = self.installed(root, docker)
            config, plan = self.new_config(old_values)

            ProviderReconfigurer(docker).reconfigure(config, plan)

            api_env = (Path(config.state_dir) / "api.env").read_text(encoding="utf-8")
            self.assertNotIn("BT_LOCAL_ALLOWED_IPV6", api_env)
            report = DeploymentDoctor(docker).run(config, plan)
            artifacts = next(
                check for check in report.checks if check["name"] == "artifacts"
            )
            self.assertEqual(artifacts["status"], "ok", report.to_dict())

    def test_credential_only_rotation_uses_private_state_not_public_fingerprint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = ReconfigureDocker()
            old_values, _old_config, _old_plan, old_state = self.installed(root, docker)
            config, plan = self.rotated_key_config(old_values)

            self.assertEqual(old_state.config_fingerprint, plan.config_fingerprint)
            state = ProviderReconfigurer(docker).reconfigure(config, plan)

            self.assertEqual(state.config_fingerprint, old_state.config_fingerprint)
            api_env = (Path(config.state_dir) / "api.env").read_text(encoding="utf-8")
            self.assertIn("rotated-openai-secret", api_env)
            self.assertNotIn("old-openai-secret", api_env)

    def test_prepared_key_rotation_crash_rolls_back_then_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = ReconfigureDocker()
            old_values, _old_config, _old_plan, old_state = self.installed(root, docker)
            config, plan = self.rotated_key_config(old_values)
            reconfigurer = ProviderReconfigurer(docker)
            paths = self.seed_key_rotation_journal(
                reconfigurer, config, plan, old_state, "prepared"
            )

            state = reconfigurer.reconfigure(config, plan)

            self.assertEqual(state.config_fingerprint, old_state.config_fingerprint)
            self.assertIn(
                "rotated-openai-secret",
                paths["active"].read_text(encoding="utf-8"),
            )
            self.assertFalse(paths["journal"].exists())

    def test_key_rotation_crash_after_api_removal_rolls_back_then_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = ReconfigureDocker()
            old_values, _old_config, _old_plan, old_state = self.installed(root, docker)
            config, plan = self.rotated_key_config(old_values)
            reconfigurer = ProviderReconfigurer(docker)
            paths = self.seed_key_rotation_journal(
                reconfigurer, config, plan, old_state, "replacing"
            )
            reconfigurer._remove_owned_api(
                config, old_state, str(plan.resources["api"]["name"])
            )

            state = reconfigurer.reconfigure(config, plan)

            self.assertEqual(state.config_fingerprint, old_state.config_fingerprint)
            self.assertIn(
                "rotated-openai-secret",
                paths["active"].read_text(encoding="utf-8"),
            )
            self.assertFalse(paths["journal"].exists())

    def test_key_rotation_crash_after_state_commit_finishes_new_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = ReconfigureDocker()
            old_values, _old_config, _old_plan, old_state = self.installed(root, docker)
            config, plan = self.rotated_key_config(old_values)

            with self.assertRaisesRegex(InstallError, "committed"):
                CleanupFailReconfigurer(docker).reconfigure(config, plan)

            state = ProviderReconfigurer(docker).reconfigure(config, plan)
            self.assertEqual(state.config_fingerprint, old_state.config_fingerprint)
            self.assertIn(
                "rotated-openai-secret",
                (Path(config.state_dir) / "api.env").read_text(encoding="utf-8"),
            )
            self.assertFalse(
                (Path(config.state_dir) / "reconfigure.json").exists()
            )

    def test_committed_cleanup_recovers_after_each_snapshot_deletion(self):
        for delete_count in (1, 2):
            with (
                self.subTest(delete_count=delete_count),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                docker = ReconfigureDocker()
                old_values, _old_config, _old_plan, old_state = self.installed(
                    root, docker
                )
                config, plan = self.rotated_key_config(old_values)

                with self.assertRaisesRegex(InstallError, "committed"):
                    PartialCleanupFailReconfigurer(
                        docker, delete_count=delete_count
                    ).reconfigure(config, plan)

                state = ProviderReconfigurer(docker).reconfigure(config, plan)

                self.assertEqual(state.install_id, old_state.install_id)
                self.assertIn(
                    "rotated-openai-secret",
                    (Path(config.state_dir) / "api.env").read_text(encoding="utf-8"),
                )
                for filename in (
                    "reconfigure.json",
                    "api.env.reconfigure-old",
                    "api.env.reconfigure-new",
                ):
                    self.assertFalse((Path(config.state_dir) / filename).exists())

    def test_raw_credential_artifact_survives_preview_apply_and_recovery(self):
        sentinel = "dollar=$HOME $$ hash=# quotes='\" slash=\\ equals=a=b spaces=x y"
        replacement = "next='quoted' slash=\\ with spaces=x y equals=a=b"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = ReconfigureDocker()
            old_values, _old_config, _old_plan, old_state = self.installed(
                root, docker, old_key=sentinel
            )
            new_values = {
                **old_values,
                "LLM_PROVIDER": "gemini",
                "LLM_MODEL": "gemini-3.5-flash-lite",
                "LLM_API_KEY": replacement,
                "LLM_FALLBACK_PROVIDER": "local",
                "LLM_FALLBACK_MODEL": "gemma4-12b",
                "BT_LOCAL_URL": "http://host.docker.internal:2819/v1/chat/completions",
            }
            config = InstallConfig.from_mapping(new_values, self.identity)
            plan = DeploymentPlan.from_config(config)
            reconfigurer = ProviderReconfigurer(docker)

            preview = reconfigurer.preview(config, plan)
            self.assertNotIn(sentinel, repr(preview))
            self.assertNotIn(replacement, repr(preview))

            with self.assertRaisesRegex(InstallError, "committed"):
                PartialCleanupFailReconfigurer(docker, delete_count=1).reconfigure(
                    config, plan
                )
            state = reconfigurer.reconfigure(config, plan)

            live = docker.containers[str(plan.resources["api"]["name"])]
            environment = dict(
                entry.split("=", 1) for entry in live["Config"]["Env"]
            )
            self.assertEqual(state.install_id, old_state.install_id)
            self.assertEqual(environment["LLM_API_KEY"], replacement)
            self.assertFalse((Path(config.state_dir) / "reconfigure.json").exists())

    def test_interrupted_cutover_is_rolled_back_before_a_fresh_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = ReconfigureDocker()
            old_values, _old_config, _old_plan, old_state = self.installed(root, docker)
            config, plan = self.new_config(old_values)
            reconfigurer = ProviderReconfigurer(docker)
            (
                _state,
                _api,
                _proxy,
                _current,
                target,
                paths,
            ) = reconfigurer._load_current(config, plan)
            old_text = paths["active"].read_text(encoding="utf-8")
            new_text = _environment_text(target)
            _write_private(paths["old"], old_text)
            _write_private(paths["new"], new_text)
            _write_private(paths["active"], new_text)
            reconfigurer._save_journal(
                paths["journal"],
                {
                    "schema_version": 1,
                    "status": "replacing",
                    "install_id": old_state.install_id,
                    "old_config_fingerprint": old_state.config_fingerprint,
                    "new_config_fingerprint": plan.config_fingerprint,
                    "old_snapshot_sha256": hashlib.sha256(
                        old_text.encode("utf-8")
                    ).hexdigest(),
                    "new_snapshot_sha256": hashlib.sha256(
                        new_text.encode("utf-8")
                    ).hexdigest(),
                    "role": "api",
                    "credentials_changed": True,
                    "custom_endpoint_changed": False,
                    "old_api_id": old_state.resources["api"]["id"],
                    "new_api_id": None,
                },
            )

            state = reconfigurer.reconfigure(config, plan)

            self.assertEqual(state.config_fingerprint, plan.config_fingerprint)
            self.assertGreaterEqual(docker.provider_probes, 2)
            self.assertIn(
                "LLM_PROVIDER=gemini",
                paths["active"].read_text(encoding="utf-8"),
            )
            self.assertFalse(paths["journal"].exists())

    def test_rollback_cleanup_can_resume_after_snapshot_deletion(self):
        for recovering in (False, True):
            with self.subTest(recovering=recovering), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                docker = ReconfigureDocker(fail_first_provider_probe=not recovering)
                old_values, _, _, old_state = self.installed(root, docker)
                config, plan = self.rotated_key_config(old_values)
                interrupted = PartialCleanupFailReconfigurer(docker, delete_count=2)
                if recovering:
                    self.seed_key_rotation_journal(interrupted, config, plan, old_state, "replacing")
                with self.assertRaises((InstallError, OSError)):
                    interrupted.reconfigure(config, plan)
                paths = interrupted._artifact_paths(config)
                self.assertFalse(paths["old"].exists())
                self.assertTrue(paths["journal"].exists())
                result = ProviderReconfigurer(docker).reconfigure(config, plan)
                self.assertEqual(result.config_fingerprint, plan.config_fingerprint)
                self.assertIn("LLM_API_KEY=rotated-openai-secret", paths["active"].read_text())
                self.assertFalse(paths["journal"].exists())

    def test_state_save_after_replace_preserves_verified_new_deployment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = UniqueIdReconfigureDocker()
            old_values, _, _, old_state = self.installed(root, docker)
            config, plan = self.rotated_key_config(old_values)
            reconfigurer = ProviderReconfigurer(docker)
            save = StateStore.save

            def save_then_fail(store, state):
                save(store, state)
                if state.resources["api"]["id"] != old_state.resources["api"]["id"]:
                    raise OSError("synthetic post-replace fsync failure")

            with mock.patch.object(StateStore, "save", autospec=True, side_effect=save_then_fail):
                with self.assertRaisesRegex(InstallError, "finalization is pending; rerun"):
                    reconfigurer.reconfigure(config, plan)
            paths = reconfigurer._artifact_paths(config)
            journal = reconfigurer._load_journal(config, paths["journal"])
            self.assertEqual(journal["status"], "verified")
            # Older implementations could write rollback-failed despite the
            # state commit. Recover only after verifying the new live runtime.
            journal["status"] = "rollback-failed"
            reconfigurer._save_journal(paths["journal"], journal)
            recovered, committed = reconfigurer._recover_if_needed(config, plan)
            self.assertTrue(committed)
            self.assertEqual(recovered.resources["api"]["id"], journal["new_api_id"])
            self.assertFalse(paths["journal"].exists())

    def test_failed_verified_journal_write_is_not_reported_as_committed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = UniqueIdReconfigureDocker(fail_first_provider_probe=True)
            old_values, _, _, _ = self.installed(root, docker)
            config, plan = self.rotated_key_config(old_values)
            reconfigurer = ProviderReconfigurer(docker)
            save = reconfigurer._save_journal

            def fail_verified(path, journal):
                if journal["status"] == "rollback-verified":
                    raise OSError("journal unavailable")
                save(path, journal)

            with mock.patch.object(reconfigurer, "_save_journal", side_effect=fail_verified):
                with self.assertRaisesRegex(InstallError, "automatic rollback both failed"):
                    reconfigurer.reconfigure(config, plan)
            paths = reconfigurer._artifact_paths(config)
            self.assertEqual(reconfigurer._load_journal(config, paths["journal"])["status"],
                             "rollback-failed")
            self.assertTrue(paths["old"].exists())
            restored, committed = reconfigurer._recover_if_needed(config, plan)
            self.assertFalse(committed)
            self.assertFalse(paths["journal"].exists())
            self.assertEqual(restored.config_fingerprint, StateStore(Path(config.state_dir)).load().config_fingerprint)

    def test_rollback_verified_recovers_after_state_save_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = UniqueIdReconfigureDocker(fail_first_provider_probe=True)
            old_values, _, _, old_state = self.installed(root, docker)
            config, plan = self.rotated_key_config(old_values)
            reconfigurer = ProviderReconfigurer(docker)
            with mock.patch.object(StateStore, "save", side_effect=OSError("state unavailable")):
                with self.assertRaisesRegex(InstallError, "finalization is pending"):
                    reconfigurer.reconfigure(config, plan)
            paths = reconfigurer._artifact_paths(config)
            journal = reconfigurer._load_journal(config, paths["journal"])
            self.assertEqual(journal["status"], "rollback-verified")
            self.assertEqual(StateStore(Path(config.state_dir)).load(), old_state)
            restored, committed = reconfigurer._recover_if_needed(config, plan)
            self.assertFalse(committed)
            self.assertEqual(restored.resources["api"]["id"], journal["restored_api_id"])
            self.assertFalse(paths["journal"].exists())

    def test_rollback_recovery_checks_active_environment_and_live_identity(self):
        for scenario in ("legacy", "wrong-container", "wrong-environment"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                docker = UniqueIdReconfigureDocker(fail_first_provider_probe=True)
                old_values, _, _, _ = self.installed(root, docker)
                config, plan = self.rotated_key_config(old_values)
                interrupted = PartialCleanupFailReconfigurer(docker, delete_count=2)
                with self.assertRaises(InstallError):
                    interrupted.reconfigure(config, plan)
                paths = interrupted._artifact_paths(config)
                journal = interrupted._load_journal(config, paths["journal"])
                reconfigurer = ProviderReconfigurer(docker)
                if scenario == "legacy":
                    journal["status"] = "rolling-back"
                    journal.pop("restored_api_id")
                    reconfigurer._save_journal(paths["journal"], journal)
                    restored, committed = reconfigurer._recover_if_needed(config, plan)
                    self.assertFalse(committed)
                    self.assertEqual(restored.config_fingerprint, journal["old_config_fingerprint"])
                    self.assertFalse(paths["journal"].exists())
                elif scenario == "wrong-container":
                    docker.containers[str(plan.resources["api"]["name"])]["Id"] = "different-id"
                    with self.assertRaisesRegex(InstallError, "identity does not match"):
                        reconfigurer._recover_if_needed(config, plan)
                    self.assertTrue(paths["journal"].exists())
                else:
                    _write_private(paths["active"], paths["active"].read_text() + "# changed\n")
                    with self.assertRaisesRegex(InstallError, "differs from the verified snapshot"):
                        reconfigurer._recover_if_needed(config, plan)
                    self.assertTrue(paths["journal"].exists())

    def test_failed_new_provider_probe_restores_old_runtime_and_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = ReconfigureDocker(fail_first_provider_probe=True)
            old_values, old_config, old_plan, old_state = self.installed(root, docker)
            config, plan = self.new_config(old_values)
            proxy_name = str(plan.resources["proxy"]["name"])
            proxy_id = docker.containers[proxy_name]["Id"]

            with self.assertRaisesRegex(InstallError, "rolled back"):
                ProviderReconfigurer(docker).reconfigure(config, plan)

            restored = StateStore(Path(config.state_dir)).load()
            self.assertEqual(restored.config_fingerprint, old_state.config_fingerprint)
            self.assertEqual(restored.install_id, old_state.install_id)
            self.assertEqual(docker.containers[proxy_name]["Id"], proxy_id)
            api_env = (Path(config.state_dir) / "api.env").read_text(encoding="utf-8")
            self.assertIn("LLM_PROVIDER=openai", api_env)
            self.assertIn("old-openai-secret", api_env)
            self.assertNotIn("new-gemini-secret", api_env)
            self.assertGreaterEqual(docker.provider_probes, 2)
            self.assertEqual(old_config.public_contract(), old_config.public_contract())
            self.assertEqual(old_plan.config_fingerprint, restored.config_fingerprint)

    def test_compose_reconfigure_recreates_only_api_service(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old_values = compose_values(root, reader="kavita")
            old_config = InstallConfig.from_mapping(old_values, self.identity)
            old_plan = DeploymentPlan.from_config(old_config)
            docker = ReconfigureComposeDocker()
            old_state = ComposeInstaller(docker).install(old_config, old_plan, root)
            new_values = {
                **old_values,
                "LLM_PROVIDER": "gemini",
                "LLM_MODEL": "gemini-3.5-flash-lite",
                "LLM_API_KEY": "compose-gemini-secret",
                "LLM_FALLBACK_PROVIDER": "local",
                "LLM_FALLBACK_MODEL": "gemma4-12b",
            }
            config = InstallConfig.from_mapping(new_values, self.identity)
            plan = DeploymentPlan.from_config(config)
            proxy_name = str(plan.resources["proxy"]["name"])
            proxy_id = docker.containers[proxy_name]["Id"]

            state = ProviderReconfigurer(docker).reconfigure(config, plan)

            self.assertEqual(state.install_id, old_state.install_id)
            self.assertEqual(state.config_fingerprint, plan.config_fingerprint)
            self.assertEqual(docker.containers[proxy_name]["Id"], proxy_id)
            self.assertIn(
                "compose-gemini-secret",
                (Path(config.state_dir) / "api.env").read_text(
                    encoding="utf-8"
                ),
            )
            self.assertNotIn(
                "compose-gemini-secret",
                (Path(config.state_dir) / "deployment.compose.json").read_text(
                    encoding="utf-8"
                ),
            )
            self.assertIn(
                ("probe_providers", str(plan.resources["api"]["name"])),
                docker.calls,
            )

    def test_compose_reconfigure_rejects_tampered_document_before_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old_values = compose_values(root, reader="kavita")
            old_config = InstallConfig.from_mapping(old_values, self.identity)
            old_plan = DeploymentPlan.from_config(old_config)
            docker = ReconfigureComposeDocker()
            ComposeInstaller(docker).install(old_config, old_plan, root)
            new_values = {
                **old_values,
                "LLM_PROVIDER": "gemini",
                "LLM_MODEL": "gemini-3.5-flash-lite",
                "LLM_API_KEY": "new-private-value",
                "BT_LOCAL_URL": "",
            }
            config = InstallConfig.from_mapping(new_values, self.identity)
            plan = DeploymentPlan.from_config(config)
            state_dir = Path(config.state_dir)
            compose_path = state_dir / "deployment.compose.json"
            document = json.loads(compose_path.read_text(encoding="utf-8"))
            document["services"]["api"]["read_only"] = False
            _write_private_json(compose_path, document)
            old_environment = (state_dir / "api.env").read_bytes()
            calls_before = len(docker.calls)

            with self.assertRaisesRegex(InstallError, "does not match the plan"):
                ProviderReconfigurer(docker).reconfigure(config, plan)

            new_calls = docker.calls[calls_before:]
            self.assertFalse(
                [call for call in new_calls if call[0].startswith("compose_")]
            )
            self.assertEqual((state_dir / "api.env").read_bytes(), old_environment)
            self.assertFalse((state_dir / "reconfigure.json").exists())

    def test_preview_and_reconfigure_refused_while_engine_switch_recorded(self):
        refusal = (
            "reconfigure is refused while an engine switch is recorded; "
            "run rollback-engine first"
        )
        for status in ("switching", "switched", "rolling-back"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                docker = ReconfigureDocker()
                old_values, _old_config, _old_plan, old_state = self.installed(root, docker)
                config, plan = self.new_config(old_values)
                self.seed_engine_journal(config, old_state, status)
                active_before = (Path(config.state_dir) / "api.env").read_bytes()
                calls_before = len(docker.calls)
                reconfigurer = ProviderReconfigurer(docker)

                with self.assertRaises(ConfigError) as raised:
                    reconfigurer.preview(config, plan)
                self.assertEqual(str(raised.exception), refusal)
                with self.assertRaises(ConfigError) as raised:
                    reconfigurer.reconfigure(config, plan)
                self.assertEqual(str(raised.exception), refusal)

                self.assertEqual(docker.calls[calls_before:], [])
                self.assertEqual(
                    (Path(config.state_dir) / "api.env").read_bytes(), active_before
                )
                self.assertFalse(
                    (Path(config.state_dir) / "reconfigure.json").exists()
                )

    def test_preview_and_reconfigure_permitted_without_switch_or_after_rollback(self):
        for status in (None, "rolled-back"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                docker = ReconfigureDocker()
                old_values, _old_config, _old_plan, old_state = self.installed(root, docker)
                config, plan = self.rotated_key_config(old_values)
                if status is not None:
                    self.seed_engine_journal(config, old_state, status)
                reconfigurer = ProviderReconfigurer(docker)

                preview = reconfigurer.preview(config, plan)
                self.assertEqual(preview["status"], "planned")

                state = reconfigurer.reconfigure(config, plan)
                self.assertEqual(state.install_id, old_state.install_id)
                self.assertIn(
                    "LLM_API_KEY=rotated-openai-secret",
                    (Path(config.state_dir) / "api.env").read_text(encoding="utf-8"),
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
