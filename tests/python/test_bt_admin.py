"""ADR-023 bt-admin invocation contract (operation equivalence: tools/parity/m45_admin.py)."""

import io
import json
import os
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import bt_admin

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "bt_admin.py"


class BtAdminInvocationTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="bt-admin-test-"))
        self.addCleanup(shutil.rmtree, self.directory)
        self.command = self.directory / "bt-admin"
        shutil.copyfile(SOURCE, self.command)
        (self.directory / "VERSION").write_text("2.5.3\n", encoding="utf-8")

    def run_admin(self, *arguments):
        return subprocess.run(
            [sys.executable, str(self.command), *arguments],
            capture_output=True,
            text=True,
            timeout=30,
            env={"PATH": os.defpath},
            check=False,
        )

    def test_hub_key_validation_is_atomic_across_both_readers(self):
        root = self.directory / "hub"
        root.mkdir()
        readers = ["cwa", "kavita"]
        keys = []
        for name in readers:
            folder = root / name
            folder.mkdir()
            key = folder / "reader_session_key"
            key.write_bytes(b"s" * 32)
            keys.append(key)
        uid, gid = str(os.geteuid()), str(os.getegid())
        self.assertEqual(bt_admin.main(["1", "prepare-hub-data", str(root), uid, gid, *readers]), 0)
        inspect = ["1", "inspect-hub-keys", str(root), uid, *readers]
        remove = ["1", "remove-hub-keys", str(root), *readers]
        keys[1].chmod(0o644)
        self.assertEqual(bt_admin.main(inspect), 3)
        self.assertEqual(bt_admin.main(remove), 3)
        self.assertTrue(all(key.exists() for key in keys))
        keys[1].chmod(0o600)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(bt_admin.main(inspect), 0)
            self.assertEqual(bt_admin.main(remove), 0)
            self.assertEqual(bt_admin.main(remove), 0)
            self.assertEqual(bt_admin.main(inspect), 0)
        self.assertEqual([json.loads(line) for line in output.getvalue().splitlines()],
                         [dict.fromkeys(readers, True), dict.fromkeys(readers, False)])

    def test_probe_never_creates_a_missing_database_or_writes_to_a_healthy_one(self):
        path = self.directory / "data.db"
        probe = ["1", "probe-sqlite", str(path)]
        self.assertEqual(bt_admin.main(probe), 2)
        self.assertFalse(path.exists())
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE probe (n INTEGER)")
        db.close()
        before = path.read_bytes()
        self.assertEqual(bt_admin.main(probe), 0)
        self.assertEqual(path.read_bytes(), before)

    def test_image_version_reads_the_version_beside_the_executable(self):
        self.assertEqual(self.run_admin("1", "image-version", "2.5.3").returncode, 0)
        self.assertEqual(self.run_admin("1", "image-version", "2.5.4").returncode, 3)
        (self.directory / "VERSION").unlink()
        self.assertEqual(self.run_admin("1", "image-version", "2.5.3").returncode, 1)

    def test_unknown_versions_operations_and_shapes_are_usage_errors(self):
        for arguments in (
            (),
            ("1",),
            ("2", "image-version", "2.5.3"),
            ("v1", "image-version", "2.5.3"),
            ("1", "unknown"),
            ("1", "image-version"),
            ("1", "image-version", "2.5.3", "extra"),
            ("1", "probe-providers", "extra"),
            ("1", "probe-reader-auth", "audiobookshelf", "http://127.0.0.1:9/"),
            ("1", "remove-credential", "/data", "translations.db"),
            ("1", "prepare-data", "/data", "-1", "102"),
            ("1", "prepare-data", "/data", "101"),
            ("1", "prepare-hub-data", "/data", "101", "x", "cwa"),
        ):
            with self.subTest(arguments=arguments):
                result = self.run_admin(*arguments)
                self.assertEqual(result.returncode, 64)
                self.assertEqual(result.stdout, "")

    def test_invalid_reader_lists_are_rejections_like_the_frozen_scripts(self):
        data = self.directory / "data"
        data.mkdir()
        for arguments in (
            ("1", "inspect-hub-keys", str(data), "101", "cwa", "cwa"),
            ("1", "verify-hub-data", str(data), "kavita", "kavita"),
            ("1", "inspect-hub-keys", str(data), "101", "audiobookshelf"),
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.run_admin(*arguments).returncode, 3)

    def test_failures_never_echo_paths_or_values(self):
        secret = self.directory / "private-secret-name"
        result = self.run_admin("1", "remove-credential", str(secret), "reader_session_key")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("private-secret-name", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_unreachable_probe_targets_exit_2_without_output(self):
        result = self.run_admin("1", "probe-http", "http://127.0.0.1:9/")
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        result = self.run_admin("1", "probe-sqlite", str(self.directory / "missing.db"))
        self.assertEqual((result.returncode, result.stdout), (2, ""))


class ImageWiringTests(unittest.TestCase):
    def test_dockerfile_ships_bt_admin_and_declares_the_runtime_contract(self):
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn('LABEL io.book-translator.engine="python" \\\n', dockerfile)
        self.assertIn('      io.book-translator.admin-abi="1"\n', dockerfile)
        self.assertIn("COPY bt_admin.py ./bt-admin\n", dockerfile)
        self.assertIn("RUN chmod 755 docker-entrypoint.sh bt-admin\n", dockerfile)

    def test_the_script_uses_the_image_interpreter_without_a_shell(self):
        first_line = SOURCE.read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(first_line, "#!/usr/local/bin/python")


if __name__ == "__main__":
    unittest.main()
