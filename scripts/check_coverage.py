"""Check branch coverage by critical module and executable lines added to a PR."""

import json
import os
import re
import subprocess
import sys

FLOORS = {
    "auth.py": 97, "cache.py": 83, "server.py": 79, "envconfig.py": 100,
    "feedback.py": 95, "btctl_engine_switch.py": 84, "btctl_hub.py": 80,
    "hub_runtime.py": 70, "translator.py": 84,
}
CHANGED_FLOOR = 80


def added_lines(diff):
    lines = set()
    for start, count in re.findall(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", diff, re.M):
        lines.update(range(int(start), int(start) + int(count or 1)))
    return lines


def check(files, base):
    errors = []
    for path, minimum in FLOORS.items():
        score = files.get(path, {}).get("summary", {}).get("percent_covered", 0)
        if score < minimum:
            errors.append(f"{path} coverage {score:.2f}% is below {minimum}%")
    if not base:
        return errors
    if not re.fullmatch("[0-9a-f]{40}", base):
        raise ValueError("coverage base must be an exact Git commit")
    hit = total = 0
    for path, info in files.items():
        diff = subprocess.check_output(
            ["git", "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "-U0",
             f"{base}...HEAD", "--", path], text=True,
        )
        lines = added_lines(diff)
        covered = len(lines.intersection(info["executed_lines"]))
        hit += covered
        total += covered + len(lines.intersection(info["missing_lines"]))
    print(f"Changed executable lines covered {hit}/{total}")
    if hit * 100 < total * CHANGED_FLOOR:
        errors.append(f"changed-line coverage below {CHANGED_FLOOR}%")
    return errors


def main():
    base = os.getenv("BT_COVERAGE_BASE", "")
    if os.getenv("GITHUB_EVENT_NAME") == "pull_request" and not base:
        raise SystemExit("missing pull request coverage base")
    report = subprocess.check_output([sys.executable, "-m", "coverage", "json", "-o", "-"])
    errors = check(json.loads(report)["files"], base)
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
