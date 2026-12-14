"""ADR-025: journaled engine switch, rollback and the journal-backed engine policy."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest import mock

import btctl
from btctl_compose import ComposeInstaller, InstallError, _completed_uninstall_for_reinstall
from btctl_core import (
    LABEL_ENGINE_KEY,
    LABEL_REVISION_KEY,
    ConfigError,
    DeploymentPlan,
    InstallConfig,
    ReleaseIdentity,
    is_lower_release_version,
    stable_engine_for_version,
)
from btctl_docker import DockerCLI, DockerCommandError
from btctl_engine import (
    EngineJournalStore,
    archive_stale_engine_journal,
    cross_major_refusal,
    engine_policy_error,
    is_fresh_v3_install,
    engine_journal_may_record_install,
    journal_records_v2_origin_for_install,
    resolve_engine,
    resolve_existing_engine,
)
from btctl_engine_switch import (
    EngineSwitch,
    host_manifest,
    ownership_problems,
    parse_manifest,
)
from btctl_hub import (
    HubInstallConfig,
    HubPlan,
    HubState,
    HubStateStore,
    HubTopologyMigration,
    _verify_completed_hub_state,
)
from btctl_lifecycle import DeploymentDoctor
from tests.python.test_btctl_compose import FakeDocker, values
from tests.python.test_btctl_hub import TopologyDocker, hub_values, split_source
from tests.python.test_btctl_unraid import FakeDocker as UnraidFakeDocker
from tests.python.test_btctl_unraid import values as unraid_values

PRIOR = ReleaseIdentity(version="2.5.3", sha="1" * 40)
TARGET = ReleaseIdentity(version="2.5.3", sha="2" * 40)
V3 = ReleaseIdentity(version="3.0.0", sha="3" * 40)
V3_NEXT = ReleaseIdentity(version="3.0.1", sha="4" * 40)
V2_NEXT = ReleaseIdentity(version="2.5.4", sha="5" * 40)
PYTHON = {"io.book-translator.engine": "python", "io.book-translator.admin-abi": "1"}
RUST = {"io.book-translator.engine": "rust", "io.book-translator.admin-abi": "1"}


def manifest_text(path: Path) -> str:
    return "".join(
        " ".join(str(value) for value in entry.to_list()) + "\n"
        for entry in host_manifest(Path(path)).values()
    )


class DataHelpers:
    """Host-side models of the busybox data helpers."""

    fail_snapshot = 0

    def data_manifest(self, image_id, path):
        self.calls.append(("data_manifest", image_id))
        return "".join(
            line for line in manifest_text(path).splitlines(keepends=True)
            if not any(line.rstrip().endswith(".db" + s) for s in ("-wal", "-shm", "-journal"))
        )

    def snapshot_data(self, image_id, path, destination):
        self.calls.append(("snapshot_data", image_id, destination.name))
        if self.fail_snapshot:
            self.fail_snapshot -= 1
            destination.mkdir()
            raise DockerCommandError("Docker run failed")
        text = manifest_text(path)
        shutil.copytree(path, destination, symlinks=True)
        for item in [destination, *destination.rglob("*")]:
            item.chmod(0o700 if item.is_dir() else 0o600)
        return text

    def restore_data(self, image_id, path, snapshot, ownership):
        self.calls.append(("restore_data", image_id))
        for child in Path(path).iterdir():
            shutil.rmtree(child) if child.is_dir() else child.unlink()
        shutil.copytree(snapshot, path, dirs_exist_ok=True)
        for mode, _uid, _gid, relative in ownership:
            (Path(path) / relative).chmod(int(mode, 8))


class EngineDocker(DataHelpers, FakeDocker):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.counter = 0
        self.fail_rust_health = False
        self.fail_build = False
        self.activation_images = []

    def _next(self, prefix):
        self.counter += 1
        return f"{prefix}-{self.counter}"

    def build_image(self, repository, image, labels, *, dockerfile="Dockerfile"):
        self.calls.append(("build_image", image, dockerfile))
        if self.fail_build:
            raise InstallError("build failed")
        identifier = "sha256:" + hashlib.sha256(image.encode()).hexdigest()
        engine = RUST if dockerfile == "Dockerfile.rust" else PYTHON
        payload = {"Id": identifier, "Config": {"Labels": {**labels, **engine}}}
        self.images[image] = payload
        self.images[identifier] = payload

    def compose_up(self, document, project):
        super().compose_up(document, project)
        payload = json.loads(Path(document).read_text(encoding="utf-8"))
        self.activation_images.extend(service["image"] for service in payload["services"].values())
        network = self.networks[payload["networks"]["private"]["name"]]
        network["Id"] = self._next("network")
        for service in payload["services"].values():
            container = self.containers[service["container_name"]]
            container["Id"] = self._next(service["container_name"])
            container["Image"] = self.images[service["image"]]["Id"]

    def wait_healthy(self, names, timeout_seconds):
        self.calls.append(("wait_healthy", tuple(names)))
        for name in names:
            image = self.containers[name]["Config"]["Image"]
            if self.fail_rust_health and self.images[image]["Config"]["Labels"].items() >= RUST.items():
                raise InstallError("health check failed")

    def stop_container(self, name, timeout_seconds=30):
        self.__dict__.setdefault("stop_budgets", {})[name] = timeout_seconds
        self.calls.append(("stop_container", name))
        self.containers[name]["State"]["Status"] = "exited"

    def start_container(self, name):
        self.calls.append(("start_container", name))
        self.containers[name]["State"] = {"Status": "running", "Health": {"Status": "healthy"}}

    def remove_container(self, name):
        self.calls.append(("remove_container", name))
        self.containers.pop(name, None)

    def remove_network(self, name):
        self.calls.append(("remove_network", name))
        self.networks.pop(name, None)

    def probe_providers(self, container):
        self.calls.append(("probe_providers", container))


def write_rows(database: Path, marker: str) -> None:
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA user_version = 2")
        connection.execute("CREATE TABLE IF NOT EXISTS translations_v2 (k TEXT PRIMARY KEY, v TEXT)")
        connection.execute("CREATE TABLE IF NOT EXISTS glossary_v1 (k TEXT)")
        connection.execute("CREATE TABLE IF NOT EXISTS feedback_v1 (k TEXT)")
        connection.execute("INSERT INTO translations_v2 VALUES (?, ?)", (marker, marker))
        connection.commit()
    database.chmod(0o640)


def rows(database: Path) -> list[str]:
    with closing(sqlite3.connect(database)) as connection:
        return [row[0] for row in connection.execute("SELECT k FROM translations_v2 ORDER BY k")]


class SplitEngineSwitchTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.repository = self.root / "checkout"
        self.repository.mkdir()
        self.prior = InstallConfig.from_mapping(values(self.root), PRIOR)
        self.target = InstallConfig.from_mapping(values(self.root), TARGET)
        self.docker = EngineDocker()
        self.installed = ComposeInstaller(self.docker).install(
            self.prior, DeploymentPlan.from_config(self.prior), self.repository
        )
        self.docker.networks["cwa-translate-test-private"]["Internal"] = True
        self.data = Path(self.prior.data_dir)
        write_rows(self.data / "translations.db", "before-switch")
        self.state_path = Path(self.prior.state_dir) / "state.json"
        self.prior_bytes = self.state_path.read_bytes()
        self.journal = EngineJournalStore.for_config(self.target)

    def tearDown(self):
        self.directory.cleanup()

    def switch(self, engine="rust"):
        return EngineSwitch(self.docker).switch(self.target, self.repository, engine=engine)

    def rollback(self, **kwargs):
        return EngineSwitch(self.docker).rollback(self.target, **kwargs)

    def doctor(self, config):
        return DeploymentDoctor(self.docker).run(config, DeploymentPlan.from_config(config))

    def assert_only_runtime_ids_changed(self):
        prior = json.loads(self.prior_bytes)
        current = json.loads(self.state_path.read_bytes())
        for name in ("api", "proxy", "private_network"):
            self.assertNotEqual(prior["resources"][name].pop("id"), current["resources"][name].pop("id"))
        self.assertEqual(prior, current)

    def test_switch_rollback_and_forward_again_retain_data_keys_and_identity(self):
        key = (self.data / "reader_session_key").read_bytes()
        state = self.switch()
        self.assertEqual(sorted(self.docker.stop_budgets.values()), [270, 270])
        self.assertEqual(state.install_id, self.installed.install_id)
        self.assertTrue(state.image.endswith("-rust"))
        self.assertEqual(state.revision, TARGET.sha)
        journal = self.journal.load()
        self.assertEqual(journal["status"], "switched")
        self.assertEqual(journal["prior"]["engine"], "python")
        self.assertEqual(journal["target"]["engine"], "rust")
        self.assertIn(("build_image", state.image, "Dockerfile.rust"), self.docker.calls)
        api = self.docker.containers["cwa-translate-test-api"]
        self.assertEqual(api["Image"], journal["target"]["image_id"])
        self.assertEqual((self.data / "reader_session_key").read_bytes(), key)
        self.assertEqual(sorted(os.listdir(self.prior.state_dir)), sorted(
            ["api.env", "deployment.compose.json", "proxy.env", "state.json"]))
        report = self.doctor(resolve_engine(self.target))
        self.assertTrue(report.ok, report.checks)
        snapshot = Path(journal["snapshots"]["switch"]["path"])
        self.assertEqual(rows(snapshot / "translations.db"), ["before-switch"])
        self.assertEqual(oct(snapshot.stat().st_mode & 0o777), "0o700")

        write_rows(self.data / "translations.db", "written-under-rust")
        restored = self.rollback()
        self.assertEqual(restored.image, self.prior.image)
        self.assert_only_runtime_ids_changed()
        self.assertEqual(self.journal.load()["status"], "rolled-back")
        self.assertEqual(rows(self.data / "translations.db"), ["before-switch", "written-under-rust"])
        self.assertEqual((self.data / "reader_session_key").read_bytes(), key)
        self.assertEqual(
            self.docker.containers["cwa-translate-test-api"]["Image"],
            self.journal.load()["prior"]["image_id"],
        )
        report = self.doctor(self.prior)
        self.assertTrue(report.ok, report.checks)
        self.assertEqual(resolve_engine(self.target).engine, "python")

        again = self.switch()
        self.assertEqual(again.image, state.image)
        self.assertEqual(self.journal.load()["attempt"], 2)
        self.assertEqual(self.journal.load()["status"], "switched")

    def test_a_target_health_failure_restarts_the_prior_image_on_identical_data(self):
        before = manifest_text(self.data)
        self.docker.fail_rust_health = True
        with self.assertRaisesRegex(InstallError, "health check failed"):
            self.switch()
        journal = self.journal.load()
        self.assertEqual(journal["status"], "switch-failed")
        self.assertIn("health check failed", journal["error"])
        self.assertEqual(self.docker.activation_images[-2:], [journal["prior"]["image_id"]] * 2)
        self.assertEqual(manifest_text(self.data), before)
        self.assert_only_runtime_ids_changed()
        self.assertEqual(
            self.docker.containers["cwa-translate-test-api"]["Image"], journal["prior"]["image_id"]
        )
        self.assertTrue(self.doctor(self.prior).ok)
        with self.assertRaisesRegex(InstallError, "no switched engine runtime"):
            self.rollback()
        self.docker.fail_rust_health = False
        self.assertEqual(self.switch().revision, TARGET.sha)

    def test_prepare_build_does_not_stop_or_restart_the_prior_containers(self):
        self.docker.calls.clear()
        self.docker.fail_build = True
        with self.assertRaisesRegex(InstallError, "build failed"):
            self.switch()
        self.assertFalse(any(call[0] in {"start_container", "stop_container", "snapshot_data"}
                             for call in self.docker.calls))
        self.assertEqual(self.journal.load()["status"], "switch-failed")
        self.assertEqual(self.state_path.read_bytes(), self.prior_bytes)
        self.assertEqual(
            self.docker.containers["cwa-translate-test-api"]["State"]["Status"], "running"
        )

    def test_build_rechecks_ownership_before_stop_and_uses_immutable_target(self):
        self.docker.calls.clear()
        self.docker.activation_images.clear()
        self.switch()
        actions = [call[0] for call in self.docker.calls]
        self.assertLess(actions.index("build_image"), actions.index("stop_container"))
        self.assertEqual(self.docker.activation_images, [self.journal.load()["target"]["image_id"]] * 2)
        self.docker.activation_images.clear()
        self.rollback()
        self.assertEqual(self.docker.activation_images, [self.journal.load()["prior"]["image_id"]] * 2)

    def test_identity_change_during_preparation_aborts_before_stop(self):
        original = self.docker.build_image

        def replace_container(*args, **kwargs):
            original(*args, **kwargs)
            self.docker.containers["cwa-translate-test-api"]["Id"] = "replacement"

        self.docker.calls.clear()
        with mock.patch.object(self.docker, "build_image", side_effect=replace_container):
            with self.assertRaisesRegex(InstallError, "does not match deployment state"):
                self.switch()
        self.assertFalse(any(call[0] in {"start_container", "stop_container", "snapshot_data"}
                             for call in self.docker.calls))

    def test_unknown_data_refuses_retention_and_the_snapshot_restore_discards_it(self):
        self.switch()
        write_rows(self.data / "translations.db", "written-under-rust")
        (self.data / "unexpected").write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(InstallError, "--restore-snapshot"):
            self.rollback()
        journal = self.journal.load()
        self.assertEqual(journal["status"], "switched")
        self.assertEqual(
            self.docker.containers["cwa-translate-test-api"]["State"]["Status"], "running"
        )
        self.rollback(restore_snapshot=True)
        self.assertFalse((self.data / "unexpected").exists())
        self.assertEqual(rows(self.data / "translations.db"), ["before-switch"])
        self.assertEqual(self.journal.load()["status"], "rolled-back")
        self.assertTrue(self.doctor(self.prior).ok)

    def test_an_unknown_table_or_changed_key_refuses_retention(self):
        for index, damage in enumerate(("table", "key")):
            with self.subTest(damage=damage):
                if index:
                    self.tearDown()
                    self.setUp()
                self.switch()
                if damage == "table":
                    with closing(sqlite3.connect(self.data / "translations.db")) as connection:
                        connection.execute("CREATE TABLE surprise (x)")
                        connection.commit()
                else:
                    (self.data / "reader_session_key").write_bytes(b"k" * 32)
                with self.assertRaisesRegex(InstallError, "cannot be retained"):
                    self.rollback()
                self.assertEqual(self.journal.load()["status"], "switched")
                # The suggested remedy must then work.
                self.rollback(restore_snapshot=True)
                self.assertEqual(self.journal.load()["status"], "rolled-back")
                self.assertEqual(rows(self.data / "translations.db"), ["before-switch"])
                self.assertTrue(self.doctor(self.prior).ok)

    def test_rollback_retains_preexisting_legacy_tables_without_merging_them(self):
        database = self.data / "translations.db"
        with closing(sqlite3.connect(database)) as connection:
            for table, marker in (("translations", "old primary"), ("translations_v1", "old draft")):
                connection.execute(f"CREATE TABLE {table} (cache_key TEXT PRIMARY KEY, source_text TEXT NOT NULL, source_lang TEXT NOT NULL, target_lang TEXT NOT NULL, translated_text TEXT NOT NULL, model TEXT NOT NULL, created_at TEXT NOT NULL, hit_count INTEGER NOT NULL DEFAULT 0)")
                connection.execute(f"INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?)",
                                   ("same-key", "old source", "English", "Spanish", marker, "legacy", "2026-01-01T00:00:00+00:00", 1))
            connection.commit()
        self.switch()
        tables = self.journal.load()["snapshots"]["switch"]["tables"]
        self.assertIn("translations", tables["./translations.db"])
        self.assertIn("translations_v1", tables["./translations.db"])
        write_rows(database, "written-under-rust")
        self.rollback()
        self.assertEqual(rows(database), ["before-switch", "written-under-rust"])
        with closing(sqlite3.connect(database)) as connection:
            for table, marker in (("translations", "old primary"), ("translations_v1", "old draft")):
                self.assertEqual(connection.execute(f"SELECT cache_key, translated_text FROM {table}").fetchall(),
                                 [("same-key", marker)])

    def test_rollback_refuses_retention_when_a_recorded_legacy_table_is_missing(self):
        database = self.data / "translations.db"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("CREATE TABLE translations (cache_key TEXT PRIMARY KEY, translated_text TEXT)")
            connection.execute("INSERT INTO translations VALUES (?,?)", ("old-key", "legacy row"))
            connection.commit()
        self.switch()
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("DROP TABLE translations")
            connection.commit()
        with self.assertRaisesRegex(InstallError, "--restore-snapshot"):
            self.rollback()
        self.assertEqual(self.journal.load()["status"], "switched")
        self.rollback(restore_snapshot=True)
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("SELECT * FROM translations").fetchall(), [("old-key", "legacy row")])

    def test_a_failed_rollback_copy_restarts_the_target_and_a_retry_succeeds(self):
        self.switch()
        self.docker.fail_snapshot = 1
        with self.assertRaises(DockerCommandError):
            self.rollback()
        self.assertEqual(self.journal.load()["status"], "switched")
        self.assertEqual(
            self.docker.containers["cwa-translate-test-api"]["State"]["Status"], "running"
        )
        self.rollback()
        self.assertEqual(self.journal.load()["status"], "rolled-back")

    def test_retry_after_prior_health_failure_retains_data(self):
        self.switch()
        write_rows(self.data / "translations.db", "under-rust")
        # The first restore has reached the old image but cannot establish
        # its health. The retry must complete, not rebuild or lose data.
        with mock.patch.object(self.docker, "wait_healthy",
                               side_effect=InstallError("prior health failed")):
            with self.assertRaisesRegex(InstallError, "prior health failed"):
                self.rollback()
        self.assertEqual(self.journal.load()["status"], "rolling-back")
        self.assertIn("prior health failed", self.journal.load()["error"])
        self.assertEqual(rows(self.data / "translations.db"), ["before-switch", "under-rust"])

        self.rollback()
        self.assertEqual(self.journal.load()["status"], "rolled-back")
        self.assert_only_runtime_ids_changed()
        self.assertEqual(rows(self.data / "translations.db"), ["before-switch", "under-rust"])
        self.assertTrue(self.doctor(self.prior).ok)

    def test_a_refusal_whose_target_restart_fails_says_so(self):
        self.switch()
        (self.data / "unexpected").write_text("x", encoding="utf-8")
        with mock.patch.object(self.docker, "start_container", side_effect=InstallError("start failed")):
            with self.assertRaises(InstallError) as caught:
                self.rollback()
        self.assertIn("the target could not be restarted: start failed", str(caught.exception))
        self.assertIn("--restore-snapshot", str(caught.exception))
        journal = self.journal.load()
        self.assertEqual(journal["status"], "rolling-back")
        self.assertIn("could not be restarted", journal["error"])

    def test_an_undeletable_work_copy_gets_a_fresh_snapshot_name(self):
        self.switch()
        self.docker.fail_snapshot = 1
        with mock.patch("btctl_engine_switch.shutil.rmtree"):
            with self.assertRaises(DockerCommandError):
                self.rollback()
        self.rollback()
        journal = self.journal.load()
        self.assertEqual(journal["snapshots"]["rollback-2"]["path"],
                         str(self.journal.attempt_directory(1) / "rollback-data-2"))

    def test_commas_in_mounted_paths_and_unexpected_artifact_paths_are_refused(self):
        comma = replace(self.target, backup_dir=str(self.root / "back,up"))
        with self.assertRaisesRegex(InstallError, "without commas"):
            EngineSwitch(self.docker).switch(comma, self.repository, engine="rust")
        self.switch()
        journal = self.journal.load()
        journal["artifacts"]["api.env"]["path"] = str(self.root / "elsewhere.env")
        self.journal.save(journal)
        with self.assertRaisesRegex(InstallError, "unexpected path"):
            self.rollback()
        self.assertFalse((self.root / "elsewhere.env").exists())

    def test_malformed_journals_are_refused(self):
        from btctl_engine import EngineJournalError, validate_journal

        self.switch()
        good = self.journal.load()
        for damage in (
            {"install_id": "../../x"},
            {"artifacts": {"state.json": {"path": "/x"}}},
            {"artifacts": {}},
            {"snapshots": {"switch": {"path": "/x"}}},
            {"phase": 3},
            {"status": "unknown"},
        ):
            with self.subTest(damage=damage):
                with self.assertRaises(EngineJournalError):
                    validate_journal({**good, **damage})

    def test_a_damaged_snapshot_is_refused_before_live_data_is_touched(self):
        self.switch()
        write_rows(self.data / "translations.db", "written-under-rust")
        attempt = self.journal.attempt_directory(1)
        (attempt / "switch-data" / "reader_session_key").unlink()
        with self.assertRaisesRegex(InstallError, "no longer matches"):
            self.rollback(restore_snapshot=True)
        self.assertNotIn("restore_data", [call[0] for call in self.docker.calls])
        self.assertEqual(rows(self.data / "translations.db"), ["before-switch", "written-under-rust"])
        self.assertTrue((self.data / "reader_session_key").exists())
        self.assertEqual(self.journal.load()["status"], "switched")

    def test_an_interrupted_switch_after_replacement_rolls_back(self):
        self.switch()
        journal = self.journal.load()
        journal.update(status="switching", phase="prior-removed")
        self.journal.save(journal)
        self.rollback()
        self.assert_only_runtime_ids_changed()
        self.assertTrue(self.doctor(self.prior).ok)

    def test_an_orphan_attempt_directory_does_not_block_the_next_switch(self):
        self.journal.ensure_directories()
        self.journal.attempt_directory(1).mkdir(mode=0o700)
        self.switch()
        self.assertEqual(self.journal.load()["attempt"], 2)

    def test_hard_linked_data_is_refused_before_the_prior_runtime_is_replaced(self):
        os.link(self.data / "translations.db", self.data / "linked.db")
        with self.assertRaisesRegex(InstallError, "extra hard links"):
            self.switch()
        self.assertEqual(self.journal.load()["status"], "switch-failed")
        self.assertEqual(self.state_path.read_bytes(), self.prior_bytes)
        self.assertNotIn("remove_container", [call[0] for call in self.docker.calls])

    def test_a_journal_from_an_earlier_install_never_applies_to_a_new_one(self):
        from btctl_lifecycle import RuntimeUninstaller

        self.switch()
        rust = resolve_engine(self.target)
        RuntimeUninstaller(self.docker).uninstall(rust, DeploymentPlan.from_config(rust))
        fresh = ComposeInstaller(self.docker).install(
            self.target, DeploymentPlan.from_config(self.target), self.repository
        )
        self.docker.networks["cwa-translate-test-private"]["Internal"] = True
        self.assertEqual(resolve_engine(self.target).engine, "python")
        self.assertTrue(self.doctor(self.target).ok)
        # The reinstall itself archives the earlier install's journal at
        # commit time; it no longer sits at the primary path.
        archived = self.journal.root / f"cwa-translate-test.{self.installed.install_id}"
        self.assertTrue((archived / "journal.json").is_file())
        self.assertFalse(self.journal.exists())
        archived_payload = json.loads((archived / "journal.json").read_text())
        self.assertRegex(
            engine_policy_error(rust, RUST, archived_payload["target"]["image_id"]),
            "recorded engine switch",
        )
        # A later switch of the new install writes a fresh journal and
        # leaves the archived evidence untouched.
        newer = InstallConfig.from_mapping(values(self.root), ReleaseIdentity(version="2.5.3", sha="3" * 40))
        EngineSwitch(self.docker).switch(newer, self.repository, engine="rust")
        self.assertEqual(self.journal.load()["install_id"], fresh.install_id)
        self.assertTrue((archived / "journal.json").is_file())

    def test_rollback_refuses_without_the_tagged_prior_image_and_never_rebuilds(self):
        self.switch()
        self.docker.images.pop(self.prior.image)
        builds = [call for call in self.docker.calls if call[0] == "build_image"]
        with self.assertRaisesRegex(InstallError, "never rebuilt"):
            self.rollback()
        self.assertEqual(builds, [call for call in self.docker.calls if call[0] == "build_image"])
        self.assertEqual(self.journal.load()["status"], "switched")

    def test_rollback_refuses_a_stopped_switched_runtime_and_runs_once_started(self):
        # A stopped switched runtime is what topology migration leaves behind;
        # resurrecting its prior next to a hub would fork the data.
        self.switch()
        api = self.docker.containers["cwa-translate-test-api"]
        api["State"]["Status"] = "exited"
        with self.assertRaisesRegex(InstallError, "switched runtime is stopped"):
            self.rollback()
        self.assertEqual(self.journal.load()["status"], "switched")
        self.assertEqual(api["Image"], self.journal.load()["target"]["image_id"])
        # unless-stopped keeps a crashing target restarting: rollback stays available.
        api["State"]["Status"] = "restarting"
        restored = self.rollback()
        self.assertEqual(restored.image, self.prior.image)

    def test_switch_refusals(self):
        with self.assertRaisesRegex(InstallError, "already runs"):
            EngineSwitch(self.docker).switch(self.prior, self.repository, engine="python")
        changed = InstallConfig.from_mapping({**values(self.root), "LLM_MODEL": "other"}, TARGET)
        with self.assertRaisesRegex(InstallError, "keep the configuration"):
            EngineSwitch(self.docker).switch(changed, self.repository, engine="rust")
        self.switch()
        with self.assertRaisesRegex(InstallError, "run rollback-engine first"):
            self.switch(engine="python")

    def test_the_engine_policy_admits_rust_only_as_the_recorded_runtime(self):
        rust_config = replace(self.target, engine="rust")
        image = "sha256:" + "b" * 64
        self.assertIsNone(engine_policy_error(self.target, PYTHON, image))
        self.assertIsNone(engine_policy_error(self.target, {}, image))
        self.assertRegex(engine_policy_error(self.target, RUST, image), "not supported")
        self.assertRegex(engine_policy_error(rust_config, RUST, image), "recorded engine switch")
        self.assertRegex(engine_policy_error(rust_config, PYTHON, image), "not supported")
        self.switch()
        recorded = self.journal.load()["target"]["image_id"]
        self.assertIsNone(engine_policy_error(rust_config, RUST, recorded))
        self.assertRegex(engine_policy_error(rust_config, RUST, image), "recorded engine switch")
        self.assertEqual(resolve_engine(self.target).engine, "rust")
        self.assertEqual(resolve_engine(self.prior).engine, "python")
        # A fresh install never resolves the journal and refuses the Rust image.
        with self.assertRaisesRegex(InstallError, "not supported"):
            ComposeInstaller(self.docker)._verify_image(
                self.target, self.docker.inspect_image(recorded)
            )

    def test_manifest_parsing_and_ownership_rules(self):
        text = manifest_text(self.data)
        entries = parse_manifest(text)
        self.assertEqual(ownership_problems(entries, entries), [])
        for bad in ("f 600 0 0 1 1 nothex ./x\n", "d 700 0 0 2 0 - ./a b\n", "x\n",
                    "d 700 0 0 2 0 - ./..\n"):
            with self.assertRaises(InstallError):
                parse_manifest(text + bad)
        with self.assertRaises(InstallError):
            parse_manifest("f 600 0 0 1 1 " + "a" * 64 + " ./x\n")
        changed = dict(entries)
        key = changed["./reader_session_key"]
        changed["./reader_session_key"] = replace(key, mode="644")
        self.assertIn("ownership or mode changed", ownership_problems(entries, changed)[0])
        sidecar = dict(entries)
        sidecar["./translations.db-wal"] = replace(key, path="./translations.db-wal")
        self.assertEqual(ownership_problems(entries, sidecar), [])
        lazy = dict(entries)
        for name in ("./cleanup_token", "./cleanup_token.lock"):
            lazy[name] = replace(key, path=name)
        self.assertEqual(ownership_problems(entries, lazy), [])
        unknown = dict(entries)
        unknown["./cleanup_token.bak"] = replace(key, path="./cleanup_token.bak")
        self.assertEqual(ownership_problems(entries, unknown), ["unknown data entry ./cleanup_token.bak"])
        root = entries["."]
        for name, entry in (
            ("./cleanup_token", replace(key, path="./cleanup_token", mode="644")),
            ("./cleanup_token", replace(key, path="./cleanup_token", uid=str(int(root.uid) + 1))),
            ("./new/cleanup_token", replace(key, path="./new/cleanup_token")),
        ):
            with self.subTest(name=name, entry=entry):
                damaged = dict(entries)
                if name.startswith("./new/"):
                    damaged["./new"] = replace(root, path="./new")
                damaged[name] = entry
                self.assertIn(f"unknown data entry {name}", ownership_problems(entries, damaged))

    def test_cli_requires_the_candidate_acknowledgement_and_confirmation(self):
        env = self.root / "split.env"
        env.write_text("".join(f"{k}={v}\n" for k, v in values(self.root).items()), encoding="utf-8")
        env.chmod(0o600)
        with mock.patch("btctl._release_identity", return_value=TARGET), \
                mock.patch("btctl.validate_unraid_config_paths"), \
                redirect_stderr(StringIO()) as error:
            self.assertEqual(btctl.main(["switch-engine", "--env", str(env), "--engine", "rust", "--yes"]), 64)
            self.assertIn("--accept-candidate-engine", error.getvalue())
            with mock.patch("sys.stdout", StringIO()):
                self.assertEqual(btctl.main([
                    "switch-engine", "--env", str(env), "--engine", "rust",
                    "--accept-candidate-engine",
                ]), 64)
            self.assertEqual(btctl.main(["rollback-engine", "--env", str(env)]), 64)
            self.switch()
            error.truncate(0)
            self.assertEqual(btctl.main(["reconfigure", "--env", str(env), "--yes"]), 64)
            self.assertIn("engine switch is recorded", error.getvalue())

    def test_legacy_lifecycle_refuses_an_active_engine_switch(self):
        from btctl_lifecycle import LegacyUpgrade

        self.switch()
        plan = DeploymentPlan.from_config(self.target)
        migration = LegacyUpgrade(self.docker)
        before = list(self.docker.calls)
        with self.assertRaisesRegex(InstallError, "run rollback-engine first"):
            migration.upgrade(self.target, plan, self.repository, {})
        with self.assertRaisesRegex(InstallError, "run rollback-engine first"):
            migration.rollback(self.target, plan)
        self.assertEqual(self.docker.calls, before)


class UnraidEngineDocker(DataHelpers, UnraidFakeDocker):
    def __init__(self):
        super().__init__()
        self.counter = 0

    def build_image(self, repository, image, labels, *, dockerfile="Dockerfile"):
        identifier = "sha256:" + hashlib.sha256(image.encode()).hexdigest()
        engine = RUST if dockerfile == "Dockerfile.rust" else PYTHON
        payload = {"Id": identifier, "Config": {"Labels": {**labels, **engine}}}
        self.images[image] = payload
        self.images[identifier] = payload

    def create_network(self, name, labels, *, internal):
        super().create_network(name, labels, internal=internal)
        self.counter += 1
        self.networks[name]["Id"] = f"private-{self.counter}"

    def create_container(self, spec):
        super().create_container(spec)
        self.counter += 1
        self.containers[spec.name]["Id"] = f"{spec.name}-{self.counter}"
        self.containers[spec.name]["Image"] = self.images[spec.image]["Id"]


class UnraidEngineSwitchTests(unittest.TestCase):
    def test_unraid_switch_and_rollback_restore_templates_and_recreate_roles(self):
        from btctl_unraid import UnraidInstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prior = InstallConfig.from_mapping(unraid_values(root), PRIOR)
            target = InstallConfig.from_mapping(unraid_values(root), TARGET)
            plan = DeploymentPlan.from_config(prior)
            docker = UnraidEngineDocker()
            UnraidInstaller(docker, prepare_data=lambda path: path.mkdir()).install(prior, plan, root)
            write_rows(Path(prior.data_dir) / "translations.db", "before")
            template = Path(str(plan.resources["api_template"]["path"]))
            prior_template = template.read_bytes()
            state_path = Path(prior.state_dir) / "state.json"
            prior_bytes = state_path.read_bytes()

            switched = EngineSwitch(docker).switch(target, root, engine="rust")
            self.assertIn(b"-rust", template.read_bytes())
            self.assertEqual(
                switched.resources["api_template"]["sha256"],
                hashlib.sha256(template.read_bytes()).hexdigest(),
            )
            api = docker.containers["cwa-translate-test-api"]
            self.assertEqual(api["Config"]["Labels"]["io.book-translator.revision"], TARGET.sha)

            EngineSwitch(docker).rollback(target)
            self.assertEqual(template.read_bytes(), prior_template)
            before, after = json.loads(prior_bytes), json.loads(state_path.read_bytes())
            for name in ("api", "proxy", "private_network"):
                self.assertNotEqual(before["resources"][name].pop("id"), after["resources"][name].pop("id"))
            self.assertEqual(before, after)
            api = docker.containers["cwa-translate-test-api"]
            self.assertEqual(api["Config"]["Labels"]["io.book-translator.revision"], PRIOR.sha)
            self.assertEqual(api["Image"], docker.images[prior.image]["Id"])


class DataHelperArgvTests(unittest.TestCase):
    IMAGE = "sha256:" + "c" * 64

    def run_helper(self, operation):
        result = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch("subprocess.run", return_value=result) as run:
            operation(DockerCLI())
        return run.call_args.args[0]

    def test_helpers_are_offline_least_privilege_and_read_only_where_they_read(self):
        data, parent = Path("/srv/data"), Path("/srv/backup/attempt-1")
        for argv, data_mode in (
            (self.run_helper(lambda d: d.data_manifest(self.IMAGE, data)), ",readonly"),
            (self.run_helper(lambda d: d.snapshot_data(self.IMAGE, data, parent / "switch-data.partial")), ",readonly"),
            (self.run_helper(lambda d: d.restore_data(self.IMAGE, data, parent / "switch-data", [("2750", "101", "1000", ".")])), ""),
        ):
            joined = " ".join(argv)
            self.assertEqual(argv[:3], ["docker", "run", "--rm"])
            self.assertIn("--network none", joined)
            self.assertIn("--cap-drop ALL", joined)
            self.assertEqual(
                sorted(argv[i + 1] for i, value in enumerate(argv) if value == "--cap-add"),
                ["CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID"],
            )
            self.assertIn("no-new-privileges:true", argv)
            self.assertIn(f"type=bind,src={data},dst=/data{data_mode}", argv)
            self.assertIn(self.IMAGE, argv)
            self.assertNotIn("--privileged", argv)

    def test_helper_inputs_are_validated_before_docker_runs(self):
        with mock.patch("subprocess.run") as run:
            with self.assertRaises(DockerCommandError):
                DockerCLI().snapshot_data(self.IMAGE, Path("/d"), Path("/b/x; rm -rf /"))
            for record in (("2750; id", "1", "1", "."), ("700", "1", "1", "../escape"),
                           ("700", "x", "1", "."), ("700", "1", "1", "./a b"),
                           ("700", "1", "1", "./../x"), ("700", "1", "1", "./a/./b")):
                with self.assertRaises(DockerCommandError):
                    DockerCLI().restore_data(self.IMAGE, Path("/d"), Path("/s"), [record])
        run.assert_not_called()


class HubEngineDocker(DataHelpers):
    def __init__(self):
        self.calls = []
        self.images = {}
        self.hub = None
        self.counter = 0

    def require_available(self):
        pass

    def inspect_container(self, name):
        if name in {"calibre-web", "kavita"}:
            network = "cwa_default" if name == "calibre-web" else "kavita_default"
            version = "4.0.6" if name == "calibre-web" else "0.9.0.2"
            return {
                "State": {"Status": "running"},
                "Config": {"Image": f"reader:{version}"},
                "NetworkSettings": {"Networks": {network: {}}},
            }
        return self.hub

    def build_image(self, _repository, image, labels, *, dockerfile="Dockerfile"):
        self.calls.append(("build_image", image, dockerfile))
        identifier = "sha256:" + hashlib.sha256(image.encode()).hexdigest()
        engine = RUST if dockerfile == "Dockerfile.rust" else PYTHON
        payload = {"Id": identifier, "Config": {"Labels": {**labels, **engine}}}
        self.images[image] = payload
        self.images[identifier] = payload

    def inspect_image(self, name):
        return self.images.get(name)

    def prepare_hub_data_directory(self, _image, path, readers):
        path.chmod(0o700)
        for reader in readers:
            (path / reader).mkdir(mode=0o700, exist_ok=True)
            (path / reader / "reader_session_key").write_bytes(reader.encode() * 8)
            (path / reader / "reader_session_key").chmod(0o600)

    def inspect_hub_data_credentials(self, _image, _path, readers):
        return {reader: True for reader in readers}

    def compose_validate(self, _document, _project):
        pass

    def compose_up(self, document, _project):
        payload = json.loads(Path(document).read_text(encoding="utf-8"))
        service = payload["services"]["hub"]
        self._create_fake_hub(service["image"], service["labels"], Path(service["env_file"][0]["path"]),
                              service["volumes"][0]["source"],
                              tuple((port["published"], port["target"]) for port in service["ports"]),
                              tuple(payload["networks"][network]["name"] for network in service["networks"]),
                              service["tmpfs"][0].split(":", 1)[1])
        self.start_container(service["container_name"])

    def create_hub_container(self, spec):
        self.calls.append(("create_hub_container", spec.name, spec.primary_network))
        self._create_fake_hub(spec.image, spec.labels, spec.env_file, str(spec.data_dir), spec.ports,
                              (spec.primary_network,), "rw,noexec,nosuid,size=128m,uid=101,gid=102,mode=700")

    def connect_network(self, network, name):
        self.calls.append(("connect_network", network, name))
        self.hub["NetworkSettings"]["Networks"][network] = {}

    def _create_fake_hub(self, image, labels, env_file, data_dir, ports, networks, tmpfs):
        environment = dict(
            line.split("=", 1)
            for line in env_file.read_text(encoding="utf-8").splitlines()
        )
        self.counter += 1
        self.hub = {
            "Id": f"hub-{self.counter}",
            "Image": self.images[image]["Id"],
            "State": {"Status": "created"},
            "Config": {
                "Labels": labels,
                "User": "101:102",
                "Env": [f"{key}={value}" for key, value in environment.items()],
            },
            "HostConfig": {
                "ReadonlyRootfs": True,
                "Privileged": False,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges:true"],
                "Tmpfs": {"/tmp": tmpfs},
                "PidsLimit": 384,
                "Memory": 2 * 1024 * 1024 * 1024,
                "NanoCpus": 2_500_000_000,
                "PortBindings": {
                    f"{target}/tcp": [{"HostPort": str(published)}] for published, target in ports
                },
            },
            "Mounts": [{
                "Type": "bind", "Source": data_dir,
                "Destination": "/app/data", "RW": True,
            }],
            "NetworkSettings": {"Networks": {network: {} for network in networks}},
        }

    def wait_healthy(self, _names, _timeout):
        pass

    def probe_http(self, _container, _url):
        pass

    def probe_reader_auth(self, _container, _reader, _url):
        pass

    def probe_sqlite(self, _container, _path):
        pass

    def stop_container(self, _name, timeout_seconds=30):
        self.stop_budget = timeout_seconds
        self.hub["State"]["Status"] = "exited"

    def start_container(self, _name):
        self.hub["State"] = {"Status": "running", "Health": {"Status": "healthy"}}

    def remove_container(self, _name):
        self.hub = None


class HubEngineSwitchTests(unittest.TestCase):
    def test_hub_rollback_retains_both_legacy_tables_for_each_reader(self):
        from btctl_hub import HubInstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prior = HubInstallConfig.from_mapping(hub_values(root), PRIOR)
            target = HubInstallConfig.from_mapping(hub_values(root), TARGET)
            docker = HubEngineDocker()
            HubInstaller(docker).install(prior, HubPlan.from_config(prior), root)
            data = Path(prior.data_dir)
            readers = ("cwa", "kavita")
            tables = ("translations", "translations_v1")

            def legacy_snapshot(database):
                with closing(sqlite3.connect(database)) as conn:
                    return {
                        table: (conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone(),
                                conn.execute(f"SELECT * FROM {table}").fetchall())
                        for table in tables
                    }

            expected = {}
            for reader in readers:
                database = data / reader / "translations.db"
                write_rows(database, f"{reader}-before")
                with closing(sqlite3.connect(database)) as conn:
                    for table in tables:
                        conn.execute(f"CREATE TABLE {table} (cache_key TEXT PRIMARY KEY, source_text TEXT NOT NULL, source_lang TEXT NOT NULL, target_lang TEXT NOT NULL, translated_text TEXT NOT NULL, model TEXT NOT NULL, created_at TEXT NOT NULL, hit_count INTEGER NOT NULL DEFAULT 0)")
                        conn.execute(f"INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?)",
                                     ("same-key", "old source", "English", "Spanish", f"{reader}-{table}", "legacy", "2026-01-01T00:00:00+00:00", 1))
                    conn.commit()
                expected[reader] = legacy_snapshot(database)

            switch = EngineSwitch(docker)
            switch.switch(target, root, engine="rust")
            journal = EngineJournalStore.for_config(target)
            recorded = journal.load()["snapshots"]["switch"]["tables"]
            for reader in readers:
                database = data / reader / "translations.db"
                self.assertTrue(set(tables).issubset(recorded[f"./{reader}/translations.db"]))
                self.assertEqual(legacy_snapshot(database), expected[reader])
                write_rows(database, f"{reader}-rust")
            switch.rollback(target)
            self.assertEqual(journal.load()["status"], "rolled-back")
            for reader in readers:
                database = data / reader / "translations.db"
                self.assertEqual(legacy_snapshot(database), expected[reader])
                self.assertEqual(rows(database), [f"{reader}-before", f"{reader}-rust"])

    def test_missing_recorded_hub_reader_table_refuses_retention_for_both_readers(self):
        from btctl_hub import HubInstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prior = HubInstallConfig.from_mapping(hub_values(root), PRIOR)
            target = HubInstallConfig.from_mapping(hub_values(root), TARGET)
            docker = HubEngineDocker()
            HubInstaller(docker).install(prior, HubPlan.from_config(prior), root)
            data = Path(prior.data_dir)
            for reader in ("cwa", "kavita"):
                write_rows(data / reader / "translations.db", f"{reader}-before")
            database = data / "cwa" / "translations.db"
            with closing(sqlite3.connect(database)) as conn:
                conn.execute("CREATE TABLE translations (cache_key TEXT PRIMARY KEY, translated_text TEXT)")
                conn.execute("INSERT INTO translations VALUES (?,?)", ("old", "legacy data"))
                conn.commit()
            switch = EngineSwitch(docker)
            switch.switch(target, root, engine="rust")
            for reader in ("cwa", "kavita"):
                write_rows(data / reader / "translations.db", f"{reader}-rust")
            with closing(sqlite3.connect(database)) as conn:
                conn.execute("DROP TABLE translations")
                conn.commit()
            with self.assertRaisesRegex(InstallError, "--restore-snapshot"):
                switch.rollback(target)
            self.assertEqual(EngineJournalStore.for_config(target).load()["status"], "switched")
            self.assertEqual(docker.hub["State"]["Status"], "running")
            for reader in ("cwa", "kavita"):
                self.assertEqual(rows(data / reader / "translations.db"), [f"{reader}-before", f"{reader}-rust"])
            switch.rollback(target, restore_snapshot=True)
            for reader in ("cwa", "kavita"):
                self.assertEqual(rows(data / reader / "translations.db"), [f"{reader}-before"])
            with closing(sqlite3.connect(database)) as conn:
                self.assertEqual(conn.execute("SELECT * FROM translations").fetchall(), [("old", "legacy data")])

    def test_topology_lifecycle_refuses_an_active_hub_engine_switch(self):
        from contextlib import nullcontext
        from btctl_hub import HubInstaller, HubTopologyMigration

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prior = HubInstallConfig.from_mapping(hub_values(root), PRIOR)
            target = HubInstallConfig.from_mapping(hub_values(root), TARGET)
            docker = HubEngineDocker()
            HubInstaller(docker).install(prior, HubPlan.from_config(prior), root)
            for reader in target.runtime.readers:
                write_rows(Path(target.data_dir) / reader.name / "translations.db", "before")
            EngineSwitch(docker).switch(target, root, engine="rust")
            migration = HubTopologyMigration(docker)
            before = list(docker.calls)
            with (mock.patch.object(migration, "_source_locks", side_effect=lambda *args: nullcontext()),
                  mock.patch("btctl_hub._effective_uid", return_value=0),
                  mock.patch.object(migration, "_load_journal", return_value={"status": "committed", "sources": {}})):
                with self.assertRaisesRegex(InstallError, "run rollback-engine first"):
                    migration.migrate(target, HubPlan.from_config(target), root, [])
                with self.assertRaisesRegex(InstallError, "run rollback-engine first"):
                    migration.rollback(target, HubPlan.from_config(target))
            self.assertEqual(docker.calls, before)

    def test_unraid_hub_switch_and_rollback_preserve_both_readers(self):
        from btctl_hub import HubInstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {**hub_values(root), "BT_INSTALL_PROFILE": "unraid"}
            prior = HubInstallConfig.from_mapping(env, PRIOR)
            target = HubInstallConfig.from_mapping(env, TARGET)
            docker = HubEngineDocker()
            installed = HubInstaller(docker).install(prior, HubPlan.from_config(prior), root)
            data = Path(prior.data_dir)
            for reader in ("cwa", "kavita"):
                write_rows(data / reader / "translations.db", f"{reader}-before")
            state_path = Path(prior.state_dir) / "state.json"
            before = json.loads(state_path.read_bytes())
            switch = EngineSwitch(docker)
            switched = switch.switch(target, root, engine="rust")
            self.assertTrue(switched.image.endswith("-rust"))
            self.assertEqual(set(docker.hub["NetworkSettings"]["Networks"]), {"cwa_default", "kavita_default"})
            for reader in ("cwa", "kavita"):
                write_rows(data / reader / "translations.db", f"{reader}-rust")
            switch.rollback(target)
            after = json.loads(state_path.read_bytes())
            self.assertNotEqual(before["resources"]["hub"].pop("id"), after["resources"]["hub"].pop("id"))
            self.assertEqual(before, after)
            self.assertEqual(docker.hub["Image"], installed.resources["hub"]["image_id"])
            self.assertEqual(set(docker.hub["NetworkSettings"]["Networks"]), {"cwa_default", "kavita_default"})
            self.assertEqual([call for call in docker.calls if call[0] == "connect_network"],
                             [("connect_network", "kavita_default", prior.install_name)] * 3)
            self.assertEqual(sorted(os.listdir(prior.state_dir)), ["hub.env", "state.json"])
            for reader in ("cwa", "kavita"):
                self.assertEqual(rows(data / reader / "translations.db"), [f"{reader}-before", f"{reader}-rust"])

    def test_hub_retry_after_prior_health_failure_retains_both_readers(self):
        from btctl_hub import HubInstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prior = HubInstallConfig.from_mapping(hub_values(root), PRIOR)
            target = HubInstallConfig.from_mapping(hub_values(root), TARGET)
            docker = HubEngineDocker()
            installed = HubInstaller(docker).install(prior, HubPlan.from_config(prior), root)
            data = Path(prior.data_dir)
            readers = ("cwa", "kavita")
            for reader in readers:
                write_rows(data / reader / "translations.db", f"{reader}-before")
            switch = EngineSwitch(docker)
            switch.switch(target, root, engine="rust")
            for reader in readers:
                write_rows(data / reader / "translations.db", f"{reader}-under-rust")
            journal = EngineJournalStore.for_config(target)
            with mock.patch.object(docker, "wait_healthy", side_effect=InstallError("prior hub health failed")):
                with self.assertRaisesRegex(InstallError, "prior hub health failed"):
                    switch.rollback(target)
            self.assertEqual(journal.load()["status"], "rolling-back")
            switch.rollback(target)
            self.assertEqual(journal.load()["status"], "rolled-back")
            self.assertEqual(docker.hub["Image"], installed.resources["hub"]["image_id"])
            for reader in readers:
                self.assertEqual(rows(data / reader / "translations.db"),
                                 [f"{reader}-before", f"{reader}-under-rust"])

    def test_hub_switch_and_rollback_keep_per_reader_data_and_state_shape(self):
        from btctl_hub import HubInstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inputs = dict(hub_values(root), BT_REQUEST_DEADLINE_SECONDS="600.5")
            prior = HubInstallConfig.from_mapping(inputs, PRIOR)
            target = HubInstallConfig.from_mapping(inputs, TARGET)
            docker = HubEngineDocker()
            installed = HubInstaller(docker).install(prior, HubPlan.from_config(prior), root)
            data = Path(prior.data_dir)
            for reader in ("cwa", "kavita"):
                write_rows(data / reader / "translations.db", f"{reader}-before")
            state_path = Path(prior.state_dir) / "state.json"
            prior_bytes = state_path.read_bytes()

            switched = EngineSwitch(docker).switch(target, root, engine="rust")
            self.assertEqual(docker.stop_budget, 781)
            self.assertEqual(switched.install_id, installed.install_id)
            self.assertTrue(switched.image.endswith("-rust"))
            self.assertEqual(switched.resources["hub"]["image_id"], docker.hub["Image"])
            for reader in ("cwa", "kavita"):
                database = data / reader / "translations.db"
                self.assertEqual(rows(database), [f"{reader}-before"])
                write_rows(database, f"{reader}-under-rust")

            EngineSwitch(docker).rollback(target)
            before, after = json.loads(prior_bytes), json.loads(state_path.read_bytes())
            self.assertNotEqual(before["resources"]["hub"].pop("id"), after["resources"]["hub"].pop("id"))
            self.assertEqual(before, after)
            for reader in ("cwa", "kavita"):
                with self.subTest(reader=reader):
                    self.assertEqual(rows(data / reader / "translations.db"),
                                     [f"{reader}-before", f"{reader}-under-rust"])
            self.assertEqual(docker.hub["Image"], installed.resources["hub"]["image_id"])
            self.assertEqual(HubStateStore(Path(prior.state_dir)).load().status, "installed")
            self.assertEqual(
                sorted(os.listdir(prior.state_dir)),
                ["deployment.hub.compose.json", "hub.env", "state.json"],
            )

    def test_hub_snapshot_restore_discards_post_switch_writes_for_both_readers(self):
        from btctl_hub import HubInstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prior = HubInstallConfig.from_mapping(hub_values(root), PRIOR)
            target = HubInstallConfig.from_mapping(hub_values(root), TARGET)
            docker = HubEngineDocker()
            installed = HubInstaller(docker).install(prior, HubPlan.from_config(prior), root)
            data = Path(prior.data_dir)
            readers = ("cwa", "kavita")
            keys = {}
            for reader in readers:
                reader_root = data / reader
                write_rows(reader_root / "translations.db", f"{reader}-before")
                keys[reader] = (reader_root / "reader_session_key").read_bytes()
            state_path = Path(prior.state_dir) / "state.json"
            before = json.loads(state_path.read_bytes())

            switch = EngineSwitch(docker)
            switch.switch(target, root, engine="rust")
            for reader in readers:
                write_rows(data / reader / "translations.db", f"{reader}-under-rust")

            # A changed key in just one reader refuses retention for the
            # entire hub, without losing either reader's post-switch rows.
            (data / "cwa" / "reader_session_key").write_bytes(b"z" * 32)
            with self.assertRaisesRegex(InstallError, "--restore-snapshot"):
                switch.rollback(target)
            self.assertEqual(EngineJournalStore.for_config(target).load()["status"], "switched")
            self.assertEqual(docker.hub["State"]["Status"], "running")
            for reader in readers:
                self.assertEqual(rows(data / reader / "translations.db"),
                                 [f"{reader}-before", f"{reader}-under-rust"])

            switch.rollback(target, restore_snapshot=True)
            journal = EngineJournalStore.for_config(target).load()
            self.assertEqual(journal["status"], "rolled-back")
            self.assertTrue(journal["restore_snapshot"])
            after = json.loads(state_path.read_bytes())
            self.assertNotEqual(before["resources"]["hub"].pop("id"), after["resources"]["hub"].pop("id"))
            self.assertEqual(before, after)
            self.assertEqual(docker.hub["Image"], installed.resources["hub"]["image_id"])
            for reader in readers:
                with self.subTest(reader=reader):
                    self.assertEqual(rows(data / reader / "translations.db"), [f"{reader}-before"])
                    self.assertEqual((data / reader / "reader_session_key").read_bytes(), keys[reader])
            switched = switch.switch(target, root, engine="rust")
            self.assertTrue(switched.image.endswith("-rust"))
            for reader in readers:
                self.assertEqual(rows(data / reader / "translations.db"), [f"{reader}-before"])


class StableSelectionTests(unittest.TestCase):
    def test_stable_engine_is_a_pure_function_of_release_major(self):
        for version, expected in (
            ("2.5.3", "python"),
            ("2.5.4", "python"),
            ("3.0.0", "rust"),
            ("3.1.4", "rust"),
        ):
            with self.subTest(version=version):
                self.assertEqual(stable_engine_for_version(version), expected)
        for version in ("4.0.0", "1.0.0", "3.0", "v3.0.0", ""):
            with self.subTest(version=version):
                with self.assertRaises(ConfigError):
                    stable_engine_for_version(version)

    def test_engine_label_key_matches_image_contract(self):
        self.assertEqual(LABEL_ENGINE_KEY, "io.book-translator.engine")

    def test_lower_release_version_orders_prereleases(self):
        # ReleaseIdentity accepts a prerelease semver (its regex allows the
        # suffix), so ordering must follow semver precedence instead of
        # rejecting prereleases outright.
        ordered = (
            "3.0.0-alpha",
            "3.0.0-alpha.1",
            "3.0.0-alpha.beta",
            "3.0.0-beta",
            "3.0.0-beta.2",
            "3.0.0-beta.11",
            "3.0.0-rc.1",
            "3.0.0",
            "3.0.1",
        )
        for lower, higher in zip(ordered, ordered[1:]):
            with self.subTest(lower=lower, higher=higher):
                self.assertTrue(is_lower_release_version(lower, higher))
                self.assertFalse(is_lower_release_version(higher, lower))
        self.assertFalse(is_lower_release_version("3.0.0-rc.1", "3.0.0-rc.1"))
        self.assertTrue(is_lower_release_version("2.5.3", "2.5.4"))
        with self.assertRaises(ConfigError):
            is_lower_release_version("3.0.0-rc.1", "not-a-version")

    def test_split_and_hub_configs_select_by_identity_major(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for identity, engine in ((PRIOR, "python"), (V3, "rust")):
                with self.subTest(engine=engine):
                    split = InstallConfig.from_mapping(values(root), identity)
                    self.assertEqual(split.engine, engine)
                    self.assertEqual(split.image.endswith("-rust"), engine == "rust")
                    self.assertEqual(
                        DeploymentPlan.from_config(split).image, split.image
                    )
                    hub = HubInstallConfig.from_mapping(hub_values(root), identity)
                    self.assertEqual(hub.engine, engine)
                    self.assertEqual(hub.image.endswith("-rust"), engine == "rust")


class FreshV3InstallTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.repository = self.root / "checkout"
        self.repository.mkdir()
        self.config = InstallConfig.from_mapping(values(self.root), V3)
        self.docker = EngineDocker()
        self.installed = ComposeInstaller(self.docker).install(
            self.config,
            DeploymentPlan.from_config(self.config),
            self.repository,
        )
        self.docker.networks["cwa-translate-test-private"]["Internal"] = True
        self.data = Path(self.config.data_dir)
        write_rows(self.data / "translations.db", "v3-before")

    def tearDown(self):
        self.directory.cleanup()

    def test_fresh_split_install_builds_rust_and_doctor_passes(self):
        self.assertTrue(self.installed.image.endswith("-rust"))
        self.assertIn(
            ("build_image", self.installed.image, "Dockerfile.rust"),
            self.docker.calls,
        )
        image = self.docker.images[self.installed.image]
        labels = image["Config"]["Labels"]
        self.assertEqual(labels[LABEL_ENGINE_KEY], "rust")
        self.assertEqual(labels[LABEL_REVISION_KEY], V3.sha)
        self.assertTrue(is_fresh_v3_install(self.config))
        report = DeploymentDoctor(self.docker).run(
            self.config, DeploymentPlan.from_config(self.config)
        )
        self.assertTrue(report.ok, report.checks)

    def test_engine_policy_allows_fresh_v3_rust_without_a_journal(self):
        image_id = self.docker.images[self.installed.image]["Id"]
        self.assertIsNone(engine_policy_error(self.config, RUST, image_id))
        self.assertIsNotNone(engine_policy_error(self.config, PYTHON, image_id))
        self.assertIsNotNone(engine_policy_error(self.config, {}, image_id))

    def test_uninstall_then_reinstall_next_v3_patch_retains_data(self):
        from btctl_lifecycle import RuntimeUninstaller

        resolved = resolve_existing_engine(self.config, self.docker)
        self.assertEqual(resolved.engine, "rust")
        RuntimeUninstaller(self.docker).uninstall(
            resolved, DeploymentPlan.from_config(resolved)
        )
        self.assertEqual(rows(self.data / "translations.db"), ["v3-before"])
        following = InstallConfig.from_mapping(values(self.root), V3_NEXT)
        reinstalled = ComposeInstaller(self.docker).install(
            following, DeploymentPlan.from_config(following), self.repository
        )
        self.assertEqual(reinstalled.version, "3.0.1")
        self.assertTrue(reinstalled.image.endswith("-rust"))
        self.assertIn(
            ("build_image", reinstalled.image, "Dockerfile.rust"), self.docker.calls
        )
        self.assertEqual(rows(self.data / "translations.db"), ["v3-before"])


class FreshV3HubAndUnraidTests(unittest.TestCase):
    def test_fresh_hub_install_builds_rust_and_reinstall_retains_data(self):
        from btctl_hub import HubDoctor, HubInstaller, HubUninstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), V3)
            docker = HubEngineDocker()
            docker.verify_hub_data_directory = lambda *_a: None
            docker.compose_down = lambda *_a: setattr(docker, "hub", None)
            docker.remove_hub_data_credentials = (
                lambda _i, path, readers: [
                    (Path(path) / reader / "reader_session_key").unlink(
                        missing_ok=True
                    )
                    for reader in readers
                ]
            )
            installed = HubInstaller(docker).install(
                config, HubPlan.from_config(config), root
            )
            self.assertTrue(installed.image.endswith("-rust"))
            self.assertIn(
                ("build_image", installed.image, "Dockerfile.rust"), docker.calls
            )
            image_id = installed.resources["hub"]["image_id"]
            self.assertEqual(docker.hub["Image"], image_id)
            self.assertEqual(
                docker.images[image_id]["Config"]["Labels"][LABEL_ENGINE_KEY],
                "rust",
            )
            for reader in ("cwa", "kavita"):
                write_rows(
                    Path(config.data_dir) / reader / "translations.db",
                    f"{reader}-v3",
                )
            self.assertEqual(
                resolve_existing_engine(config, docker).engine, "rust"
            )
            report = HubDoctor(docker).run(config, HubPlan.from_config(config))
            self.assertTrue(report.ok, report.checks)
            HubUninstaller(docker).uninstall(config, HubPlan.from_config(config))
            following = HubInstallConfig.from_mapping(hub_values(root), V3_NEXT)
            reinstalled = HubInstaller(docker).install(
                following, HubPlan.from_config(following), root
            )
            self.assertEqual(reinstalled.version, "3.0.1")
            self.assertTrue(reinstalled.image.endswith("-rust"))
            for reader in ("cwa", "kavita"):
                self.assertEqual(
                    rows(Path(config.data_dir) / reader / "translations.db"),
                    [f"{reader}-v3"],
                )

    def test_fresh_unraid_install_builds_rust(self):
        from btctl_unraid import UnraidInstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = InstallConfig.from_mapping(unraid_values(root), V3)
            docker = UnraidEngineDocker()
            installed = UnraidInstaller(
                docker, prepare_data=lambda path: path.mkdir()
            ).install(config, DeploymentPlan.from_config(config), root)
            self.assertTrue(installed.image.endswith("-rust"))
            image = docker.images[installed.image]
            self.assertEqual(
                image["Config"]["Labels"][LABEL_ENGINE_KEY], "rust"
            )
            self.assertEqual(
                image["Config"]["Labels"][LABEL_REVISION_KEY], V3.sha
            )
            self.assertEqual(
                docker.containers["cwa-translate-test-api"]["Image"], image["Id"]
            )
            self.assertEqual(resolve_existing_engine(config, docker).engine, "rust")


class EngineLabelReaderTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.repository = self.root / "checkout"
        self.repository.mkdir()
        self.docker = EngineDocker()
        self.v2 = InstallConfig.from_mapping(values(self.root), PRIOR)
        self.v2_state = ComposeInstaller(self.docker).install(
            self.v2, DeploymentPlan.from_config(self.v2), self.repository
        )
        self.v3 = InstallConfig.from_mapping(values(self.root), V3)
        self.v3_state = None

    def tearDown(self):
        self.directory.cleanup()

    def install_v3(self):
        other = tempfile.mkdtemp(dir=self.root)
        root = Path(other)
        config = InstallConfig.from_mapping(values(root), V3)
        docker = EngineDocker()
        state = ComposeInstaller(docker).install(
            config, DeploymentPlan.from_config(config), self.repository
        )
        return config, docker, state

    def test_matching_labels_resolve_both_majors(self):
        self.assertEqual(
            resolve_existing_engine(self.v2, self.docker).engine, "python"
        )
        config, docker, _state = self.install_v3()
        self.assertEqual(resolve_existing_engine(config, docker).engine, "rust")

    def test_unlabeled_legacy_python_image_resolves_to_python_on_v2(self):
        labels = self.docker.images[self.v2_state.image]["Config"]["Labels"]
        labels.pop(LABEL_ENGINE_KEY, None)
        labels.pop("io.book-translator.admin-abi", None)
        self.assertEqual(
            resolve_existing_engine(self.v2, self.docker).engine, "python"
        )

    def test_tampered_engine_revision_and_missing_labels_fail_closed(self):
        config, docker, state = self.install_v3()
        labels = docker.images[state.image]["Config"]["Labels"]
        cases = (
            ("engine", lambda: labels.__setitem__(LABEL_ENGINE_KEY, "python")),
            ("missing", lambda: (labels.pop(LABEL_ENGINE_KEY), labels.pop(
                "io.book-translator.admin-abi"))),
            ("partial", lambda: labels.pop("io.book-translator.admin-abi")),
            ("revision", lambda: labels.__setitem__(LABEL_REVISION_KEY, "9" * 40)),
            (
                "revision-missing",
                lambda: (
                    labels.pop(LABEL_REVISION_KEY, None),
                    labels.pop("io.cwa-translate.revision", None),
                ),
            ),
        )
        original = dict(labels)
        for name, damage in cases:
            with self.subTest(name=name):
                labels.clear()
                labels.update(original)
                damage()
                with self.assertRaises(ConfigError):
                    resolve_existing_engine(config, docker)

    def test_missing_recorded_image_fails_closed(self):
        _config, docker, state = self.install_v3()
        image_id = docker.images[state.image]["Id"]
        docker.images.pop(state.image)
        docker.images.pop(image_id)
        with self.assertRaises(ConfigError):
            resolve_existing_engine(_config, docker)

    def test_v3_operator_refuses_an_unjournaled_v2_install(self):
        with self.assertRaisesRegex(ConfigError, "refuses to manage"):
            resolve_existing_engine(self.v3, self.docker)

    def test_journal_and_label_must_agree(self):
        target = InstallConfig.from_mapping(values(self.root), TARGET)
        EngineSwitch(self.docker).switch(target, self.repository, engine="rust")
        resolved = resolve_engine(target)
        self.assertEqual(resolved.engine, "rust")
        self.assertEqual(
            resolve_existing_engine(target, self.docker).engine, "rust"
        )
        labels = self.docker.images[resolved.image]["Config"]["Labels"]
        labels[LABEL_ENGINE_KEY] = "python"
        with self.assertRaisesRegex(ConfigError, "journal"):
            resolve_existing_engine(target, self.docker)

    def test_hub_reader_uses_recorded_image_id(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), V3)
            docker = HubEngineDocker()
            docker.verify_hub_data_directory = lambda *_a: None
            from btctl_hub import HubInstaller

            installed = HubInstaller(docker).install(
                config, HubPlan.from_config(config), root
            )
            image_id = installed.resources["hub"]["image_id"]
            self.assertEqual(resolve_existing_engine(config, docker).engine, "rust")
            docker.images[image_id]["Config"]["Labels"][LABEL_REVISION_KEY] = "9" * 40
            with self.assertRaises(ConfigError):
                resolve_existing_engine(config, docker)


class FreshV3RefusalTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.repository = self.root / "checkout"
        self.repository.mkdir()
        self.config = InstallConfig.from_mapping(values(self.root), V3)
        self.docker = EngineDocker()
        ComposeInstaller(self.docker).install(
            self.config, DeploymentPlan.from_config(self.config), self.repository
        )
        write_rows(Path(self.config.data_dir) / "translations.db", "fresh-v3")

    def tearDown(self):
        self.directory.cleanup()

    def test_switch_and_rollback_refuse_on_a_fresh_v3_install(self):
        switch = EngineSwitch(self.docker)
        for engine in ("python", "rust"):
            with self.subTest(engine=engine):
                with self.assertRaisesRegex(InstallError, "fresh v3"):
                    switch.switch(self.config, self.repository, engine=engine)
        with self.assertRaisesRegex(InstallError, "fresh v3"):
            switch.rollback(self.config)

    def _env_file(self, mapping, name="split.env"):
        env = self.root / name
        env.write_text(
            "".join(f"{key}={value}\n" for key, value in mapping.items()),
            encoding="utf-8",
        )
        env.chmod(0o600)
        return env

    def test_cli_refuses_fresh_v3_switch_and_rollback_without_candidate_flag(self):
        env = self._env_file(values(self.root))
        for argv in (
            ["switch-engine", "--env", str(env), "--engine", "python", "--yes"],
            ["switch-engine", "--env", str(env), "--engine", "rust", "--yes"],
            ["rollback-engine", "--env", str(env), "--yes"],
        ):
            with self.subTest(argv=argv[0] + argv[3] if len(argv) > 3 else argv[0]):
                with mock.patch("btctl._release_identity", return_value=V3), \
                        mock.patch("btctl.validate_unraid_config_paths"), \
                        redirect_stderr(StringIO()) as error:
                    self.assertEqual(btctl.main(argv), 64)
                self.assertIn("fresh v3", error.getvalue())

    def test_cli_keeps_candidate_flag_for_v2_conversions(self):
        env = self._env_file(values(self.root), "v2.env")
        # The recorded install in this root is the fresh v3 one; rebuild a
        # v2-origin root for the conversion checks.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = root / "checkout"
            repository.mkdir()
            prior = InstallConfig.from_mapping(values(root), PRIOR)
            docker = EngineDocker()
            ComposeInstaller(docker).install(
                prior, DeploymentPlan.from_config(prior), repository
            )
            write_rows(Path(prior.data_dir) / "translations.db", "v2-data")
            env2 = root / "split.env"
            env2.write_text(
                "".join(f"{k}={v}\n" for k, v in values(root).items()),
                encoding="utf-8",
            )
            env2.chmod(0o600)
            target = InstallConfig.from_mapping(values(root), TARGET)
            EngineSwitch(docker).switch(target, repository, engine="rust")
            with mock.patch("btctl._release_identity", return_value=TARGET), \
                    mock.patch("btctl.validate_unraid_config_paths"), \
                    redirect_stderr(StringIO()) as error:
                self.assertEqual(
                    btctl.main([
                        "switch-engine", "--env", str(env2),
                        "--engine", "rust", "--yes",
                    ]),
                    64,
                )
                self.assertIn("--accept-candidate-engine", error.getvalue())
            # A v3 checkout switching a v2 install back to Python is refused
            # as an unstable target, not silently built.
            rolled = EngineSwitch(docker)
            rolled.rollback(target)
            with mock.patch("btctl._release_identity", return_value=V3), \
                    mock.patch("btctl.validate_unraid_config_paths"), \
                    redirect_stderr(StringIO()) as error:
                self.assertEqual(
                    btctl.main([
                        "switch-engine", "--env", str(env2),
                        "--engine", "python", "--yes",
                    ]),
                    64,
                )
                self.assertIn("stable v3", error.getvalue())

    def test_cli_v3_checkout_converts_unjournaled_v2_and_pair_works(self):
        # ADR-026 intended path: a v3 checkout converts an unjournaled v2
        # install only through the explicit ADR-025 switch. The journal it
        # creates records the v2 origin, so the pair keeps working after.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = root / "checkout"
            repository.mkdir()
            prior = InstallConfig.from_mapping(values(root), PRIOR)
            docker = EngineDocker()
            installed = ComposeInstaller(docker).install(
                prior, DeploymentPlan.from_config(prior), repository
            )
            write_rows(Path(prior.data_dir) / "translations.db", "v2-data")
            env = root / "split.env"
            env.write_text(
                "".join(f"{k}={v}\n" for k, v in values(root).items()),
                encoding="utf-8",
            )
            env.chmod(0o600)
            journal = EngineJournalStore.for_config(prior)
            state_path = Path(prior.state_dir) / "state.json"
            state_bytes = state_path.read_bytes()

            def cli(*argv):
                with mock.patch("btctl._release_identity", return_value=V3), \
                        mock.patch("btctl.validate_unraid_config_paths"), \
                        mock.patch("btctl._docker_for", return_value=docker), \
                        mock.patch("sys.stdout", StringIO()), \
                        redirect_stderr(StringIO()) as error:
                    code = btctl.main(list(argv))
                return code, error.getvalue()

            code, error = cli(
                "switch-engine", "--env", str(env), "--engine", "rust", "--yes"
            )
            self.assertEqual(code, 64)
            self.assertIn("--accept-candidate-engine", error)
            self.assertFalse(journal.exists())
            self.assertEqual(state_path.read_bytes(), state_bytes)

            code, error = cli(
                "switch-engine", "--env", str(env), "--engine", "rust",
                "--accept-candidate-engine", "--yes",
            )
            self.assertEqual(code, 0, error)
            recorded = journal.load()
            self.assertEqual(recorded["install_id"], installed.install_id)
            self.assertEqual(recorded["prior"]["version"], PRIOR.version)
            self.assertEqual(recorded["prior"]["engine"], "python")
            self.assertEqual(recorded["target"]["version"], V3.version)
            self.assertEqual(recorded["target"]["engine"], "rust")
            self.assertEqual(recorded["status"], "switched")
            self.assertEqual(rows(Path(prior.data_dir) / "translations.db"), ["v2-data"])

            code, error = cli("rollback-engine", "--env", str(env), "--yes")
            self.assertEqual(code, 0, error)
            self.assertEqual(journal.load()["status"], "rolled-back")
            code, error = cli(
                "switch-engine", "--env", str(env), "--engine", "rust",
                "--accept-candidate-engine", "--yes",
            )
            self.assertEqual(code, 0, error)
            self.assertEqual(journal.load()["status"], "switched")
            self.assertEqual(
                journal.load()["prior"]["version"], PRIOR.version
            )


class ReconfigureAndDispatcherTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.repository = self.root / "checkout"
        self.repository.mkdir()
        self.config = InstallConfig.from_mapping(values(self.root), V3)
        self.docker = EngineDocker()
        ComposeInstaller(self.docker).install(
            self.config, DeploymentPlan.from_config(self.config), self.repository
        )
        self.docker.networks["cwa-translate-test-private"]["Internal"] = True

    def tearDown(self):
        self.directory.cleanup()

    def _env_file(self, mapping):
        env = self.root / "reconfigure.env"
        env.write_text(
            "".join(f"{key}={value}\n" for key, value in mapping.items()),
            encoding="utf-8",
        )
        env.chmod(0o600)
        return env

    def test_reconfigure_on_rust_v3_uses_reader_and_needs_confirmation(self):
        changed = {**values(self.root), "LLM_MODEL": "other-model"}
        env = self._env_file(changed)
        with mock.patch("btctl._release_identity", return_value=V3), \
                mock.patch("btctl.validate_unraid_config_paths"), \
                mock.patch("btctl._docker_for", return_value=self.docker), \
                mock.patch("sys.stdout", StringIO()), \
                redirect_stderr(StringIO()) as error:
            self.assertEqual(btctl.main(["reconfigure", "--env", str(env)]), 64)
        self.assertIn("requires --yes", error.getvalue())
        # A tampered revision label is refused by the reader before any
        # provider cutover can start.
        labels = self.docker.images[self.config.image]["Config"]["Labels"]
        labels[LABEL_REVISION_KEY] = "9" * 40
        calls = list(self.docker.calls)
        with mock.patch("btctl._release_identity", return_value=V3), \
                mock.patch("btctl.validate_unraid_config_paths"), \
                mock.patch("btctl._docker_for", return_value=self.docker), \
                redirect_stderr(StringIO()) as error:
            self.assertEqual(
                btctl.main(["reconfigure", "--env", str(env), "--yes"]), 64
            )
        self.assertIn("revision", error.getvalue())
        self.assertEqual(
            [call for call in self.docker.calls[len(calls):]
             if call[0] in {"compose_recreate_service", "remove_container"}],
            [],
        )

    def test_containerized_dispatcher_carries_selection_and_refuses_switch(self):
        from btctl_container import _config_for_command, command_path_access

        for command in ("switch-engine", "rollback-engine"):
            with self.assertRaises(ConfigError):
                command_path_access(command)
        env = self._env_file(unraid_values(self.root))
        for identity, engine in ((V3, "rust"), (TARGET, "python")):
            with self.subTest(engine=engine):
                with mock.patch(
                    "btctl_container._release_identity", return_value=identity
                ):
                    config, _values = _config_for_command(
                        "install", self.repository, env, identity.sha
                    )
                self.assertEqual(config.engine, engine)

    def test_adopt_stays_python_only(self):
        from btctl_compose import ComposeAdopter

        with self.assertRaisesRegex(InstallError, "Python"):
            ComposeAdopter(self.docker).adopt(
                self.config, DeploymentPlan.from_config(self.config)
            )

    def test_unraid_adopt_refuses_non_python_before_any_state(self):
        from btctl_unraid import UnraidAdopter

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = InstallConfig.from_mapping(unraid_values(root), V3)
            docker = UnraidFakeDocker()
            with self.assertRaisesRegex(InstallError, "Python"):
                UnraidAdopter(docker).adopt(
                    config, DeploymentPlan.from_config(config)
                )
            self.assertFalse((Path(config.state_dir) / "state.json").exists())
            self.assertEqual(docker.calls, [])

    def test_reconfigure_with_missing_recorded_image_fails_before_mutation(self):
        changed = {**values(self.root), "LLM_MODEL": "other-model"}
        env = self._env_file(changed)
        state_path = Path(self.config.state_dir) / "state.json"
        state_bytes = state_path.read_bytes()
        image_id = self.docker.images[self.config.image]["Id"]
        self.docker.images.pop(self.config.image)
        self.docker.images.pop(image_id)
        calls = list(self.docker.calls)
        with mock.patch("btctl._release_identity", return_value=V3), \
                mock.patch("btctl.validate_unraid_config_paths"), \
                mock.patch("btctl._docker_for", return_value=self.docker), \
                redirect_stderr(StringIO()) as error:
            self.assertEqual(
                btctl.main(["reconfigure", "--env", str(env), "--yes"]), 64
            )
        self.assertIn("recorded runtime image is unavailable", error.getvalue())
        self.assertEqual(state_path.read_bytes(), state_bytes)
        self.assertEqual(
            [
                call for call in self.docker.calls[len(calls):]
                if call[0] in {"compose_recreate_service", "remove_container"}
            ],
            [],
        )

    def test_reconfigure_refuses_v3_checkout_on_unjournaled_v2_install(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = root / "checkout"
            repository.mkdir()
            prior = InstallConfig.from_mapping(values(root), PRIOR)
            docker = EngineDocker()
            ComposeInstaller(docker).install(
                prior, DeploymentPlan.from_config(prior), repository
            )
            changed = {**values(root), "LLM_MODEL": "other-model"}
            env = root / "reconfigure.env"
            env.write_text(
                "".join(f"{k}={v}\n" for k, v in changed.items()),
                encoding="utf-8",
            )
            env.chmod(0o600)
            state_path = Path(prior.state_dir) / "state.json"
            state_bytes = state_path.read_bytes()
            calls = list(docker.calls)
            with mock.patch("btctl._release_identity", return_value=V3), \
                    mock.patch("btctl.validate_unraid_config_paths"), \
                    mock.patch("btctl._docker_for", return_value=docker), \
                    redirect_stderr(StringIO()) as error:
                self.assertEqual(
                    btctl.main(["reconfigure", "--env", str(env), "--yes"]), 64
                )
            self.assertIn("refuses to manage a v2 install", error.getvalue())
            self.assertEqual(state_path.read_bytes(), state_bytes)
            self.assertEqual(
                [
                    call for call in docker.calls[len(calls):]
                    if call[0] in {"compose_recreate_service", "remove_container"}
                ],
                [],
            )
            from btctl_reconfigure import ProviderReconfigurer

            v3_config = InstallConfig.from_mapping(values(root), V3)
            with self.assertRaisesRegex(
                ConfigError, "refuses to manage a v2 install"
            ):
                ProviderReconfigurer(docker).preview(
                    v3_config, DeploymentPlan.from_config(v3_config)
                )


class ClarificationTests(unittest.TestCase):
    def _split_root(self, root: Path, identity):
        repository = root / "checkout"
        repository.mkdir(exist_ok=True)
        config = InstallConfig.from_mapping(values(root), identity)
        docker = EngineDocker()
        state = ComposeInstaller(docker).install(
            config, DeploymentPlan.from_config(config), repository
        )
        return repository, config, docker, state

    def _env_file(self, root: Path, mapping):
        env = root / "split.env"
        env.write_text(
            "".join(f"{key}={value}\n" for key, value in mapping.items()),
            encoding="utf-8",
        )
        env.chmod(0o600)
        return env

    def test_doctor_reports_missing_recorded_image_as_failed_check(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _repo, config, docker, state = self._split_root(root, V3)
            image_id = docker.images[state.image]["Id"]
            docker.images.pop(state.image)
            docker.images.pop(image_id)
            env = self._env_file(root, values(root))
            stdout = StringIO()
            with mock.patch("btctl._release_identity", return_value=V3), \
                    mock.patch("btctl.validate_unraid_config_paths"), \
                    mock.patch("btctl._docker_for", return_value=docker), \
                    mock.patch("sys.stdout", stdout), \
                    redirect_stderr(StringIO()):
                self.assertEqual(btctl.main(["doctor", "--env", str(env)]), 1)
            report = json.loads(stdout.getvalue())
            self.assertFalse(report["ok"])
            self.assertIn(
                "failed",
                [c["status"] for c in report["checks"] if c["name"] == "image"],
            )

    def test_uninstall_with_missing_image_keeps_previous_behavior(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _repo, config, docker, state = self._split_root(root, V3)
            write_rows(Path(config.data_dir) / "translations.db", "kept")
            image_id = docker.images[state.image]["Id"]
            docker.images.pop(state.image)
            docker.images.pop(image_id)
            env = self._env_file(root, values(root))
            with mock.patch("btctl._release_identity", return_value=V3), \
                    mock.patch("btctl.validate_unraid_config_paths"), \
                    mock.patch("btctl._docker_for", return_value=docker), \
                    mock.patch("sys.stdout", StringIO()), \
                    redirect_stderr(StringIO()):
                self.assertEqual(
                    btctl.main(["uninstall", "--env", str(env), "--yes"]), 0
                )
            from btctl_core import StateStore

            self.assertEqual(
                StateStore(Path(config.state_dir)).load().status, "uninstalled"
            )
            self.assertEqual(
                rows(Path(config.data_dir) / "translations.db"), ["kept"]
            )

    def test_fix_forward_refuses_lower_checkout_and_tampered_history(self):
        from btctl_lifecycle import RuntimeUninstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, config, docker, state = self._split_root(root, V3_NEXT)
            write_rows(Path(config.data_dir) / "translations.db", "newer")
            RuntimeUninstaller(docker).uninstall(
                config, DeploymentPlan.from_config(config)
            )
            state_bytes = (Path(config.state_dir) / "state.json").read_bytes()
            builds = [c for c in docker.calls if c[0] == "build_image"]
            lower = InstallConfig.from_mapping(values(root), V3)
            with self.assertRaisesRegex(InstallError, "lower"):
                ComposeInstaller(docker).install(
                    lower, DeploymentPlan.from_config(lower), repository
                )
            self.assertEqual(
                (Path(config.state_dir) / "state.json").read_bytes(), state_bytes
            )
            self.assertEqual(
                builds, [c for c in docker.calls if c[0] == "build_image"]
            )
            history = Path(config.state_dir) / "history"
            history.mkdir(mode=0o700)
            forged = history / f"{state.install_id}-uninstalled.json"
            forged.write_text("{}\n", encoding="utf-8")
            forged.chmod(0o600)
            with self.assertRaisesRegex(InstallError, "archived state history"):
                ComposeInstaller(docker).install(
                    config, DeploymentPlan.from_config(config), repository
                )
            self.assertEqual(
                rows(Path(config.data_dir) / "translations.db"), ["newer"]
            )

    def test_hub_fix_forward_refuses_lower_checkout(self):
        from btctl_hub import HubInstaller, HubUninstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), V3_NEXT)
            docker = HubEngineDocker()
            docker.verify_hub_data_directory = lambda *_a: None
            docker.compose_down = lambda *_a: setattr(docker, "hub", None)
            docker.remove_hub_data_credentials = (
                lambda _i, path, readers: [
                    (Path(path) / reader / "reader_session_key").unlink(
                        missing_ok=True
                    )
                    for reader in readers
                ]
            )
            HubInstaller(docker).install(config, HubPlan.from_config(config), root)
            HubUninstaller(docker).uninstall(config, HubPlan.from_config(config))
            builds = [c for c in docker.calls if c[0] == "build_image"]
            lower = HubInstallConfig.from_mapping(hub_values(root), V3)
            with self.assertRaisesRegex(InstallError, "lower"):
                HubInstaller(docker).install(
                    lower, HubPlan.from_config(lower), root
                )
            self.assertEqual(
                builds, [c for c in docker.calls if c[0] == "build_image"]
            )

    def test_major2_lower_reinstall_still_works_split(self):
        from btctl_lifecycle import RuntimeUninstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, config, docker, _state = self._split_root(root, V2_NEXT)
            write_rows(Path(config.data_dir) / "translations.db", "v2-data")
            RuntimeUninstaller(docker).uninstall(
                config, DeploymentPlan.from_config(config)
            )
            lower = InstallConfig.from_mapping(values(root), PRIOR)
            reinstalled = ComposeInstaller(docker).install(
                lower, DeploymentPlan.from_config(lower), repository
            )
            self.assertEqual(reinstalled.version, "2.5.3")
            self.assertEqual(
                rows(Path(config.data_dir) / "translations.db"), ["v2-data"]
            )

    def test_major2_lower_reinstall_still_works_hub(self):
        from btctl_hub import HubInstaller, HubUninstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = HubInstallConfig.from_mapping(hub_values(root), V2_NEXT)
            docker = HubEngineDocker()
            docker.verify_hub_data_directory = lambda *_a: None
            docker.compose_down = lambda *_a: setattr(docker, "hub", None)
            docker.remove_hub_data_credentials = (
                lambda _i, path, readers: [
                    (Path(path) / reader / "reader_session_key").unlink(
                        missing_ok=True
                    )
                    for reader in readers
                ]
            )
            HubInstaller(docker).install(config, HubPlan.from_config(config), root)
            HubUninstaller(docker).uninstall(config, HubPlan.from_config(config))
            lower = HubInstallConfig.from_mapping(hub_values(root), PRIOR)
            reinstalled = HubInstaller(docker).install(
                lower, HubPlan.from_config(lower), root
            )
            self.assertEqual(reinstalled.version, "2.5.3")
            # The history-equality preflight is scoped out for major 2, so a
            # forged archive entry does not refuse the completed state here
            # (the commit-time archive conflict remains base behavior).
            HubUninstaller(docker).uninstall(lower, HubPlan.from_config(lower))
            history = Path(lower.state_dir) / "history"
            completed = HubStateStore(Path(lower.state_dir)).load()
            forged = history / f"{completed.install_id}-uninstalled.json"
            forged.write_text("{}\n", encoding="utf-8")
            forged.chmod(0o600)
            _verify_completed_hub_state(lower, completed)

    def test_history_equality_scoped_to_v3_split(self):
        from btctl_lifecycle import RuntimeUninstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, config, docker, _state = self._split_root(root, V2_NEXT)
            RuntimeUninstaller(docker).uninstall(
                config, DeploymentPlan.from_config(config)
            )
            lower = InstallConfig.from_mapping(values(root), PRIOR)
            completed = _completed_uninstall_for_reinstall(
                lower, DeploymentPlan.from_config(lower)
            )
            self.assertIsNotNone(completed)
            history = Path(config.state_dir) / "history"
            history.mkdir(mode=0o700, exist_ok=True)
            forged = history / f"{completed.install_id}-uninstalled.json"
            forged.write_text("{}\n", encoding="utf-8")
            forged.chmod(0o600)
            # Major 2: forged history and the lower checkout both pass the
            # preflight exactly as on the base branch.
            self.assertIsNotNone(
                _completed_uninstall_for_reinstall(
                    lower, DeploymentPlan.from_config(lower)
                )
            )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _repo, config, docker, _state = self._split_root(root, V3_NEXT)
            RuntimeUninstaller(docker).uninstall(
                config, DeploymentPlan.from_config(config)
            )
            # Major 3 is also triggered by the recorded major alone: a
            # major-2 checkout over a completed v3 state is refused as lower.
            lower = InstallConfig.from_mapping(values(root), PRIOR)
            with self.assertRaisesRegex(InstallError, "lower"):
                _completed_uninstall_for_reinstall(
                    lower, DeploymentPlan.from_config(lower)
                )

    def test_journal_scan_and_cross_major_helpers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, prior, docker, installed = self._split_root(root, PRIOR)
            target = InstallConfig.from_mapping(values(root), TARGET)
            EngineSwitch(docker).switch(target, repository, engine="rust")
            self.assertTrue(
                journal_records_v2_origin_for_install(
                    prior.backup_dir, installed.install_id
                )
            )
            self.assertFalse(
                journal_records_v2_origin_for_install(
                    prior.backup_dir, "21234567-89ab-4cde-8123-0123456789ab"
                )
            )
            self.assertFalse(
                journal_records_v2_origin_for_install(
                    root / "missing-backups", installed.install_id
                )
            )
            self.assertTrue(
                engine_journal_may_record_install(prior.backup_dir, installed.install_id)
            )
            self.assertFalse(
                engine_journal_may_record_install(
                    prior.backup_dir, "21234567-89ab-4cde-8123-0123456789ab"
                )
            )
            self.assertFalse(
                engine_journal_may_record_install(root / "missing-backups", installed.install_id)
            )
            # An archived journal still records its install; another install's does not.
            store = EngineJournalStore.for_config(prior)
            archived = store.root / f"{prior.install_name}.{installed.install_id}"
            os.replace(store.directory, archived)
            self.assertTrue(
                engine_journal_may_record_install(prior.backup_dir, installed.install_id)
            )
            self.assertFalse(
                engine_journal_may_record_install(
                    prior.backup_dir, "21234567-89ab-4cde-8123-0123456789ab"
                )
            )
            # An empty journal directory may be an interrupted first save: fail closed.
            empty = store.root / "interrupted"
            empty.mkdir(mode=0o700)
            self.assertTrue(
                engine_journal_may_record_install(
                    prior.backup_dir, "21234567-89ab-4cde-8123-0123456789ab"
                )
            )
            empty.rmdir()
            unreadable = Path(prior.backup_dir) / "engine-switch" / "other" / "journal.json"
            unreadable.parent.mkdir(mode=0o700)
            unreadable.write_text("{", encoding="utf-8")
            unreadable.chmod(0o600)
            self.assertTrue(
                engine_journal_may_record_install(
                    prior.backup_dir, "21234567-89ab-4cde-8123-0123456789ab"
                )
            )
            # The current install's own journal is never archived.
            self.assertIsNone(
                archive_stale_engine_journal(target, installed.install_id)
            )
        self.assertIsNone(
            cross_major_refusal(3, "3.0.0", v2_origin=False)
        )
        self.assertIsNone(
            cross_major_refusal(3, "2.5.3", v2_origin=True)
        )
        self.assertIn(
            "v3 operator refuses to manage a v2 install",
            cross_major_refusal(3, "2.5.3", v2_origin=False),
        )
        self.assertIn(
            "refuses to manage a v3 install",
            cross_major_refusal(2, "3.0.0", v2_origin=False),
        )
        self.assertIn(
            "identity is invalid",
            cross_major_refusal(3, "not-a-version", v2_origin=False),
        )

    def _outage_docker(self, docker):
        def inspect_image(_name):
            raise DockerCommandError("Cannot connect to the Docker daemon")

        docker.inspect_image = inspect_image
        return docker

    def test_doctor_reports_docker_outage_as_failed_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _repo, config, docker, _state = self._split_root(root, V3)
            self._outage_docker(docker)
            env = self._env_file(root, values(root))
            stdout = StringIO()
            with mock.patch("btctl._release_identity", return_value=V3), \
                    mock.patch("btctl.validate_unraid_config_paths"), \
                    mock.patch("btctl._docker_for", return_value=docker), \
                    mock.patch("sys.stdout", stdout), \
                    redirect_stderr(StringIO()):
                self.assertEqual(btctl.main(["doctor", "--env", str(env)]), 1)
            report = json.loads(stdout.getvalue())
            self.assertFalse(report["ok"])
            self.assertIn(
                "failed",
                [c["status"] for c in report["checks"] if c["name"] == "image"],
            )

    def test_uninstall_and_reconfigure_keep_base_behavior_on_docker_outage(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _repo, config, docker, _state = self._split_root(root, V3)
            self._outage_docker(docker)
            env = self._env_file(root, values(root))
            state_path = Path(config.state_dir) / "state.json"
            state_bytes = state_path.read_bytes()
            stdout = StringIO()
            with mock.patch("btctl._release_identity", return_value=V3), \
                    mock.patch("btctl.validate_unraid_config_paths"), \
                    mock.patch("btctl._docker_for", return_value=docker), \
                    mock.patch("sys.stdout", stdout), \
                    redirect_stderr(StringIO()) as error:
                self.assertEqual(
                    btctl.main(["uninstall", "--env", str(env), "--yes"]), 1
                )
            self.assertEqual(stdout.getvalue(), "")
            self.assertIn("deployment failed", error.getvalue())
            self.assertEqual(state_path.read_bytes(), state_bytes)
            with mock.patch("btctl._release_identity", return_value=V3), \
                    mock.patch("btctl.validate_unraid_config_paths"), \
                    mock.patch("btctl._docker_for", return_value=docker), \
                    mock.patch("sys.stdout", StringIO()), \
                    redirect_stderr(StringIO()) as error:
                self.assertEqual(
                    btctl.main(["reconfigure", "--env", str(env), "--yes"]), 1
                )
            self.assertIn("deployment failed", error.getvalue())
            self.assertEqual(state_path.read_bytes(), state_bytes)

    def test_v3_topology_migrate_refuses_v2_sources_before_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = TopologyDocker()
            sources = [
                split_source(root, reader, docker)
                for reader in ("cwa", "kavita")
            ]
            source_bytes = {
                path: (Path(path) / "state.json").read_bytes() for path in sources
            }
            config = HubInstallConfig.from_mapping(hub_values(root / "hub"), V3)
            with mock.patch("btctl_hub._effective_uid", return_value=0), \
                    self.assertRaisesRegex(
                        InstallError, "refuses to manage a v2 install"
                    ):
                HubTopologyMigration(docker).migrate(
                    config, HubPlan.from_config(config), root, sources
                )
            self.assertFalse(
                [call for call in docker.calls if call[0] == "stop"]
            )
            self.assertFalse(
                HubTopologyMigration._journal_path(config).exists()
            )
            self.assertFalse(Path(config.state_dir).exists())
            for path, content in source_bytes.items():
                self.assertEqual(
                    (Path(path) / "state.json").read_bytes(), content
                )

    def test_v3_topology_rollback_refuses_unjournaled_v2_hub(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            v2_identity = ReleaseIdentity(version="2.2.0", sha="a" * 40)
            hub_v2 = HubInstallConfig.from_mapping(hub_values(root), v2_identity)
            plan_v2 = HubPlan.from_config(hub_v2)
            state = HubState.new(
                install_id="21234567-89ab-4cde-8123-0123456789ab", plan=plan_v2
            )
            state_dir = Path(hub_v2.state_dir)
            state_dir.mkdir(parents=True)
            state_dir.chmod(0o700)
            HubStateStore(state_dir).save(state)
            state_bytes = (state_dir / "state.json").read_bytes()
            docker = TopologyDocker()
            hub_v3 = HubInstallConfig.from_mapping(hub_values(root), V3)
            with mock.patch(
                "btctl_hub.HubUninstaller.uninstall"
            ) as uninstall, self.assertRaisesRegex(
                InstallError, "refuses to manage a v2 install"
            ):
                HubTopologyMigration(docker).rollback(
                    hub_v3, HubPlan.from_config(hub_v3)
                )
            uninstall.assert_not_called()
            self.assertEqual((state_dir / "state.json").read_bytes(), state_bytes)

    def test_v2_origin_reinstall_from_v3_archives_journal_and_refuses_pair(self):
        from btctl_lifecycle import RuntimeUninstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, prior, docker, installed = self._split_root(root, PRIOR)
            target = InstallConfig.from_mapping(values(root), TARGET)
            EngineSwitch(docker).switch(target, repository, engine="rust")
            write_rows(Path(prior.data_dir) / "translations.db", "under-rust")
            journal = EngineJournalStore.for_config(target)
            old_id = journal.load()["install_id"]
            self.assertEqual(old_id, installed.install_id)
            rust = resolve_engine(target)
            RuntimeUninstaller(docker).uninstall(
                rust, DeploymentPlan.from_config(rust)
            )
            v3 = InstallConfig.from_mapping(values(root), V3)
            ComposeInstaller(docker).install(
                v3, DeploymentPlan.from_config(v3), repository
            )
            self.assertEqual(
                rows(Path(prior.data_dir) / "translations.db"), ["under-rust"]
            )
            self.assertTrue(is_fresh_v3_install(v3))
            # Archiving happened at reinstall commit, before any pair
            # attempt; the pair refusals below mutate nothing.
            archived = (
                Path(v3.backup_dir) / "engine-switch"
                / f"{v3.install_name}.{old_id}" / "journal.json"
            )
            self.assertTrue(archived.is_file())
            self.assertEqual(json.loads(archived.read_text())["install_id"], old_id)
            self.assertFalse(journal.exists())
            archived_bytes = archived.read_bytes()
            state_bytes = (Path(v3.state_dir) / "state.json").read_bytes()
            with self.assertRaisesRegex(InstallError, "fresh v3"):
                EngineSwitch(docker).rollback(v3)
            self.assertEqual(archived.read_bytes(), archived_bytes)
            self.assertFalse(journal.exists())
            with self.assertRaisesRegex(InstallError, "fresh v3"):
                EngineSwitch(docker).switch(v3, repository, engine="python")
            self.assertEqual(archived.read_bytes(), archived_bytes)
            self.assertFalse(journal.exists())
            self.assertEqual(
                (Path(v3.state_dir) / "state.json").read_bytes(), state_bytes
            )

    def test_stale_journal_at_primary_path_refusal_is_read_only(self):
        from btctl_lifecycle import RuntimeUninstaller

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, prior, docker, installed = self._split_root(root, PRIOR)
            target = InstallConfig.from_mapping(values(root), TARGET)
            EngineSwitch(docker).switch(target, repository, engine="rust")
            journal = EngineJournalStore.for_config(target)
            old_id = journal.load()["install_id"]
            rust = resolve_engine(target)
            RuntimeUninstaller(docker).uninstall(
                rust, DeploymentPlan.from_config(rust)
            )
            v3 = InstallConfig.from_mapping(values(root), V3)
            ComposeInstaller(docker).install(
                v3, DeploymentPlan.from_config(v3), repository
            )
            archived = journal.root / f"{v3.install_name}.{old_id}"
            self.assertTrue((archived / "journal.json").is_file())
            # Simulate state replaced outside the installer: the stale
            # journal is back at the primary path. Detection must treat it
            # as not v2-origin and refuse read-only (no archiving move).
            shutil.copytree(archived, journal.directory)
            journal.directory.chmod(0o700)
            primary_bytes = journal.path.read_bytes()
            archived_bytes = (archived / "journal.json").read_bytes()
            state_bytes = (Path(v3.state_dir) / "state.json").read_bytes()
            self.assertTrue(is_fresh_v3_install(v3))
            switch = EngineSwitch(docker)
            with self.assertRaisesRegex(InstallError, "fresh v3"):
                switch.rollback(v3)
            with self.assertRaisesRegex(InstallError, "fresh v3"):
                switch.switch(v3, repository, engine="rust")
            self.assertEqual(journal.path.read_bytes(), primary_bytes)
            self.assertEqual(
                (archived / "journal.json").read_bytes(), archived_bytes
            )
            self.assertEqual(
                (Path(v3.state_dir) / "state.json").read_bytes(), state_bytes
            )


if __name__ == "__main__":
    unittest.main()
