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
from btctl_compose import ComposeInstaller, InstallError
from btctl_core import DeploymentPlan, InstallConfig, ReleaseIdentity
from btctl_docker import DockerCLI, DockerCommandError
from btctl_engine import EngineJournalStore, engine_policy_error, resolve_engine
from btctl_engine_switch import (
    EngineSwitch,
    host_manifest,
    ownership_problems,
    parse_manifest,
)
from btctl_hub import HubInstallConfig, HubPlan, HubStateStore
from btctl_lifecycle import DeploymentDoctor
from tests.python.test_btctl_compose import FakeDocker, values
from tests.python.test_btctl_hub import hub_values
from tests.python.test_btctl_unraid import FakeDocker as UnraidFakeDocker
from tests.python.test_btctl_unraid import values as unraid_values

PRIOR = ReleaseIdentity(version="2.5.3", sha="1" * 40)
TARGET = ReleaseIdentity(version="2.5.3", sha="2" * 40)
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
            if self.fail_rust_health and image.endswith("-rust"):
                raise InstallError("health check failed")

    def stop_container(self, name):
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

    def test_a_failure_before_replacement_restarts_the_stopped_prior_containers(self):
        self.docker.fail_build = True
        with self.assertRaisesRegex(InstallError, "build failed"):
            self.switch()
        self.assertEqual(self.journal.load()["status"], "switch-failed")
        self.assertEqual(self.state_path.read_bytes(), self.prior_bytes)
        self.assertEqual(
            self.docker.containers["cwa-translate-test-api"]["State"]["Status"], "running"
        )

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
        self.assertRegex(
            engine_policy_error(rust, RUST, self.journal.load()["target"]["image_id"]),
            "recorded engine switch",
        )
        # A later switch of the new install archives the old journal.
        newer = InstallConfig.from_mapping(values(self.root), ReleaseIdentity(version="2.5.3", sha="3" * 40))
        EngineSwitch(self.docker).switch(newer, self.repository, engine="rust")
        self.assertEqual(self.journal.load()["install_id"], fresh.install_id)
        archived = self.journal.root / f"cwa-translate-test.{self.installed.install_id}"
        self.assertTrue((archived / "journal.json").is_file())

    def test_rollback_refuses_without_the_tagged_prior_image_and_never_rebuilds(self):
        self.switch()
        self.docker.images.pop(self.prior.image)
        builds = [call for call in self.docker.calls if call[0] == "build_image"]
        with self.assertRaisesRegex(InstallError, "never rebuilt"):
            self.rollback()
        self.assertEqual(builds, [call for call in self.docker.calls if call[0] == "build_image"])
        self.assertEqual(self.journal.load()["status"], "switched")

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

    def stop_container(self, _name):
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
            prior = HubInstallConfig.from_mapping(hub_values(root), PRIOR)
            target = HubInstallConfig.from_mapping(hub_values(root), TARGET)
            docker = HubEngineDocker()
            installed = HubInstaller(docker).install(prior, HubPlan.from_config(prior), root)
            data = Path(prior.data_dir)
            for reader in ("cwa", "kavita"):
                write_rows(data / reader / "translations.db", f"{reader}-before")
            state_path = Path(prior.state_dir) / "state.json"
            prior_bytes = state_path.read_bytes()

            switched = EngineSwitch(docker).switch(target, root, engine="rust")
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


if __name__ == "__main__":
    unittest.main()
