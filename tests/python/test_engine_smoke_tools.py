"""Contracts for the ADR-025 engine switch smoke helpers."""
import http.client
import json
import os
import subprocess
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from scripts import engine_smoke_tools as tools
from tests.integration.engine_provider_fixture import Handler


ROOT = Path(__file__).resolve().parents[2]
SMOKES = (
    "engine-switch-smoke.sh",
    "hub-engine-switch-smoke.sh",
    "ca-digest-rollback-smoke.sh",
    "topology-migration-smoke.sh",
)


def _split_state(api="a", proxy="p", network="n", image="local/kavita-translate:2.5.3-abc"):
    return {
        "image": image,
        "install_id": "00000000-0000-4000-8000-000000000000",
        "resources": {
            "api": {"id": api, "name": "x-api"},
            "proxy": {"id": proxy, "name": "x-proxy"},
            "private_network": {"id": network, "name": "x-private"},
        },
    }


class StateDirectoryTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.directory = Path(self._temporary.name)

    def write(self, name, mode=0o600):
        path = self.directory / name
        path.write_text("{}")
        path.chmod(mode)

    def test_split_directory_with_only_v253_entries_passes(self):
        for name in ("state.json", "deployment.compose.json", "api.env", "proxy.env"):
            self.write(name)
        (self.directory / "history").mkdir(mode=0o700)
        tools.state_dir_check(str(self.directory), "split")

    def test_unknown_and_temporary_entries_are_refused(self):
        for name in ("state.json", "deployment.compose.json", "api.env", "proxy.env"):
            self.write(name)
        for stray in ("engine-journal.json", ".api.env.engine-restore"):
            with self.subTest(stray=stray):
                self.write(stray)
                with self.assertRaises(tools.SmokeFailure):
                    tools.state_dir_check(str(self.directory), "split")
                (self.directory / stray).unlink()

    def test_missing_required_entry_and_loose_modes_are_refused(self):
        self.write("state.json")
        with self.assertRaises(tools.SmokeFailure):
            tools.state_dir_check(str(self.directory), "hub")
        self.write("deployment.hub.compose.json")
        self.write("hub.env", mode=0o644)
        with self.assertRaises(tools.SmokeFailure):
            tools.state_dir_check(str(self.directory), "hub")
        (self.directory / "hub.env").chmod(0o600)
        tools.state_dir_check(str(self.directory), "hub")


class StateAndJournalTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.directory = Path(self._temporary.name)

    def dump(self, name, payload):
        path = self.directory / name
        path.write_text(json.dumps(payload))
        return str(path)

    def test_rollback_state_may_differ_only_by_runtime_ids(self):
        prior = self.dump("prior.json", _split_state())
        same = self.dump("same.json", _split_state(api="a2", proxy="p2", network="n2"))
        tools.state_equals_prior(same, prior, "split")
        other_image = self.dump("image.json", _split_state(image="local/kavita-translate:9-abc-rust"))
        with self.assertRaises(tools.SmokeFailure):
            tools.state_equals_prior(other_image, prior, "split")
        renamed = _split_state()
        renamed["resources"]["api"]["name"] = "other"
        with self.assertRaises(tools.SmokeFailure):
            tools.state_equals_prior(self.dump("renamed.json", renamed), prior, "split")
        missing = _split_state()
        del missing["resources"]["proxy"]["id"]
        with self.assertRaises(tools.SmokeFailure):
            tools.state_equals_prior(self.dump("missing.json", missing), prior, "split")

    def test_hub_rollback_ignores_only_the_hub_container_id(self):
        def hub(container, image_id):
            return {"resources": {"hub": {"id": container, "image_id": image_id}}}

        prior = self.dump("prior.json", hub("c1", "sha256:1"))
        tools.state_equals_prior(self.dump("a.json", hub("c2", "sha256:1")), prior, "hub")
        with self.assertRaises(tools.SmokeFailure):
            tools.state_equals_prior(self.dump("b.json", hub("c2", "sha256:2")), prior, "hub")

    def test_journal_status_attempt_and_fields(self):
        journal = self.dump("journal.json", {
            "status": "switched", "attempt": 2, "prior": {"image_id": "sha256:1"},
        })
        self.assertEqual(tools.journal_check(journal, "switched", 2)["attempt"], 2)
        with self.assertRaises(tools.SmokeFailure):
            tools.journal_check(journal, "rolled-back")
        with self.assertRaises(tools.SmokeFailure):
            tools.journal_check(journal, "switched", 1)
        self.assertEqual(tools.dotted(tools.load_json(journal), "prior.image_id"), "sha256:1")
        with self.assertRaises(tools.SmokeFailure):
            tools.dotted(tools.load_json(journal), "prior.missing")

    def test_topology_journal_evidence_binds_hub_and_both_readers(self):
        sources = {reader: {"reader": reader, "api_id": f"{reader}-api", "proxy_id": f"{reader}-proxy"}
                   for reader in ("cwa", "kavita")}
        statuses = {reader: {"api": "running", "proxy": "running"} for reader in sources}
        statuses["kavita"]["proxy"] = "exited"
        committed = {"schema_version": 1, "status": "committed", "migration_id": "migration",
                     "hub_install_id": "hub", "hub_fingerprint": "fingerprint", "sources": sources,
                     "initial_statuses": statuses, "copied": {reader: {"files": 3, "manifest": "f" * 64} for reader in sources}}
        hub = {"schema_version": 3, "topology": "hub", "status": "installed", "install_id": "hub",
               "config_fingerprint": "fingerprint"}
        tools.topology_journal_check(committed, hub, "committed")
        rolled_back = dict(committed, status="rolled_back")
        completed = dict(hub, status="rolled_back")
        tools.topology_journal_check(rolled_back, completed, "rolled_back", prior=committed)
        committed_path = self.dump("topology-committed.json", committed)
        installed_path = self.dump("hub-installed.json", hub)
        self.assertEqual(tools.main(["topology-journal-check", committed_path, installed_path, "--status", "committed"]), 0)
        rollback_path = self.dump("topology-rolled-back.json", rolled_back)
        state_path = self.dump("hub-state.json", completed)
        command = ["topology-journal-check", rollback_path, state_path, "--status", "rolled_back"]
        self.assertEqual(tools.main(command + ["--prior", committed_path]), 0)
        with mock.patch("sys.stderr") as diagnostic:
            self.assertEqual(tools.main(command), 1)
        self.assertTrue(diagnostic.write.called)
        for journal, state, status, prior in (
            (dict(committed, schema_version=True), hub, "committed", None),
            (dict(committed, schema_version=1.0), hub, "committed", None),
            (committed, dict(hub, schema_version=3.0), "committed", None),
            (dict(committed, copied=dict(committed["copied"], cwa={"files": 3, "manifest": "f" * 63})), hub, "committed", None),
            (dict(committed, copied=dict(committed["copied"], cwa={"files": 3, "manifest": "g" * 64})), hub, "committed", None),
            (committed, dict(hub, install_id="other"), "committed", None),
            (committed, dict(hub, config_fingerprint="other"), "committed", None),
            (committed, dict(hub, topology="split"), "committed", None),
            (dict(committed, copied={"cwa": {"files": 3}}), hub, "committed", None),
            (dict(committed, initial_statuses={"cwa": statuses["cwa"]}), hub, "committed", None),
            (rolled_back, hub, "rolled_back", committed),
            (dict(rolled_back, migration_id="other"), completed, "rolled_back", committed),
            (dict(rolled_back, initial_statuses={reader: {"api": "running", "proxy": "running"} for reader in sources}),
             completed, "rolled_back", committed),
            (rolled_back, completed, "rolled_back", None),
        ):
            with self.subTest(status=status, journal=journal), self.assertRaises(tools.SmokeFailure):
                tools.topology_journal_check(journal, state, status, prior=prior)

    def test_doctor_report_requires_every_check_ok(self):
        tools.doctor_ok({"ok": True, "checks": [{"status": "ok"}]})
        for report in (
            {"ok": False, "checks": [{"status": "ok"}]},
            {"ok": True, "checks": [{"status": "ok"}, {"status": "fail"}]},
            {"ok": True, "checks": []},
        ):
            with self.subTest(report=report), self.assertRaises(tools.SmokeFailure):
                tools.doctor_ok(report)

    def test_deep_doctor_report_requires_an_ok_providers_check(self):
        deep = {
            "ok": True,
            "checks": [
                {"name": "runtime", "status": "ok"},
                {"name": "providers", "status": "ok"},
            ],
        }
        tools.doctor_deep_ok(deep)
        for report in (
            {"ok": True, "checks": [{"name": "runtime", "status": "ok"}]},
            {"ok": True, "checks": [{"name": "providers", "status": "fail"}]},
            {"ok": True, "checks": []},
            {"ok": False, "checks": [{"name": "providers", "status": "ok"}]},
        ):
            with self.subTest(report=report), self.assertRaises(tools.SmokeFailure):
                tools.doctor_deep_ok(report)


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        (self.root / "reader_session_key").write_bytes(b"k" * 32)
        (self.root / "reader_session_key").chmod(0o600)
        (self.root / "translations.db").write_bytes(b"db-v1")
        (self.root / "translations.db-wal").write_bytes(b"wal")
        self.before = tools.inventory(str(self.root))

    def test_database_contents_and_sidecars_may_change(self):
        (self.root / "translations.db").write_bytes(b"db-v2-longer")
        (self.root / "translations.db-wal").unlink()
        tools.inventory_compare(self.before, tools.inventory(str(self.root)))

    def test_key_bytes_modes_and_new_entries_are_refused(self):
        key = self.root / "reader_session_key"
        key.write_bytes(b"x" * 32)
        with self.assertRaises(tools.SmokeFailure):
            tools.inventory_compare(self.before, tools.inventory(str(self.root)))
        key.write_bytes(b"k" * 32)
        key.chmod(0o640)
        with self.assertRaises(tools.SmokeFailure):
            tools.inventory_compare(self.before, tools.inventory(str(self.root)))
        key.chmod(0o600)
        tools.inventory_compare(self.before, tools.inventory(str(self.root)))
        (self.root / "rust-marker").write_text("new")
        with self.assertRaises(tools.SmokeFailure):
            tools.inventory_compare(self.before, tools.inventory(str(self.root)))

    def test_symbolic_links_are_not_accepted(self):
        os.symlink("/etc/hostname", self.root / "link")
        with self.assertRaises(tools.SmokeFailure):
            tools.inventory_compare(self.before, tools.inventory(str(self.root)))

    def test_required_files(self):
        tools.inventory_require_files(self.before, ["./translations.db", "./reader_session_key"])
        with self.assertRaises(tools.SmokeFailure):
            tools.inventory_require_files(self.before, ["./tenant_key"])

    def test_after_uninstall_removes_only_the_named_keys(self):
        for reader in ("cwa", "kavita"):
            directory = self.root / reader
            directory.mkdir()
            (directory / "translations.db").write_bytes(b"db")
            (directory / "reader_session_key").write_bytes(b"k" * 32)
            (directory / "reader_session_key").chmod(0o600)
            (directory / "tenant_key").write_bytes(b"t" * 32)
            (directory / "tenant_key").chmod(0o600)
        before = tools.inventory(str(self.root))
        removed = ["./cwa/reader_session_key", "./kavita/reader_session_key"]
        for path in removed:
            (self.root / path).unlink()
        (self.root / "cwa" / "translations.db").write_bytes(b"db-v2-longer")
        after = tools.inventory(str(self.root))
        tools.inventory_after_uninstall(before, after, removed)
        # A key that survives, a retained file that vanishes or changes, and
        # a removal the baseline never had must all fail.
        (self.root / "cwa" / "reader_session_key").write_bytes(b"k" * 32)
        (self.root / "cwa" / "reader_session_key").chmod(0o600)
        with self.assertRaises(tools.SmokeFailure):
            tools.inventory_after_uninstall(
                before, tools.inventory(str(self.root)), removed)
        (self.root / "cwa" / "reader_session_key").unlink()
        (self.root / "kavita" / "tenant_key").unlink()
        with self.assertRaises(tools.SmokeFailure):
            tools.inventory_after_uninstall(
                before, tools.inventory(str(self.root)), removed)
        (self.root / "kavita" / "tenant_key").write_bytes(b"x" * 32)
        (self.root / "kavita" / "tenant_key").chmod(0o600)
        with self.assertRaises(tools.SmokeFailure):
            tools.inventory_after_uninstall(
                before, tools.inventory(str(self.root)), removed)
        with self.assertRaises(tools.SmokeFailure):
            tools.inventory_after_uninstall(
                before, tools.inventory(str(self.root)), ["./cwa/tenant_key"])
        with self.assertRaises(tools.SmokeFailure):
            tools.inventory_after_uninstall(
                before, tools.inventory(str(self.root)), ["./cwa/no-such-key"])


