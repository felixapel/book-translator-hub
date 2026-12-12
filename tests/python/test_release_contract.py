"""Fail-closed contracts for production image releases.

The integration tests build tiny local Git repositories, so they exercise the
same annotated-tag, ancestry, and peeled-mirror checks as the release runner
without contacting either Gitea or GitHub.
"""
from __future__ import annotations

import datetime
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "release_preflight.py"
GITEA_RELEASE = ROOT / ".gitea" / "workflows" / "release.yml"
GITEA_CI = ROOT / ".gitea" / "workflows" / "ci.yml"
GITHUB_RELEASE = ROOT / ".github" / "workflows" / "release.yml"
GITHUB_CI = ROOT / ".github" / "workflows" / "ci.yml"
POLICY_FILE = ROOT / "docs" / "maintainers" / "maintenance-policy.json"
VERSION = "2.5.4"
TAG = f"v{VERSION}"
TODAYS_RELEASE_JOBS = ("preflight", "backend", "frontend", "docker-smoke")
REQUIRED_V3_JOBS = (
    "backend",
    "frontend",
    "reference-parity",
    "rust-candidate",
    "rust-audit",
    "docker-smoke",
)
_POLICY_ABSENT = object()

# Gitea's runner rejects these workflow keys; a quoted key ("if": false) or
# spaced colon (timeout-minutes :) must not slip past a substring scan.
UNSUPPORTED_WORKFLOW_KEY_RE = re.compile(
    r'^\s*["\']?(?:if|timeout-minutes|concurrency|continue-on-error)["\']?\s*:',
    re.MULTILINE,
)

_MAJOR3_COMPARISONS = (
    re.compile(
        r"(?i)(?:release_tag|\btag\b|\bversion\b|\bmajor\b)[^\n]*?"
        r"(?:-eq|-ne|-lt|-le|-gt|-ge)\s+3\b"
    ),
    re.compile(
        r"(?i)\b3\s+(?:-eq|-ne|-lt|-le|-gt|-ge)\b[^\n]*?"
        r"(?:release_tag|\btag\b|\bversion\b|\bmajor\b)"
    ),
    re.compile(
        r"(?i)(?:release_tag|\btag\b|\bversion\b|\bmajor\b)[^\n]*?"
        r"(?:==|=)\s*[\"']?v?3[\"']?(?:\s|\]|\)|;|$)"
    ),
    re.compile(
        r"(?i)(?:release_tag|\btag\b|\bversion\b|\bmajor\b)[^\n]*?"
        r"(?:==|\bin)\s*[\"']?v?3\."
    ),
)


def _major3_assertion_lines(text: str) -> list[str]:
    """Shell lines gating on major version 3, ignoring comments/prose."""
    hits = []
    for line in text.splitlines():
        code = line.split(" #", 1)[0]
        if not code.strip() or code.strip().startswith("#"):
            continue
        if any(pattern.search(code) for pattern in _MAJOR3_COMPARISONS):
            hits.append(line)
    return hits


def _load_preflight_module():
    spec = importlib.util.spec_from_file_location("release_preflight", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def surfaces_for(version: str) -> dict[str, str]:
    return {
        "version_file": version,
        "package": version,
        "lock": version,
        "lock_root": version,
        "ui": version,
        "overlay_css": version,
        "overlay_js": version,
        "changelog": version,
        "unreleased": "",
    }


def policy_for(**overrides) -> dict:
    policy = {
        "branch": "maintenance/v2.5",
        "family": "v2.5",
        "origin_commit": "d" * 40,
        "window_end": None,
        "release_yml_sha256": "0" * 64,
        "state": "inactive",
    }
    policy.update(overrides)
    return policy


def commit_policy_on_main(fixture, text: str) -> str:
    fixture._git("switch", "main")
    policy_path = (
        fixture.repo / "docs" / "maintainers" / "maintenance-policy.json"
    )
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    policy_path.write_text(text)
    fixture._git("add", "docs/maintainers/maintenance-policy.json")
    fixture._git("commit", "-m", "maintenance policy")
    return fixture._git("rev-parse", "HEAD").stdout.strip()


class ReleaseRepository:
    """A disposable repository and bare public mirror for preflight tests.

    ``jobs`` is the job set written to the fixture tree's
    ``.gitea/workflows/release.yml``; ``False`` omits the file entirely.
    ``policy`` defaults to an absent policy file (which also counts as
    ``inactive``); pass a dict for JSON or a string for raw file text.
    """

    def __init__(
        self,
        root: Path,
        versions: dict[str, str] | None = None,
        *,
        version: str | None = None,
        jobs=None,
        policy=_POLICY_ABSENT,
    ):
        self.version = version or VERSION
        self.tag = f"v{self.version}"
        self.repo = root / "source"
        self.mirror = root / "mirror.git"
        self.repo.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.name", "Release Contract Test")
        self._git("config", "user.email", "release-contract@example.invalid")
        values = surfaces_for(self.version)
        values.update(versions or {})
        self.write_version_surfaces(values)
        self.write_release_workflow(
            TODAYS_RELEASE_JOBS if jobs is None else jobs
        )
        if policy is not _POLICY_ABSENT:
            policy_path = (
                self.repo / "docs" / "maintainers" / "maintenance-policy.json"
            )
            policy_path.parent.mkdir(parents=True, exist_ok=True)
            policy_path.write_text(
                policy if isinstance(policy, str) else json.dumps(policy)
            )
        self._git("add", ".")
        self._git("commit", "-m", "release fixture")
        self.sha = self._git("rev-parse", "HEAD").stdout.strip()
        self._git("tag", "-a", self.tag, "-m", self.tag)
        subprocess.run(
            ["git", "init", "--bare", str(self.mirror)],
            check=True,
            capture_output=True,
            text=True,
        )
        self._git("remote", "add", "mirror", str(self.mirror))
        self._git("push", "mirror", "main", self.tag)

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=self.repo,
            check=check,
            capture_output=True,
            text=True,
        )

    def write_version_surfaces(self, values: dict[str, str]) -> None:
        (self.repo / "static").mkdir(exist_ok=True)
        (self.repo / "VERSION").write_text(values["version_file"] + "\n")
        (self.repo / "package.json").write_text(json.dumps({
            "name": "release-fixture",
            "version": values["package"],
        }))
        (self.repo / "package-lock.json").write_text(json.dumps({
            "name": "release-fixture",
            "version": values["lock"],
            "lockfileVersion": 3,
            "packages": {"": {
                "name": "release-fixture",
                "version": values["lock_root"],
            }},
        }))
        (self.repo / "static" / "translator.js").write_text(
            f"const BT_UI_VERSION = '{values['ui']}';\n"
        )
        (self.repo / "overlay").mkdir(exist_ok=True)
        (self.repo / "overlay" / "read.html").write_text(
            f'<link href="/static/css/translator.css?v={values["overlay_css"]}">\n'
            f'<script src="/static/js/translator.js?v={values["overlay_js"]}"></script>\n'
        )
        (self.repo / "CHANGELOG.md").write_text(
            "# Changelog\n\n## [Unreleased]\n\n"
            f"{values['unreleased']}"
            f"## [{values['changelog']}] - 2026-07-12\n"
        )

    def write_release_workflow(self, jobs) -> None:
        workflow = self.repo / ".gitea" / "workflows" / "release.yml"
        if jobs is False:
            workflow.unlink(missing_ok=True)
            return
        workflow.parent.mkdir(parents=True, exist_ok=True)
        blocks = "".join(
            f"  {job}:\n    runs-on: ubuntu-latest\n" for job in jobs
        )
        workflow.write_text(
            'name: Release\non:\n  push:\n    tags: ["v*"]\njobs:\n' + blocks
        )

    def preflight(
        self,
        *,
        tag: str = TAG,
        sha: str | None = None,
        main_ref: str = "refs/heads/main",
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--repository",
                str(self.repo),
                "--tag",
                tag,
                "--sha",
                sha or self.sha,
                "--main-ref",
                main_ref,
                "--mirror-url",
                str(self.mirror),
            ],
            check=False,
            capture_output=True,
            text=True,
        )


class ReleasePreflightTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    def fixture(self, versions: dict[str, str] | None = None) -> ReleaseRepository:
        return ReleaseRepository(Path(self.tempdir.name), versions)

    def assert_failed(self, result: subprocess.CompletedProcess[str], fragment: str):
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(fragment, result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_accepts_matching_annotated_tag_on_main_and_mirror(self):
        fixture = self.fixture()

        result = fixture.preflight()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["version"], VERSION)
        self.assertEqual(payload["tag"], TAG)
        self.assertEqual(payload["sha"], fixture.sha)
        self.assertEqual(payload["mirror_sha"], fixture.sha)
        self.assertEqual(payload["route"], "v2.5-main")
        self.assertEqual(payload["policy_state"], "inactive")

    def test_rejects_non_semver_tag_before_git_ref_interpretation(self):
        fixture = self.fixture()

        result = fixture.preflight(tag="v2.1.4^{commit}")

        self.assert_failed(result, "valid SemVer release tag")

    def test_rejects_each_version_surface_mismatch(self):
        for surface in (
            "version_file",
            "package",
            "lock",
            "lock_root",
            "ui",
            "overlay_css",
            "overlay_js",
            "changelog",
        ):
            with self.subTest(surface=surface):
                with tempfile.TemporaryDirectory() as directory:
                    fixture = ReleaseRepository(
                        Path(directory), {surface: "9.9.9"}
                    )
                    result = fixture.preflight()
                self.assert_failed(result, surface)

    def test_rejects_release_notes_left_under_unreleased(self):
        fixture = self.fixture({"unreleased": "### Added\n\n- pending item\n\n"})

        result = fixture.preflight()

        self.assert_failed(result, "Unreleased section must be empty")

    def test_rejects_checkout_sha_mismatch(self):
        fixture = self.fixture()

        result = fixture.preflight(sha="0" * 40)

        self.assert_failed(result, "checked-out commit")

    def test_rejects_lightweight_release_tag(self):
        fixture = self.fixture()
        fixture._git("tag", "-d", TAG)
        fixture._git("tag", TAG)

        result = fixture.preflight()

        self.assert_failed(result, "annotated tag")

    def test_rejects_tag_commit_outside_main(self):
        fixture = self.fixture()
        fixture._git("switch", "-c", "unmerged")
        (fixture.repo / "unmerged.txt").write_text("not on main\n")
        fixture._git("add", "unmerged.txt")
        fixture._git("commit", "-m", "unmerged release")
        fixture.sha = fixture._git("rev-parse", "HEAD").stdout.strip()
        fixture._git("tag", "-f", "-a", TAG, "-m", TAG)
        fixture._git("push", "--force", "mirror", TAG)

        result = fixture.preflight()

        self.assert_failed(result, "not reachable from")

    def test_rejects_missing_mirror_tag(self):
        fixture = self.fixture()
        fixture._git("--git-dir", str(fixture.mirror), "update-ref", "-d", f"refs/tags/{TAG}")

        result = fixture.preflight()

        self.assert_failed(result, "mirror tag")

    def test_rejects_lightweight_mirror_tag(self):
        fixture = self.fixture()
        fixture._git(
            "--git-dir",
            str(fixture.mirror),
            "update-ref",
            f"refs/tags/{TAG}",
            fixture.sha,
        )

        result = fixture.preflight()

        self.assert_failed(result, "same annotated tag")

    def test_rejects_mirror_tag_pointing_to_a_different_commit(self):
        fixture = self.fixture()
        (fixture.repo / "later.txt").write_text("different mirror commit\n")
        fixture._git("add", "later.txt")
        fixture._git("commit", "-m", "different mirror commit")
        later_sha = fixture._git("rev-parse", "HEAD").stdout.strip()
        fixture._git("tag", "-a", "mirror-other", "-m", "mirror-other")
        fixture._git("push", "mirror", "main", "mirror-other")
        other_tag_object = fixture._git(
            "rev-parse", "refs/tags/mirror-other"
        ).stdout.strip()
        fixture._git(
            "--git-dir",
            str(fixture.mirror),
            "update-ref",
            f"refs/tags/{TAG}",
            other_tag_object,
        )
        self.assertNotEqual(later_sha, fixture.sha)
        fixture._git("checkout", "--detach", fixture.sha)

        result = fixture.preflight()

        self.assert_failed(result, "mirror tag commit")

    def test_rejects_different_annotated_tag_object_for_same_commit(self):
        fixture = self.fixture()
        fixture._git(
            "tag", "-a", "mirror-other", "-m", "different annotation", fixture.sha
        )
        fixture._git("push", "mirror", "mirror-other")
        other_tag_object = fixture._git(
            "rev-parse", "refs/tags/mirror-other"
        ).stdout.strip()
        fixture._git(
            "--git-dir",
            str(fixture.mirror),
            "update-ref",
            f"refs/tags/{TAG}",
            other_tag_object,
        )

        result = fixture.preflight()

        self.assert_failed(result, "mirror tag object")


class ReleaseFamilyRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    def assert_failed(self, result, fragment: str):
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(fragment, result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def fixture(self, **kwargs) -> ReleaseRepository:
        return ReleaseRepository(Path(self.tempdir.name), **kwargs)

    def test_prerelease_versions_and_tags_are_rejected(self):
        for version in (
            "2.5.4-rc.1",
            "2.5.4-alpha.1",
            "2.5.4-1",
            "3.0.0-rc.1",
            "3.0.0-beta.2",
        ):
            with self.subTest(version=version):
                with tempfile.TemporaryDirectory() as directory:
                    fixture = ReleaseRepository(
                        Path(directory), version=version
                    )
                    result = fixture.preflight(tag=f"v{version}")
                self.assert_failed(result, "prerelease")

    def test_unknown_families_are_rejected(self):
        for version in ("2.6.0", "2.4.0", "2.1.4", "4.0.0", "1.0.0", "0.9.9"):
            with self.subTest(version=version):
                with tempfile.TemporaryDirectory() as directory:
                    fixture = ReleaseRepository(
                        Path(directory), version=version
                    )
                    result = fixture.preflight(tag=f"v{version}")
                self.assert_failed(result, "unsupported release family")

    def test_v3_with_every_required_job_passes(self):
        fixture = self.fixture(
            version="3.0.0", jobs=("preflight",) + REQUIRED_V3_JOBS
        )

        result = fixture.preflight(tag="v3.0.0")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["route"], "v3-main")
        self.assertEqual(payload["policy_state"], "inactive")

    def test_v3_with_inactive_policy_passes(self):
        fixture = self.fixture(
            version="3.0.0",
            jobs=("preflight",) + REQUIRED_V3_JOBS,
            policy=policy_for(),
        )

        result = fixture.preflight(tag="v3.0.0")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["route"], "v3-main")

    def test_v3_missing_each_required_job_fails(self):
        for missing in REQUIRED_V3_JOBS:
            with self.subTest(missing=missing):
                jobs = tuple(
                    job
                    for job in ("preflight",) + REQUIRED_V3_JOBS
                    if job != missing
                )
                with tempfile.TemporaryDirectory() as directory:
                    fixture = ReleaseRepository(
                        Path(directory), version="3.0.0", jobs=jobs
                    )
                    result = fixture.preflight(tag="v3.0.0")
                self.assert_failed(result, "missing required jobs")
                self.assertIn(missing, result.stderr)

    def test_v3_with_todays_release_jobs_fails_closed(self):
        fixture = self.fixture(version="3.0.0", jobs=TODAYS_RELEASE_JOBS)

        result = fixture.preflight(tag="v3.0.0")

        self.assert_failed(result, "missing required jobs")
        for job in ("reference-parity", "rust-candidate", "rust-audit"):
            self.assertIn(job, result.stderr)

    def test_v3_without_release_workflow_fails_closed(self):
        fixture = self.fixture(version="3.0.0", jobs=False)

        result = fixture.preflight(tag="v3.0.0")

        self.assert_failed(result, "required v3 jobs")

    def test_v3_tag_outside_main_fails(self):
        fixture = self.fixture(
            version="3.0.0", jobs=("preflight",) + REQUIRED_V3_JOBS
        )
        fixture._git("switch", "-c", "unmerged")
        (fixture.repo / "unmerged.txt").write_text("not on main\n")
        fixture._git("add", "unmerged.txt")
        fixture._git("commit", "-m", "unmerged release")
        fixture.sha = fixture._git("rev-parse", "HEAD").stdout.strip()
        fixture._git("tag", "-f", "-a", "v3.0.0", "-m", "v3.0.0")
        fixture._git("push", "--force", "mirror", "v3.0.0")

        result = fixture.preflight(tag="v3.0.0")

        self.assert_failed(result, "not reachable from")

    def test_v25_missing_and_inactive_policy_pass_on_main(self):
        cases = {
            "missing": {},
            "inactive": {"policy": policy_for(window_end="2000-01-01")},
        }
        for name, kwargs in cases.items():
            with self.subTest(policy=name):
                with tempfile.TemporaryDirectory() as directory:
                    fixture = ReleaseRepository(Path(directory), **kwargs)
                    result = fixture.preflight()
                self.assertEqual(
                    result.returncode, 0, result.stdout + result.stderr
                )
                payload = json.loads(result.stdout)
                self.assertEqual(payload["route"], "v2.5-main")
                self.assertEqual(payload["policy_state"], "inactive")

    def test_real_current_state_shape_passes(self):
        fixture = self.fixture(
            version="2.5.3",
            policy={
                "branch": "maintenance/v2.5",
                "family": "v2.5",
                "origin_commit": "ddcaa33fe59b3e2785658202a48a308776c4b0d0",
                "release_yml_sha256": "c0d1e4a68e92062e1fba1894b8bbe47016f1a66bff765c85259a66e624b641d2",
                "state": "inactive",
            },
        )

        result = fixture.preflight(tag="v2.5.3")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            json.loads(result.stdout)["route"], "v2.5-main"
        )


