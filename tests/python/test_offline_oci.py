"""Protect the comparison receipts for disconnected builds."""
import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from tests.python.test_retained_inputs import ROOT, fake_layout, write_json

spec = importlib.util.spec_from_file_location("offline_oci", ROOT / "scripts/rust-offline-oci.py")
oci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oci)


def layer(entries):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for name, value in entries:
            member = tarfile.TarInfo(name)
            if isinstance(value, bytes):
                member.size = len(value)
                archive.addfile(member, io.BytesIO(value))
            else:
                member.type, member.linkname = value
                archive.addfile(member)
    return stream.getvalue()


class OfflineImageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.layout = self.root / "layout"
        self.output = self.root / "output"
        self.target = "app/bin/program"

    def image(self, *layers):
        return fake_layout(self.layout, [layer([(self.target, b"old")]), *layers])

    def bundle(self):
        name = self.root / "image.tar"
        with tarfile.open(name, "w") as archive:
            for item in self.layout.iterdir():
                archive.add(item, arcname=item.name)
        return name

    def reject(self, path, *targets):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                oci.main(["oci", "extract", str(path), str(self.output), *targets])
        self.assertEqual(stdout.getvalue(), "")
        self.assertFalse(any(self.output.glob("*")))

    def test_validate_entire_image_before_comparing_either_export_format(self):
        manifest, config, layers = self.image(layer([(self.target, b"new")]))
        for desc in (manifest, config, *layers):
            path = self.layout / "blobs/sha256" / desc["digest"].split(":")[1]
            original = path.read_bytes()
            # Preserve file size and parseability. A covered lower layer
            # still needs to match its digest even when all targets moved.
            if desc in layers:
                data = original[:4] + bytes([original[4] ^ 1]) + original[5:]
            else:
                data = original.replace(b" ", b"\t", 1)
                self.assertEqual(json.loads(data), json.loads(original))
            self.assertNotEqual(data, original)
            path.write_bytes(data)
            for image in (self.layout, self.bundle()):
                with self.subTest(digest=desc["digest"], image=image.name):
                    self.reject(image, self.target)
            path.write_bytes(original)

    def test_ambiguous_platform_or_malformed_descriptor_is_not_a_receipt(self):
        desc, _, _ = self.image()
        for descriptors in ([desc, desc], [None], [{**desc, "size": desc["size"] + 1}],
                            [{"digest": desc["digest"]}], [{**desc, "digest": "sha256:abc"}]):
            write_json(self.layout / "index.json", {"schemaVersion": 2, "manifests": descriptors})
            with self.subTest(descriptors=descriptors):
                self.reject(self.bundle(), self.target)

    def test_missing_linked_and_invalid_metadata_are_controlled_failures(self):
        self.image()
        index = self.layout / "index.json"
        original = index.read_bytes()
        for value in (b"[]", b"null", b"{"):
            index.write_bytes(value)
            with self.subTest(value=value):
                self.reject(self.layout, self.target)
        index.unlink()
        self.reject(self.layout, self.target)
        self.reject(self.bundle(), self.target)
        elsewhere = self.root / "other.json"
        elsewhere.write_bytes(original)
        index.symlink_to(elsewhere)
        self.reject(self.layout, self.target)
        self.reject(self.bundle(), self.target)

    def test_destination_checks_precede_all_writes(self):
        self.image(layer([("app/other", b"other")]))
        self.reject(self.layout, self.target, "app/program")
        self.reject(self.layout, "../program")
        self.output.mkdir()
        original = self.root / "original"
        original.write_bytes(b"untouched")
        (self.output / "other").symlink_to(original)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                oci.main(["oci", "extract", str(self.layout), str(self.output), self.target, "app/other"])
        self.assertEqual(stdout.getvalue(), "")
        self.assertFalse((self.output / "program").exists())
        self.assertEqual(original.read_bytes(), b"untouched")

    def test_distinct_layers_contribute_files_in_requested_order(self):
        self.image(layer([("app/other", b"new")]))
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            oci.main(["oci", "extract", str(self.bundle()), str(self.output), self.target, "app/other"])
        self.assertEqual(stdout.getvalue().splitlines(), [
            f"{hashlib.sha256(b'old').hexdigest()} 3 {self.target}",
            f"{hashlib.sha256(b'new').hexdigest()} 3 app/other",
        ])

    def test_deleted_or_replaced_ancestor_hides_lower_layer_contents(self):
        for marker in (".wh.app", "app/.wh.bin", "app/bin/.wh.program",
                       ".wh..wh..opq", "app/.wh..wh..opq", "app/bin/.wh..wh..opq", "app/bin"):
            with self.subTest(marker=marker):
                self.layout = self.root / ("case-" + marker.replace("/", "-"))
                self.image(layer([(marker, b"")]))
                self.reject(self.bundle(), self.target)

    def test_missing_second_target_produces_no_partial_receipt(self):
        self.image()
        self.reject(self.bundle(), self.target, "app/bin/missing")

    def test_unresolved_links_and_ambiguous_target_fail_closed(self):
        for i, entries in enumerate((
            [(self.target, (tarfile.SYMTYPE, "elsewhere"))],
            [(self.target, (tarfile.LNKTYPE, "previous/file"))],
            [(self.target, b"a"), ("./" + self.target, b"b")],
        )):
            with self.subTest(i=i):
                self.layout = self.root / str(i)
                self.image(layer(entries))
                self.reject(self.bundle(), self.target)

    def test_same_layer_replacement_wins_and_receipts_follow_requested_order(self):
        target = self.target
        self.image(layer([("app/.wh.bin", b""), ("app/bin/.wh..wh..opq", b""),
                          ("./" + target, b"new"), ("app/alias", (tarfile.LNKTYPE, target))]))
        digest = hashlib.sha256(b"new").hexdigest()
        for path in (self.layout, self.bundle()):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                oci.main(["oci", "extract", str(path), str(self.output), "app/alias", target])
            self.assertEqual(stdout.getvalue(), f"{digest} 3 app/alias\n{digest} 3 {target}\n")
            self.assertEqual((self.output / "program").read_bytes(), b"new")
            self.assertEqual((self.output / "alias").read_bytes(), b"new")

    def test_verify_directory_layout_and_reject_corruption(self):
        _, _, layers = self.image()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(oci.main(["oci", "check", str(self.layout)]), 0)
        digest = layers[0]["digest"].split(":")[1]
        (self.layout / "blobs/sha256" / digest).write_bytes(b"corrupt")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            oci.main(["oci", "check", str(self.layout)])
