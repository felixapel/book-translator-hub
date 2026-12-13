"""Regression checks for the incremental static-analysis and coverage gates."""

from unittest import TestCase, mock

from scripts import check_coverage, check_quality


class QualityGateTests(TestCase):
    def test_a_removed_warning_does_not_buy_a_new_one(self):
        old = {"file.py:F401": ["old"]}
        rows = [("file.py:F401", "new", "replacement"),
                ("file.py:F401", "old", "existing"),
                ("file.py:F401", "old", "duplicate")]
        self.assertEqual(list(check_quality.compare(old, rows)), ["replacement", "duplicate"])
        self.assertEqual(list(check_quality.compare(old, [])), [])

    def test_tool_failure_cannot_pass_as_a_clean_run(self):
        with mock.patch.object(check_quality.subprocess, "run") as run:
            for status, output in [(1, "[]"), (0, "[{}]"), (2, "")]:
                run.return_value = mock.Mock(returncode=status, stdout=output)
                with self.assertRaises(SystemExit):
                    list(check_quality.diagnostics(["ruff"]))

    def test_changed_line_floor_counts_only_executable_lines(self):
        report = {"api.py": {"summary": {"percent_covered": 98},
                             "executed_lines": [2, 4, 5, 6, 9], "missing_lines": [7, 11]}}
        diff = "@@ -1,0 +2,6 @@\n@@ -11 +11,0 @@\n"
        self.assertEqual(check_coverage.added_lines(diff), set(range(2, 8)))
        with (mock.patch.object(check_coverage, "FLOORS", {"api.py": 98}),
              mock.patch.object(check_coverage.subprocess, "check_output", return_value=diff) as git):
            self.assertEqual(check_coverage.check(report, "a" * 40), [])
            git.return_value += "@@ -10 +11 @@\n"
            self.assertEqual(len(check_coverage.check(report, "a" * 40)), 1)
            with self.assertRaises(ValueError):
                check_coverage.check(report, "--invalid")
            self.assertEqual(len(check_coverage.check({}, "")), 1)