class SmokeScriptContractTests(unittest.TestCase):
    def test_topology_smoke_opt_in_precedes_any_docker_action(self):
        script = ROOT / "scripts/topology-migration-smoke.sh"
        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory) / "docker"
            stub.write_text('#!/bin/sh\nprintf "called" > "$TOPOLOGY_TEST_MARKER"\nexit 1\n')
            stub.chmod(0o700)
            identity = Path(directory) / "id"
            identity.write_text('#!/bin/sh\nprintf "%s\\n" "$TOPOLOGY_TEST_UID"\n')
            identity.chmod(0o700)
            marker = Path(directory) / "docker-called"
            env = dict(os.environ, PATH=f"{directory}:{os.environ['PATH']}",
                       BT_TOPOLOGY_SMOKE_DISPOSABLE="0", TOPOLOGY_TEST_MARKER=str(marker))
            cases = (("fixture", "1", "0", "1000", 0),
                     ("Bad/fixture", "1", "0", "1000", 64),
                     ("fixture-", "1", "0", "1000", 64),
                     ("fixture.", "1", "0", "1000", 64),
                     ("double..separator", "1", "0", "1000", 64),
                     ("fixture", "0", "0", "0", 64),
                     ("fixture", "0", "1", "1000", 64))
            for prefix, validate, opt_in, uid, code in cases:
                with self.subTest(prefix=prefix, validate=validate, opt_in=opt_in, uid=uid):
                    result = subprocess.run([str(script), "unused-image", prefix],
                                            env=dict(env, BT_SMOKE_VALIDATE_PREFIX_ONLY=validate,
                                                     BT_TOPOLOGY_SMOKE_DISPOSABLE=opt_in, TOPOLOGY_TEST_UID=uid),
                                            capture_output=True, text=True, check=False)
                    self.assertEqual(result.returncode, code, result.stderr)
                    self.assertFalse(marker.exists())

    def test_topology_smoke_records_and_replays_both_reader_tags(self):
        source = (ROOT / "scripts/topology-migration-smoke.sh").read_text()
        migration = source.index('operator migrate-topology --env')
        rollback = source.index('operator rollback-topology --env', migration)
        repeat = source.index('operator rollback-topology --env', rollback + 1)
        for reader, port in (("cwa", "CWA_PORT"), ("kavita", "KAVITA_PORT")):
            self.assertLess(source.index(f'api {reader} "${port}" write {reader}-split'), migration)
            readback = source.index(f'api {reader} "$HUB_{port}" verify {reader}-split')
            write = source.index(f'api {reader} "$HUB_{port}" write {reader}-hub')
            verify = source.index(f'api {reader} "$HUB_{port}" verify {reader}-split {reader}-hub')
            self.assertLess(migration, readback)
            self.assertLess(readback, write)
            self.assertLess(write, verify)
            self.assertLess(verify, rollback)
            absent = source.index(f'api {reader} "${port}" verify-absent {reader}-hub --present {reader}-split')
            self.assertLess(rollback, absent)
            self.assertLess(absent, repeat)
        self.assertLess(migration, source.index('--status committed', migration))
        self.assertLess(rollback, source.index('--status rolled_back --prior', rollback))
        self.assertLess(rollback, source.index('before="$(source_start_times)"'))
        self.assertLess(source.index('before="$(source_start_times)"'), repeat)
        self.assertIn('test "$(source_start_times)" = "$before"', source[repeat:])
        self.assertIn('docker network connect "$CWA_NETWORK" "$PROVIDER_CONTAINER"', source)
        self.assertIn('cmp "$WORK_DIR/$reader-prior.json" "$WORK_DIR/$reader/state/state.json"', source)
        self.assertIn('test ! -e "$HUB_DATA/$reader/reader_session_key"', source)
        self.assertIn('for name in "$CWA_INSTALL-private" "$KAVITA_INSTALL-private"', source[repeat:])

    def test_topology_smoke_checkout_failure_and_collision_are_preflight_only(self):
        script = ROOT / "scripts/topology-migration-smoke.sh"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, body in {
                "id": "printf '0\\n'",
                "python3": "cat >/dev/null; exit \"$TOPOLOGY_CHECKOUT_STATUS\"",
                "docker": 'printf "%s\\n" "$*" >> "$TOPOLOGY_CALL_LOG"; exit 0',
                "git": 'exit 99',
            }.items():
                path = root / name
                path.write_text("#!/bin/sh\n" + body + "\n")
                path.chmod(0o700)
            scratch = root / "scratch"
            scratch.mkdir()
            log = root / "docker.log"
            env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", TMPDIR="scratch",
                       BT_TOPOLOGY_SMOKE_DISPOSABLE="1", BT_SMOKE_VALIDATE_PREFIX_ONLY="0",
                       TOPOLOGY_CALL_LOG=str(log))
            result = subprocess.run([str(script), "fixture-image", "fixture"], cwd=root,
                                    env=dict(env, TOPOLOGY_CHECKOUT_STATUS="1"), capture_output=True, text=True)
            self.assertEqual(result.returncode, 64, result.stderr)
            self.assertIn("clean candidate checkout", result.stderr)
            self.assertFalse(log.exists())
            self.assertEqual(list(scratch.iterdir()), [])
            result = subprocess.run([str(script), "fixture-image", "fixture"], cwd=root,
                                    env=dict(env, TOPOLOGY_CHECKOUT_STATUS="0"), capture_output=True, text=True)
            self.assertEqual(result.returncode, 64, result.stderr)
            self.assertIn("container name already exists", result.stderr)
            calls = log.read_text().splitlines()
            self.assertEqual(calls[:3], ["version", "compose version", "image inspect fixture-image"])
            self.assertEqual(len(calls), 4)
            self.assertRegex(calls[3], r"^container inspect fixture-[a-z0-9]{8}-cwa$")
            self.assertEqual(list(scratch.glob("bt-topology.*")), [])

    def test_topology_smoke_environment_matches_real_operator_config(self):
        from btctl_core import InstallConfig, ReleaseIdentity
        from btctl_hub import HubInstallConfig

        source = (ROOT / "scripts/topology-migration-smoke.sh").read_text()
        split = source[source.index('provider_env() {'):source.index('api() {')]
        hub = source[source.index('hub_reader_env() {'):source.index('source_status() {')]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ids = {"cwa": "01234567-89ab-4cde-8123-0123456789ab",
                   "kavita": "11234567-89ab-4cde-8123-0123456789ab"}
            for reader, identifier in ids.items():
                (root / f"{reader}-prior.json").write_text(json.dumps({"install_id": identifier}))
            environment = dict(os.environ, WORK_DIR=directory, ROOT_DIR=str(ROOT),
                               CWA_INSTALL="fixture-cwa-split", KAVITA_INSTALL="fixture-kavita-split",
                               CWA_CONTAINER="fixture-cwa", KAVITA_CONTAINER="fixture-kavita",
                               CWA_NETWORK="fixture-cwa-net", KAVITA_NETWORK="fixture-kavita-net",
                               PROVIDER_CONTAINER="fixture-provider", HUB_CONTAINER="fixture-hub",
                               CWA_PORT="18001", KAVITA_PORT="18002", HUB_CWA_PORT="18003", HUB_KAVITA_PORT="18004",
                               HUB_ENV=str(root / "hub.env"), HUB_STATE=str(root / "hub/state"),
                               HUB_DATA=str(root / "hub/data"))
            header = source[:source.index('SMOKE_IMAGE=')]
            result = subprocess.run(['bash', '-c', 'umask 022\n' + header +
                                     'tools() { python3 "$ROOT_DIR/scripts/engine_smoke_tools.py" "$@"; }\n'
                                     + split + hub], env=environment, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            identity = ReleaseIdentity(version="2.5.3", sha="a" * 40)
            def settings(name):
                path = root / name
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                return dict(line.split("=", 1) for line in path.read_text().splitlines())

            split_configs = {reader: InstallConfig.from_mapping(settings(f"{reader}.env"), identity)
                             for reader in ids}
            hub_settings = settings("hub.env")
            self.assertEqual(hub_settings["BT_TOPOLOGY"], "hub")
            hub_config = HubInstallConfig.from_mapping(hub_settings, identity)
            self.assertEqual({r.name for r in hub_config.runtime.readers}, set(ids))
            for reader_config in hub_config.runtime.readers:
                original = split_configs[reader_config.name]
                self.assertTrue(original.uses_reader_session)
                self.assertEqual(reader_config.environment["BT_READER_CONNECTOR_ID"], ids[reader_config.name])
                self.assertEqual(hub_config.reader_containers[reader_config.name], original.reader_container)
                self.assertEqual(hub_config.reader_networks[reader_config.name], original.reader_network)
                self.assertNotEqual(reader_config.published_port, original.proxy_port)
                self.assertNotEqual(hub_config.data_dir, original.data_dir)

    def test_ordinary_hub_lifecycle_writes_and_verifies_before_and_after_reinstall(self):
        source = (ROOT / 'scripts' / 'hub-btctl-lifecycle-smoke.sh').read_text()
        lifecycle = source[source.index('# This is deliberately caller-owned'):]
        write = lifecycle.index('api_each_reader write')
        first_verify = lifecycle.index('api_each_reader verify')
        uninstall = lifecycle.index(' uninstall --env')
        reinstall = lifecycle.index(' install --env', uninstall)
        second_verify = lifecycle.index('api_each_reader verify', reinstall)
        self.assertLess(write, first_verify)
        self.assertLess(first_verify, uninstall)
        self.assertLess(uninstall, reinstall)
        self.assertLess(reinstall, second_verify)
        self.assertLess(lifecycle.index('doctor --env "$ENV_FILE" --deep --json'), write)
        history = lifecycle.index('"$STATE_DIR/history" "$WORK_DIR/prior-uninstalled.json"')
        self.assertLess(reinstall, history)
        self.assertLess(history, second_verify)
        self.assertIn('assert json.loads(archives[0].read_text()) == state', lifecycle)
        self.assertIn('BT_LOCAL_URL=http://%s:8000/v1/chat/completions', source)
        self.assertNotIn('host.docker.internal', source)
        function = source[source.index('api_each_reader() {'):source.index('# This is deliberately caller-owned')]
        result = subprocess.run(['bash', '-c', 'set -euo pipefail\nROOT_DIR=/fixture\nWORK_DIR=/tmp/fixture\n'
                                 'CWA_PORT=1111\nKAVITA_PORT=2222\n'
                                 'python3() { printf "%s\\n" "$*"; }\n' + function +
                                 '\napi_each_reader write\napi_each_reader verify\n'],
                                capture_output=True, text=True, check=True)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 8)
        for index, port, reader, mode in ((0, 1111, 'cwa', 'cwa-reader-session'),
                                           (2, 2222, 'kavita', 'bearer')):
            for offset, action in ((0, 'write'), (4, 'verify')):
                self.assertIn(f'--base http://127.0.0.1:{port}', lines[index + offset])
                self.assertIn(f'/{reader}.cookie', lines[index + offset])
                self.assertIn(f'--mode {mode}', lines[index + offset])
                self.assertIn(f' {action} ', lines[index + offset + 1])

    def test_smokes_are_executable_valid_bash_with_strict_mode(self):
        for name in (*SMOKES, "engine_smoke_tools.py"):
            with self.subTest(script=name):
                self.assertTrue((ROOT / "scripts" / name).stat().st_mode & 0o111)
        for name in SMOKES:
            with self.subTest(script=name):
                source = (ROOT / "scripts" / name).read_text()
                self.assertEqual(source.splitlines()[0], "#!/usr/bin/env bash")
                self.assertIn("set -euo pipefail", source)
                checked = subprocess.run(
                    ["bash", "-n", str(ROOT / "scripts" / name)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_smokes_never_remove_the_ci_smoke_images_by_name(self):
        for name in SMOKES:
            with self.subTest(script=name):
                source = (ROOT / "scripts" / name).read_text()
                self.assertNotRegex(source, r'image rm[^\n]*"\$SMOKE_IMAGE(-rust)?"')

    def test_digest_rollback_runs_only_immutable_image_ids(self):
        source = (ROOT / "scripts" / "ca-digest-rollback-smoke.sh").read_text()
        self.assertIn("{{.Id}}", source)
        self.assertNotRegex(source, r'(?m)^\s*"\$SMOKE_IMAGE(-rust)?"\s*\\?$')
        self.assertNotIn('--entrypoint python "$SMOKE_IMAGE"', source)

    def test_hub_smoke_uninstalls_the_rust_switched_install_with_candidate(self):
        source = (ROOT / "scripts" / "hub-engine-switch-smoke.sh").read_text()
        failed_switch = source.index("assert_prior_restored switch-failed 3")
        final_switch = source.index("assert_switched 4")
        deep_doctor = source.index('doctor --env "$ENV_FILE" --deep --json')
        uninstall = source.index('"${CANDIDATE_OPERATOR[@]}" uninstall')
        self.assertLess(failed_switch, final_switch)
        self.assertLess(final_switch, deep_doctor)
        self.assertLess(deep_doctor, uninstall)
        self.assertIn("doctor-deep-ok", source)
        self.assertIn("inventory-after-uninstall", source)
        self.assertNotIn('"${RELEASE_OPERATOR[@]}" uninstall', source)

    def test_hub_smoke_write_and_verify_each_reader_with_separate_sessions(self):
        source = (ROOT / 'scripts' / 'hub-engine-switch-smoke.sh').read_text()
        functions = source[source.index('api_client() {'):source.index('assert_doctor() {')]
        script = ('set -euo pipefail\nCWA_PORT=1111\nKAVITA_PORT=2222\n'
                  'CWA_COOKIE_FILE=cwa.cookie\nCOOKIE_FILE=kavita.cookie\n'
                  'tools() { printf "%s\\n" "$*"; }\n' + functions +
                  '\napi_write v2\napi_verify v2 rust\napi_verify_absent rust2 --present v2 rust\n')
        result = subprocess.run(['bash', '-c', script], capture_output=True,
                                text=True, check=True)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 12)
        for index, port, cookie, mode in ((0, 1111, 'cwa.cookie', 'cwa-reader-session'),
                                          (2, 2222, 'kavita.cookie', 'bearer'),
                                          (4, 1111, 'cwa.cookie', 'cwa-reader-session'),
                                          (6, 2222, 'kavita.cookie', 'bearer'),
                                          (8, 1111, 'cwa.cookie', 'cwa-reader-session'),
                                          (10, 2222, 'kavita.cookie', 'bearer')):
            common = f'--base http://127.0.0.1:{port} --origin http://127.0.0.1:{port} --cookie-file {cookie}'
            self.assertEqual(lines[index], f'login {common} --mode {mode}')
            action = 'write' if index < 4 else 'verify' if index < 8 else 'verify-absent'
            tags = 'v2' if index < 4 else 'v2 rust' if index < 8 else 'rust2 --present v2 rust'
            self.assertEqual(lines[index + 1], f'{action} {common} {tags}')

    def test_release_rehearsal_uses_the_released_operator_and_tag(self):
        for name in ("engine-switch-smoke.sh", "hub-engine-switch-smoke.sh"):
            with self.subTest(script=name):
                source = (ROOT / "scripts" / name).read_text()
                self.assertIn("RELEASE_TAG=v2.5.3", source)
                self.assertIn('git clone --quiet --no-hardlinks "$ROOT_DIR" "$RELEASE_DIR"', source)
                self.assertIn('--detach "$RELEASE_TAG"', source)
                self.assertIn('RELEASE_OPERATOR=(python3 "$RELEASE_DIR/btctl.py" --repository "$RELEASE_DIR")', source)
                self.assertIn("--accept-candidate-engine", source)

    def test_rehearsals_read_each_cache_contract_crossing_cold_once(self):
        expected = {
            "engine-switch-smoke.sh": [
                "assert_switched 1 v2 --cold v2\n",
                "assert_prior_restored rolled-back 1 v2 rust --cold rust\n",
            ],
            "hub-engine-switch-smoke.sh": [
                "assert_switched 1 v2 --cold v2\n",
                "assert_prior_restored rolled-back 1 v2 rust --cold rust\n",
            ],
            "ca-digest-rollback-smoke.sh": [
                "api_verify v2a --cold v2a\n",
                "api_verify v2a rust --cold rust\n",
                "api_verify v2a rust v2b --cold v2b\n",
            ],
        }
        for name, crossings in expected.items():
            with self.subTest(script=name):
                source = (ROOT / "scripts" / name).read_text()
                self.assertEqual(source.count("--cold"), len(crossings))
                positions = [source.index(line) for line in crossings]
                self.assertEqual(positions, sorted(positions))

    def test_split_smoke_exercises_snapshot_restore_rollback(self):
        for name in ("engine-switch-smoke.sh", "hub-engine-switch-smoke.sh"):
            with self.subTest(script=name):
                source = (ROOT / "scripts" / name).read_text()
                restore = source.index('rollback-engine --env "$ENV_FILE" --restore-snapshot --yes --json')
                self.assertLess(source.index("api_write rust2"), restore)
                self.assertLess(restore, source.index("api_verify_absent rust2 --present v2 rust"))

    def test_split_smoke_exercises_rust_deep_doctor_before_rollback(self):
        source = (ROOT / "scripts" / "engine-switch-smoke.sh").read_text()
        switched = source.index("assert_switched 1 v2")
        doctor = source.index('"${CANDIDATE_OPERATOR[@]}" doctor --env "$ENV_FILE" --deep --json')
        gate = source.index("| tools doctor-deep-ok", doctor)
        rollback = source.index('"${CANDIDATE_OPERATOR[@]}" rollback-engine', switched)
        self.assertLess(switched, doctor)
        self.assertLess(doctor, gate)
        self.assertLess(gate, rollback)
        reference_doctor = source.index('"${RELEASE_OPERATOR[@]}" doctor --env "$ENV_FILE" --deep --json')
        self.assertLess(reference_doctor, switched)
        self.assertLess(source.index('| tools doctor-deep-ok', reference_doctor), switched)


class CwaLoginTests(unittest.TestCase):
    def test_reader_session_login_keeps_only_plugin_cookie(self):
        from email.message import Message

        upstream, issued = Message(), Message()
        upstream.add_header('Set-Cookie', 'session=synthetic-fixture-cookie; Path=/')
        issued.add_header('Set-Cookie', 'ignored=unrelated-fixture-cookie; Path=/')
        issued.add_header('Set-Cookie', 'bt-cwa-session=synthetic-plugin-cookie; Path=/')
        with tempfile.TemporaryDirectory() as directory:
            client = tools.Client('http://app.test', 'http://app.test', 'ua',
                                  os.path.join(directory, 'cookie'))
            with mock.patch.object(client, 'call', side_effect=[(upstream, b''), (issued, b'')]) as call:
                client.login('cwa-reader-session')
            self.assertEqual(call.call_count, 2)
            self.assertEqual(call.call_args_list[0].args,
                             ('GET', f'http://app.test/fixture/login?user={tools.CWA_FIXTURE_USER}'))
            self.assertEqual(call.call_args_list[1].args, ('POST', 'http://app.test/bt-api/session'))
            self.assertEqual(call.call_args_list[1].kwargs['headers']['Origin'], 'http://app.test')
            self.assertEqual(call.call_args_list[1].kwargs['headers']['Cookie'],
                             'session=synthetic-fixture-cookie')
            self.assertEqual(client._cookie(), 'bt-cwa-session=synthetic-plugin-cookie')

    def test_split_reader_session_login_accepts_the_split_cookie_name(self):
        """A split CWA install issues the default bt-session, not the hub's bt-cwa-session."""
        from email.message import Message

        upstream, issued = Message(), Message()
        upstream.add_header('Set-Cookie', 'session=synthetic-fixture-cookie; Path=/')
        issued.add_header('Set-Cookie', 'bt-session=synthetic-split-cookie; Path=/')
        with tempfile.TemporaryDirectory() as directory:
            client = tools.Client('http://app.test', 'http://app.test', 'ua',
                                  os.path.join(directory, 'cookie'))
            with mock.patch.object(client, 'call', side_effect=[(upstream, b''), (issued, b'')]):
                client.login('cwa-reader-session', session_cookie='bt-session')
            self.assertEqual(client._cookie(), 'bt-session=synthetic-split-cookie')

    def test_topology_split_cwa_login_expects_the_split_cookie(self):
        source = (ROOT / "scripts/topology-migration-smoke.sh").read_text()
        start = source.index('api() {')
        function = source[start:source.index('\n}\n', start) + 3]
        result = subprocess.run(
            ['bash', '-c', 'set -euo pipefail\nWORK_DIR=/tmp/fixture\nCWA_PORT=1111\n'
             'tools() { printf "%s\\n" "$*"; }\n' + function +
             'api cwa 1111 write t\napi cwa 3333 write t\napi kavita 2222 write t\n'],
            capture_output=True, text=True, check=True)
        logins = [line for line in result.stdout.splitlines() if line.startswith('login ')]
        self.assertEqual(len(logins), 3)
        self.assertIn('--mode cwa-reader-session --session-cookie bt-session', logins[0])
        self.assertNotIn('--session-cookie', logins[1])
        self.assertNotIn('--session-cookie', logins[2])

    def test_reader_session_login_requires_issued_cookie(self):
        from email.message import Message

        upstream, issued = Message(), Message()
        upstream.add_header('Set-Cookie', 'session=synthetic-fixture-cookie; Path=/')
        issued.add_header('Set-Cookie', 'unrelated=synthetic-other-cookie; Path=/')
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'cookie')
            client = tools.Client('http://app.test', 'http://app.test', 'ua', path)
            with mock.patch.object(client, 'call', side_effect=[(upstream, b''), (issued, b'')]):
                with self.assertRaisesRegex(tools.SmokeFailure, 'session cookie'):
                    client.login('cwa-reader-session')
            self.assertFalse(os.path.exists(path))

    def test_cwa_login_claims_a_numeric_user_for_a_stable_tenant(self):
        """A per-cookie tenant would lose data across every container restart."""
        from unittest import mock

        from reader_session import _cwa_cookie_user
        from tests.python.test_cwa_strong_fixture import create_cwa_strong_app

        fixture = create_cwa_strong_app().test_client()
        requested = []

        def call(_self, method, url, **_kwargs):
            requested.append(url)
            path = url.split("http://app.test", 1)[1]
            response = fixture.open(path, method=method, headers={"User-Agent": "ua"})
            return response.headers, response.data

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(tools.Client, "call", call):
            client = tools.Client("http://app.test", "http://app.test", "ua",
                                  os.path.join(directory, "cookie"))
            client.login("cwa")
            name, _, value = client._cookie().partition("=")

        self.assertEqual(requested, [f"http://app.test/fixture/login?user={tools.CWA_FIXTURE_USER}"])
        self.assertEqual(name, "session")
        self.assertEqual(_cwa_cookie_user(name, value), tools.CWA_FIXTURE_USER)


