#!/usr/bin/env python3
"""Verify the BuildKit graph and expose its exact root bytes to crane push --index."""
import argparse
import hashlib
import json
from pathlib import Path
import re


def require(ok, label):
    if not ok:
        raise ValueError(f"invalid release {label}")


def check(root: Path, digest: str, version: str, revision: str) -> None:
    def verified(ref):
        oid = ref["digest"]
        require(re.fullmatch(r"sha256:[0-9a-f]{64}", oid), "descriptor")
        path = root / "blobs/sha256" / oid[7:]
        require(path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(root.resolve()),
                "blob path")
        require(path.stat().st_size == ref["size"], "blob length")
        with path.open("rb") as stream:
            require(hashlib.file_digest(stream, "sha256").hexdigest() == oid[7:], "blob digest")
        return path

    require(re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "index digest")
    index_file = root / "index.json"
    require(not index_file.is_symlink(), "index path")
    data = index_file.read_bytes()
    if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
        # OCI exporters may wrap the image index in a layout descriptor.
        wrapper, = json.loads(data)["manifests"]
        require(wrapper["digest"] == digest, "exported root")
        data = verified(wrapper).read_bytes()
    index = json.loads(data)
    require(index["mediaType"] == "application/vnd.oci.image.index.v1+json" and
            len(index["manifests"]) == 2, "index")
    image, = [m for m in index["manifests"] if m.get("platform") == {"architecture": "amd64", "os": "linux"}]
    proof, = [m for m in index["manifests"] if m.get("annotations", {}).get(
        "vnd.docker.reference.type") == "attestation-manifest"]
    require(proof != image and proof["annotations"]["vnd.docker.reference.digest"] == image["digest"],
            "attestation subject")
    manifest = json.loads(verified(image).read_bytes())
    config = json.loads(verified(manifest["config"]).read_bytes())
    labels = config["config"]["Labels"]
    require(config["os"] == "linux" and config["architecture"] == "amd64" and
            labels["org.opencontainers.image.version"] == version and
            labels["org.opencontainers.image.revision"] == revision, "image identity")
    for layer in manifest["layers"]:
        verified(layer)
    evidence = json.loads(verified(proof).read_bytes())
    verified(evidence["config"])
    predicates = set()
    for layer in evidence["layers"]:
        statement = json.loads(verified(layer).read_bytes())
        kind = layer["annotations"]["in-toto.io/predicate-type"]
        require(statement["predicateType"] == kind and isinstance(statement.get("predicate"), dict)
                and any(subject.get("digest", {}).get("sha256") == image["digest"][7:]
                        for subject in statement["subject"]), "in-toto statement")
        predicates.add(kind)
    require("https://spdx.dev/Document" in predicates and any(
        p.startswith("https://slsa.dev/provenance/") for p in predicates), "SBOM or provenance")
    index_file.write_bytes(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("layout", type=Path)
    parser.add_argument("version")
    parser.add_argument("revision")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--metadata", type=Path)
    source.add_argument("--digest")
    args = parser.parse_args()
    digest = args.digest or json.loads(args.metadata.read_bytes())["containerimage.digest"]
    check(args.layout, digest, args.version, args.revision)
    print(digest)


if __name__ == "__main__":
    main()
