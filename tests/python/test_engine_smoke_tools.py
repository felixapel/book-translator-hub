"""Contracts for the ADR-025 engine switch smoke helpers."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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

    def test_release_rehearsal_uses_the_released_operator_and_tag(self):
        for name in ("engine-switch-smoke.sh", "hub-engine-switch-smoke.sh"):
            with self.subTest(script=name):
                source = (ROOT / "scripts" / name).read_text()
                self.assertIn("RELEASE_TAG=v2.5.3", source)
                self.assertIn('git clone --quiet --no-hardlinks "$ROOT_DIR" "$RELEASE_DIR"', source)
                self.assertIn('--detach "$RELEASE_TAG"', source)
                self.assertIn('RELEASE_OPERATOR=(python3 "$RELEASE_DIR/btctl.py" --repository "$RELEASE_DIR")', source)
                self.assertIn("--accept-candidate-engine", source)

    def test_split_smoke_exercises_snapshot_restore_rollback(self):
        source = (ROOT / "scripts" / "engine-switch-smoke.sh").read_text()
        self.assertIn(
            'rollback-engine --env "$ENV_FILE" --restore-snapshot --yes --json', source)
        self.assertIn("verify-absent", source)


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


if __name__ == "__main__":
    unittest.main()
