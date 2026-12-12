"""Exercise mirror governance and signed release approvals without a live forge."""
import base64
import copy
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import mirror_authority as authority
from tests.python.test_release_contract import ReleaseRepository, TAG, ROOT


def rulesets():
    return [
        {"id": i, "source_type": "Repository", "source": authority.MIRROR,
         "target": target, "enforcement": "active", "updated_at": "2026-01-01T00:00:00Z",
         "conditions": {"ref_name": {"include": [ref], "exclude": []}},
         "rules": [{"type": kind} for kind in kinds],
         "bypass_actors": [{"actor_type": "Integration", "actor_id": 23, "bypass_mode": "always"}]
         if sync else []}
        for i, (target, ref, kinds, sync) in enumerate(authority.POLICIES, 1)
    ]


class MirrorAuthorityTests(unittest.TestCase):
    def test_only_the_expected_sync_app_can_write_and_nobody_can_rewrite(self):
        valid = rulesets()
        authority.check_rules(valid, 23, issuing=True)
        for i in range(4):
            for field, value in (("enforcement", "evaluate"), ("source", "someone/else"),
                                 ("rules", []), ("conditions", {}), ("bypass_actors", None)):
                with self.subTest(index=i, field=field):
                    bad = copy.deepcopy(valid)
                    bad[i][field] = value
                    with self.assertRaises(ValueError):
                        authority.check_rules(bad, 23, issuing=True)
            bad = copy.deepcopy(valid)
            bad[i]["bypass_actors"].append({"actor_type": "Team", "actor_id": 7})
            with self.assertRaises(ValueError):
                authority.check_rules(bad, 23, issuing=False)
        with self.assertRaises(ValueError):
            authority.check_rules(valid, 24, issuing=True)
        with self.assertRaises(ValueError):
            authority.check_rules([], 23, issuing=False)

    def test_signing_requires_authoritative_tag_and_exact_main(self):
        with tempfile.TemporaryDirectory() as work:
            fixture = ReleaseRepository(Path(work))
            identity = {"tag": TAG, "tag_object": fixture._git("rev-parse", TAG).stdout.strip(),
                        "main_sha": fixture.sha, "sha": fixture.sha}
            authority.check_source(fixture.repo, "mirror", identity)
            for field in ("tag_object", "sha", "main_sha"):
                with self.assertRaises(ValueError):
                    authority.check_source(fixture.repo, "mirror", dict(identity, **{field: "0" * 40}))

    def test_signed_object_survives_hidden_bypass_fields_but_rejects_mirror_drift(self):
        with tempfile.TemporaryDirectory() as work:
            key = Path(work, "test")
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
            public = key.with_suffix(".pub").read_text()
            identity = dict(sha="1" * 40, tag_object="2" * 40, tag=TAG,
                            main_sha="3" * 40, version=TAG[1:])
            rules = rulesets()
            payload = authority.payload(identity, rules, 23, issuing=True)
            signature = subprocess.run(
                ["ssh-keygen", "-Y", "sign", "-n", authority.NAMESPACE, "-f", key],
                input=payload, capture_output=True, check=True,
            ).stdout
            encoded = base64.b64encode(signature).decode()
            for item in rules:
                del item["bypass_actors"]
            data = authority.payload(identity, rules, 23, issuing=False)
            authority.verify(data, public, encoded)
            for field in identity:
                bad = dict(identity, **{field: "changed"})
                with self.assertRaises(ValueError):
                    authority.verify(authority.payload(bad, rules, 23, issuing=False), public, encoded)
            rules[0]["updated_at"] = "2026-01-02T00:00:00Z"
            with self.assertRaises(ValueError):
                authority.verify(authority.payload(identity, rules, 23, issuing=False), public, encoded)
            for signer, proof in (("", encoded), (public, ""), (public, "!"), (public + public, encoded)):
                with self.assertRaises(ValueError):
                    authority.verify(data, signer, proof)

    def test_publication_requires_unchanged_reviewed_main_and_four_real_rules(self):
        env = {"GITEA_MIRROR_RULESET_IDS": "1,2,3,4", "GITEA_SYNC_APP_ID": "23",
               "GITHUB_SHA": "1" * 40}
        identity = {"main_sha": env["GITHUB_SHA"]}
        def responses(*args, **kwargs):
            number = int(args[0][-1].split("/")[-1])
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(rulesets()[number - 1]))
        with (patch.dict(os.environ, env), patch.object(subprocess, "run", side_effect=responses),
              patch.object(authority, "verify") as verify):
            authority.approve(identity, ROOT, None)
            verify.assert_called_once()
            with self.assertRaises(ValueError):
                authority.approve({"main_sha": "2" * 40}, ROOT, None)
            for ids in ("", "1,2,3,3", "2,1,3,4"):
                with patch.dict(os.environ, GITEA_MIRROR_RULESET_IDS=ids), self.assertRaises(ValueError):
                    authority.approve(identity, ROOT, None)

    def test_workflow_requires_authority_before_any_image_build(self):
        workflow = (ROOT / ".github/workflows/publish-image.yml").read_text()
        self.assertIn("github.ref == 'refs/heads/main'", workflow)
        self.assertIn("github.ref_protected", workflow)
        self.assertIn("environment: ghcr-release", workflow)
        self.assertIn("vars.GITEA_RELEASE_SIGNER", workflow)
        self.assertIn("inputs.release_approval", workflow)
        self.assertLess(workflow.index("--require-approval"), workflow.index("Build the exact amd64"))
        self.assertLess(workflow.index("--require-approval"), workflow.index("packages: write"))

    def test_writer_cannot_allow_anonymous_fetch_and_merge_exceptions(self):
        rules = rulesets()
        rules[0]["rules"][1]["parameters"] = {"update_allows_fetch_and_merge": True}
        for issuing in (True, False):
            with self.assertRaises(ValueError):
                authority.check_rules(rules, 23, issuing=issuing)

    def test_revalidate_signature_and_live_refs_after_environment_approval(self):
        source = (ROOT / ".github/workflows/publish-image.yml").read_text()
        publish = source.split("\n  publish:\n", 1)[1]
        before_login = publish.split("docker login ghcr.io", 1)[0]
        self.assertIn("environment: ghcr-release", before_login)
        self.assertIn("path: trusted", before_login)
        self.assertIn("ref: ${{ github.sha }}", before_login)
        self.assertIn("path: candidate\n          fetch-depth: 0", before_login)
        refresh = before_login.split("      - name: Revalidate release authority", 1)[1]
        for required in ("inputs.release_approval", "GITEA_MIRROR_RULESET_IDS", "GITEA_SYNC_APP_ID",
                         "GITEA_RELEASE_SIGNER", "GH_TOKEN:", "git -C candidate fetch --no-tags",
                         "+refs/heads/main:refs/remotes/origin/main", "trusted/scripts/release_preflight.py",
                         "--require-approval --repository candidate", "--main-ref refs/remotes/origin/main",
                         "--mirror-url"):
            self.assertIn(required, refresh)
