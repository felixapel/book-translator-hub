"""Synthetic-fixture tests for the read-only worktree inventory tool."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.worktree_inventory import build_inventory, main

PRIVATE_UNTRACKED_NAME = "private-untracked-name.txt"


def _git_env(home: Path) -> dict:
    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_NAME": "Inventory Test",
            "GIT_AUTHOR_EMAIL": "inventory@example.invalid",
            "GIT_COMMITTER_NAME": "Inventory Test",
            "GIT_COMMITTER_EMAIL": "inventory@example.invalid",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "HOME": str(home),
        }
    )
    return env


class WorktreeInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="bth-inventory-"))
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.home = self.temp / "home"
        self.home.mkdir()
        self.env = _git_env(self.home)
        # Repository path contains spaces on purpose (porcelain -z parsing).
        self.repo = self.temp / "main repo"
        self.repo.mkdir()
        self.git(self.repo, "init", "--initial-branch=main")
        (self.repo / "tracked.txt").write_text("one\n", encoding="utf-8")
        self.git(self.repo, "add", "tracked.txt")
        self.git(self.repo, "commit", "-m", "c1")
        (self.repo / "tracked.txt").write_text("two\n", encoding="utf-8")
        self.git(self.repo, "add", "tracked.txt")
        self.git(self.repo, "commit", "-m", "c2")
        # merged-branch stays at c1, an ancestor of main (c2).
        self.git(self.repo, "branch", "merged-branch", "HEAD~1")
        # unique-branch diverges from c1 and is never merged into main.
        self.git(self.repo, "checkout", "-b", "unique-branch", "HEAD~1")
        (self.repo / "unique.txt").write_text("unique\n", encoding="utf-8")
        self.git(self.repo, "add", "unique.txt")
        self.git(self.repo, "commit", "-m", "unique")
        self.git(self.repo, "checkout", "main")

    def git(self, cwd: Path, *args: str) -> None:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, f"git {args}: {result.stderr}")

    def add_worktree(self, name: str, *args: str) -> Path:
        path = self.temp / name
        if args[:1] == ("-b",):
            # git worktree add: options precede <path>, commit-ish follows.
            self.git(self.repo, "worktree", "add", "-b", args[1], str(path), *args[2:])
        else:
            self.git(self.repo, "worktree", "add", str(path), *args)
        return path

    def by_branch(self, inventory: dict, name: str) -> dict:
        for branch in inventory["branches"]:
            if branch["name"] == name:
                return branch
        self.fail(f"branch {name} missing from inventory")

    def worktree_for_branch(self, inventory: dict, name: str) -> dict:
        for worktree in inventory["worktrees"]:
            if worktree["branch"] == f"refs/heads/{name}":
                return worktree
        self.fail(f"no worktree for branch {name}")

    def test_short_local_base_with_slash_remains_protected(self):
        self.git(self.repo, 'branch', 'integration/qualification', 'HEAD')
        for ref in ('integration/qualification', 'refs/heads/integration/qualification'):
            result = build_inventory(self.repo, ref)
            self.assertEqual(result['repository']['base_local_branch'], 'integration/qualification')
            self.assertTrue(self.by_branch(result, 'integration/qualification')['protected'])

    def test_merged_unique_detached_locked_and_missing(self):
        feature_wt = self.add_worktree("wt feature", "unique-branch")
        detached_wt = self.add_worktree("wt-detached", "--detach", "HEAD")
        locked_wt = self.add_worktree("wt-locked", "merged-branch")
        self.git(locked_wt, "worktree", "lock", "--reason", "ci fixture", str(locked_wt))
        missing_wt = self.add_worktree("wt-missing", "-b", "orphan-branch")
        shutil.rmtree(missing_wt)

        inventory = build_inventory(self.repo)

        main = self.by_branch(inventory, "main")
        self.assertTrue(main["protected"])
        self.assertTrue(main["merged_into_base"])
        self.assertFalse(main["unique_vs_base"])

        merged = self.by_branch(inventory, "merged-branch")
        self.assertTrue(merged["merged_into_base"])
        self.assertFalse(merged["unique_vs_base"])
        self.assertFalse(merged["protected"])
        self.assertEqual(merged["checked_out_in"], str(locked_wt))

        unique = self.by_branch(inventory, "unique-branch")
        self.assertFalse(unique["merged_into_base"])
        self.assertTrue(unique["unique_vs_base"])
        self.assertEqual(unique["checked_out_in"], str(feature_wt))

        orphan = self.by_branch(inventory, "orphan-branch")
        self.assertEqual(orphan["checked_out_in"], str(missing_wt))

        detached = [w for w in inventory["worktrees"] if w["detached"]]
        self.assertEqual(len(detached), 1)
        self.assertIsNone(detached[0]["branch"])
        self.assertEqual(detached[0]["path"], str(detached_wt))

        locked = self.worktree_for_branch(inventory, "merged-branch")
        self.assertTrue(locked["locked"])
        self.assertEqual(locked["lock_reason"], "ci fixture")

        missing = self.worktree_for_branch(inventory, "orphan-branch")
        self.assertTrue(missing["missing"])
        self.assertIsNone(missing["dirty"])

        primary = [w for w in inventory["worktrees"] if w["is_primary"]]
        self.assertEqual(len(primary), 1)
        self.assertEqual(primary[0]["ownership"], "primary")
        self.assertEqual(unique["ownership"], "unknown")

    def test_unknown_ownership_never_recommends_cleanup(self):
        self.add_worktree("wt-feature", "unique-branch")
        inventory = build_inventory(self.repo)
        for worktree in inventory["worktrees"]:
            self.assertIsNone(worktree["cleanup_recommendation"])
        for branch in inventory["branches"]:
            self.assertIsNone(branch["cleanup_recommendation"])
            self.assertEqual(branch["ownership"], "unknown")

    def test_dirty_counts_without_untracked_filenames(self):
        feature_wt = self.add_worktree("wt-feature", "unique-branch")
        (feature_wt / "tracked.txt").write_text("dirty\n", encoding="utf-8")
        (feature_wt / "unique.txt").write_text("staged\n", encoding="utf-8")
        self.git(feature_wt, "add", "unique.txt")
        (feature_wt / PRIVATE_UNTRACKED_NAME).write_text("x\n", encoding="utf-8")

        inventory = build_inventory(self.repo)
        worktree = self.worktree_for_branch(inventory, "unique-branch")
        self.assertTrue(worktree["dirty"]["clean"] is False)
        self.assertGreaterEqual(worktree["dirty"]["unstaged"], 1)
        self.assertGreaterEqual(worktree["dirty"]["staged"], 1)
        self.assertGreaterEqual(worktree["dirty"]["untracked"], 1)
        self.assertNotIn(PRIVATE_UNTRACKED_NAME, json.dumps(inventory))

    def test_release_checkout_independent_of_other_worktrees(self):
        feature_wt = self.add_worktree("wt-feature", "unique-branch")
        (feature_wt / "tracked.txt").write_text("dirty\n", encoding="utf-8")

        inventory = build_inventory(self.repo)
        release = inventory["release_checkout"]
        self.assertEqual(release["path"], str(self.repo))
        self.assertTrue(release["excludes_other_worktrees"])
        self.assertTrue(release["clean"])

        (self.repo / "tracked.txt").write_text("dirty main\n", encoding="utf-8")
        inventory = build_inventory(self.repo)
        self.assertFalse(inventory["release_checkout"]["clean"])

    def test_read_only_no_git_writes(self):
        feature_wt = self.add_worktree("wt-feature", "unique-branch")
        (feature_wt / PRIVATE_UNTRACKED_NAME).write_text("x\n", encoding="utf-8")

        def snapshot(root: Path) -> dict:
            state = {}
            for path in sorted(root.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                    state[path.relative_to(root).as_posix()] = digest
            return state

        git_before = snapshot(self.repo / ".git")
        files_before = snapshot(self.repo)
        build_inventory(self.repo)
        self.assertEqual(snapshot(self.repo / ".git"), git_before)
        self.assertEqual(snapshot(self.repo), files_before)

    def test_cli_json_and_text(self):
        self.add_worktree("wt-feature", "unique-branch")
        json_path = self.temp / "inventory.json"
        with open(json_path, "w", encoding="utf-8") as handle:
            code = main(["--repo", str(self.repo), "--json"], stdout=handle)
        self.assertEqual(code, 0)
        parsed = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["schema"], 1)
        self.assertIn("release_checkout", parsed)

        code = main(["--repo", str(self.repo)])
        self.assertEqual(code, 0)

    def test_missing_repository_is_an_error_not_a_crash(self):
        code = main(["--repo", str(self.temp / "does-not-exist")])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
