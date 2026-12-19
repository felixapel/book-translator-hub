import io
import re
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from scripts import check_apk_pins

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".gitea" / "workflows" / "apk-pins.yml"


def apkindex(*packages):
    text = "\n\n".join(f"C:Q1x=\nP:{name}\nV:{version}\nA:x86_64" for name, version in packages)
    data = (text + "\n\n").encode()
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        member = tarfile.TarInfo("APKINDEX")
        member.size = len(data)
        tar.addfile(member, io.BytesIO(data))
    return archive.getvalue()


class CheckApkPinsTests(unittest.TestCase):
    def run_check(self, dockerfile, indexes):
        urls = []

        def opener(url):
            urls.append(url)
            return indexes[url.split("/")[-3]]

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Dockerfile"
            path.write_text(dockerfile)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                status = check_apk_pins.main([str(path)], opener=opener)
        return status, out.getvalue(), err.getvalue(), urls

    def test_pins_found_in_either_repository_pass(self):
        status, out, err, urls = self.run_check(
            "RUN apk add --no-cache \\\n    busybox=1.37.0-r35 \\\n    docker-cli=29.9.3-r1\n",
            {"main": apkindex(("busybox", "1.37.0-r35")),
             "community": apkindex(("docker-cli", "29.9.3-r1"))},
        )
        self.assertEqual((status, err), (0, ""))
        self.assertIn("available", out)
        self.assertEqual(urls, [
            "https://dl-cdn.alpinelinux.org/alpine/v3.24/main/x86_64/APKINDEX.tar.gz",
            "https://dl-cdn.alpinelinux.org/alpine/v3.24/community/x86_64/APKINDEX.tar.gz",
        ])

    def test_withdrawn_pin_fails_and_names_the_available_version(self):
        status, _, err, _ = self.run_check(
            "RUN apk add --no-cache busybox=1.37.0-r34 tzdata=2026f-r0\n",
            {"main": apkindex(("busybox", "1.37.0-r35")), "community": apkindex()},
        )
        self.assertEqual(status, 1)
        self.assertIn("busybox=1.37.0-r34 is gone (available: 1.37.0-r35)", err)
        self.assertIn("tzdata=2026f-r0 is gone (available: not in the index)", err)

    def test_dockerfile_without_pins_fails(self):
        status, _, err, _ = self.run_check(
            "FROM alpine\nARG REVISION=1.0-r1\nRUN apk add --no-cache git\n",
            {"main": apkindex(), "community": apkindex()},
        )
        self.assertEqual(status, 1)
        self.assertIn("no apk pins", err)

    def test_branch_matches_the_alpine_base_images(self):
        base = re.search(r"(?m)^FROM alpine:(\d+\.\d+)\.", (ROOT / "Dockerfile.rust").read_text())
        self.assertEqual(check_apk_pins.BRANCH, f"v{base.group(1)}")

    def test_workflow_checks_every_dockerfile_with_apk_pins(self):
        workflow = WORKFLOW.read_text()
        for path in sorted(ROOT.glob("Dockerfile*")):
            if check_apk_pins.pins(path.read_text()):
                self.assertRegex(workflow, rf"check_apk_pins\.py [^\n]*(?<![\w.]){re.escape(path.name)}(?![\w.])")
        self.assertIn("scripts/repin-release-baseline.sh", workflow)
        self.assertRegex(workflow, r"(?m)^  schedule:\n    - cron: ")


if __name__ == "__main__":
    unittest.main()
