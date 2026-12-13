"""Small, deterministic OCI release graphs with no engine or network dependency."""
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from scripts import oci_release


def fixture(root, version="1.0.0", revision="a" * 40, *, missing_sbom=False, wrong_subject=False):
    blobs = root / "blobs/sha256"
    blobs.mkdir(parents=True)
    (root / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')

    def blob(data, media):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        digest = hashlib.sha256(raw).hexdigest()
        (blobs / digest).write_bytes(raw)
        return {"digest": "sha256:" + digest, "size": len(raw), "mediaType": media}

    def manifest(layers, config):
        kind = "application/vnd.oci.image.manifest.v1+json"
        return blob({"mediaType": kind, "schemaVersion": 2, "layers": layers,
                     "config": blob(config, "application/vnd.oci.image.config.v1+json")}, kind)

    image = manifest([blob(gzip.compress(bytes(10240), mtime=0), "application/vnd.oci.image.layer.v1.tar+gzip")], {
        "os": "linux", "architecture": "amd64",
        "config": {"Labels": {"org.opencontainers.image.version": version,
                              "org.opencontainers.image.revision": revision}},
        "rootfs": {"type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(bytes(10240)).hexdigest()]},
    })
    image["platform"] = {"os": "linux", "architecture": "amd64"}
    statements = []
    kinds = ["https://slsa.dev/provenance/v1"]
    if not missing_sbom:
        kinds.append("https://spdx.dev/Document")
    for kind in kinds:
        statement = blob({"predicateType": kind, "predicate": {},
                          "subject": [{"digest": {"sha256": image["digest"][7:]}}]},
                         "application/vnd.in-toto+json")
        statement["annotations"] = {"in-toto.io/predicate-type": kind}
        statements.append(statement)
    attestation = manifest(statements, {"os": "unknown", "architecture": "unknown",
                                        "rootfs": {"type": "layers", "diff_ids": []}})
    attestation["platform"] = {"os": "unknown", "architecture": "unknown"}
    attestation["annotations"] = {"vnd.docker.reference.type": "attestation-manifest",
                                  "vnd.docker.reference.digest": "wrong" if wrong_subject else image["digest"]}
    index = "application/vnd.oci.image.index.v1+json"
    descriptor = blob({"schemaVersion": 2, "mediaType": index, "manifests": [image, attestation]}, index)
    (root / "index.json").write_text(json.dumps({"schemaVersion": 2, "manifests": [descriptor]}))
    return descriptor["digest"]


class OciReleaseTests(unittest.TestCase):
    def test_exact_graph_bound_to_revision_and_digest(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            digest = fixture(root)
            oci_release.check(root, digest, "1.0.0", "a" * 40)
            self.assertEqual("sha256:" + hashlib.sha256((root / "index.json").read_bytes()).hexdigest(), digest)
            oci_release.check(root, digest, "1.0.0", "a" * 40)
            for args in [(digest, "1.0.1", "a" * 40), (digest, "1.0.0", "b" * 40),
                         ("sha256:" + "1" * 64, "1.0.0", "a" * 40)]:
                with self.assertRaises((ValueError, FileNotFoundError)):
                    oci_release.check(root, *args)
            layer = root / "blobs/sha256" / hashlib.sha256(gzip.compress(bytes(10240), mtime=0)).hexdigest()
            layer.write_bytes(b"corrupt")
            with self.assertRaises(ValueError):
                oci_release.check(root, digest, "1.0.0", "a" * 40)

    def test_partial_or_misdirected_attestations_cannot_be_promoted(self):
        for fault in ("wrong_subject", "missing_sbom"):
            with tempfile.TemporaryDirectory() as work:
                root = Path(work)
                digest = fixture(root, **{fault: True})
                with self.assertRaises(ValueError):
                    oci_release.check(root, digest, "1.0.0", "a" * 40)

    def test_local_rehearsal_uses_the_same_crane_commands_as_publication(self):
        root = Path(__file__).resolve().parents[2]
        script = (root / "tests/integration/oci-promotion-smoke.sh").read_text()
        workflow = (root / ".github/workflows/publish-image.yml").read_text()
        self.assertIn("127.0.0.1", script)
        self.assertNotIn("ghcr.io", script)
        self.assertNotIn("docker login", script)
        for command in ("crane push --index", "crane copy --no-clobber",
                        'crane digest "$IMAGE:$VERSION"'):
            self.assertIn(command, workflow)
            self.assertIn(command, script)

    def test_only_one_build_and_promotion_after_success(self):
        workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/publish-image.yml").read_text()
        verify, publish = workflow.split("\n  publish:\n")
        self.assertEqual(workflow.count("docker buildx build "), 1)
        self.assertNotIn("docker build ", workflow)
        self.assertIn("type=oci", verify)
        self.assertNotIn("--push", workflow)
        self.assertNotIn("packages: write", verify)
        self.assertNotIn("docker buildx build ", publish)
        self.assertLess(verify.index("--severity HIGH,CRITICAL"), verify.index("actions/upload-artifact"))
        self.assertLess(publish.index("actions/download-artifact"), publish.index("oci_release.py"))
        self.assertLess(publish.index("oci_release.py"), publish.index("docker login"))
        self.assertIn('crane copy --no-clobber "$GHCR_DIGEST" "$IMAGE:$VERSION"', publish)
        self.assertIn('test "$(crane digest "$IMAGE:$VERSION")" = "$DIGEST"', publish)
