"""Cold build contracts using synthetic OCI content and no Docker daemon."""
import hashlib
import io
import json
import os
import sys
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest

from scripts import retained_inputs as ri

ROOT = Path(__file__).resolve().parents[2]
BUILDKIT = "moby/buildkit@sha256:" + "1" * 64
REV = "2" * 40


def write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def fake_layout(path):
    def blob(data):
        content = json.dumps(data).encode()
        digest = hashlib.sha256(content).hexdigest()
        (path / "blobs/sha256" / digest).write_bytes(content)
        return {"digest": f"sha256:{digest}", "size": len(content)}

    (path / "blobs/sha256").mkdir(parents=True)
    write_json(path / "oci-layout", {"imageLayoutVersion": "1.0.0"})
    config = blob({"os": "linux", "architecture": "amd64"})
    manifest = blob({"config": config, "layers": [blob("example layer")]})
    write_json(path / "index.json", {"manifests": [manifest]})


def vendor(path, name="vendor/example/src/lib.rs", kind=tarfile.REGTYPE):
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo(name)
        info.type = kind
        info.size = 0
        archive.addfile(info, io.BytesIO())


class Retention(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "source"
        self.bundle = bundle = Path(tmp.name) / "inputs"
        for name in ri.INPUTS:
            dest = self.root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, dest)
        self.lock = self.root / "requirements/requirements.txt"
        self.lock.write_text("demo==1.0 --hash=sha256:" + hashlib.sha256(b"wheel").hexdigest() + "\n")
        contract = self.plan()
        for name in contract["bases"]:
            fake_layout(bundle / "oci" / name)
        for group, pins in contract["apk"].items():
            directory = bundle / "apk" / group
            directory.mkdir(parents=True)
            for pin in pins:
                (directory / (pin.replace("=", "-") + ".apk")).write_bytes(b"signed")
        (bundle / "wheels").mkdir()
        self.wheel = bundle / "wheels/demo-1.0-py3-none-any.whl"
        self.wheel.write_bytes(b"wheel")
        (bundle / "buildkit.tar").write_bytes(b"saved buildkit")
        (bundle / "buildkit.id").write_text("sha256:" + "3" * 64 + "\n")
        (bundle / "registry-src-path.txt").write_text("/usr/local/cargo/registry/src/index.crates.io-abcdef0123456789\n")
        vendor(bundle / "vendor.tar.gz")
        for profile, targets in ri.TARGETS.items():
            (bundle / f"reference-{profile}.txt").write_text(
                "".join("0" * 64 + f" 11 {target}\n" for target in targets))

    def plan(self):
        return ri.plan(self.root, REV, BUILDKIT)

    def test_inventory_and_replay_are_bound_to_actual_inputs(self):
        anchor = ri.seal(self.bundle, self.plan())
        self.assertEqual(len(anchor), 64)
        ri.verify(self.bundle, self.plan(), anchor)
        inventory = json.loads((self.bundle / "inventory.json").read_text())
        self.assertEqual(inventory["contract"]["platform"], "linux/amd64")
        self.assertEqual(inventory["files"][self.wheel.relative_to(self.bundle).as_posix()]["bytes"], 5)
        for name in ri.INPUTS:
            with self.subTest(name=name):
                path = self.root / name
                original = path.read_bytes()
                path.write_bytes(original + b"\n")
                with self.assertRaises(ValueError):
                    ri.verify(self.bundle, self.plan(), anchor)
                path.write_bytes(original)
        for key in ["revision", "buildkit", "platform"]:
            with self.assertRaises(ValueError):
                ri.verify(self.bundle, {**self.plan(), key: "changed"}, anchor)

    def test_anchor_required_before_replay_even_after_rehash(self):
        anchor = ri.seal(self.bundle, self.plan())
        for wrong in ("", "b" * 64, None):
            with self.assertRaises(ValueError):
                ri.verify(self.bundle, self.plan(), wrong)
        original = (self.bundle / "SHA256SUMS").read_bytes()
        duplicate = original + original.splitlines(keepends=True)[0]
        (self.bundle / "SHA256SUMS").write_bytes(duplicate)
        for digest in (anchor, hashlib.sha256(duplicate).hexdigest()):
            with self.assertRaises(ValueError):
                ri.verify(self.bundle, self.plan(), digest)

    def test_forbid_missing_extra_corrupt_and_linked_files(self):
        anchor = ri.seal(self.bundle, self.plan())
        for name in ("extra.apk", "apk/python-0/extra.apk", "wheels/other.whl"):
            extra = self.bundle / name
            extra.write_bytes(b"other")
            with self.assertRaises(ValueError):
                ri.verify(self.bundle, self.plan(), anchor)
            extra.unlink()
        for path in (self.wheel, self.bundle / "SHA256SUMS", self.bundle / "inventory.json",
                     self.bundle / "oci/pythonbase/index.json", self.bundle / "vendor.tar.gz"):
            original = path.read_bytes()
            path.unlink()
            with self.assertRaises(ValueError):
                ri.verify(self.bundle, self.plan(), anchor)
            path.symlink_to(self.lock)
            with self.assertRaises(ValueError):
                ri.verify(self.bundle, self.plan(), anchor)
            path.unlink()
            path.write_bytes(original + b"x")
            with self.assertRaises(ValueError):
                ri.verify(self.bundle, self.plan(), anchor)
            path.write_bytes(original)
        ri.verify(self.bundle, self.plan(), anchor)

    def test_reject_incomplete_or_untrusted_capture(self):
        for path in [self.wheel, next(self.bundle.glob("apk/rust-0/nginx-*.apk")),
                     self.bundle / "buildkit.id", self.bundle / "reference-operator.txt",
                     self.bundle / "oci/rustbuilder/index.json"]:
            original = path.read_bytes()
            path.unlink()
            with self.assertRaises(ValueError):
                ri.seal(self.bundle, self.plan())
            path.write_bytes(original)
        self.wheel.write_bytes(b"wrong")
        with self.assertRaisesRegex(ValueError, "wheel"):
            ri.seal(self.bundle, self.plan())

    def test_reject_unapproved_base_and_path_types(self):
        for invalid in ("moby/buildkit:latest", "moby/buildkit@sha256:abc", "untrusted,option@sha256:" + "0" * 64):
            with self.assertRaises(ValueError):
                ri.plan(self.root, REV, invalid)
        for name, kind in [("../outside", tarfile.REGTYPE), ("/vendor/foo", tarfile.REGTYPE),
                           ("vendor/out", tarfile.SYMTYPE), ("vendor/ld", tarfile.LNKTYPE)]:
            vendor(self.bundle / "vendor.tar.gz", name, kind)
            with self.assertRaises(ValueError):
                ri.seal(self.bundle, self.plan())

    def test_offline_recipes_derive_from_pinned_release_sources(self):
        plan = self.plan()
        self.assertEqual(len(plan["bases"]), 3)
        self.assertEqual(len(plan["apk"]), 5)
        for profile, filename in ri.PROFILES.items():
            dockerfile = ri.recipe(self.root, profile, plan)
            original = (self.root / filename).read_text()
            self.assertEqual(dockerfile.count("--no-network"), original.count("RUN apk add"))
            self.assertNotIn("--allow-untrusted", dockerfile)
            self.assertNotIn("cargo fetch", dockerfile)
            self.assertNotIn("@sha256:", dockerfile)
            self.assertIn(original.splitlines()[-1], dockerfile)
            for group, pins in plan["apk"].items():
                if group.startswith(profile + "-"):
                    self.assertIn("apk/" + group, dockerfile)
                    for pin in pins:
                        self.assertIn(pin, dockerfile)
        self.assertIn("cargo build --release --frozen --offline", ri.recipe(self.root, "rust", plan))
        python = ri.recipe(self.root, "python", plan)
        for flag in ["--no-index", "--find-links=", "--require-hashes", "--only-binary=:all:"]:
            self.assertIn(flag, python)
        path = self.root / "Dockerfile"
        path.write_text(path.read_text().replace("nginx=1.30.9-r0", "nginx"))
        with self.assertRaises(ValueError):
            self.plan()

    def test_cli_fails_closed_before_docker(self):
        for mode in ("", "verify", "rebuild-offline", "invalid-mode"):
            result = subprocess.run(["bash", "scripts/rust-offline-rebuild.sh", mode], cwd=ROOT,
                                    env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertRegex(result.stderr, "usage|BTH_")
            self.assertNotIn("docker", result.stderr)


    def test_strict_replay_uses_only_six_disconnected_cold_builds(self):
        # A synthetic Docker CLI records invocations and returns a small OCI
        # fixture. No daemon, package registry or book is involved.
        scripts = self.root / "scripts"
        scripts.mkdir()
        for name in ("rust-offline-rebuild.sh", "rust-offline-oci.py", "retained_inputs.py"):
            shutil.copyfile(ROOT / "scripts" / name, scripts / name)
        for args in (["init", "-q"], ["add", "."], ["-c", "user.email=test@example.invalid",
                     "-c", "user.name=Test", "-c", "commit.gpgsign=false", "commit", "-qm", "test"]):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)
        rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.root, text=True).strip()
        tmp = self.root.parent
        binary = tmp / "bin"
        binary.mkdir()
        (binary / "python3").symlink_to(sys.executable)
        # Keep all generated evidence and scratch data in this fixture.
        (binary / "mktemp").write_text('#!/bin/sh\nexec /usr/bin/mktemp -d "$TEMP_BASE/test.XXXXXXXX"\n')
        (binary / "mktemp").chmod(0o700)
        fake = binary / "docker"
        fake.write_text("""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import shutil
import sys

tmp = Path(os.environ["TEMP_BASE"])
args = sys.argv[1:]
with (tmp / "calls").open("a") as out:
    print(json.dumps(args), file=out)
if args[:2] == ["image", "inspect"]:
    print(args[-1])
elif args[0] == "ps":
    print("fake-builder")
elif args[0] == "inspect":
    if "image={{.Image}}" not in args[args.index("--format") + 1]:
        raise SystemExit(93)
    image = "4" if (tmp / "substitute").exists() else "3"
    print("network=none memory=8589934592 memory_swap=8589934592 cpuset=0-3 image=sha256:" + image * 64)
elif args[0] == "exec":
    print(128)
elif args[:2] == ["buildx", "build"]:
    if not (Path(args[-1]) / ".dockerignore").read_text().endswith("!retained/**\\n"):
        raise SystemExit(92)
    output = args[args.index("--output") + 1].split("dest=")[1]
    shutil.copyfile(tmp / "fixture.tar", output)
elif args[:2] not in [["buildx", "inspect"], ["buildx", "create"], ["buildx", "rm"]]:
    raise SystemExit(90)
""")
        fake.chmod(0o700)
        # Redirect only disposable scratch paths in the wrapper. The checked
        # helper scripts and the exact source archive still come from Git.
        wrapper = scripts / "rust-offline-rebuild.sh"
        wrapper.write_text(wrapper.read_text().replace("/var/tmp/bth-offline-work.", str(tmp / "test.")))
        payload = b"fixture"
        layer = io.BytesIO()
        with tarfile.open(fileobj=layer, mode="w") as archive:
            for profile, targets in ri.TARGETS.items():
                receipt = []
                for target in targets:
                    member = tarfile.TarInfo(target)
                    member.size = len(payload)
                    archive.addfile(member, io.BytesIO(payload))
                    receipt.append(f"{hashlib.sha256(payload).hexdigest()} {len(payload)} {target}\n")
                (self.bundle / f"reference-{profile}.txt").write_text("".join(receipt))
        with tarfile.open(tmp / "fixture.tar", "w") as image:
            for name, content in (
                ("index.json", json.dumps({"manifests": [{"digest": "sha256:abc"}]}).encode()),
                ("blobs/sha256/abc", json.dumps({"layers": [{"digest": "sha256:def"}]}).encode()),
                ("blobs/sha256/def", layer.getvalue()),
            ):
                member = tarfile.TarInfo(name)
                member.size = len(content)
                image.addfile(member, io.BytesIO(content))
        anchor = ri.seal(self.bundle, ri.plan(self.root, rev, BUILDKIT))
        env = dict(os.environ, PATH=f"{binary}:/usr/bin:/bin", TEMP_BASE=str(tmp),
                   BTH_RETAINED_DIR=str(self.bundle), BTH_BUILDKIT_IMAGE=BUILDKIT,
                   BTH_RETAINED_SHA256SUMS_SHA256=anchor)

        def run(mode):
            return subprocess.run(["bash", str(wrapper), mode], env=env, cwd=self.root,
                                  text=True, capture_output=True, check=False)

        checked = run("verify")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertFalse((tmp / "calls").exists())
        result = run("rebuild-offline")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        calls = [json.loads(row) for row in (tmp / "calls").read_text().splitlines()]
        created = [c for c in calls if c[:2] == ["buildx", "create"]]
        builds = [c for c in calls if c[:2] == ["buildx", "build"]]
        self.assertEqual(len(created), 6)
        self.assertEqual(len({c[c.index("--name") + 1] for c in created}), 6)
        self.assertEqual(len(builds), 6)
        for call in created:
            self.assertIn("image=sha256:" + "3" * 64 + ",network=none", call[call.index("--driver-opt") + 1])
        for call in builds:
            self.assertIn("--no-cache", call)
            self.assertIn("--network=none", call)
            self.assertIn("--build-context", call)
        ri.verify(self.bundle, ri.plan(self.root, rev, BUILDKIT), anchor)
        (tmp / "calls").unlink()
        (tmp / "substitute").touch()
        self.assertNotEqual(run("rebuild-offline").returncode, 0)
        self.assertNotIn('"buildx", "build"', (tmp / "calls").read_text())
        self.wheel.write_bytes(b"bad")
        (tmp / "calls").unlink()
        self.assertNotEqual(run("rebuild-offline").returncode, 0)
        self.assertFalse((tmp / "calls").exists())