def maintenance_scenario(
    root: Path,
    *,
    candidate: str = "2.5.4",
    window_end: str = "2999-12-31",
    policy_overrides: dict | None = None,
    candidate_pin_drift: bool = False,
    drop_candidate_workflow: bool = False,
    extra_mirror_patches: tuple[int, ...] = (),
    candidate_on_main: bool = False,
) -> ReleaseRepository:
    fixture = ReleaseRepository(root, version="2.5.3")
    origin = fixture.sha
    pin = hashlib.sha256(
        (fixture.repo / ".gitea" / "workflows" / "release.yml").read_bytes()
    ).hexdigest()
    policy = {
        "branch": "maintenance/v2.5",
        "family": "v2.5",
        "origin_commit": origin,
        "window_end": window_end,
        "release_yml_sha256": pin,
        "state": "active",
    }
    policy.update(policy_overrides or {})
    candidate_tag = f"v{candidate}"
    if candidate_on_main:
        fixture.write_version_surfaces(surfaces_for(candidate))
        fixture._git("add", ".")
        fixture._git("commit", "-m", "main candidate")
        candidate_sha = fixture._git("rev-parse", "HEAD").stdout.strip()
        fixture._git("tag", "-a", candidate_tag, "-m", candidate_tag)
        fixture._git("push", "mirror", candidate_tag)
        commit_policy_on_main(fixture, json.dumps(policy))
    else:
        commit_policy_on_main(fixture, json.dumps(policy))
        fixture._git("switch", "-c", "maintenance/v2.5", origin)
        fixture.write_version_surfaces(surfaces_for(candidate))
        workflow = fixture.repo / ".gitea" / "workflows" / "release.yml"
        if drop_candidate_workflow:
            workflow.unlink()
        elif candidate_pin_drift:
            workflow.write_text(workflow.read_text() + "# drift\n")
        fixture._git("add", "-A")
        fixture._git("commit", "-m", "maintenance candidate")
        candidate_sha = fixture._git("rev-parse", "HEAD").stdout.strip()
        fixture._git("tag", "-a", candidate_tag, "-m", candidate_tag)
        fixture._git("push", "mirror", candidate_tag)
        fixture._git(
            "update-ref",
            "refs/remotes/origin/maintenance/v2.5",
            candidate_sha,
        )
    for patch in extra_mirror_patches:
        extra_tag = f"v2.5.{patch}"
        fixture._git("tag", "-a", extra_tag, "-m", extra_tag, origin)
        fixture._git("push", "mirror", extra_tag)
    fixture.sha = candidate_sha
    fixture.tag = candidate_tag
    fixture.version = candidate
    fixture.origin_sha = origin
    fixture._git("checkout", "--detach", candidate_sha)
    return fixture


class MaintenancePolicyTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    def assert_failed(self, result, fragment: str):
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(fragment, result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def scenario(self, **kwargs) -> ReleaseRepository:
        return maintenance_scenario(Path(self.tempdir.name), **kwargs)

    def test_malformed_policy_files_fail_closed_for_v25(self):
        def without(key, value=None):
            policy = dict(value if value is not None else policy_for())
            del policy[key]
            return json.dumps(policy)

        def active(**overrides):
            policy = policy_for(
                state="active",
                window_end="2999-12-31",
                origin_commit="d" * 40,
                release_yml_sha256="0" * 64,
            )
            policy.update(overrides)
            return json.dumps(policy)

        def active_without(key):
            policy = policy_for(
                state="active",
                window_end="2999-12-31",
                origin_commit="d" * 40,
                release_yml_sha256="0" * 64,
            )
            del policy[key]
            return json.dumps(policy)

        cases = {
            "not json": "{oops",
            "json array": "[]",
            "missing state": without("state"),
            "missing branch": without("branch"),
            "missing family": without("family"),
            "extra key": json.dumps(policy_for(extra="nope")),
            "bad state": json.dumps(policy_for(state="enabled")),
            "state null": json.dumps(policy_for(state=None)),
            "branch null": json.dumps(policy_for(branch=None)),
            "family null": json.dumps(policy_for(family=None)),
            "branch wrong type": json.dumps(policy_for(branch=123)),
            "wrong branch": json.dumps(
                policy_for(branch="maintenance/v2.6")
            ),
            "wrong family": json.dumps(policy_for(family="v2.6")),
            "family without v": json.dumps(policy_for(family="2.5")),
            "active without origin": active_without("origin_commit"),
            "active origin null": active(origin_commit=None),
            "active bad origin": active(origin_commit="xyz"),
            "active without window": active_without("window_end"),
            "active window null": active(window_end=None),
            "active window wrong format": active(window_end="2026/01/01"),
            "active window invalid date": active(window_end="2026-13-40"),
            "active without pin": active_without("release_yml_sha256"),
            "active pin null": active(release_yml_sha256=None),
            "active bad pin format": active(release_yml_sha256="zz"),
            "active next_patch string": active(next_patch="soon"),
            "active next_patch bool": active(next_patch=True),
            "active next_patch negative": active(next_patch=-1),
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory() as directory:
                    fixture = ReleaseRepository(Path(directory))
                    commit_policy_on_main(fixture, text)
                    fixture._git("checkout", "--detach", fixture.sha)
                    result = fixture.preflight()
                self.assert_failed(result, "maintenance policy")

    def test_inactive_policy_ignores_optional_fields(self):
        fixture = ReleaseRepository(Path(self.tempdir.name))
        commit_policy_on_main(
            fixture,
            json.dumps(
                {
                    "state": "inactive",
                    "branch": "maintenance/v2.5",
                    "family": "v2.5",
                    "origin_commit": "xyz",
                    "window_end": "whenever",
                    "release_yml_sha256": 123,
                    "next_patch": "soon",
                }
            ),
        )
        fixture._git("checkout", "--detach", fixture.sha)

        result = fixture.preflight()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["route"], "v2.5-main")

    def test_malformed_policy_also_blocks_v3(self):
        fixture = ReleaseRepository(
            Path(self.tempdir.name),
            version="3.0.0",
            jobs=("preflight",) + REQUIRED_V3_JOBS,
            policy="{oops",
        )

        result = fixture.preflight(tag="v3.0.0")

        self.assert_failed(result, "maintenance policy")

    def test_active_maintenance_release_passes(self):
        fixture = self.scenario()

        result = fixture.preflight()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["route"], "v2.5-maintenance")
        self.assertEqual(payload["policy_state"], "active")

    def test_active_window_expired_fails(self):
        fixture = self.scenario(window_end="2000-01-01")

        result = fixture.preflight()

        self.assert_failed(result, "window expired")

    def test_active_window_boundaries_with_injected_today(self):
        fixture = self.scenario(window_end="2026-06-15")
        module = _load_preflight_module()
        cases = (
            (datetime.date(2026, 6, 14), True),
            (datetime.date(2026, 6, 15), True),
            (datetime.date(2026, 6, 16), False),
        )
        for today, passes in cases:
            with self.subTest(today=today.isoformat(), passes=passes):
                if passes:
                    result = module.verify_release(
                        fixture.repo,
                        "v2.5.4",
                        fixture.sha,
                        "refs/heads/main",
                        str(fixture.mirror),
                        today=today,
                    )
                    self.assertEqual(result["route"], "v2.5-maintenance")
                else:
                    with self.assertRaises(module.PreflightError) as caught:
                        module.verify_release(
                            fixture.repo,
                            "v2.5.4",
                            fixture.sha,
                            "refs/heads/main",
                            str(fixture.mirror),
                            today=today,
                        )
                    self.assertIn("window expired", str(caught.exception))

    def test_active_pin_must_match_origin_tree(self):
        fixture = self.scenario(
            policy_overrides={"release_yml_sha256": "0" * 64}
        )

        result = fixture.preflight()

        self.assert_failed(result, "pin")
        self.assertIn("origin", result.stderr)

    def test_active_candidate_release_yml_drift_fails(self):
        fixture = self.scenario(candidate_pin_drift=True)

        result = fixture.preflight()

        self.assert_failed(result, "pin")
        self.assertIn("candidate", result.stderr)

    def test_active_missing_candidate_release_yml_fails(self):
        fixture = self.scenario(drop_candidate_workflow=True)

        result = fixture.preflight()

        self.assert_failed(result, "release.yml")
        self.assertIn("candidate", result.stderr)

    def test_active_unknown_origin_commit_fails(self):
        fixture = self.scenario(
            policy_overrides={"origin_commit": "f" * 40}
        )

        result = fixture.preflight()

        self.assert_failed(result, "origin")

    def test_active_release_on_main_fails(self):
        fixture = self.scenario(candidate_on_main=True)

        result = fixture.preflight()

        self.assert_failed(result, "maintenance line")

    def test_active_release_unrelated_to_origin_fails(self):
        fixture = self.scenario()
        fixture._git("switch", "--orphan", "maintenance-alt")
        fixture.write_version_surfaces(surfaces_for("2.5.4"))
        fixture.write_release_workflow(TODAYS_RELEASE_JOBS)
        fixture._git("add", "-A")
        fixture._git("commit", "-m", "orphan candidate")
        fixture.sha = fixture._git("rev-parse", "HEAD").stdout.strip()
        fixture._git("tag", "-f", "-a", "v2.5.4", "-m", "v2.5.4")
        fixture._git("push", "--force", "mirror", "v2.5.4")
        fixture._git("checkout", "--detach", fixture.sha)

        result = fixture.preflight()

        self.assert_failed(result, "maintenance origin")

    def test_active_release_not_on_local_maintenance_tip_fails(self):
        fixture = self.scenario()
        fixture._git(
            "update-ref",
            "refs/remotes/origin/maintenance/v2.5",
            fixture.origin_sha,
        )

        result = fixture.preflight()

        self.assert_failed(result, "maintenance branch")

    def test_active_missing_maintenance_ref_fails(self):
        fixture = self.scenario()
        fixture._git(
            "update-ref",
            "-d",
            "refs/remotes/origin/maintenance/v2.5",
        )

        result = fixture.preflight()

        self.assert_failed(result, "maintenance branch")

    def test_active_next_patch_override_allows_skip(self):
        fixture = self.scenario(
            candidate="2.5.6", policy_overrides={"next_patch": 6}
        )

        result = fixture.preflight(tag="v2.5.6")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            json.loads(result.stdout)["route"], "v2.5-maintenance"
        )

    def test_active_next_patch_override_mismatch_fails(self):
        fixture = self.scenario(policy_overrides={"next_patch": 9})

        result = fixture.preflight()

        self.assert_failed(result, "next patch")

    def test_active_next_patch_gap_fails(self):
        fixture = self.scenario(extra_mirror_patches=(5,))

        result = fixture.preflight()

        self.assert_failed(result, "next patch")

    def test_active_next_patch_jump_fails(self):
        fixture = self.scenario(candidate="2.5.6")

        result = fixture.preflight(tag="v2.5.6")

        self.assert_failed(result, "next patch")

    def test_active_next_patch_without_mirrored_base_fails(self):
        fixture = self.scenario()
        fixture._git(
            "--git-dir",
            str(fixture.mirror),
            "update-ref",
            "-d",
            "refs/tags/v2.5.3",
        )

        result = fixture.preflight()

        self.assert_failed(result, "next patch")


