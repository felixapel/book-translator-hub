"""Bind a publication to the reviewed Gitea object and the mirror write policy."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


MIRROR = "felixapel/book-translator-hub"
NAMESPACE = "book-translator-hub-release-v1"
# Separate writer restrictions and non-bypassable history protection. The
# synchronization app may fast-forward main and create tags, never retag.
POLICIES = (
    ("branch", "refs/heads/main", ("creation", "update"), True),
    ("branch", "refs/heads/main", ("non_fast_forward", "deletion"), False),
    ("tag", "refs/tags/v*", ("creation",), True),
    ("tag", "refs/tags/v*", ("update", "deletion"), False),
)


def check_source(repo: Path, remote: str, identity: dict) -> None:
    tag = "refs/tags/" + identity["tag"]
    expected = {"refs/heads/main": identity["main_sha"], tag: identity["tag_object"],
                tag + "^{}": identity["sha"]}
    result = subprocess.run(
        ["git", "-C", str(repo), "ls-remote", "--exit-code", "--", remote, *expected],
        check=True, capture_output=True, text=True, timeout=30,
    )
    refs = {ref: oid for oid, ref in (line.split("\t") for line in result.stdout.splitlines())}
    if refs != expected:
        raise ValueError("Gitea main or release tag differs from the approved checkout")


def check_rules(rules: list, app_id: int, *, issuing: bool) -> None:
    if len(rules) != len(POLICIES) or app_id <= 0:
        raise ValueError("missing synchronization policy")
    for item, (target, ref, kinds, sync) in zip(rules, POLICIES):
        actors = [{"actor_type": "Integration", "actor_id": app_id, "bypass_mode": "always"}] if sync else []
        # GitHub hides bypass_actors from read-only tokens. Require the complete
        # list when signing, then bind the exact ruleset revision to the proof.
        if (item.get("source_type") != "Repository" or item.get("source") != MIRROR
                or item.get("target") != target or item.get("enforcement") != "active"
                or item.get("conditions") != {"ref_name": {"include": [ref], "exclude": []}}
                or sorted(rule["type"] for rule in item["rules"]) != sorted(kinds)
                or any(rule.get("parameters", {}).get("update_allows_fetch_and_merge", False)
                       for rule in item["rules"])
                or not item.get("updated_at")
                or ((issuing or "bypass_actors" in item) and item.get("bypass_actors") != actors)):
            raise ValueError("mirror protection or authorized writer is incorrect")


def payload(identity: dict, rules: list, app_id: int, *, issuing: bool) -> bytes:
    check_rules(rules, app_id, issuing=issuing)
    data = {"source": "felix/book-translator-hub", "mirror": MIRROR, "release": identity,
            "sync_app": app_id, "policies": POLICIES,
            "revisions": [[rule["id"], rule["updated_at"]] for rule in rules]}
    return (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode()


def verify(data: bytes, signer: str, signature: str) -> None:
    public = signer.strip()
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]+={0,2}(?: [^\r\n]*)?", public):
        raise ValueError("one approved Ed25519 public key is required")
    if not signature or len(signature) > 4096:
        raise ValueError("missing release approval")
    with tempfile.TemporaryDirectory() as work:
        allowed = Path(work, "allowed")
        allowed.write_text(f"gitea-release {public}\n")
        proof = Path(work, "signature")
        proof.write_bytes(base64.b64decode(signature, validate=True))
        result = subprocess.run(
            ["ssh-keygen", "-Y", "verify", "-I", "gitea-release", "-f", allowed,
             "-n", NAMESPACE, "-s", proof],
            input=data, capture_output=True, timeout=10,
        )
        if result.returncode:
            raise ValueError("release approval does not match the Gitea object and mirror rules")


def approve(identity: dict, repo: Path, source: str | None) -> bytes | None:
    """Issue unsigned bytes on the authority, or require their signature in CI."""
    ids = os.environ.get("GITEA_MIRROR_RULESET_IDS", "").split(",")
    if len(set(ids)) != 4 or len(ids) != 4 or not all(re.fullmatch(r"[1-9][0-9]*", n) for n in ids):
        raise ValueError("four distinct mirror ruleset IDs are required")
    app_id = int(os.environ.get("GITEA_SYNC_APP_ID", ""))
    if source is not None:
        if not source:
            raise ValueError("Gitea remote required")
        check_source(repo, source, identity)
    rules = []
    for identifier in ids:
        result = subprocess.run(
            ["gh", "api", "--hostname", "github.com", f"repos/{MIRROR}/rulesets/{identifier}"],
            check=True, capture_output=True, timeout=30,
        )
        rule = json.loads(result.stdout)
        if not isinstance(rule, dict) or rule.get("id") != int(identifier):
            raise ValueError("invalid GitHub ruleset response")
        rules.append(rule)
    data = payload(identity, rules, app_id, issuing=source is not None)
    if source is not None:
        return data
    if identity["main_sha"] != os.environ.get("GITHUB_SHA"):
        raise ValueError("the reviewed workflow revision is no longer main")
    verify(data, os.environ.get("GITEA_RELEASE_SIGNER", ""), os.environ.get("RELEASE_APPROVAL", ""))
    return None
