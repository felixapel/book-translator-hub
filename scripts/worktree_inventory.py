"""Read-only git worktree and branch lifecycle inventory.

Reports, per worktree and local branch, whether content is merged into the
base ref or unique, dirty (staged, unstaged, conflicted, untracked counts),
checked out, locked, detached, or missing, plus protected-branch and
ownership facts. Git records no owner for worktrees or branches, so
ownership is ``unknown`` except for the primary (first) worktree, and no
entry ever carries a cleanup recommendation: a human who knows the owner
decides what, if anything, to remove.

The tool never mutates the repository. Every git invocation uses
``--no-optional-locks`` (plus ``GIT_NO_LAZY_FETCH=1``) and machine-readable
``-z`` output, and untracked paths are counted but never printed.

Usage:

    python3 scripts/worktree_inventory.py [--repo PATH] [--base REF] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

SCHEMA = 1
PROTECTED_NAMES = ("main", "master")


class InventoryError(RuntimeError):
    """Raised when git cannot answer a required read-only question."""


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    command = ["git", "--no-optional-locks", "-C", str(repo), *args]
    return subprocess.run(command, capture_output=True, env=env, check=False)


def _decode(value: bytes) -> str:
    return os.fsdecode(value)


def _require(repo: Path, *args: str) -> bytes:
    result = _git(repo, *args)
    if result.returncode != 0:
        detail = _decode(result.stderr).strip()
        raise InventoryError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout


def _optional(repo: Path, *args: str) -> bytes | None:
    result = _git(repo, *args)
    return result.stdout if result.returncode == 0 else None


def _parse_worktrees(raw: bytes) -> list[dict]:
    worktrees: list[dict] = []
    current: dict | None = None
    for token in raw.split(b"\0"):
        if not token:
            current = None
            continue
        text = _decode(token)
        if text.startswith("worktree "):
            current = {
                "path": text[len("worktree "):],
                "head": None,
                "branch": None,
                "detached": False,
                "bare": False,
                "locked": False,
                "lock_reason": None,
                "prunable": False,
            }
            worktrees.append(current)
        elif current is None:
            continue
        elif text.startswith("HEAD "):
            current["head"] = text[len("HEAD "):]
        elif text.startswith("branch "):
            current["branch"] = text[len("branch "):]
        elif text == "detached":
            current["detached"] = True
        elif text == "bare":
            current["bare"] = True
        elif text.startswith("locked"):
            current["locked"] = True
            reason = text[len("locked"):].strip()
            current["lock_reason"] = reason or None
        elif text.startswith("prunable"):
            current["prunable"] = True
    return worktrees


def _dirty_counts(path: Path) -> dict | None:
    result = _git(
        path,
        "status",
        "--porcelain=v2",
        "-z",
        "--branch",
        "--untracked-files=normal",
    )
    if result.returncode != 0:
        return None
    counts = {"staged": 0, "unstaged": 0, "conflicted": 0, "untracked": 0}
    tokens = result.stdout.split(b"\0")
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token:
            continue
        text = _decode(token)
        if text.startswith("#"):
            continue
        if text.startswith("? "):
            counts["untracked"] += 1
        elif text.startswith("u "):
            counts["conflicted"] += 1
        elif text.startswith("1 ") or text.startswith("2 "):
            fields = text.split(" ", 3)
            status = fields[1] if len(fields) > 1 else ".."
            if status[0:1] not in (".", ""):
                counts["staged"] += 1
            if status[1:2] not in (".", ""):
                counts["unstaged"] += 1
            if text.startswith("2 ") and index < len(tokens):
                index += 1  # -z rename entries carry the source path next.
        # Filenames are deliberately never retained or emitted.
    counts["clean"] = not any(counts.values())
    return counts


def _branches(repo: Path) -> list[dict]:
    fmt = "%(refname)%09%(objectname)%09%(upstream)%09%(upstream:track)"
    raw = _require(repo, "for-each-ref", f"--format={fmt}", "refs/heads/")
    branches = []
    for line in _decode(raw).splitlines():
        if not line:
            continue
        fields = line.split("\t")
        while len(fields) < 4:
            fields.append("")
        refname, tip, upstream, track = fields[:4]
        branches.append(
            {
                "name": refname.removeprefix("refs/heads/"),
                "ref": refname,
                "tip": tip,
                "upstream": upstream or None,
                "upstream_track": track,
                "checked_out_in": None,
                "merged_into_base": None,
                "unique_vs_base": None,
                "protected": False,
                "ownership": "unknown",
                "cleanup_recommendation": None,
            }
        )
    return branches


def _resolve_base(repo: Path, base: str | None) -> tuple[str | None, str | None, str]:
    if base:
        tip = _optional(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{base}^{{commit}}")
        symbolic = _optional(repo, "rev-parse", "--symbolic-full-name", "--verify", "--quiet",
                             "--end-of-options", base)
        ref = _decode(symbolic).strip() if symbolic else ""
        local = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else None
        return (tip.decode().strip() if tip else None), local, f"requested {base}"
    origin_head = _optional(repo, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    candidates: list[tuple[str, str | None]] = []
    if origin_head:
        target = _decode(origin_head).strip()
        local = target.removeprefix("refs/remotes/origin/")
        candidates.append((target, local or None))
    candidates.extend([("refs/heads/main", "main"), ("refs/heads/master", "master")])
    for ref, local in candidates:
        tip = _optional(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if tip:
            return tip.decode().strip(), local, ref
    return None, None, "unresolved"


def build_inventory(repo: Path, base: str | None = None) -> dict:
    """Inventory worktrees and local branches without writing to the repo."""
    repo = Path(repo).resolve()
    if not repo.is_dir():
        raise InventoryError(f"repository path does not exist: {repo}")
    if _optional(repo, "rev-parse", "--git-common-dir") is None:
        raise InventoryError(f"not a git repository: {repo}")

    raw_worktrees = _parse_worktrees(_require(repo, "worktree", "list", "--porcelain", "-z"))
    branches = _branches(repo)
    base_tip, base_local, base_source = _resolve_base(repo, base)
    protected_names = set(PROTECTED_NAMES)
    if base_local:
        protected_names.add(base_local)

    by_ref = {branch["ref"]: branch for branch in branches}
    worktrees = []
    for position, entry in enumerate(raw_worktrees):
        path = Path(entry["path"])
        missing = not path.is_dir()
        branch_ref = entry["branch"]
        branch = by_ref.get(branch_ref) if branch_ref else None
        if branch is not None:
            branch["checked_out_in"] = entry["path"]
        is_primary = position == 0
        protected = is_primary or (branch is not None and branch["protected"])
        worktrees.append(
            {
                "path": entry["path"],
                "head": entry["head"],
                "branch": branch_ref,
                "detached": entry["detached"],
                "bare": entry["bare"],
                "locked": entry["locked"],
                "lock_reason": entry["lock_reason"],
                "prunable": entry["prunable"],
                "missing": missing,
                "is_primary": is_primary,
                "dirty": None if missing or entry["bare"] else _dirty_counts(path),
                "protected": protected,
                "ownership": "primary" if is_primary else "unknown",
                "cleanup_recommendation": None,
            }
        )

    for branch in branches:
        branch["protected"] = branch["name"] in protected_names
        if base_tip is not None:
            ancestor = _git(repo, "merge-base", "--is-ancestor", branch["tip"], base_tip)
            if ancestor.returncode not in (0, 1):
                raise InventoryError("cannot establish branch ancestry")
            branch["merged_into_base"] = ancestor.returncode == 0
            branch["unique_vs_base"] = not branch["merged_into_base"]
    for worktree in worktrees:
        if worktree["branch"] in by_ref:
            worktree["protected"] = worktree["protected"] or by_ref[worktree["branch"]]["protected"]

    primary = worktrees[0] if worktrees else None
    primary_dirty = primary["dirty"] if primary else None
    release_checkout = {
        "path": primary["path"] if primary else None,
        "clean": bool(primary_dirty and primary_dirty["clean"]),
        "dirty": primary_dirty,
        "excludes_other_worktrees": True,
        "scope": "primary_worktree_only",
    }
    summary = {
        "worktrees": len(worktrees),
        "branches": len(branches),
        "merged_into_base": sum(1 for b in branches if b["merged_into_base"]),
        "unique_vs_base": sum(1 for b in branches if b["unique_vs_base"]),
        "dirty_worktrees": sum(
            1 for w in worktrees if w["dirty"] is not None and not w["dirty"]["clean"]
        ),
        "missing_worktrees": sum(1 for w in worktrees if w["missing"]),
        "locked_worktrees": sum(1 for w in worktrees if w["locked"]),
        "detached_worktrees": sum(1 for w in worktrees if w["detached"]),
    }
    return {
        "schema": SCHEMA,
        "repository": {
            "path": str(repo),
            "base_tip": base_tip,
            "base_local_branch": base_local,
            "base_source": base_source,
        },
        "release_checkout": release_checkout,
        "worktrees": worktrees,
        "branches": branches,
        "summary": summary,
        "notes": [
            "Git records no owner for worktrees or branches; ownership is "
            "unknown except for the primary worktree, so nothing here "
            "carries a cleanup recommendation.",
            "Merged means the branch tip is an ancestor of the base tip; "
            "it says nothing about review, deployment, or staleness.",
            "Release-checkout cleanliness covers only the primary "
            "worktree and is independent of every other worktree.",
        ],
    }


def _print_text(inventory: dict, stdout) -> None:
    repository = inventory["repository"]
    base = repository["base_local_branch"] or repository["base_source"]
    print(f"repository: {repository['path']} (base {base})", file=stdout)
    release = inventory["release_checkout"]
    state = "clean" if release["clean"] else "dirty"
    print(f"release checkout: {release['path']} {state} (primary worktree only)", file=stdout)
    summary = inventory["summary"]
    print(
        "worktrees: {worktrees} (dirty {dirty_worktrees}, missing "
        "{missing_worktrees}, locked {locked_worktrees}, detached "
        "{detached_worktrees})".format(**summary),
        file=stdout,
    )
    for worktree in inventory["worktrees"]:
        dirty = worktree["dirty"]
        dirty_text = "unknown" if dirty is None else ("clean" if dirty["clean"] else "dirty")
        flags = [
            label
            for label, active in (
                ("detached", worktree["detached"]),
                ("bare", worktree["bare"]),
                ("locked", worktree["locked"]),
                ("missing", worktree["missing"]),
                ("prunable", worktree["prunable"]),
            )
            if active
        ]
        suffix = f" [{', '.join(flags)}]" if flags else ""
        print(
            f"  {worktree['path']} branch={worktree['branch'] or '-'} "
            f"{dirty_text} ownership={worktree['ownership']}{suffix}",
            file=stdout,
        )
    print(
        "branches: {branches} (merged {merged_into_base}, unique "
        "{unique_vs_base})".format(**summary),
        file=stdout,
    )
    for branch in inventory["branches"]:
        if branch["merged_into_base"] is None:
            verdict = "base unresolved"
        elif branch["merged_into_base"]:
            verdict = "merged"
        else:
            verdict = "unique"
        print(f"  {branch['name']} {verdict} ownership=unknown", file=stdout)


def main(argv: list[str] | None = None, stdout=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".", help="repository to inventory (default: .)")
    parser.add_argument("--base", default=None, help="base ref for merged/unique (default: auto)")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)
    out = stdout if stdout is not None else sys.stdout
    try:
        inventory = build_inventory(Path(args.repo), base=args.base)
    except (InventoryError, OSError) as exc:
        print(f"worktree-inventory: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(inventory, indent=2), file=out)
    else:
        _print_text(inventory, out)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        sys.stdout.close()
        raise SystemExit(0) from None