class ReleaseWorkflowContractTests(unittest.TestCase):
    def test_changelog_has_one_active_unreleased_section(self):
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertEqual(changelog.count("\n## [Unreleased]\n"), 1)
        unreleased = changelog.split("## [Unreleased]", 1)[1].split("\n## [", 1)[0]
        if unreleased.strip():
            self.assertRegex(
                unreleased,
                r"(?m)^### (?:Added|Changed|Deprecated|Removed|Fixed|Security)$",
            )

    def test_v214_compose_upgrade_is_offline_external_and_reversible(self):
        lifecycle = (ROOT / "docs" / "operations" / "lifecycle.md").read_text(encoding="utf-8")
        gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")

        for contract in (
            "stops the only writer",
            "checkpoints the SQLite WAL",
            "external snapshot",
            "./btctl rollback --env",
            "Never point a fresh install at the live legacy directory",
        ):
            self.assertIn(contract, lifecycle)
        self.assertRegex(lifecycle, r"validates\s+the copy")
        self.assertIn("backups/", gitignore.splitlines())
        self.assertIn("/config/translator/", gitignore.splitlines())
        self.assertIn("/data/", gitignore.splitlines())

    def test_gitea_is_the_only_release_authority(self):
        self.assertTrue(GITEA_RELEASE.is_file())
        self.assertTrue(GITEA_CI.is_file())
        self.assertFalse(GITHUB_RELEASE.exists())

    def test_ci_uses_provider_appropriate_docker_runners(self):
        # Gitea uses the first existing workflow directory. Once .gitea exists,
        # a missing CI copy would silently remove every normal push/PR gate.
        gitea_ci = GITEA_CI.read_text(encoding="utf-8")
        github_ci = GITHUB_CI.read_text(encoding="utf-8")
        self.assertRegex(
            gitea_ci,
            r"(?m)^  docker-smoke:\n    runs-on: bt-pr-docker-ephemeral$",
        )
        self.assertRegex(
            github_ci,
            r"(?m)^  docker-smoke:\n    runs-on: ubuntu-latest$",
        )

    def test_source_release_is_gated_by_preflight_and_all_quality_checks(self):
        workflow = GITEA_RELEASE.read_text(encoding="utf-8")
        self.assertIn("fetch-depth: 0", workflow)
        self.assertIn("scripts/release_preflight.py", workflow)
        self.assertIn(
            "https://github.com/felixapel/book-translator-hub.git",
            workflow,
        )
        self.assertNotIn("continue-on-error", workflow)

    def test_release_runbook_mirrors_exact_tag_before_gitea_trigger(self):
        release = (ROOT / "docs" / "maintainers" / "release.md").read_text(encoding="utf-8")
        github = release.index("Push that exact object to the public GitHub")
        gitea = release.index("then push the same tag object to authoritative Gitea")

        self.assertLess(github, gitea)
        self.assertIn("Gitea tag workflow immediately verifies", release)

    def test_unverified_tag_code_cannot_run_before_trusted_preflight(self):
        workflow = GITEA_RELEASE.read_text(encoding="utf-8")
        self.assertIn("ref: main", workflow)
        self.assertIn("path: trusted", workflow)
        self.assertIn("path: candidate", workflow)
        self.assertIn("python3 trusted/scripts/release_preflight.py", workflow)
        self.assertIn("timeout 60 git -C candidate fetch --no-tags ../trusted", workflow)
        self.assertIn("path: trusted\n          fetch-depth: 0", workflow)
        self.assertIn("'+HEAD:refs/remotes/origin/main'", workflow)
        self.assertNotIn("git -C candidate fetch --no-tags origin", workflow)
        for job in (
            "backend",
            "frontend",
            "reference-parity",
            "rust-candidate",
            "rust-audit",
            "docker-smoke",
        ):
            self.assertRegex(
                workflow,
                rf"(?m)^  {re.escape(job)}:\n    needs: preflight$",
            )

    def test_gitea_release_avoids_unsupported_workflow_features(self):
        workflow = GITEA_RELEASE.read_text(encoding="utf-8")
        self.assertNotRegex(workflow, UNSUPPORTED_WORKFLOW_KEY_RE)
        self.assertNotIn("continue-on-error", workflow)

    def test_unsupported_workflow_key_detection_catches_quoted_and_spaced_variants(self):
        for sample in (
            "    if: false\n",
            '    "if": false\n',
            "    'if': false\n",
            '    "if" : false\n',
            "    timeout-minutes: 5\n",
            "    timeout-minutes : 5\n",
            '    "timeout-minutes" : 5\n',
            "  concurrency : release\n",
            "      continue-on-error: true\n",
            '      "continue-on-error" : true\n',
        ):
            with self.subTest(sample=sample):
                self.assertRegex(sample, UNSUPPORTED_WORKFLOW_KEY_RE)
        for harmless in (
            '        if [ "$(id -u)" -eq 0 ]; then\n',
            "    # if: false is only a comment\n",
            '          run: echo "timeout-minutes: 5"\n',
        ):
            with self.subTest(sample=harmless):
                self.assertNotRegex(harmless, UNSUPPORTED_WORKFLOW_KEY_RE)

    def test_release_reuses_every_required_ci_contract(self):
        workflow = GITEA_RELEASE.read_text(encoding="utf-8")
        for command in (
            "git ls-files -z -- '*.py' | xargs -0 -r python3 -m py_compile",
            "python3 -m tests.python.test_translation",
            "python3 -m tests.python.test_hardening",
            "python3 -m coverage erase",
            "python3 -m coverage run --branch --source=. --omit='.venv/*,tests/*,tools/*' -m unittest discover -v -s tests/python -t .",
            "python3 -m coverage report --precision=1 --show-missing --fail-under=\"$BT_COVERAGE_FAIL_UNDER\"",
            "git ls-files -z -- btctl '*.sh' | xargs -0 -r -n 1 bash -n",
            "npm ci",
            "npm audit --audit-level=high",
            "npm test",
            "docker version",
            'docker build -t "$SMOKE_IMAGE" .',
            './scripts/container-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX"',
            './scripts/btctl-lifecycle-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX"',
            './scripts/btctl-bootstrap-smoke.sh "$SMOKE_PREFIX"',
            './scripts/ca-container-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX-ca"',
            './scripts/hub-container-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX-hub"',
            './scripts/hub-btctl-lifecycle-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX-hl"',
            './scripts/admin-abi-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX-abi"',
            # ADR-026 step 3: the v3 tag gates mirror CI's Rust contracts.
            "sh scripts/ci-reference-parity.sh",
            "cargo fmt --all -- --check",
            "cargo clippy --locked --workspace --all-targets -- -D warnings",
            "cargo test --locked --workspace",
            "cargo build --release --locked --workspace",
            "cargo build --locked --example m2_roundtrip",
            "sh scripts/ci-reference-parity.sh --m2-roundtrip rust-runtime/target/debug/examples/m2_roundtrip",
            "sh scripts/ci-rust-candidate-smoke.sh",
            "cargo install --locked cargo-audit --version 0.23.0",
            "cargo audit --deny yanked",
            "cargo build --locked --example differential",
            "BT_REQUIRE_DIFFERENTIAL=1",
            "-m unittest -v tests.parity.test_differential",
            'docker build -f Dockerfile.rust --build-arg "BUILD_VERSION=$(tr -d \'\\n\' < VERSION)" --build-arg "BUILD_REVISION=$RELEASE_SHA" -t "$SMOKE_IMAGE-rust" .',
            './scripts/rust-image-inventory.sh "$SMOKE_IMAGE-rust"',
            'FIXTURE_IMAGE="$SMOKE_IMAGE" ./scripts/container-smoke.sh "$SMOKE_IMAGE-rust" "$SMOKE_PREFIX-rs"',
            'FIXTURE_IMAGE="$SMOKE_IMAGE" ./scripts/ca-container-smoke.sh "$SMOKE_IMAGE-rust" "$SMOKE_PREFIX-rs-ca"',
            'FIXTURE_IMAGE="$SMOKE_IMAGE" ./scripts/hub-container-smoke.sh "$SMOKE_IMAGE-rust" "$SMOKE_PREFIX-rs-hub"',
            'FIXTURE_IMAGE="$SMOKE_IMAGE" ./scripts/rust-browser-smoke.sh "$SMOKE_IMAGE-rust" "$SMOKE_PREFIX-rs-browser"',
            'FIXTURE_IMAGE="$SMOKE_IMAGE" ./scripts/admin-abi-smoke.sh "$SMOKE_IMAGE-rust" "$SMOKE_PREFIX-rs-abi"',
            './scripts/engine-switch-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX-es"',
            './scripts/hub-engine-switch-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX-hes"',
            './scripts/ca-digest-rollback-smoke.sh "$SMOKE_IMAGE" "$SMOKE_PREFIX-cad"',
        ):
            self.assertIn(command, workflow)
        self.assertIn("BT_COVERAGE_FAIL_UNDER: \"80.5\"", workflow)

    def test_release_runbook_lists_python_image_lifecycle_and_admin_smokes(self):
        runbook = (ROOT / "docs/maintainers/release.md").read_text()
        self.assertIn('./scripts/hub-btctl-lifecycle-smoke.sh "cwa-translate:${VERSION}-candidate" release-hl', runbook)
        self.assertIn('./scripts/admin-abi-smoke.sh "cwa-translate:${VERSION}-candidate" release-abi', runbook)

    def test_rust_acceptance_runbook_preserves_cold_build_and_relogin_contract(self):
        runbook = (ROOT / "docs/maintainers/release.md").read_text()
        stock = runbook.split("## Rust runtime image stock-host acceptance", 1)[1].split("## Rust engine switch", 1)[0]
        for requirement in ("120 s archive", "1,800 s", "4 CPU slots", "8 GiB RAM", "20 GiB",
                            "Docker storage/vDisk", "BUILD_VERSION", "--no-cache", "do not prune"):
            self.assertIn(requirement, stock)
        switch = runbook.split("## Rust engine switch stock-host rehearsal", 1)[1].split("## Reader connector", 1)[0]
        for requirement in ("Reauthenticate", "same durable tenant", "glossary", "feedback",
                            "runtime IDs", "both enabled readers"):
            self.assertIn(requirement, switch)

    def test_rust_release_runbook_names_all_candidate_ci_jobs(self):
        runbook = (ROOT / "docs/maintainers/release.md").read_text()
        candidate = runbook.split("### Additive Rust candidate gates", 1)[1].split("## Merge", 1)[0]
        workflow = GITEA_CI.read_text()
        for job in ("reference-parity", "rust-candidate", "rust-audit", "docker-smoke"):
            self.assertIn(f"`{job}`", candidate)
            self.assertIn(f"\n  {job}:\n", workflow)
        self.assertIn("keep `VERSION` and the Python default unchanged", candidate)
        normalized = " ".join(candidate.split())
        self.assertIn("tag-triggered release workflow runs the full gate matrix", normalized)
        self.assertIn("native Rust browser/session smoke", normalized)
        self.assertIn("frozen v2.5.3 rehearsal", candidate)

    def test_topology_rehearsal_keeps_fixture_data_and_rollback_separate(self):
        runbook = (ROOT / "docs/maintainers/release.md").read_text()
        rehearsal = runbook.split("## Split-to-hub topology rehearsal (test-only)", 1)[1].split("## Reader connector", 1)[0]
        rehearsal = " ".join(rehearsal.split())
        for requirement in ("scratch", "host Python 3.11+", "migrate-topology",
                            "rollback-topology", "both readers", "doctor --deep",
                            "same durable tenant", "source container IDs",
                            "not copied back", "initially running", "no-op",
                            "not automated Docker evidence", "topology-journal-check",
                            "--status committed", "--status rolled_back --prior"):
            self.assertIn(requirement, rehearsal)

    def test_release_docker_smoke_uses_an_isolated_runner_and_scoped_names(self):
        workflow = GITEA_RELEASE.read_text(encoding="utf-8")
        self.assertRegex(
            workflow,
            r"(?m)^  docker-smoke:\n    needs: preflight\n"
            r"(?:    #[^\n]*\n)*    runs-on: bt-tag-docker-ephemeral$",
        )
        self.assertIn("sh scripts/ci-docker-names.sh", workflow)
        self.assertNotIn("bt-release-smoke-${{ gitea.run_id }}", workflow)
        self.assertNotIn("bt-release-audit:${{ gitea.run_id }}", workflow)

    def test_shipped_maintenance_policy_is_inactive_and_well_formed(self):
        policy = json.loads(POLICY_FILE.read_text(encoding="utf-8"))
        self.assertEqual(
            set(policy),
            {
                "branch",
                "family",
                "origin_commit",
                "release_yml_sha256",
                "state",
            },
        )
        self.assertEqual(policy["branch"], "maintenance/v2.5")
        self.assertEqual(policy["family"], "v2.5")
        self.assertEqual(policy["state"], "inactive")
        self.assertNotIn("window_end", policy)
        self.assertNotIn("next_patch", policy)
        self.assertEqual(
            policy["origin_commit"],
            "ddcaa33fe59b3e2785658202a48a308776c4b0d0",
        )
        self.assertRegex(policy["release_yml_sha256"], r"^[0-9a-f]{64}$")
        # In a full checkout the pin must hash the origin tree's workflow;
        # shallow CI checkouts may not carry the origin commit object.
        shown = subprocess.run(
            [
                "git",
                "-C",
                str(ROOT),
                "show",
                f"{policy['origin_commit']}:.gitea/workflows/release.yml",
            ],
            check=False,
            capture_output=True,
        )
        if shown.returncode == 0:
            self.assertEqual(
                hashlib.sha256(shown.stdout).hexdigest(),
                policy["release_yml_sha256"],
            )

    def test_current_release_workflow_defines_required_v3_jobs(self):
        # Step 3 of ADR-026 defines every required v3 job in the tagged
        # tree's workflow, so the step-2 preflight job-set check passes
        # against the real file.
        workflow = GITEA_RELEASE.read_text(encoding="utf-8")
        for job in ("reference-parity", "rust-candidate", "rust-audit"):
            self.assertRegex(workflow, rf"(?m)^  {re.escape(job)}:\s*$")

    def test_step2_v3_jobset_check_passes_against_the_real_release_workflow(self):
        module = _load_preflight_module()
        jobs = module._workflow_jobs(GITEA_RELEASE.read_text(encoding="utf-8"))
        missing = [job for job in module.REQUIRED_V3_JOBS if job not in jobs]
        self.assertEqual(missing, [])
        self.assertEqual(tuple(module.REQUIRED_V3_JOBS), REQUIRED_V3_JOBS)

    def test_release_rust_gates_assert_engine_and_tag_identity_never_major(self):
        workflow = GITEA_RELEASE.read_text(encoding="utf-8")
        for token in (
            'io.book-translator.engine',
            'org.opencontainers.image.version',
            'org.opencontainers.image.revision',
            'RELEASE_TAG: ${{ gitea.ref_name }}',
            'RELEASE_SHA: ${{ gitea.sha }}',
            '"${RELEASE_TAG#v}"',
        ):
            self.assertIn(token, workflow)
        # Every tag cut from main runs the full matrix, so the gates must
        # never require major version 3 (inactive v2.5.* tags included).
        self.assertEqual(_major3_assertion_lines(workflow), [])
        self.assertNotIn("needs.python", workflow)
        self.assertNotIn("needs.preflight.outputs", workflow)

    def test_major3_assertion_detection_catches_real_gates_but_not_prose(self):
        for sample in (
            '          test "${RELEASE_TAG#v}" = "3"\n',
            '          [ "$major" -eq 3 ]\n',
            '          if [ "${VERSION%%.*}" = "3" ]; then\n',
            '          [[ "$RELEASE_TAG" == v3.* ]]\n',
            '          case "$TAG" in v3.*)\n',
        ):
            with self.subTest(sample=sample):
                self.assertTrue(_major3_assertion_lines(sample), sample)
        for harmless in (
            "    # never require major version 3 (inactive v2.5.* tags included)\n",
            '          run: echo "major 3 is mentioned here only"\n',
            '          test "$(docker image inspect x --format '
            "'{{index .Config.Labels \"org.opencontainers.image.version\"}}')\" "
            '= "${RELEASE_TAG#v}"\n',
            "          PYTHON: /usr/local/bin/python3.11\n",
            '          if [ "$(id -u)" -eq 0 ]; then\n',
        ):
            with self.subTest(sample=harmless):
                self.assertEqual(_major3_assertion_lines(harmless), [], harmless)

    def test_release_docker_smoke_rust_gates_stay_ordered(self):
        workflow = GITEA_RELEASE.read_text(encoding="utf-8")
        job = workflow.split("\n  docker-smoke:\n", 1)[1]
        steps = (
            "Run the Python-vs-Rust differential check on the pinned reference interpreter",
            "Build and verify disposable image",
            "trap 'docker image rm",
            "docker build -t",
            './scripts/admin-abi-smoke.sh "$SMOKE_IMAGE"',
            "docker build -f Dockerfile.rust",
            "io.book-translator.engine",
            "./scripts/rust-image-inventory.sh",
            './scripts/container-smoke.sh "$SMOKE_IMAGE-rust"',
            './scripts/ca-container-smoke.sh "$SMOKE_IMAGE-rust"',
            './scripts/hub-container-smoke.sh "$SMOKE_IMAGE-rust"',
            "./scripts/rust-browser-smoke.sh",
            './scripts/admin-abi-smoke.sh "$SMOKE_IMAGE-rust"',
            "./scripts/engine-switch-smoke.sh",
            "./scripts/hub-engine-switch-smoke.sh",
            "./scripts/ca-digest-rollback-smoke.sh",
        )
        positions = [job.index(step) for step in steps]
        self.assertEqual(positions, sorted(positions))

    def test_release_is_source_only_and_requires_no_secrets(self):
        workflow = GITEA_RELEASE.read_text(encoding="utf-8")
        self.assertNotIn("publish:", workflow)
        self.assertNotIn("secrets.", workflow)
        self.assertNotIn("docker login", workflow)
        self.assertNotIn("build-push-action", workflow)
        self.assertNotIn("cosign", workflow.lower())
        self.assertNotIn("SBOM", workflow)
        self.assertNotIn("Provenance", workflow)


