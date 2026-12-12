"""Generated deployment state is never a build input or a source artifact."""
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


class PrivateArtifactTests(unittest.TestCase):
    def test_private_files_are_ignored_and_examples_remain_trackable(self):
        with tempfile.TemporaryDirectory() as work:
            subprocess.run(["git", "init", "-q", work], check=True)
            Path(work, ".gitignore").write_bytes((ROOT / ".gitignore").read_bytes())
            for name in ("config/api.env", "config/hub.env", "nested/config/api.env",
                         "foo.sqlite", "foo.sqlite3-wal", "config/private.db-shm",
                         "nested/runtime.env", "nested/.env.production"):
                with self.subTest(name=name):
                    self.assertEqual(subprocess.run(
                        ["git", "check-ignore", "-q", name], cwd=work
                    ).returncode, 0)
            for name in (".env.example", ".env.hub.example", "config/example.env.example"):
                self.assertEqual(subprocess.run(
                    ["git", "check-ignore", "-q", name], cwd=work
                ).returncode, 1)

    def test_docker_excludes_private_files_at_any_depth(self):
        patterns = (ROOT / ".dockerignore").read_text().splitlines()
        for suffix in ("*.env", ".env.*", "*.sqlite", "*.sqlite-*", "*.sqlite3",
                       "*.sqlite3-*", "*.db", "*.db-*"):
            self.assertIn("**/" + suffix, patterns)

    def test_exact_fingerprints_and_full_history_gate_on_both_forges(self):
        lines = (ROOT / ".gitleaksignore").read_text().splitlines()
        exceptions = [s for s in lines if s and not s.startswith("#")]
        self.assertEqual(len(exceptions), len(set(exceptions)))
        for fingerprint in exceptions:
            self.assertRegex(fingerprint, r"^[0-9a-f]{40}:[\w./-]+:[\w-]+:[1-9]\d*$")
        for forge in (".github", ".gitea"):
            workflow = (ROOT / forge / "workflows/ci.yml").read_text()
            job = workflow.split("  secret-scan:\n", 1)[1]
            self.assertIn("fetch-depth: 0", job)
            self.assertIn("persist-credentials: false", job)
            self.assertIn("run: sh scripts/scan-secrets.sh", job)
        script = (ROOT / "scripts/scan-secrets.sh").read_text()
        self.assertIn("--redact=100", script)
        self.assertIn("--all --full-history --diff-merges=first-parent --root", script)
        self.assertRegex(script, r"sha256='[a-f0-9]{64}'")