class VerifyAbsentTests(unittest.TestCase):
    """Snapshot restore must discard post-switch writes but keep snapshot data."""

    @staticmethod
    def fake_api(glossary_tags, feedback_up, cached_tags):
        def api(_self, method, path, body=None):
            if path.startswith("/glossary"):
                return {"entries": [
                    {"source": f"term-{tag}", "target": f"target-{tag}"}
                    for tag in glossary_tags
                ]}
            if path.startswith("/feedback/summary"):
                return {"summary": {"up": feedback_up, "down": 0, "total": feedback_up}}
            if path == "/provider-policy":
                return {}
            if path == "/translate/batch":
                tag = body["paragraphs"][0].split(" ", 1)[0]
                return {
                    "cached": [tag in cached_tags] * 2,
                    "translations": ["translated:" + text for text in body["paragraphs"]],
                }
            raise AssertionError(f"unexpected api call {method} {path}")

        return api

    def run_case(self, *, glossary, feedback_up, cached, absent, present):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(
                    tools.Client, "api", self.fake_api(glossary, feedback_up, cached)):
            client = tools.Client(
                "http://app.test", "http://app.test", "ua",
                os.path.join(directory, "cookie"))
            client.verify_absent(absent, present)

    def test_absent_tag_is_gone_and_present_tags_remain(self):
        self.run_case(
            glossary=("v2", "rust"), feedback_up=2, cached={"v2", "rust"},
            absent=["rust2"], present=["v2", "rust"])

    def test_surviving_absent_data_is_refused(self):
        cases = (
            # Glossary still holds the post-switch entry.
            {"glossary": ("v2", "rust", "rust2"), "feedback_up": 2,
             "cached": {"v2", "rust"}},
            # Feedback still counts the post-switch entry.
            {"glossary": ("v2", "rust"), "feedback_up": 3,
             "cached": {"v2", "rust"}},
            # Cache still holds the post-switch translation.
            {"glossary": ("v2", "rust"), "feedback_up": 2,
             "cached": {"v2", "rust", "rust2"}},
            # A snapshot entry lost its cache entry.
            {"glossary": ("v2", "rust"), "feedback_up": 2,
             "cached": {"v2"}},
        )
        for case in cases:
            with self.subTest(case=case), self.assertRaises(tools.SmokeFailure):
                self.run_case(absent=["rust2"], present=["v2", "rust"], **case)

    def test_a_tag_cannot_be_both_present_and_absent(self):
        with self.assertRaises(tools.SmokeFailure):
            self.run_case(
                glossary=("v2", "rust2"), feedback_up=2, cached={"v2", "rust2"},
                absent=["rust2"], present=["v2", "rust2"])

    def test_verify_absent_command_wires_tags_and_present(self):
        seen = {}

        def record(_self, absent, present):
            seen["absent"], seen["present"] = absent, present

        with mock.patch.object(tools.Client, "verify_absent", record):
            status = tools.main([
                "verify-absent", "--base", "http://app.test",
                "--origin", "http://app.test", "--cookie-file", "unused",
                "rust2", "--present", "v2", "rust",
            ])
        self.assertEqual(status, 0)
        self.assertEqual(seen, {"absent": ["rust2"], "present": ["v2", "rust"]})


