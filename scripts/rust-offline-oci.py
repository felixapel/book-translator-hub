#!/usr/bin/env python3
"""Stdlib-only OCI helpers for scripts/rust-offline-rebuild.sh.

Subcommands:
  check LAYOUT_DIR...         verify index/manifest/config/layer digests
  extract IMAGE OUTDIR PATH.. extract image files (e.g. app/bth-candidate)
                              from an OCI layout dir or an OCI tar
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
    expected = digest.removeprefix("sha256:")
    with read("blobs/sha256/" + expected) as stream:
        if stream.seek(0, os.SEEK_END) != size:
            fail(f"{kind} size mismatch: {digest}")
        stream.seek(0)
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            fail(f"{kind} digest mismatch: {digest}")
        stream.seek(0)
        yield stream


def layer_file(archive, members, target):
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
    return archive.extractfile(member).read()


def read_object(stream):
    data = json.load(stream)
    if not isinstance(data, dict):
        fail("expected an OCI JSON object")
    return data


def read_image(image, targets=()):
    found = {}
    with image_reader(image) as read:
        with read("oci-layout") as stream:
            if read_object(stream).get("imageLayoutVersion") != "1.0.0":
                fail(f"unsupported layout in {image}")
        with read("index.json") as stream:
            index = read_object(stream)
        descriptors = index.get("manifests")
        if index.get("schemaVersion") != 2 or not isinstance(descriptors, list) or len(descriptors) != 1:
            fail("expected one OCI image manifest")
        with checked_blob(read, descriptors[0], "manifest") as stream:
            manifest = read_object(stream)
        layers = manifest.get("layers")
        if manifest.get("schemaVersion") != 2 or not isinstance(layers, list) or not layers:
            fail("invalid OCI image manifest")
        with checked_blob(read, manifest.get("config"), "config") as stream:
            config = read_object(stream)
        if (config.get("os"), config.get("architecture")) != ("linux", "amd64"):
            fail(f"expected linux/amd64 image: {image}")

        # Read each layer once for all outstanding targets. Even shadowed
        # layers must pass descriptor verification before we emit a receipt.
        for descriptor in reversed(layers):
            with checked_blob(read, descriptor, "layer") as stream:
                if len(found) == len(targets):
                    continue
                with tarfile.open(fileobj=stream, mode="r:*") as archive:
                    members = members_by_name(archive)
                    for target in targets:
                        if target not in found:
                            data = layer_file(archive, members, target)
                            if data is not None:
                                found[target] = data
        missing = [target for target in targets if target not in found]
        if missing:
            fail(f"missing image files: {', '.join(missing)}")
        if not targets:
            print(f"OK {image} manifest={descriptors[0]['digest']} "
                  f"config={manifest['config']['digest']} layers={len(layers)}")
    return found


def cmd_extract(image, outdir, targets):
    names = [relative_name(name.lstrip("/")) for name in targets]
    if "." in names or len(set(map(os.path.basename, names))) != len(names):
        fail("invalid or duplicate output names")
    files = read_image(image, names)
    os.makedirs(outdir, exist_ok=True)
    destinations = {name: Path(outdir) / os.path.basename(name) for name in names}
    for dest in destinations.values():
        if dest.is_symlink() or (dest.exists() and (not dest.is_file() or dest.stat().st_nlink != 1)):
            fail(f"linked or non-regular output file: {dest}")
    for name, dest in destinations.items():
        dest.write_bytes(files[name])
        dest.chmod(0o755)
    for name in names:
        data = files[name]
        print(f"{hashlib.sha256(data).hexdigest()} {len(data)} {name}")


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
    elif cmd == "diffstat":
        if len(argv) != 4:
            fail("diffstat needs exactly two files")
        cmd_diffstat(argv[2], argv[3])
    else:
        fail(f"unknown subcommand: {cmd}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
