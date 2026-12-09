"""Contracts for the ADR-025 engine switch smoke helpers."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts import engine_smoke_tools as tools


ROOT = Path(__file__).resolve().parents[2]
SMOKES = (
    "engine-switch-smoke.sh",
    "hub-engine-switch-smoke.sh",
    "ca-digest-rollback-smoke.sh",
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

    def test_doctor_report_requires_every_check_ok(self):
        tools.doctor_ok({"ok": True, "checks": [{"status": "ok"}]})
        for report in (
            {"ok": False, "checks": [{"status": "ok"}]},
            {"ok": True, "checks": [{"status": "ok"}, {"status": "fail"}]},
            {"ok": True, "checks": []},
        ):
            with self.subTest(report=report), self.assertRaises(tools.SmokeFailure):
                tools.doctor_ok(report)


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


class SmokeScriptContractTests(unittest.TestCase):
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

    def test_release_rehearsal_uses_the_released_operator_and_tag(self):
        for name in ("engine-switch-smoke.sh", "hub-engine-switch-smoke.sh"):
            with self.subTest(script=name):
                source = (ROOT / "scripts" / name).read_text()
                self.assertIn("RELEASE_TAG=v2.5.3", source)
                self.assertIn('git clone --quiet --no-hardlinks "$ROOT_DIR" "$RELEASE_DIR"', source)
                self.assertIn('--detach "$RELEASE_TAG"', source)
                self.assertIn('RELEASE_OPERATOR=(python3 "$RELEASE_DIR/btctl.py" --repository "$RELEASE_DIR")', source)
                self.assertIn("--accept-candidate-engine", source)


if __name__ == "__main__":
    unittest.main()


class CwaLoginTests(unittest.TestCase):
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
