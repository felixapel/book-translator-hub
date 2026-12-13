"""Pin cold-build inputs to an exact source archive and an external digest.

This helper never contacts a registry or a Docker daemon. Preparation, replay
and verification use the same release Dockerfiles and the same inventory.
"""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import tarfile

PROFILES = {"rust": "Dockerfile.rust", "python": "Dockerfile", "operator": "Dockerfile.btctl"}
INPUTS = (*PROFILES.values(), ".dockerignore", "requirements/requirements.txt",
          "rust-runtime/Cargo.toml", "rust-runtime/crates/candidate/Cargo.toml",
          "rust-runtime/Cargo.lock", "rust-runtime/rust-toolchain.toml", "VERSION")
TARGETS = {
    "rust": ["app/" + name for name in ("bth-candidate", "bth-hub", "bt-admin", "bth-proxy-config")],
    "python": ["app/server.py", "app/translator.py", "app/static/translator.js",
               "usr/local/lib/python3.11/site-packages/flask/__init__.py", "usr/sbin/nginx"],
    "operator": ["opt/btctl/btctl.py", "opt/btctl/btctl_docker.py", "usr/bin/docker", "usr/bin/git"],
}
HEX = r"[a-f0-9]{64}"
IMAGE = r"[a-z0-9][a-z0-9._:/-]*@sha256:" + HEX
APK = re.compile(r"^RUN apk add --no-cache ([^\n]+)$", re.M)
FROM = re.compile(r"^FROM (\S+)(?: AS (\S+))?$", re.M)


def check(valid, reason):
    if not valid:
        raise ValueError(reason)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def dockerfile(root, profile):
    text = (root / PROFILES[profile]).read_text(encoding="utf-8")
    return re.sub(r"^#.*$", "", text, flags=re.M).replace("\\\n", " ")


def plan(root, revision, buildkit):
    check(re.fullmatch(IMAGE, buildkit), "expected a digest-pinned BuildKit image")
    check(re.fullmatch("[a-f0-9]{40}", revision), "expected an exact commit")
    bases, packages = {}, {}
    for profile, aliases in (("rust", ("rustbuilder", "alpinebase")),
                             ("python", ("pythonbase",)), ("operator", ("pythonbase",))):
        source = dockerfile(root, profile)
        stages = set()
        refs = []
        for image, stage in FROM.findall(source):
            if image not in stages:
                check(re.fullmatch(IMAGE, image), f"unpinned FROM in {profile}")
                refs.append(image)
            if stage:
                stages.add(stage)
        for alias, ref in zip(aliases, refs, strict=True):
            check(bases.setdefault(alias, ref) == ref, f"conflicting base for {alias}")
        groups = APK.findall(source)
        check(groups and len(groups) == source.count("apk add"), f"unexpected apk syntax in {profile}")
        for i, group in enumerate(groups):
            pins = group.split()
            check(pins and all(re.fullmatch(r"[a-z0-9+_.-]+=[a-zA-Z0-9+_.~-]+", p) for p in pins),
                  f"expected exact apk pins in {profile}")
            packages[f"{profile}-{i}"] = pins
    return {"schema": 1, "revision": revision, "buildkit": buildkit, "platform": "linux/amd64",
            "inputs": {name: digest(root / name) for name in INPUTS},
            "bases": bases, "apk": packages, "wheels": locked_wheels(root)}


def locked_wheels(root):
    lock = (root / "requirements/requirements.txt").read_text().replace("\\\n", " ")
    result = {}
    for line in lock.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, *hashes = line.split()
        check(re.fullmatch(r"[\w.-]+==[\w.+-]+", name) and hashes and
              all(re.fullmatch("--hash=sha256:" + HEX, value) for value in hashes), "invalid wheel lock")
        key = name.lower().replace("-", "_").replace("==", "-")
        check(key not in result, "duplicate wheel requirement")
        result[key] = [value.split(":")[1] for value in hashes]
    check(result, "empty wheel lock")
    return result