def _rewrite_fixture_workflow(fixture, text, tag):
    workflow = fixture.repo / ".gitea" / "workflows" / "release.yml"
    workflow.parent.mkdir(parents=True, exist_ok=True)
    workflow.write_text(text)
    fixture._git("add", ".gitea/workflows/release.yml")
    fixture._git("commit", "-m", "custom release workflow")
    fixture.sha = fixture._git("rev-parse", "HEAD").stdout.strip()
    fixture._git("tag", "-f", "-a", tag, "-m", tag)
    fixture._git("push", "--force", "mirror", tag)
    fixture._git("checkout", "--detach", fixture.sha)


class MalformedTagShapeTests(unittest.TestCase):
    def test_malformed_tag_shapes_are_rejected_cleanly(self):
        cases = [
            ("v2.5.03", "valid SemVer"),
            ("v3.01.0", "valid SemVer"),
            ("V2.5.3", "valid SemVer"),
            ("v3.0.0+build", "valid SemVer"),
            ("v2.5.3+build", "valid SemVer"),
            ("v2.5.3\n", "valid SemVer"),
            ("v2.5.3 ", "valid SemVer"),
            ("v2.5.3\t", "valid SemVer"),
            ("v2.5.3\u200b", "valid SemVer"),
            ("v\uff12.\uff15.\uff13", "valid SemVer"),
            ("v2.5.3-01", "valid SemVer"),
            ("v2.5.3-", "valid SemVer"),
            ("v2.5.3-rc.1", "prerelease"),
            ("v2.5.3rc1", "valid SemVer"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            fixture = ReleaseRepository(Path(directory))
            for tag, fragment in cases:
                with self.subTest(tag=repr(tag)):
                    result = fixture.preflight(tag=tag)
                    self.assertEqual(
                        result.returncode, 2, result.stdout + result.stderr
                    )
                    self.assertIn("release preflight rejected:", result.stderr)
                    self.assertIn(fragment, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

    def test_nul_and_overlong_tags_are_rejected_by_the_module(self):
        module = _load_preflight_module()
        tags = ("v2.5.3\x00", "v" + "2" * 5000 + ".5.3", "v2.5.3" + "x" * 200)
        for tag in tags:
            with self.subTest(tag=repr(tag[:24])):
                with self.assertRaises(module.PreflightError):
                    module.verify_release(
                        Path("."),
                        tag,
                        "0" * 40,
                        "refs/heads/main",
                        "https://example.invalid/repo.git",
                    )


class CandidatePolicyIsolationTests(unittest.TestCase):
    def _candidate_active_fixture(self, root, main_policy):
        fixture = ReleaseRepository(root, version="2.5.3")
        origin = fixture.sha
        pin = hashlib.sha256(
            (
                fixture.repo / ".gitea" / "workflows" / "release.yml"
            ).read_bytes()
        ).hexdigest()
        if main_policy is not None:
            commit_policy_on_main(fixture, json.dumps(main_policy))
        fixture._git("switch", "-c", "maintenance/v2.5", origin)
        active = {
            "branch": "maintenance/v2.5",
            "family": "v2.5",
            "origin_commit": origin,
            "window_end": "2999-12-31",
            "release_yml_sha256": pin,
            "state": "active",
        }
        policy_path = (
            fixture.repo / "docs" / "maintainers" / "maintenance-policy.json"
        )
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.write_text(json.dumps(active))
        fixture.write_version_surfaces(surfaces_for("2.5.4"))
        fixture._git("add", "-A")
        fixture._git("commit", "-m", "candidate active policy")
        candidate_sha = fixture._git("rev-parse", "HEAD").stdout.strip()
        fixture._git("tag", "-a", "v2.5.4", "-m", "v2.5.4")
        fixture._git("push", "mirror", "v2.5.4")
        fixture._git(
            "update-ref",
            "refs/remotes/origin/maintenance/v2.5",
            candidate_sha,
        )
        fixture.sha = candidate_sha
        fixture._git("checkout", "--detach", candidate_sha)
        return fixture

    def test_candidate_active_policy_ignored_when_main_inactive_or_missing(self):
        cases = {"inactive main": policy_for(), "missing main": None}
        for name, main_policy in cases.items():
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory() as directory:
                    fixture = self._candidate_active_fixture(
                        Path(directory), main_policy
                    )
                    result = fixture.preflight(tag="v2.5.4")
                self.assertEqual(
                    result.returncode, 2, result.stdout + result.stderr
                )
                self.assertNotIn("Traceback", result.stderr)
                self.assertIn(
                    "not reachable from refs/heads/main", result.stderr
                )

    def test_local_maintenance_branch_ignored_for_remote_ref(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = maintenance_scenario(Path(directory))
            fixture._git(
                "update-ref",
                "refs/heads/maintenance/v2.5",
                fixture.sha,
            )
            fixture._git(
                "update-ref",
                "refs/remotes/origin/maintenance/v2.5",
                fixture.origin_sha,
            )
            result = fixture.preflight()
            self.assertEqual(
                result.returncode, 2, result.stdout + result.stderr
            )
            self.assertIn("maintenance branch", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            fixture._git(
                "update-ref",
                "-d",
                "refs/remotes/origin/maintenance/v2.5",
            )
            result = fixture.preflight()
            self.assertEqual(
                result.returncode, 2, result.stdout + result.stderr
            )
            self.assertIn("maintenance branch", result.stderr)
            self.assertNotIn("Traceback", result.stderr)


class WorkflowJobScannerTests(unittest.TestCase):
    def test_comments_and_blank_lines_between_jobs_do_not_stop_scan(self):
        module = _load_preflight_module()
        text = (
            "jobs:\n"
            "  backend:\n"
            "\n"
            "# a comment at column zero\n"
            "  frontend:\n"
            "    # an indented comment\n"
            "\n"
            "# another column-zero comment\n"
            "  docker-smoke:\n"
            "other-top-level:\n"
            "  hidden:\n"
        )
        self.assertEqual(
            module._workflow_jobs(text),
            {"backend", "frontend", "docker-smoke"},
        )

    def test_job_named_only_in_a_comment_does_not_count(self):
        module = _load_preflight_module()
        text = (
            "jobs:\n"
            "# backend:\n"
            "  # frontend:\n"
            "  docker-smoke:\n"
        )
        jobs = module._workflow_jobs(text)
        self.assertNotIn("backend", jobs)
        self.assertNotIn("frontend", jobs)
        self.assertIn("docker-smoke", jobs)

    def test_quoted_job_keys_count_but_mismatched_quotes_do_not(self):
        module = _load_preflight_module()
        text = (
            "jobs:\n"
            '  "backend":\n'
            "  'frontend':\n"
            '  "docker-smoke\':\n'
            "  plain:\n"
        )
        jobs = module._workflow_jobs(text)
        self.assertIn("backend", jobs)
        self.assertIn("frontend", jobs)
        self.assertIn("plain", jobs)
        self.assertNotIn("docker-smoke", jobs)

    def test_scan_stops_at_next_top_level_key(self):
        module = _load_preflight_module()
        text = "jobs:\n  backend:\nother:\n  frontend:\n"
        self.assertEqual(module._workflow_jobs(text), {"backend"})

    def test_v3_workflow_with_comments_blanks_and_quoted_keys_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ReleaseRepository(
                Path(directory),
                version="3.0.0",
                jobs=("preflight",) + REQUIRED_V3_JOBS,
            )
            blocks = []
            for index, job in enumerate(REQUIRED_V3_JOBS):
                if index == 2:
                    blocks.append("\n# a column-zero comment\n")
                if index == 4:
                    blocks.append("\n")
                if job == "rust-candidate":
                    key = '"rust-candidate"'
                elif job == "rust-audit":
                    key = "'rust-audit'"
                else:
                    key = job
                blocks.append(f"  {key}:\n    runs-on: ubuntu-latest\n")
            text = (
                'name: Release\non:\n  push:\n    tags: ["v*"]\njobs:\n'
                + "".join(blocks)
                + "# trailing column-zero comment\n"
            )
            _rewrite_fixture_workflow(fixture, text, "v3.0.0")
            result = fixture.preflight(tag="v3.0.0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["route"], "v3-main")

    def test_v3_job_named_only_in_a_comment_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ReleaseRepository(
                Path(directory),
                version="3.0.0",
                jobs=("preflight",) + REQUIRED_V3_JOBS,
            )
            blocks = []
            for job in REQUIRED_V3_JOBS:
                if job == "rust-audit":
                    blocks.append("# rust-audit:\n  # rust-audit:\n")
                else:
                    blocks.append(
                        f"  {job}:\n    runs-on: ubuntu-latest\n\n"
                    )
            text = (
                'name: Release\non:\n  push:\n    tags: ["v*"]\njobs:\n'
                + "".join(blocks)
            )
            _rewrite_fixture_workflow(fixture, text, "v3.0.0")
            result = fixture.preflight(tag="v3.0.0")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("missing required jobs", result.stderr)
        self.assertIn("rust-audit", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


class PreflightRobustnessTests(unittest.TestCase):
    def test_policy_json_oversized_integer_is_a_clean_error(self):
        module = _load_preflight_module()
        raw = (
            '{"branch": "maintenance/v2.5", "family": "v2.5", '
            '"origin_commit": "' + "d" * 40 + '", "window_end": "2999-12-31", '
            '"release_yml_sha256": "' + "0" * 64 + '", "state": "active", '
            '"next_patch": ' + "1" * 5000 + "}"
        ).encode()
        with self.assertRaises(module.PreflightError) as caught:
            module._parse_policy(raw)
        self.assertIn("not valid JSON", str(caught.exception))

    def test_policy_json_recursion_is_a_clean_error(self):
        module = _load_preflight_module()
        from unittest import mock

        with mock.patch.object(
            module.json, "loads", side_effect=RecursionError("deep")
        ):
            with self.assertRaises(module.PreflightError) as caught:
                module._parse_policy(b"{}")
        self.assertIn("not valid JSON", str(caught.exception))

    def test_read_json_oversized_integer_and_recursion_are_clean(self):
        module = _load_preflight_module()
        from unittest import mock

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "package.json"
            path.write_text('{"version": ' + "1" * 5000 + "}")
            with self.assertRaises(module.PreflightError) as caught:
                module._read_json(path, "package.json")
            self.assertIn("not valid JSON", str(caught.exception))
            with mock.patch.object(
                module.json, "loads", side_effect=RecursionError("deep")
            ):
                with self.assertRaises(module.PreflightError):
                    module._read_json(path, "package.json")

    def test_mirror_patch_number_is_bounded_before_int(self):
        module = _load_preflight_module()
        from unittest import mock

        listing = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="a" * 40 + "\trefs/tags/v2.5." + "9" * 5000 + "\n",
            stderr="",
        )
        with mock.patch.object(module, "_git", return_value=listing):
            with self.assertRaises(module.PreflightError) as caught:
                module._mirror_v25_patches(
                    Path("."), "https://example.invalid/repo.git"
                )
        self.assertIn("patch", str(caught.exception))

    def test_git_output_decoding_tolerates_invalid_utf8(self):
        module = _load_preflight_module()
        from unittest import mock
        import os

        with tempfile.TemporaryDirectory() as directory:
            bindir = Path(directory)
            fake_git = bindir / "git"
            fake_git.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "sys.stdout.buffer.write(b'\\xff\\xfe\\n')\n"
            )
            fake_git.chmod(0o755)
            path_value = str(bindir) + os.pathsep + os.environ["PATH"]
            with mock.patch.dict(os.environ, {"PATH": path_value}):
                result = module._git(
                    Path("."), ["rev-parse", "HEAD"], label="fake git"
                )
        self.assertIn("\udcff", result.stdout)

    def test_tree_blob_rejects_non_regular_file_modes(self):
        module = _load_preflight_module()
        from unittest import mock

        cases = (
            ("120000", "blob"),
            ("160000", "commit"),
            ("040000", "tree"),
        )
        for mode, kind in cases:
            with self.subTest(mode=mode, kind=kind):
                listing = subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=f"{mode} {kind} " + "b" * 40 + "\tpath\x00",
                    stderr="",
                )
                with mock.patch.object(module, "_git", return_value=listing):
                    with self.assertRaises(module.PreflightError) as caught:
                        module._tree_blob(
                            Path("."), "a" * 40, "path", "label",
                            max_bytes=1024,
                        )
                self.assertIn("not a regular file", str(caught.exception))

    def test_tree_blob_rejects_entry_for_a_different_path(self):
        module = _load_preflight_module()
        from unittest import mock

        listing = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="100644 blob " + "b" * 40 + "\tother\x00",
            stderr="",
        )
        with mock.patch.object(module, "_git", return_value=listing):
            with self.assertRaises(module.PreflightError) as caught:
                module._tree_blob(
                    Path("."), "a" * 40, "path", "label", max_bytes=1024
                )
        self.assertIn("not a regular file", str(caught.exception))

    def test_tree_blob_rejects_oversized_blob_before_reading_it(self):
        module = _load_preflight_module()
        from unittest import mock

        listing = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="100644 blob " + "b" * 40 + "\tpath\x00",
            stderr="",
        )
        oversized = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="2049\n", stderr=""
        )

        def fake_git(repository, args, **kwargs):
            if args[0] == "ls-tree":
                return listing
            return oversized

        with mock.patch.object(module, "_git", side_effect=fake_git):
            with mock.patch.object(module.subprocess, "run") as run:
                with self.assertRaises(module.PreflightError) as caught:
                    module._tree_blob(
                        Path("."), "a" * 40, "path", "label", max_bytes=1024
                    )
        self.assertIn("maximum size", str(caught.exception))
        run.assert_not_called()

    def test_tree_blob_rejects_unparseable_blob_size(self):
        module = _load_preflight_module()
        from unittest import mock

        listing = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="100644 blob " + "b" * 40 + "\tpath\x00",
            stderr="",
        )
        bogus = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="bogus\n", stderr=""
        )

        def fake_git(repository, args, **kwargs):
            if args[0] == "ls-tree":
                return listing
            return bogus

        with mock.patch.object(module, "_git", side_effect=fake_git):
            with self.assertRaises(module.PreflightError):
                module._tree_blob(
                    Path("."), "a" * 40, "path", "label", max_bytes=1024
                )