class VerifyColdTests(unittest.TestCase):
    """A cache-contract boundary reads a tag cold once, then from the new cache."""

    @staticmethod
    def run_case(*, cached, tags, cold):
        cached = set(cached)
        calls = []

        def api(_self, method, path, body=None):
            if path.startswith("/glossary"):
                return {"entries": [
                    {"source": f"term-{tag}", "target": f"target-{tag}"} for tag in tags
                ]}
            if path.startswith("/feedback/summary"):
                return {"summary": {"up": len(tags), "down": 0, "total": len(tags)}}
            if path == "/provider-policy":
                return {}
            if path == "/translate/batch":
                tag = body["paragraphs"][0].split(" ", 1)[0]
                calls.append(tag)
                hit = tag in cached
                cached.add(tag)
                return {
                    "cached": [hit] * 2,
                    "translations": ["translated:" + text for text in body["paragraphs"]],
                }
            raise AssertionError(f"unexpected api call {method} {path}")

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(tools.Client, "api", api):
            client = tools.Client(
                "http://app.test", "http://app.test", "ua", os.path.join(directory, "cookie"))
            client.verify(tags, cold=cold)
        return calls

    def test_cold_tag_misses_once_then_reads_from_the_new_cache(self):
        calls = self.run_case(cached={"rust"}, tags=["v2", "rust"], cold=["v2"])
        self.assertEqual(calls, ["v2", "v2", "rust"])

    def test_cold_tag_served_from_the_old_contract_is_refused(self):
        with self.assertRaisesRegex(tools.SmokeFailure, "v2: crossed the cache contract"):
            self.run_case(cached={"v2"}, tags=["v2"], cold=["v2"])

    def test_cold_tag_must_be_verified(self):
        with self.assertRaises(tools.SmokeFailure):
            self.run_case(cached={"v2"}, tags=["v2"], cold=["rust"])

    def test_warm_tags_still_require_cache_hits(self):
        with self.assertRaisesRegex(tools.SmokeFailure, "rust: cached translation was lost"):
            self.run_case(cached={"v2"}, tags=["v2", "rust"], cold=[])

    def test_verify_command_wires_cold_tags(self):
        seen = {}

        def record(_self, tags, cold=()):
            seen["tags"], seen["cold"] = tags, list(cold)

        with mock.patch.object(tools.Client, "verify", record):
            status = tools.main([
                "verify", "--base", "http://app.test",
                "--origin", "http://app.test", "--cookie-file", "unused",
                "v2", "rust", "--cold", "v2",
            ])
        self.assertEqual(status, 0)
        self.assertEqual(seen, {"tags": ["v2", "rust"], "cold": ["v2"]})