def recipe(root, profile, contract):
    """Replace only dependency sources. Keep runtime commands and image metadata."""
    source = dockerfile(root, profile)
    for alias, ref in contract["bases"].items():
        source = source.replace("FROM " + ref, "FROM " + alias)
    groups = iter(k for k in contract["apk"] if k.startswith(profile + "-"))

    def install(match):
        group = next(groups)
        pins = " ".join(contract["apk"][group])
        check(match[1].split() == contract["apk"][group], "stale apk group")
        # Signed archives stay mounted for this instruction only.
        return (f"RUN --mount=type=bind,source=retained/apk/{group},target=/inputs "
                f"apk add --no-network --no-cache {pins} /inputs/*.apk")

    source = APK.sub(install, source)
    if profile == "python":
        check(source.count("RUN pip install ") == 1, "unexpected pip instructions")
        source = source.replace("RUN pip install ", "RUN --mount=type=bind,source=retained/wheels,target=/wheels "
                                "pip install --no-index --find-links=/wheels ")
    if profile == "rust":
        check(source.count("&& cargo fetch --locked") == 1 and
              source.count("cargo build --release --locked --offline") == 1, "unexpected cargo instructions")
        source = source.replace("&& cargo fetch --locked", "").replace(
            "cargo build --release --locked", "cargo build --release --frozen")
        source = source.replace("ENV RUSTUP_TOOLCHAIN=",
                                "COPY retained/vendor /usr/local/cargo/registry/src/REGISTRY_PATH\n"
                                "COPY retained/cargo-config.toml .cargo/config.toml\nENV RUSTUP_TOOLCHAIN=")
    check("@sha256:" not in source, "unexpected external image")
    return source


def inventory(bundle):
    check(not bundle.is_symlink() and bundle.is_dir(), "expected a real bundle directory")
    files = {}
    for path in sorted(bundle.rglob("*")):
        name = path.relative_to(bundle).as_posix()
        check(not path.is_symlink() and re.fullmatch(r"[a-zA-Z0-9_.+~/-]+", name), "unsafe retained path")
        if path.is_dir():
            continue
        check(path.is_file() and path.stat().st_nlink == 1, f"unsafe file {name}")
        if name not in ("SHA256SUMS", "inventory.json"):
            files[name] = {"sha256": digest(path), "bytes": path.stat().st_size}
    return files


def member_names(contract):
    names = {"vendor.tar.gz", "registry-src-path.txt", "buildkit.tar", "buildkit.id"}
    for profile in PROFILES:
        names.add(f"reference-{profile}.txt")
    for base in contract["bases"]:
        names.update([f"oci/{base}/oci-layout", f"oci/{base}/index.json"])
    for group, pins in contract["apk"].items():
        names.update(f"apk/{group}/{pin.replace('=', '-')}.apk" for pin in pins)
    return names


def check_contents(bundle, contract, files):
    required = member_names(contract)
    check(required <= files.keys(), "missing required input")
    wheels = contract["wheels"].copy()
    for name, info in files.items():
        check(info["bytes"] > 0, f"empty input {name}")
        if name in required:
            continue
        parts = name.split("/")
        if parts[0] == "wheels" and len(parts) == 2 and name.endswith(".whl"):
            key = "-".join(parts[1].lower().split("-")[:2])
            check(info["sha256"] in wheels.pop(key, ()), f"unlocked or duplicate wheel {name}")
        elif parts[0] == "apk" and len(parts) == 3 and parts[1] in contract["apk"] and name.endswith(".apk"):
            continue  # Transitive packages from apk fetch --recursive.
        elif (len(parts) == 5 and parts[0] == "oci" and parts[1] in contract["bases"]
              and parts[2:4] == ["blobs", "sha256"] and info["sha256"] == parts[4]):
            continue
        else:
            raise ValueError(f"unexpected input {name}")
    check(not wheels, "missing locked wheel")
    check(re.fullmatch("sha256:" + HEX, (bundle / "buildkit.id").read_text().strip()), "invalid builder ID")
    registry_path(bundle)
    for profile, targets in TARGETS.items():
        rows = (bundle / f"reference-{profile}.txt").read_text().splitlines()
        for row, target in zip(rows, targets, strict=True):
            check(re.fullmatch(HEX + " [1-9][0-9]* " + re.escape(target), row), "invalid reference hashes")
    seen = set()
    with tarfile.open(bundle / "vendor.tar.gz", "r:gz") as archive:
        for entry in archive:
            path = PurePosixPath(entry.name)
            check(path.parts[:1] == ("vendor",) and ".." not in path.parts and path not in seen
                  and (entry.isfile() or entry.isdir()), "invalid vendor member")
            seen.add(path)
    check(seen, "empty vendor archive")


