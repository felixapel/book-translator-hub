#!/usr/bin/env python3
"""Stdlib-only OCI helpers for offline rebuilds and cold-build qualification.

Subcommands:
  check LAYOUT_DIR...         verify index/manifest/config/layer digests
  extract IMAGE OUTDIR PATH.. extract image files (e.g. app/bth-candidate)
                              from an OCI layout dir or an OCI tar
  inspect-cold IMAGE META     verify and report a Rust BuildKit export
  diffstat FILE_A FILE_B      byte counts/sizes for two files
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile


def fail(msg):
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(1)


def relative_name(name):
    # Tar writers may prefix './'. Stripping dots indiscriminately would
    # rename a root-level OCI whiteout and resurrect its deleted directory.
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts:
        fail(f"invalid archive path: {name!r}")
    return str(path)


def members_by_name(archive):
    result = {}
    for member in archive:
        name = relative_name(member.name)
        if name in result and not (member.isdir() and result[name].isdir()):
            fail(f"ambiguous archive entry: {name}")
        result[name] = member
    return result


@contextmanager
def image_reader(image):
    """Provide identical checked file access for OCI directories and exports."""
    root = Path(image)
    if root.is_dir():
        def read(name):
            path = root / name
            if path.resolve() != root.resolve() / name or not path.is_file():
                fail(f"missing or linked OCI file: {name}")
            return path.open("rb")
        yield read
    else:
        with tarfile.open(image, "r:*") as archive:
            members = members_by_name(archive)

            def read(name):
                member = members.get(name)
                if member is None or not member.isfile():
                    fail(f"missing or linked OCI entry: {name}")
                return archive.extractfile(member)
            yield read


def sha256_stream(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def checked_blob(read, descriptor, kind):
    if not isinstance(descriptor, dict):
        fail(f"invalid {kind} descriptor")
    digest = descriptor.get("digest")
    size = descriptor.get("size")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        fail(f"unsupported {kind} digest")
    if type(size) is not int or size < 0:
        fail(f"invalid {kind} size")
    expected = digest[7:]
    with read("blobs/sha256/" + expected) as stream:
        if stream.seek(0, os.SEEK_END) != size:
            fail(f"{kind} size mismatch: {digest}")
        stream.seek(0)
        if sha256_stream(stream) != expected:
            fail(f"{kind} digest mismatch: {digest}")
        stream.seek(0)
        yield stream


def layer_file(members, target):
    """Resolve a file only when this layer establishes its contents."""
    parts = target.split("/")
    for i in range(1, len(parts)):
        parent = members.get("/".join(parts[:i]))
        if parent is not None and not parent.isdir():
            fail(f"non-directory ancestor of {target}")
    member = members.get(target)
    if member is None:
        # Whiteouts only hide LOWER layers. An upper replacement in the same
        # changeset as a whiteout or opaque directory is still visible.
        for i, part in enumerate(parts):
            for marker in (".wh." + part, ".wh..wh..opq"):
                if "/".join([*parts[:i], marker]) in members:
                    fail(f"{target} removed by layer whiteout")
        return None

    # A same-layer hardlink shares its target's bytes. Refuse unresolved
    # links and symlinks instead of looking up stale bytes in an older layer.
    seen = set()
    while member.islnk():
        name = relative_name(member.linkname)
        if name in seen or name not in members:
            fail(f"unresolved hardlink for {target}")
        seen.add(name)
        member = members[name]
    if not member.isfile():
        fail(f"{target} is not a regular file")
    return member


def json_object(data):
    if not isinstance(data, dict):
        fail("expected an OCI JSON object")
    return data


def load_manifest(read, expected_digest):
    with read("index.json") as stream:
        raw = stream.read()
    index = json_object(json.loads(raw))
    refs = index.get("manifests")
    if index.get("schemaVersion") != 2 or not isinstance(refs, list):
        fail("invalid OCI index")

    # The cold exporter may wrap the recorded BuildKit root in a layout
    # descriptor. Offline comparison deliberately requires one direct image.
    if expected_digest and "sha256:" + hashlib.sha256(raw).hexdigest() == expected_digest:
        root = index
    else:
        if len(refs) != 1:
            fail("expected one OCI image manifest")
        ref = json_object(refs[0])
        if expected_digest and ref.get("digest") != expected_digest:
            fail("BuildKit image digest mismatch")
        with checked_blob(read, ref, "manifest") as stream:
            root = json_object(json.load(stream))
        if not expected_digest or "manifests" not in root:
            return ref["digest"], root

    refs = root.get("manifests")
    if root.get("schemaVersion") != 2 or not isinstance(refs, list) or not refs:
        fail("invalid BuildKit index")
    # Default BuildKit provenance may add an attestation next to the image.
    # This gate checks its association and blob, not the attestation claims.
    images, proofs = [], []
    for ref in refs:
        annotations = json_object(json_object(ref).get("annotations", {}))
        if annotations.get("vnd.docker.reference.type") == "attestation-manifest":
            proofs.append(ref)
        else:
            images.append(ref)
    if len(images) != 1:
        fail("expected one BuildKit runtime image")
    image = images[0]
    for proof in proofs:
        if proof["annotations"].get("vnd.docker.reference.digest") != image.get("digest"):
            fail("attestation refers to another image")
        with checked_blob(read, proof, "attestation"):
            pass
    with checked_blob(read, image, "manifest") as stream:
        return image["digest"], json_object(json.load(stream))


def read_image(image, targets=(), *, expected_digest=None):
    found, python_paths = {}, []
    with image_reader(image) as read:
        with read("oci-layout") as stream:
            if json_object(json.load(stream)).get("imageLayoutVersion") != "1.0.0":
                fail(f"unsupported layout in {image}")
        digest, manifest = load_manifest(read, expected_digest)
        layers = manifest.get("layers")
        if manifest.get("schemaVersion") != 2 or not isinstance(layers, list) or not layers:
            fail("invalid OCI image manifest")
        with checked_blob(read, manifest.get("config"), "config") as stream:
            config = json_object(json.load(stream))
        if (config.get("os"), config.get("architecture")) != ("linux", "amd64"):
            fail(f"expected linux/amd64 image: {image}")

        # Read each layer once for all outstanding targets. Even shadowed
        # layers must pass descriptor verification before we emit a receipt.
        for descriptor in reversed(layers):
            with checked_blob(read, descriptor, "layer") as stream:
                if len(found) == len(targets) and not expected_digest:
                    continue
                with tarfile.open(fileobj=stream, mode="r:*") as archive:
                    members = members_by_name(archive)
                    if expected_digest:
                        python_paths.extend(name for name in members
                                            if "python" in name.lower() or name.lower().endswith((".py", ".pyc")))
                    for target in targets:
                        if target not in found:
                            member = layer_file(members, target)
                            if member is not None:
                                found[target] = (archive.extractfile(member).read(), member.mode & 0o7777)
        missing = [target for target in targets if target not in found]
        if missing:
            fail(f"missing image files: {', '.join(missing)}")
        if not targets:
            print(f"OK {image} manifest={digest} "
                  f"config={manifest['config']['digest']} layers={len(layers)}")
    return found, config, layers, python_paths


def cmd_extract(image, outdir, targets):
    names = [relative_name(name.lstrip("/")) for name in targets]
    if "." in names or len(set(map(os.path.basename, names))) != len(names):
        fail("invalid or duplicate output names")
    files, _, _, _ = read_image(image, names)
    os.makedirs(outdir, exist_ok=True)
    destinations = {name: Path(outdir) / os.path.basename(name) for name in names}
    for dest in destinations.values():
        if dest.is_symlink() or (dest.exists() and (not dest.is_file() or dest.stat().st_nlink != 1)):
            fail(f"linked or non-regular output file: {dest}")
    for name, dest in destinations.items():
        dest.write_bytes(files[name][0])
        dest.chmod(0o755)
    for name in names:
        data, _ = files[name]
        print(f"{hashlib.sha256(data).hexdigest()} {len(data)} {name}")


def cmd_inspect_cold(image, metadata):
    with open(metadata, "rb") as stream:
        meta = json_object(json.load(stream))
    descriptor = json_object(meta.get("containerimage.descriptor", {}))
    digest = meta.get("containerimage.digest") or descriptor.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        fail("missing or invalid BuildKit image digest")
    if descriptor.get("digest", digest) != digest:
        fail("inconsistent BuildKit image digests")

    targets = ["app/" + name for name in ("bth-candidate", "bth-hub", "bt-admin", "bth-proxy-config")]
    files, config, layers, paths = read_image(image, targets, expected_digest=digest)
    runtime = json_object(config.get("config"))
    labels = json_object(runtime.get("Labels"))
    with open(image, "rb") as stream:
        rows = [("sha256", sha256_stream(stream)), ("image_digest", digest)]
    rows.extend([
        ("user", runtime.get("User")), ("revision", labels.get("org.opencontainers.image.revision")),
        ("engine", labels.get("io.book-translator.engine")), ("admin_abi", labels.get("io.book-translator.admin-abi")),
        ("compressed_layers_bytes", str(sum(layer["size"] for layer in layers))),
    ])
    for name in targets:
        data, mode = files[name]
        if not data or not mode & 0o100:
            fail(f"empty or non-executable binary in image: {name}")
        rows.append(("binary", f"{name} {len(data)} {mode:04o} {hashlib.sha256(data).hexdigest()}"))
    rows.append(("python_path_count", str(len(paths))))
    rows.extend(("python_path", name) for name in paths)
    # The shell consumes one key=value per line. Reject broken fields before
    # emitting any of the evidence for this image.
    for key, value in rows:
        if not isinstance(value, str) or not value.isprintable():
            fail(f"invalid cold-build field: {key}")
    for key, value in rows:
        print(f"{key}={value}")


def cmd_diffstat(a_path, b_path):
    with open(a_path, "rb") as f:
        a = f.read()
    with open(b_path, "rb") as f:
        b = f.read()
    diff = 0
    first = -1
    for i in range(min(len(a), len(b))):
        if a[i] != b[i]:
            diff += 1
            if first < 0:
                first = i
    print(f"size_a={len(a)} size_b={len(b)} diff_bytes={diff} "
          f"first_diff={first if first >= 0 else 'none'}")


def main(argv):
    try:
        return run(argv)
    except (OSError, ValueError, tarfile.TarError, EOFError) as error:
        fail(error)


def run(argv):
    if len(argv) < 2:
        fail(__doc__.strip())
    cmd = argv[1]
    if cmd == "check":
        if len(argv) < 3:
            fail("check needs at least one layout directory")
        for layout in argv[2:]:
            read_image(layout)
    elif cmd == "extract":
        if len(argv) < 5:
            fail("extract needs IMAGE OUTDIR PATH...")
        cmd_extract(argv[2], argv[3], argv[4:])
    elif cmd == "inspect-cold":
        if len(argv) != 4:
            fail("inspect-cold needs IMAGE META")
        cmd_inspect_cold(argv[2], argv[3])
    elif cmd == "diffstat":
        if len(argv) != 4:
            fail("diffstat needs exactly two files")
        cmd_diffstat(argv[2], argv[3])
    else:
        fail(f"unknown subcommand: {cmd}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
