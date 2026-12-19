"""Fail when a Dockerfile pins an Alpine package build the mirror no longer has.

Alpine drops superseded package builds from its branch mirrors, and an exact
pin then breaks the image build (issue #133). The scheduled workflow runs this
so a withdrawn pin shows up there before an unrelated pull request trips on it.
"""

import argparse
import io
import re
import sys
import tarfile
import urllib.request
from pathlib import Path

MIRROR = "https://dl-cdn.alpinelinux.org/alpine"
BRANCH = "v3.24"
REPOSITORIES = ("main", "community")
PIN_RE = re.compile(r"(?<![\w.$/=-])([a-z0-9][a-z0-9_.+-]*)=(\d[\w.+~]*-r\d+)(?![\w.])")


def pins(text):
    return PIN_RE.findall(text)


def index_versions(archive):
    """Map each package name to the versions one APKINDEX.tar.gz lists."""
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        text = tar.extractfile("APKINDEX").read().decode()
    versions = {}
    for record in text.split("\n\n"):
        fields = dict(line.split(":", 1) for line in record.splitlines() if line[1:2] == ":")
        if "P" in fields and "V" in fields:
            versions.setdefault(fields["P"], set()).add(fields["V"])
    return versions


def download(url):
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


def problems(paths, available):
    for path in paths:
        found = pins(Path(path).read_text())
        if not found:
            yield f"{path}: no apk pins found"
        for name, version in found:
            if version not in available.get(name, ()):
                current = ", ".join(sorted(available.get(name, ()))) or "not in the index"
                yield f"{path}: {name}={version} is gone (available: {current})"


def main(argv=None, opener=download):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("dockerfiles", nargs="+")
    args = parser.parse_args(argv)
    available = {}
    for repository in REPOSITORIES:
        url = f"{MIRROR}/{BRANCH}/{repository}/x86_64/APKINDEX.tar.gz"
        for name, versions in index_versions(opener(url)).items():
            available.setdefault(name, set()).update(versions)
    errors = list(problems(args.dockerfiles, available))
    for error in errors:
        print(error, file=sys.stderr)
    if not errors:
        print(f"every apk pin in {len(args.dockerfiles)} Dockerfile(s) is available in Alpine {BRANCH}")
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
