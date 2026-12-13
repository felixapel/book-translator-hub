#!/usr/bin/env python3
"""Verify that a release tag is safe to publish from the Gitea authority.

This command is intentionally read-only. It validates local repository state
and queries the public GitHub mirror with ``git ls-remote``; it never creates,
fetches, pushes, or rewrites a ref.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path


CORE = r"(?:0|[1-9][0-9]*)"
PRERELEASE_ID = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
TAG_RE = re.compile(
    rf"^v(?P<version>{CORE}\.{CORE}\.{CORE})"
    rf"(?:-(?P<prerelease>{PRERELEASE_ID}(?:\.{PRERELEASE_ID})*))?$"
)
SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
PIN_RE = re.compile(r"^[0-9a-f]{64}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
JOBS_HEADING_RE = re.compile(r"^jobs:\s*(?:#.*)?$")
JOB_KEY_RE = re.compile(
    r"^  (?:\"([A-Za-z0-9_-]+)\"|'([A-Za-z0-9_-]+)'|([A-Za-z0-9_-]+)):"
    r"\s*(?:#.*)?$"
)
MIRROR_V25_RE = re.compile(rf"^refs/tags/v2\.5\.({CORE})$")
POLICY_PATH = "docs/maintainers/maintenance-policy.json"
RELEASE_WORKFLOW_PATH = ".gitea/workflows/release.yml"
POLICY_MAX_BYTES = 64 * 1024
WORKFLOW_MAX_BYTES = 1024 * 1024
MAINTENANCE_BRANCH = "maintenance/v2.5"
MAINTENANCE_FAMILY = "v2.5"
REQUIRED_V3_JOBS = (
    "backend",
    "frontend",
    "reference-parity",
    "rust-candidate",
    "rust-audit",
    "docker-smoke",
)
POLICY_KEYS = {
    "branch",
    "family",
    "next_patch",
    "origin_commit",
    "release_yml_sha256",
    "state",
    "window_end",
}
REF_RE = re.compile(r"^refs/(?:heads|remotes)/[0-9A-Za-z._/-]+$")
UI_VERSION_RE = re.compile(
    r"\b(?:const|let|var)\s+BT_UI_VERSION\s*=\s*(['\"])([^'\"]+)\1"
)
OVERLAY_CSS_VERSION_RE = re.compile(
    r"translator\.css[^?\r\n]*\?v=([0-9A-Za-z.-]+)"
)
OVERLAY_JS_VERSION_RE = re.compile(
    r"translator\.js[^?\r\n]*\?v=([0-9A-Za-z.-]+)"
)
CHANGELOG_VERSION_RE = re.compile(
    r"(?m)^## \[(?!Unreleased\])([^\]]+)\](?: - [0-9]{4}-[0-9]{2}-[0-9]{2})?\s*$"
)
UNRELEASED_HEADING_RE = re.compile(r"(?m)^## \[Unreleased\]\s*$")
VERSION_HEADING_RE = re.compile(r"(?m)^## \[")


class PreflightError(Exception):
    """A stable, operator-actionable release rejection."""


def _read_text(path: Path, label: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise PreflightError(f"cannot read {label}") from exc


def _read_json(path: Path, label: str) -> dict:
    try:
        value = json.loads(_read_text(path, label))
    except (ValueError, RecursionError) as exc:
        raise PreflightError(f"{label} is not valid JSON") from exc
    if not isinstance(value, dict):
        raise PreflightError(f"{label} must contain a JSON object")
    return value


def _git(
    repository: Path,
    args: list[str],
    *,
    label: str,
    accepted_codes: tuple[int, ...] = (0,),
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(repository), *args],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PreflightError(f"{label} could not be checked") from exc
    if result.returncode not in accepted_codes:
        raise PreflightError(f"{label} could not be verified")
    return result


def _git_value(repository: Path, args: list[str], *, label: str) -> str:
    value = _git(repository, args, label=label).stdout.strip()
    if not value:
        raise PreflightError(f"{label} returned no value")
    return value


def _validate_main_ref(repository: Path, main_ref: str) -> str:
    if not REF_RE.fullmatch(main_ref) or any(
        fragment in main_ref for fragment in ("..", "//", "@{")
    ):
        raise PreflightError("main ref is not a safe full branch ref")
    check = _git(
        repository,
        ["check-ref-format", main_ref],
        label="main ref syntax",
        accepted_codes=(0, 1),
    )
    if check.returncode != 0:
        raise PreflightError("main ref is not a valid Git ref")
    return _git_value(
        repository,
        ["rev-parse", "--verify", f"{main_ref}^{{commit}}"],
        label="main ref",
    )


def _version_surfaces(repository: Path) -> dict[str, str]:
    package = _read_json(repository / "package.json", "package.json")
    lock = _read_json(repository / "package-lock.json", "package-lock.json")
    lock_packages = lock.get("packages")
    if not isinstance(lock_packages, dict) or not isinstance(lock_packages.get(""), dict):
        raise PreflightError("package-lock.json has no root package metadata")

    ui_matches = UI_VERSION_RE.findall(
        _read_text(repository / "static" / "translator.js", "static/translator.js")
    )
    if len(ui_matches) != 1:
        raise PreflightError("ui version marker must appear exactly once")

    overlay = _read_text(repository / "overlay" / "read.html", "overlay/read.html")
    overlay_css_matches = OVERLAY_CSS_VERSION_RE.findall(overlay)
    overlay_js_matches = OVERLAY_JS_VERSION_RE.findall(overlay)
    if len(overlay_css_matches) != 1:
        raise PreflightError("overlay_css version marker must appear exactly once")
    if len(overlay_js_matches) != 1:
        raise PreflightError("overlay_js version marker must appear exactly once")

    changelog_matches = CHANGELOG_VERSION_RE.findall(
        _read_text(repository / "CHANGELOG.md", "CHANGELOG.md")
    )
    if not changelog_matches:
        raise PreflightError("changelog has no released version entry")

    return {
        "version_file": _read_text(repository / "VERSION", "VERSION").strip(),
        "package": package.get("version"),
        "lock": lock.get("version"),
        "lock_root": lock_packages[""].get("version"),
        "ui": ui_matches[0][1],
        "overlay_css": overlay_css_matches[0],
        "overlay_js": overlay_js_matches[0],
        "changelog": changelog_matches[0],
    }


def _verify_empty_unreleased(repository: Path) -> None:
    changelog = _read_text(repository / "CHANGELOG.md", "CHANGELOG.md")
    headings = list(UNRELEASED_HEADING_RE.finditer(changelog))
    if len(headings) != 1:
        raise PreflightError("changelog must contain one Unreleased section")
    body_start = headings[0].end()
    next_version = VERSION_HEADING_RE.search(changelog, body_start)
    if next_version is None:
        raise PreflightError("changelog Unreleased section has no released successor")
    if changelog[body_start:next_version.start()].strip():
        raise PreflightError("changelog Unreleased section must be empty")


def _verify_versions(repository: Path, version: str) -> None:
    _verify_empty_unreleased(repository)
    for surface, actual in _version_surfaces(repository).items():
        if not isinstance(actual, str) or actual != version:
            raise PreflightError(
                f"{surface} version does not match release version {version}"
            )


def _verify_mirror(
    repository: Path,
    mirror_url: str,
    tag: str,
    local_tag_object: str,
    expected_commit: str,
) -> str:
    if not mirror_url or any(char in mirror_url for char in ("\n", "\r", "\0")):
        raise PreflightError("mirror URL is invalid")
    tag_ref = f"refs/tags/{tag}"
    result = _git(
        repository,
        ["ls-remote", "--exit-code", "--", mirror_url, tag_ref, f"{tag_ref}^{{}}"],
        label="mirror tag",
    )
    refs: dict[str, str] = {}
    for line in result.stdout.splitlines():
        fields = line.split("\t", 1)
        if len(fields) == 2 and SHA_RE.fullmatch(fields[0]):
            refs[fields[1]] = fields[0]

    mirror_object = refs.get(tag_ref)
    mirror_commit = refs.get(f"{tag_ref}^{{}}")
    if mirror_object is None or mirror_commit is None:
        raise PreflightError("mirror tag must be the same annotated tag")
    if mirror_commit != expected_commit:
        raise PreflightError("mirror tag commit does not match the release SHA")
    if mirror_object != local_tag_object:
        raise PreflightError("mirror tag object does not match the local annotated tag")
    return mirror_commit


def _tree_blob(
    repository: Path, commit: str, path: str, label: str, *, max_bytes: int
) -> bytes | None:
    listing = _git(
        repository,
        ["ls-tree", "-z", commit, "--", path],
        label=label,
    )
    if not listing.stdout.strip():
        return None
    entries = [entry for entry in listing.stdout.split("\x00") if entry]
    metadata, separator, entry_path = (
        entries[0].partition("\t") if len(entries) == 1 else ("", "", "")
    )
    fields = metadata.split()
    if (
        not separator
        or len(fields) != 3
        or entry_path != path
        or fields[1] != "blob"
        or fields[0] not in ("100644", "100755")
    ):
        raise PreflightError(f"{label} is not a regular file")
    size_result = _git(
        repository, ["cat-file", "-s", fields[2]], label=label
    )
    try:
        size = int(size_result.stdout.strip())
    except ValueError as exc:
        raise PreflightError(f"{label} could not be verified") from exc
    if size > max_bytes:
        raise PreflightError(
            f"{label} exceeds the maximum size of {max_bytes} bytes"
        )
    try:
        result = subprocess.run(
            ["git", "-C", str(repository), "cat-file", "-p", f"{commit}:{path}"],
            check=False,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PreflightError(f"{label} could not be checked") from exc
    if result.returncode != 0:
        raise PreflightError(f"{label} could not be verified")
    return result.stdout


def _parse_policy(raw: bytes) -> dict:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PreflightError("maintenance policy is not valid UTF-8") from exc
    try:
        value = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise PreflightError("maintenance policy is not valid JSON") from exc
    if not isinstance(value, dict):
        raise PreflightError("maintenance policy must contain a JSON object")
    if set(value) - POLICY_KEYS:
        raise PreflightError("maintenance policy contains unknown fields")
    for key in ("state", "branch", "family"):
        if key not in value or value[key] is None:
            raise PreflightError(f"maintenance policy {key} is required")
    if value["state"] not in ("inactive", "active"):
        raise PreflightError(
            "maintenance policy state must be inactive or active"
        )
    if value["branch"] != MAINTENANCE_BRANCH:
        raise PreflightError(
            f"maintenance policy branch must be {MAINTENANCE_BRANCH}"
        )
    if value["family"] != MAINTENANCE_FAMILY:
        raise PreflightError(
            f"maintenance policy family must be {MAINTENANCE_FAMILY}"
        )
    window_end = None
    approved_next_patch = None
    if value["state"] == "active":
        for key in ("origin_commit", "window_end", "release_yml_sha256"):
            if key not in value or value[key] is None:
                raise PreflightError(
                    f"maintenance policy {key} is required while active"
                )
        if not isinstance(value["origin_commit"], str) or (
            SHA_RE.fullmatch(value["origin_commit"]) is None
        ):
            raise PreflightError(
                "maintenance policy origin_commit must be a lowercase Git object ID"
            )
        window_raw = value["window_end"]
        if not isinstance(window_raw, str) or DATE_RE.fullmatch(window_raw) is None:
            raise PreflightError(
                "maintenance policy window_end must be YYYY-MM-DD"
            )
        try:
            window_end = datetime.date.fromisoformat(window_raw)
        except ValueError as exc:
            raise PreflightError(
                "maintenance policy window_end is not a valid date"
            ) from exc
        pin = value["release_yml_sha256"]
        if not isinstance(pin, str) or PIN_RE.fullmatch(pin) is None:
            raise PreflightError(
                "maintenance policy release_yml_sha256 must be a lowercase "
                "sha256 hex digest"
            )
        if "next_patch" in value:
            next_patch = value["next_patch"]
            if type(next_patch) is not int or next_patch < 0:
                raise PreflightError(
                    "maintenance policy next_patch must be a non-negative integer"
                )
            approved_next_patch = next_patch
    policy = dict(value)
    policy["parsed_window_end"] = window_end
    policy["approved_next_patch"] = approved_next_patch
    return policy


def _read_policy(repository: Path, main_sha: str) -> dict | None:
    raw = _tree_blob(
        repository,
        main_sha,
        POLICY_PATH,
        "maintenance policy",
        max_bytes=POLICY_MAX_BYTES,
    )
    if raw is None:
        return None
    return _parse_policy(raw)


def _workflow_jobs(text: str) -> set[str]:
    jobs: set[str] = set()
    in_jobs = False
    for line in text.splitlines():
        if not in_jobs:
            if JOBS_HEADING_RE.match(line):
                in_jobs = True
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line[:1] not in (" ", "\t"):
            break
        match = JOB_KEY_RE.match(line)
        if match:
            jobs.add(match.group(1) or match.group(2) or match.group(3))
    return jobs


def _verify_v3_jobs(repository: Path, expected_sha: str) -> None:
    raw = _tree_blob(
        repository,
        expected_sha,
        RELEASE_WORKFLOW_PATH,
        "candidate release workflow",
        max_bytes=WORKFLOW_MAX_BYTES,
    )
    if raw is None:
        raise PreflightError(
            "candidate tree has no .gitea/workflows/release.yml; "
            "required v3 jobs cannot be verified"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PreflightError(
            "candidate release workflow is not valid UTF-8"
        ) from exc
    jobs = _workflow_jobs(text)
    missing = [job for job in REQUIRED_V3_JOBS if job not in jobs]
    if missing:
        raise PreflightError(
            f"v3 release workflow is missing required jobs: {', '.join(missing)}"
        )


def _is_ancestor(
    repository: Path, ancestor: str, descendant: str, label: str
) -> bool:
    result = _git(
        repository,
        ["merge-base", "--is-ancestor", ancestor, descendant],
        label=label,
        accepted_codes=(0, 1),
    )
    return result.returncode == 0


def _require_main_ancestry(
    repository: Path, expected_sha: str, main_sha: str, main_ref: str
) -> None:
    if not _is_ancestor(repository, expected_sha, main_sha, "release ancestry"):
        raise PreflightError(f"release SHA is not reachable from {main_ref}")


def _require_commit(repository: Path, sha: str) -> None:
    result = _git(
        repository,
        ["rev-parse", "--verify", f"{sha}^{{commit}}"],
        label="maintenance origin commit",
        accepted_codes=(0, 1, 128),
    )
    if result.returncode != 0 or result.stdout.strip() != sha:
        raise PreflightError(
            "maintenance origin commit is not present in the candidate repository"
        )


def _mirror_v25_patches(repository: Path, mirror_url: str) -> set[int]:
    if not mirror_url or any(char in mirror_url for char in ("\n", "\r", "\0")):
        raise PreflightError("mirror URL is invalid")
    result = _git(
        repository,
        ["ls-remote", "--exit-code", "--", mirror_url, "refs/tags/v2.5.*"],
        label="mirror maintenance tags",
        accepted_codes=(0, 2),
    )
    patches: set[int] = set()
    for line in result.stdout.splitlines():
        fields = line.split("\t", 1)
        if len(fields) != 2:
            continue
        match = MIRROR_V25_RE.fullmatch(fields[1])
        if match:
            digits = match.group(1)
            if len(digits) > 18:
                raise PreflightError(
                    "mirror maintenance tag patch number is too large"
                )
            patches.add(int(digits))
    return patches


def _verify_maintenance_route(
    repository: Path,
    *,
    expected_sha: str,
    main_sha: str,
    policy: dict,
    mirror_url: str,
    patch: int,
    today: datetime.date | None,
) -> None:
    window_end = policy["parsed_window_end"]
    if today is None:
        today = datetime.datetime.now(datetime.timezone.utc).date()
    if today > window_end:
        raise PreflightError(
            f"maintenance window expired on {window_end.isoformat()} "
            f"(today is {today.isoformat()})"
        )
    origin = policy["origin_commit"]
    pin = policy["release_yml_sha256"]
    _require_commit(repository, origin)
    origin_raw = _tree_blob(
        repository,
        origin,
        RELEASE_WORKFLOW_PATH,
        "maintenance origin release workflow",
        max_bytes=WORKFLOW_MAX_BYTES,
    )
    if origin_raw is None:
        raise PreflightError(
            "maintenance origin tree has no .gitea/workflows/release.yml; "
            "maintenance pin cannot be verified"
        )
    if hashlib.sha256(origin_raw).hexdigest() != pin:
        raise PreflightError(
            "maintenance policy pin does not match the origin tree release.yml"
        )
    candidate_raw = _tree_blob(
        repository,
        expected_sha,
        RELEASE_WORKFLOW_PATH,
        "candidate release workflow",
        max_bytes=WORKFLOW_MAX_BYTES,
    )
    if candidate_raw is None:
        raise PreflightError(
            "candidate tree has no .gitea/workflows/release.yml; "
            "maintenance pin cannot be verified"
        )
    if hashlib.sha256(candidate_raw).hexdigest() != pin:
        raise PreflightError(
            "candidate release.yml sha256 does not match the maintenance pin"
        )
    if not _is_ancestor(
        repository, origin, expected_sha, "maintenance ancestry"
    ):
        raise PreflightError(
            "release SHA is not descended from the maintenance origin commit"
        )
    if _is_ancestor(repository, expected_sha, main_sha, "maintenance ancestry"):
        raise PreflightError(
            "release SHA is on protected main, not the maintenance line"
        )
    branch = policy["branch"]
    branch_ref = f"refs/remotes/origin/{branch}"
    tip_result = _git(
        repository,
        ["rev-parse", "--verify", f"{branch_ref}^{{commit}}"],
        label="maintenance branch",
        accepted_codes=(0, 1, 128),
    )
    if tip_result.returncode != 0:
        raise PreflightError(
            f"maintenance branch ref {branch_ref} is missing in the candidate repository"
        )
    if not _is_ancestor(
        repository,
        expected_sha,
        tip_result.stdout.strip(),
        "maintenance branch ancestry",
    ):
        raise PreflightError(
            f"release SHA is not reachable from maintenance branch {branch}"
        )
    if policy["approved_next_patch"] is not None:
        if patch != policy["approved_next_patch"]:
            raise PreflightError(
                "maintenance release must be the next patch "
                f"v2.5.{policy['approved_next_patch']} per policy next_patch"
            )
        mirrored = _mirror_v25_patches(repository, mirror_url)
        mirrored.discard(patch)
        if mirrored and patch <= max(mirrored):
            highest_mirrored = max(mirrored)
            raise PreflightError(
                f"maintenance release v2.5.{patch} is already mirrored "
                f"or does not exceed highest mirrored "
                f"v2.5.{highest_mirrored}; next patch must exceed it"
            )
        return
    patches = _mirror_v25_patches(repository, mirror_url)
    patches.discard(patch)
    if not patches:
        raise PreflightError(
            "cannot verify the next patch: no mirrored v2.5 release tag "
            "exists besides the candidate"
        )
    highest = max(patches)
    if patch != highest + 1:
        raise PreflightError(
            f"maintenance release must be the next patch v2.5.{highest + 1} "
            f"(highest mirrored v2.5.{highest} + 1)"
        )


def verify_release(
    repository: Path,
    tag: str,
    expected_sha: str,
    main_ref: str,
    mirror_url: str,
    *,
    today: datetime.date | None = None,
) -> dict[str, str]:
    match = TAG_RE.fullmatch(tag)
    if match is None or len(tag) > 128:
        raise PreflightError(
            "tag is not a valid SemVer release tag (vMAJOR.MINOR.PATCH)"
        )
    if match.group("prerelease") is not None:
        raise PreflightError("prerelease release tags are not allowed")
    if SHA_RE.fullmatch(expected_sha) is None:
        raise PreflightError("release SHA must be a lowercase Git object ID")

    repository = repository.resolve()
    if not repository.is_dir():
        raise PreflightError("repository path is not a directory")
    version = match.group("version")
    major_text, minor_text, patch_text = version.split(".")
    major, minor, patch = int(major_text), int(minor_text), int(patch_text)
    is_v3 = major == 3
    is_v25 = major == 2 and minor == 5
    if not is_v3 and not is_v25:
        raise PreflightError(
            f"unsupported release family in tag {tag}: only v3.* and "
            "v2.5.* stable release tags are accepted"
        )
    _verify_versions(repository, version)

    head_sha = _git_value(
        repository,
        ["rev-parse", "--verify", "HEAD^{commit}"],
        label="checked-out commit",
    )
    if head_sha != expected_sha:
        raise PreflightError("checked-out commit does not match the release SHA")

    tag_ref = f"refs/tags/{tag}"
    tag_type = _git_value(
        repository,
        ["cat-file", "-t", tag_ref],
        label="local release tag",
    )
    if tag_type != "tag":
        raise PreflightError("local release ref must be an annotated tag")
    local_tag_object = _git_value(
        repository,
        ["rev-parse", "--verify", tag_ref],
        label="local annotated tag object",
    )
    tag_sha = _git_value(
        repository,
        ["rev-parse", "--verify", f"{tag_ref}^{{commit}}"],
        label="local release tag commit",
    )
    if tag_sha != expected_sha:
        raise PreflightError("local release tag does not point at the release SHA")

    main_sha = _validate_main_ref(repository, main_ref)
    policy = _read_policy(repository, main_sha)
    policy_state = policy["state"] if policy is not None else "inactive"
    if is_v3:
        route = "v3-main"
        _require_main_ancestry(repository, expected_sha, main_sha, main_ref)
        _verify_v3_jobs(repository, expected_sha)
    elif policy_state == "active":
        route = "v2.5-maintenance"
        _verify_maintenance_route(
            repository,
            expected_sha=expected_sha,
            main_sha=main_sha,
            policy=policy,
            mirror_url=mirror_url,
            patch=patch,
            today=today,
        )
    else:
        route = "v2.5-main"
        _require_main_ancestry(repository, expected_sha, main_sha, main_ref)

    mirror_sha = _verify_mirror(
        repository, mirror_url, tag, local_tag_object, expected_sha
    )
    return {
        "main_sha": main_sha,
        "mirror_sha": mirror_sha,
        "policy_state": policy_state,
        "route": route,
        "sha": expected_sha,
        "tag": tag,
        "tag_object": local_tag_object,
        "version": version,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=Path("."))
    parser.add_argument("--tag", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--main-ref", default="refs/remotes/origin/main")
    parser.add_argument("--mirror-url", required=True)
    approval = parser.add_mutually_exclusive_group()
    approval.add_argument("--approval-source", metavar="GITEA", help="emit bytes for offline signing")
    approval.add_argument("--require-approval", action="store_true", help="verify signed Gitea approval")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = verify_release(
            args.repository, args.tag, args.sha, args.main_ref, args.mirror_url
        )
        if args.approval_source is not None or args.require_approval:
            from mirror_authority import approve

            try:
                data = approve(result, args.repository, args.approval_source)
            except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
                raise PreflightError("Gitea approval or mirror protection could not be verified") from exc
            if data is not None:
                sys.stdout.buffer.write(data)
                return 0
    except PreflightError as exc:
        print(f"release preflight rejected: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