class TreeBlobIntegrationTests(unittest.TestCase):
    def assert_failed(self, result, fragment):
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(fragment, result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_symlink_policy_is_rejected(self):
        import os

        with tempfile.TemporaryDirectory() as directory:
            fixture = ReleaseRepository(Path(directory), version="2.5.3")
            original_sha = fixture.sha
            policy_path = (
                fixture.repo
                / "docs"
                / "maintainers"
                / "maintenance-policy.json"
            )
            policy_path.parent.mkdir(parents=True, exist_ok=True)
            policy_path.symlink_to(os.path.join("..", "..", "VERSION"))
            fixture._git("switch", "main")
            fixture._git(
                "add", "docs/maintainers/maintenance-policy.json"
            )
            fixture._git("commit", "-m", "symlink policy")
            fixture._git("checkout", "--detach", original_sha)
            result = fixture.preflight(tag="v2.5.3")
        self.assert_failed(result, "not a regular file")
        self.assertIn("maintenance policy", result.stderr)

    def test_oversized_policy_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ReleaseRepository(Path(directory), version="2.5.3")
            original_sha = fixture.sha
            text = json.dumps(policy_for()) + " " * 70000
            commit_policy_on_main(fixture, text)
            fixture._git("checkout", "--detach", original_sha)
            result = fixture.preflight(tag="v2.5.3")
        self.assert_failed(result, "maximum size")
        self.assertIn("maintenance policy", result.stderr)

    def test_symlink_workflow_is_rejected_for_v3(self):
        import os

        with tempfile.TemporaryDirectory() as directory:
            fixture = ReleaseRepository(
                Path(directory),
                version="3.0.0",
                jobs=("preflight",) + REQUIRED_V3_JOBS,
            )
            workflow = (
                fixture.repo / ".gitea" / "workflows" / "release.yml"
            )
            workflow.unlink()
            workflow.symlink_to(os.path.join("..", "..", "VERSION"))
            fixture._git("add", ".gitea/workflows/release.yml")
            fixture._git("commit", "-m", "symlink workflow")
            fixture.sha = fixture._git("rev-parse", "HEAD").stdout.strip()
            fixture._git("tag", "-f", "-a", "v3.0.0", "-m", "v3.0.0")
            fixture._git("push", "--force", "mirror", "v3.0.0")
            fixture._git("checkout", "--detach", fixture.sha)
            result = fixture.preflight(tag="v3.0.0")
        self.assert_failed(result, "not a regular file")

    def test_oversized_workflow_is_rejected_for_v3(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ReleaseRepository(
                Path(directory),
                version="3.0.0",
                jobs=("preflight",) + REQUIRED_V3_JOBS,
            )
            blocks = "".join(
                f"  {job}:\n    runs-on: ubuntu-latest\n"
                for job in REQUIRED_V3_JOBS
            )
            text = (
                'name: Release\non:\n  push:\n    tags: ["v*"]\njobs:\n'
                + blocks
                + "#" + "x" * 1100000 + "\n"
            )
            _rewrite_fixture_workflow(fixture, text, "v3.0.0")
            result = fixture.preflight(tag="v3.0.0")
        self.assert_failed(result, "maximum size")


class MirrorAndNextPatchTests(unittest.TestCase):
    def assert_failed(self, result, fragment):
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(fragment, result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_mirror_regex_rejects_leading_zero_patches(self):
        module = _load_preflight_module()
        self.assertIsNone(
            module.MIRROR_V25_RE.fullmatch("refs/tags/v2.5.04")
        )
        self.assertIsNone(
            module.MIRROR_V25_RE.fullmatch("refs/tags/v2.5.00")
        )
        self.assertIsNotNone(
            module.MIRROR_V25_RE.fullmatch("refs/tags/v2.5.0")
        )
        self.assertIsNotNone(
            module.MIRROR_V25_RE.fullmatch("refs/tags/v2.5.4")
        )

    def test_leading_zero_mirror_tag_does_not_raise_highest_patch(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = maintenance_scenario(Path(directory))
            fixture._git(
                "tag", "-a", "v2.5.05", "-m", "v2.5.05", fixture.origin_sha
            )
            fixture._git("push", "mirror", "v2.5.05")
            result = fixture.preflight()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            json.loads(result.stdout)["route"], "v2.5-maintenance"
        )

    def test_next_patch_override_reusing_published_number_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = maintenance_scenario(
                Path(directory),
                policy_overrides={"next_patch": 4},
                extra_mirror_patches=(5,),
            )
            fixture._git(
                "tag", "-a", "already-published", "-m", "already published",
                fixture.origin_sha,
            )
            fixture._git("push", "mirror", "already-published")
            other_object = fixture._git(
                "rev-parse", "refs/tags/already-published"
            ).stdout.strip()
            fixture._git(
                "--git-dir", str(fixture.mirror), "update-ref",
                "refs/tags/v2.5.4", other_object,
            )
            result = fixture.preflight()
        self.assert_failed(result, "next patch")
        self.assertIn("already mirrored", result.stderr)

    def test_next_patch_zero_fails_for_a_positive_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = maintenance_scenario(
                Path(directory), policy_overrides={"next_patch": 0}
            )
            result = fixture.preflight()
        self.assert_failed(result, "next patch")

    def test_next_patch_parser_edges(self):
        module = _load_preflight_module()
        base = {
            "branch": "maintenance/v2.5",
            "family": "v2.5",
            "origin_commit": "d" * 40,
            "window_end": "2999-12-31",
            "release_yml_sha256": "0" * 64,
            "state": "active",
        }
        for value in (-1, True, False):
            with self.subTest(next_patch=repr(value)):
                policy = dict(base, next_patch=value)
                raw = json.dumps(policy).encode()
                with self.assertRaises(module.PreflightError) as caught:
                    module._parse_policy(raw)
                self.assertIn("next_patch", str(caught.exception))
        policy = dict(base, next_patch=0)
        parsed = module._parse_policy(json.dumps(policy).encode())
        self.assertEqual(parsed["approved_next_patch"], 0)


class ReleaseRunbookReviewFixesTests(unittest.TestCase):
    def test_runbook_records_review_fix_contracts(self):
        runbook = (ROOT / "docs" / "maintainers" / "release.md").read_text(
            encoding="utf-8"
        )
        normalized = " ".join(runbook.split())
        for phrase in (
            "already published historical source releases are unaffected",
            "publications from historical families are now gated "
            "and rejected",
            "matching single- or double-quoted job keys",
            "a job named only in a comment does not count",
            "fetch-depth: 0",
            "fetches all heads from the Gitea authority into "
            "`refs/remotes/origin/*`",
            "pinned workflow hash guarantees that checkout stays true",
            "`.github/workflows/publish-image.yml`",
            "mirror must be current before a CA publication",
            "step 7 owns any change there",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, normalized)


if __name__ == "__main__":
    unittest.main(verbosity=2)