@contextmanager
def _engine_provider_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _post_chat_completion(port, body):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(
            "POST", "/v1/chat/completions", body=body,
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


class EngineProviderFixtureTests(unittest.TestCase):
    def test_single_chat_completion_returns_translated_content(self):
        payload = {
            "messages": [
                {"role": "system", "content": "Translate to Spanish."},
                {"role": "user", "content": "Hello world"},
            ]
        }
        with _engine_provider_server() as port:
            status, body = _post_chat_completion(port, json.dumps(payload).encode())
        self.assertEqual(status, 200)
        choice = json.loads(body)["choices"][0]
        self.assertEqual(choice["finish_reason"], "stop")
        self.assertTrue(choice["message"]["content"].startswith("translated:"))
        self.assertEqual(choice["message"]["content"], "translated:Hello world")

    def test_segmented_request_preserves_segment_ids_and_order(self):
        segments = [
            {"id": "seg-b", "text": "Beta"},
            {"id": "seg-a", "text": "Alpha"},
            {"id": "seg-c", "text": "Gamma"},
        ]
        payload = {
            "messages": [
                {"role": "system", "content": "Use cwa-translate-segments/v1."},
                {"role": "user", "content": json.dumps({"segments": segments})},
            ]
        }
        with _engine_provider_server() as port:
            status, body = _post_chat_completion(port, json.dumps(payload).encode())
        self.assertEqual(status, 200)
        choice = json.loads(body)["choices"][0]
        self.assertEqual(choice["finish_reason"], "stop")
        content = choice["message"]["content"]
        self.assertIsInstance(content, str)
        envelope = json.loads(content)
        self.assertEqual(envelope["protocol"], "cwa-translate-segments/v1")
        self.assertEqual(
            envelope["translations"],
            [
                {"id": "seg-b", "text": "translated:Beta"},
                {"id": "seg-a", "text": "translated:Alpha"},
                {"id": "seg-c", "text": "translated:Gamma"},
            ],
        )
        self.assertEqual(
            [item["id"] for item in envelope["translations"]],
            [segment["id"] for segment in segments],
        )

    def test_malformed_requests_fail_cleanly_without_a_stack_trace(self):
        malformed = (
            b"not json {",
            json.dumps({"no_messages": True}).encode(),
            json.dumps({
                "messages": [
                    {"role": "system", "content": "cwa-translate-segments/v1"},
                    {"role": "user", "content": "not-json"},
                ]
            }).encode(),
        )
        good = json.dumps({
            "messages": [
                {"role": "system", "content": "Translate."},
                {"role": "user", "content": "Hello world"},
            ]
        }).encode()
        with _engine_provider_server() as port:
            for body in malformed:
                with self.subTest(body=body):
                    status, response_body = _post_chat_completion(port, body)
                    self.assertEqual(status, 400)
                    self.assertEqual(response_body, b"")
                    self.assertNotIn(b"Traceback", response_body)
            # A clean failure leaves the fixture serving; a hang would have
            # raised on the short client timeout above.
            status, _ = _post_chat_completion(port, good)
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()


class ReleaseBaselineTests(unittest.TestCase):
    """v2.5.3 pins nginx=1.30.8-r2, krb5-libs=1.22.3-r0 and busybox,
    busybox-binsh and ssl_client 1.37.0-r32, which Alpine withdrew;
    rehearsals re-pin only those."""

    HELPER = ROOT / "scripts/repin-release-baseline.sh"
    RELEASED = ("RUN apk add --no-cache \\\n    busybox=1.37.0-r32 \\\n"
                "    busybox-binsh=1.37.0-r32 \\\n    krb5-libs=1.22.3-r0 \\\n"
                "    nginx=1.30.8-r2 \\\n    ssl_client=1.37.0-r32 \\\n    pcre2=10.49-r0\n")

    def run_helper(self, dockerfile_text):
        with tempfile.TemporaryDirectory() as directory:
            dockerfile = Path(directory) / "Dockerfile"
            dockerfile.write_text(dockerfile_text)
            result = subprocess.run(["sh", str(self.HELPER), directory],
                                    capture_output=True, text=True, check=False)
            return result, dockerfile.read_text()

    def test_withdrawn_pins_are_the_only_change(self):
        result, text = self.run_helper(self.RELEASED)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(text, self.RELEASED.replace("nginx=1.30.8-r2", "nginx=1.30.9-r0")
                         .replace("krb5-libs=1.22.3-r0", "krb5-libs=1.22.4-r0")
                         .replace("1.37.0-r32", "1.37.0-r34"))
        self.assertEqual(result.stderr.count("re-pinned"), 5)

    def test_baseline_without_the_withdrawn_pins_fails(self):
        current = "RUN apk add --no-cache \\\n    nginx=1.30.9-r0 \\\n    pcre2=10.49-r0\n"
        result, text = self.run_helper(current)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(text, current)

    def test_baseline_missing_one_withdrawn_pin_fails_unchanged(self):
        partial = self.RELEASED.replace("krb5-libs=1.22.3-r0", "krb5-libs=1.22.4-r0")
        result, text = self.run_helper(partial)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("krb5-libs=1.22.3-r0", result.stderr)
        self.assertEqual(text, partial)

    def test_release_rehearsals_repin_before_building_the_baseline(self):
        for script, build in (("engine-switch-smoke.sh", 'RELEASE_REVISION="$(git -C "$RELEASE_DIR" rev-parse HEAD)"'),
                              ("hub-engine-switch-smoke.sh", 'RELEASE_REVISION="$(git -C "$RELEASE_DIR" rev-parse HEAD)"'),
                              ("ca-digest-rollback-smoke.sh", "docker build --pull=false --quiet --tag \"$RELEASED_TAG\"")):
            with self.subTest(script=script):
                source = (ROOT / "scripts" / script).read_text()
                self.assertLess(source.index("repin-release-baseline.sh"), source.index(build))
