#!/usr/bin/env python3
"""Stdlib-only OCI helpers for scripts/rust-offline-rebuild.sh.

Subcommands:
  check LAYOUT_DIR...         verify index/manifest/config/layer digests
  extract IMAGE OUTDIR PATH.. extract image files (e.g. app/bth-candidate)
                              from an OCI layout dir or an OCI tar
  diffstat FILE_A FILE_B      byte counts/sizes for two files
"""
import hashlib
import io
import json
import os
import re
import sys
import tarfile


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def fail(msg):
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(1)


def check_layout(layout):
    if not os.path.isdir(layout):
        fail(f"not a directory: {layout}")
    meta_path = os.path.join(layout, "oci-layout")
    if not os.path.isfile(meta_path):
        fail(f"missing oci-layout file in {layout}")
    with open(meta_path, encoding="utf-8") as f:
        meta = json.load(f)
    if meta.get("imageLayoutVersion") != "1.0.0":
        fail(f"unexpected oci-layout version in {layout}: {meta!r}")
    with open(os.path.join(layout, "index.json"), encoding="utf-8") as f:
        index = json.load(f)
    manifests = index.get("manifests") or []
    if not manifests:
        fail(f"no manifests in index of {layout}")

    def blob_path(digest):
        algo, _, hexpart = digest.partition(":")
        if algo != "sha256" or not re.fullmatch(r"[a-f0-9]{64}", hexpart):
            fail(f"unsupported digest in {layout}: {digest}")
        return os.path.join(layout, "blobs", "sha256", hexpart)

    def verify(desc, what):
        digest = desc.get("digest", "")
        size = desc.get("size")
        path = blob_path(digest)
        if not os.path.isfile(path):
            fail(f"{what} blob missing in {layout}: {digest}")
        actual_size = os.path.getsize(path)
        if size is not None and actual_size != size:
            fail(f"{what} size mismatch in {layout}: {digest} "
                 f"index says {size}, file is {actual_size}")
        if sha256_file(path) != digest.split(":", 1)[1]:
            fail(f"{what} digest mismatch in {layout}: {digest}")
        return path

    for desc in manifests:
        mpath = verify(desc, "manifest")
        with open(mpath, encoding="utf-8") as f:
            manifest = json.load(f)
        cpath = verify(manifest["config"], "config")
        with open(cpath, encoding="utf-8") as f:
            config = json.load(f)
        if (config.get("os"), config.get("architecture")) != ("linux", "amd64"):
            fail(f"{layout} is {config.get('os')}/{config.get('architecture')}, "
                 "expected linux/amd64")
        for layer in manifest.get("layers", []):
            verify(layer, "layer")
        print(f"OK {layout} manifest={desc['digest']} "
              f"config={manifest['config']['digest']} "
              f"layers={len(manifest.get('layers', []))}")


def load_manifest_from_dir(layout):
    with open(os.path.join(layout, "index.json"), encoding="utf-8") as f:
        index = json.load(f)
    desc = index["manifests"][0]
    hexpart = desc["digest"].split(":", 1)[1]
    path = os.path.join(layout, "blobs", "sha256", hexpart)
    with open(path, encoding="utf-8") as f:
        return json.load(f), ("dir", layout)


def load_manifest_from_tar(path):
    with tarfile.open(path, "r:*") as tf:
        members = {}
        for m in tf.getmembers():
            members[m.name.lstrip("./")] = m
        if "index.json" not in members:
            fail(f"no index.json in OCI tar {path}")
        index = json.loads(tf.extractfile(members["index.json"]).read())
        desc = index["manifests"][0]
        hexpart = desc["digest"].split(":", 1)[1]
        mname = f"blobs/sha256/{hexpart}"
        if mname not in members:
            fail(f"manifest blob {mname} missing in OCI tar {path}")
        manifest = json.loads(tf.extractfile(members[mname]).read())
        return manifest, ("tar", path)


def layer_bytes(source, digest):
    hexpart = digest.split(":", 1)[1]
    kind, root = source
    if kind == "dir":
        with open(os.path.join(root, "blobs", "sha256", hexpart), "rb") as f:
            return f.read()
    with tarfile.open(root, "r:*") as tf:
        m = tf.getmember(f"blobs/sha256/{hexpart}")
        return tf.extractfile(m).read()


def member_bytes(tf, member):
    data_file = tf.extractfile(member)
    if data_file is not None:
        return data_file.read()
    if member.islnk() or member.issym():
        target = tf.getmember(member.linkname.lstrip("./"))
        return member_bytes(tf, target)
    return None


def extract_one(manifest, source, target, outdir):
    layers = manifest.get("layers", [])
    for layer in reversed(layers):
        raw = layer_bytes(source, layer["digest"])
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
            names = {}
            for m in tf.getmembers():
                names[m.name.lstrip("./")] = m
            tdir, _, tbase = target.rpartition("/")
            whiteout = f"{tdir}/.wh.{tbase}" if tdir else f".wh.{tbase}"
            if whiteout in names:
                fail(f"{target} is deleted by a whiteout in layer "
                     f"{layer['digest']}")
            if target not in names:
                continue
            data = member_bytes(tf, names[target])
            if data is None:
                fail(f"{target} in layer {layer['digest']} has no data")
            dest = os.path.join(outdir, os.path.basename(target))
            with open(dest, "wb") as f:
                f.write(data)
            os.chmod(dest, 0o755)
            print(f"{hashlib.sha256(data).hexdigest()} {len(data)} {target}")
            return
    fail(f"{target} not found in any layer")


def cmd_extract(image, outdir, targets):
    if os.path.isdir(image):
        manifest, source = load_manifest_from_dir(image)
    else:
        manifest, source = load_manifest_from_tar(image)
    os.makedirs(outdir, exist_ok=True)
    for t in targets:
        extract_one(manifest, source, t.lstrip("/"), outdir)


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
    if len(argv) < 2:
        fail(__doc__.strip())
    cmd = argv[1]
    if cmd == "check":
        if len(argv) < 3:
            fail("check needs at least one layout directory")
        for layout in argv[2:]:
            check_layout(layout)
    elif cmd == "extract":
        if len(argv) < 4:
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
