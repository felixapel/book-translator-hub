"""Synthetic regressions for the fixture-literal guard (tools.parity.fixture_literals)."""
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from tools.parity import fixture_literals as guard

DIGEST = hashlib.sha256(b"synthetic parity answer").hexdigest()
DIGEST_SHA = hashlib.sha256(DIGEST.encode()).hexdigest()
TRANSLATED = "Texto sintético de prueba."
TRANSLATED_SHA256 = hashlib.sha256(TRANSLATED.encode()).hexdigest()


def synthetic_fixture():
    return {
        "cases": [{
            "id": "c1",
            "json": {"text": "Hello there.", "source_lang": "English"},
            "response": {
                "status": 200,
                "headers": {"Content-Type": "application/json"},
                "body": {
                    "translated": TRANSLATED,
                    "digest": DIGEST,
                    "backend": "local",
                    "error": "internal_error",
                },
            },
        }],
        "vectors": [{"input": "https://EXAMPLE.test/x",
                     "canonical": "https://example.test:443/x"}],
    }


class FixtureLiteralsGuard(unittest.TestCase):
    def make_tree(self, rust_files, allowlist=None, fixture=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        fixtures = root / "fixtures"
        fixtures.mkdir()
        (fixtures / "reference-synthetic.json").write_text(
            json.dumps(fixture or synthetic_fixture(), ensure_ascii=False),
            encoding="utf-8")
        src = root / "src"
        src.mkdir()
        for relative, content in rust_files.items():
            path = src / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        allowlist_path = root / "allowlist.json"
        if allowlist is not None:
            allowlist_path.write_text(
                json.dumps({"entries": allowlist}, ensure_ascii=False),
                encoding="utf-8")
        return fixtures, src, allowlist_path

    def run_main(self, fixtures, src, allowlist_path):
        out = io.StringIO()
        with redirect_stdout(out):
            code = guard.main(["--fixtures", str(fixtures),
                               "--candidate-src", str(src),
                               "--allowlist", str(allowlist_path), "--json"])
        return code, json.loads(out.getvalue())

    def test_patterns_come_from_observations_not_inputs(self):
        fixtures, _src, _allow = self.make_tree({})
        patterns, _stats = guard.extract_patterns(fixtures)
        texts = {p.text for p in patterns}
        self.assertIn(DIGEST, texts)
        self.assertIn(TRANSLATED, texts)
        self.assertNotIn("Hello there.", texts)
        self.assertNotIn("https://EXAMPLE.test/x", texts)

    def test_review_gaps_are_caught(self):
        # Re-check findings: XML members, included data files, per-file
        # input shadowing and CRLF spellings must not slip through.
        xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<package version="2.0">'
               '<metadata><dc:title>Synthetic</dc:title></metadata></package>')
        multi = "first rendered line of config\nsecond rendered line of config"
        shadow = "synthetic canonical observation shadowed in another file only"
        fixture = synthetic_fixture()
        fixture["cases"][0]["response"]["body"]["member"] = xml
        fixture["cases"][0]["response"]["body"]["rendered"] = multi
        fixture["cases"][0]["response"]["body"]["canonical"] = shadow
        other = {"cases": [{"json": {"text": shadow}}]}
        crlf = multi.replace("\n", "\\r\\n")
        cases = {
            "xml-member": ({"prod.rs": f'pub const X: &str = r#"{xml}"#;\n'}, xml),
            "included-txt": ({"prod.rs": 'const D: &str = include_str!("sub/answers.txt");\n',
                              "sub/answers.txt": DIGEST + "\n"}, DIGEST),
            "crlf": ({"prod.rs": f'pub const C: &str = "{crlf}";\n'}, multi),
            "shadow-other-file": ({"prod.rs": f'pub const S: &str = "{shadow}";\n'}, shadow),
        }
        for name, (files, _expected) in cases.items():
            with self.subTest(case=name):
                fixtures, src, allowlist = self.make_tree(files, fixture=fixture)
                (fixtures / "reference-other.json").write_text(
                    json.dumps(other), encoding="utf-8")
                report = guard.run_check(fixtures, src, allowlist)
                self.assertGreaterEqual(len(report["violations"]), 1, report)

    def test_cross_check_gaps_are_caught(self):
        # GLM cross-check: unspaced CJK translations, JSON keys in data
        # files, and an external `tests.rs` test module stays excluded.
        cjk = "漢字の翻訳テストの文章です"
        fixture = synthetic_fixture()
        fixture["cases"][0]["response"]["body"]["translations"] = [cjk]
        cases = {
            "cjk-translation": ({"prod.rs": f'pub const T: &str = "{cjk}";\n'}, 1),
            "json-key": ({"data/table.json": json.dumps({DIGEST: 1})}, 1),
            "tests-rs-module": ({"tests.rs": f'const D: &str = "{DIGEST}";\n'}, 0),
        }
        for name, (files, expected) in cases.items():
            with self.subTest(case=name):
                fixtures, src, allowlist = self.make_tree(files, fixture=fixture)
                report = guard.run_check(fixtures, src, allowlist)
                self.assertEqual(len(report["violations"]), expected, report)

    def test_pasted_digest_in_prod_is_caught(self):
        # (a) The same answer pasted in plain, raw, escaped or embedded form.
        escaped = "\\u{%x}%s" % (ord(DIGEST[0]), DIGEST[1:])
        spellings = {
            "plain": f'pub const D: &str = "{DIGEST}";\n',
            "raw": f'pub const D: &str = r#"{DIGEST}"#;\n',
            "escaped": f'pub const D: &str = "{escaped}";\n',
            "embedded": f'pub const D: &str = "prefix-{DIGEST}-suffix";\n',
            "uppercase-hex": f'pub const D: &str = "{DIGEST.upper()}";\n',
        }
        for name, rust in spellings.items():
            with self.subTest(spelling=name):
                fixtures, src, allowlist = self.make_tree({"prod.rs": rust})
                report = guard.run_check(fixtures, src, allowlist)
                self.assertEqual(len(report["violations"]), 1, report)
                hit = report["violations"][0]
                self.assertEqual(hit["file"], "prod.rs")
                self.assertEqual(hit["line"], 1)
                self.assertEqual(hit["sha256"], DIGEST_SHA)
                code, payload = self.run_main(fixtures, src, allowlist)
                self.assertEqual(code, 1)
                self.assertEqual(len(payload["violations"]), 1)

    def test_test_code_is_ignored_and_prod_after_it_is_seen(self):
        # (b) #[cfg(test)] modules, *_tests.rs and tests/ are excluded, but a
        # pasted answer after the test module is still caught, on its line.
        rust = (
            "#[cfg(test)]\n"
            "mod tests {\n"
            '    const BRACE: &str = "}";\n'
            f'    const D: &str = "{DIGEST}";\n'
            "}\n"
            f'pub const MARKER: &str = "{TRANSLATED}";\n'
        )
        fixtures, src, allowlist = self.make_tree({
            "prod.rs": rust,
            "prod_tests.rs": f'pub const D: &str = "{DIGEST}";\n',
            "tests/extra.rs": f'pub const D: &str = "{DIGEST}";\n',
        })
        report = guard.run_check(fixtures, src, allowlist)
        self.assertEqual(len(report["violations"]), 1, report)
        hit = report["violations"][0]
        self.assertEqual(hit["file"], "prod.rs")
        self.assertEqual(hit["line"], 6)
        self.assertEqual(hit["preview"], TRANSLATED)

    def test_allowlisted_literal_passes(self):
        # (c) Literal and sha256 allowlist entries, scoped to their file.
        rust = (f'pub const D: &str = "{DIGEST}";\n'
                f'pub const T: &str = "{TRANSLATED}";\n')
        allowlist = [
            {"literal": DIGEST, "file": "prod.rs",
             "justification": "synthetic test entry"},
            {"sha256": TRANSLATED_SHA256, "file": "prod.rs",
             "justification": "synthetic test entry"},
        ]
        fixtures, src, allowlist_path = self.make_tree(
            {"prod.rs": rust}, allowlist=allowlist)
        report = guard.run_check(fixtures, src, allowlist_path)
        self.assertEqual(report["violations"], [])
        self.assertEqual(len(report["allowlisted"]), 2)
        self.assertEqual(report["stale_allowlist"], [])
        code, _payload = self.run_main(fixtures, src, allowlist_path)
        self.assertEqual(code, 0)
        # An entry for a different file must not cover this hit.
        wrong = [dict(allowlist[0], file="other.rs"), allowlist[1]]
        fixtures, src, allowlist_path = self.make_tree(
            {"prod.rs": rust}, allowlist=wrong)
        report = guard.run_check(fixtures, src, allowlist_path)
        self.assertEqual(len(report["violations"]), 1)
        self.assertEqual(len(report["stale_allowlist"]), 1)

    def test_short_wire_constants_do_not_trigger(self):
        # (d) Short/spaceless observations are not patterns at all.
        rust = ('pub const A: &str = "application/json";\n'
                'pub const B: &str = "internal_error";\n'
                'pub const C: &str = "local";\n'
                'pub const D: &str = "ok";\n')
        fixtures, src, allowlist = self.make_tree({"prod.rs": rust})
        patterns, _stats = guard.extract_patterns(fixtures)
        texts = {p.text for p in patterns}
        for wire in ("application/json", "internal_error", "local", "ok"):
            self.assertNotIn(wire, texts)
        report = guard.run_check(fixtures, src, allowlist)
        self.assertEqual(report["violations"], [])
        self.assertEqual(report["rust_literals_scanned"], 4)

    def test_data_file_rules(self):
        # High-entropy tokens in data files fail; text copies only notice.
        for name, data, expect_violation, expect_notice in (
                ("token", {"prompt": DIGEST}, True, False),
                ("text", {"prompt": TRANSLATED}, False, True)):
            with self.subTest(kind=name):
                fixtures, src, allowlist = self.make_tree({})
                (src / "prompts.json").write_text(
                    json.dumps(data, ensure_ascii=False), encoding="utf-8")
                report = guard.run_check(fixtures, src, allowlist)
                self.assertEqual(bool(report["violations"]), expect_violation, report)
                self.assertEqual(bool(report["data_notices"]), expect_notice, report)

    def test_comments_are_not_scanned(self):
        rust = (f'// "{DIGEST}"\n'
                f'/// doc example "{DIGEST}"\n'
                'pub const OK: &str = "fine";\n')
        fixtures, src, allowlist = self.make_tree({"prod.rs": rust})
        report = guard.run_check(fixtures, src, allowlist)
        self.assertEqual(report["violations"], [])

    def test_malformed_allowlist_is_an_error(self):
        fixtures, src, allowlist = self.make_tree(
            {"prod.rs": "pub const OK: &str = \"fine\";\n"},
            allowlist=[{"file": "prod.rs"}])
        with self.assertRaises(ValueError):
            guard.run_check(fixtures, src, allowlist)
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = guard.main(["--fixtures", str(fixtures),
                               "--candidate-src", str(src),
                               "--allowlist", str(allowlist)])
        self.assertEqual(code, 2)


class CurrentCandidateTree(unittest.TestCase):
    def test_production_rust_has_no_pasted_observations(self):
        # The real tree: CI runs this through the reference parity discovery.
        report = guard.run_check(guard.DEFAULT_FIXTURES,
                                 guard.DEFAULT_CANDIDATE_SRC,
                                 guard.DEFAULT_ALLOWLIST)
        self.assertEqual(report["violations"], [], guard.format_report(report))
        self.assertEqual(report["stale_allowlist"], [], guard.format_report(report))


if __name__ == "__main__":
    unittest.main()