def registry_path(bundle):
    path = (bundle / "registry-src-path.txt").read_text().strip()
    check(re.fullmatch(r"/usr/local/cargo/registry/src/index\.crates\.io-[a-f0-9]+", path),
          "unexpected Cargo registry path")
    return path


def manifest(contract, files):
    metadata = (json.dumps({"contract": contract, "files": files}, sort_keys=True, indent=2) + "\n").encode()
    sums = {name: item["sha256"] for name, item in files.items()}
    sums["inventory.json"] = hashlib.sha256(metadata).hexdigest()
    checksums = "".join(f"{value}  {name}\n" for name, value in sorted(sums.items())).encode()
    return metadata, checksums


def seal(bundle, contract):
    files = inventory(bundle)
    check_contents(bundle, contract, files)
    metadata, checksums = manifest(contract, files)
    for name, data in [("inventory.json", metadata), ("SHA256SUMS", checksums)]:
        with (bundle / name).open("xb") as stream:
            stream.write(data)
    return hashlib.sha256(checksums).hexdigest()


def verify(bundle, contract, anchor):
    # Never use paths supplied by an untrusted checksum file. Regenerate
    # canonical bytes from the local source and the actual directory tree.
    check(anchor and re.fullmatch(HEX, anchor), "external SHA256SUMS digest required")
    files = inventory(bundle)
    metadata, checksums = manifest(contract, files)
    check(hashlib.sha256(checksums).hexdigest() == anchor, "retained input or source contract changed")
    for name, expected in [("SHA256SUMS", checksums), ("inventory.json", metadata)]:
        path = bundle / name
        check(path.is_file() and path.read_bytes() == expected, f"invalid {name}")
    check_contents(bundle, contract, files)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["capture-plan", "seal", "verify", "recipes", "targets"])
    parser.add_argument("root", type=Path)
    parser.add_argument("revision")
    parser.add_argument("buildkit")
    parser.add_argument("bundle", type=Path)
    parser.add_argument("extra", nargs="?")
    args = parser.parse_args()
    contract = plan(args.root, args.revision, args.buildkit)
    if args.action == "capture-plan":
        for alias, ref in contract["bases"].items():
            print("base", alias, ref)
        for group, pins in contract["apk"].items():
            base = "alpinebase" if group.startswith("rust-") else "pythonbase"
            print("apk", group, contract["bases"][base], *pins)
    elif args.action == "verify":
        verify(args.bundle, contract, args.extra)
    elif args.action == "seal":
        print(seal(args.bundle, contract))
    elif args.action == "targets":
        print(*TARGETS[args.extra], sep="\n")
    else:
        registry = registry_path(args.bundle)
        dest = Path(args.extra)
        for profile in PROFILES:
            source = recipe(args.root, profile, contract).replace("REGISTRY_PATH", registry.split("/")[-1])
            (dest / f"Dockerfile.{profile}").write_text(source)
        (dest / "cargo-config.toml").write_text(
            '[source.crates-io]\nreplace-with = "vendored-sources"\n'
            f'[source.vendored-sources]\ndirectory = "{registry}"\n')


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, tarfile.TarError) as error:
        raise SystemExit(f"retained inputs: {error}") from error
