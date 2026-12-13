"""Block new diagnostics, including replacements for removed legacy warnings."""

from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "scripts" / "quality-baseline.json"
RULES = "E4,E7,E9,F,B023,PLW1510,BLE001"


def tracked(*patterns):
    data = subprocess.check_output(["git", "ls-files", "-z", "--", *patterns], cwd=ROOT)
    return [name for name in data.decode().split("\0") if name]


def diagnostics(command):
    result = subprocess.run(command, cwd=ROOT, text=True, stdout=subprocess.PIPE, check=False)
    if result.returncode not in (0, 1):
        raise SystemExit(f"{command[0]} failed with status {result.returncode}")
    rows = json.loads(result.stdout)
    if not isinstance(rows, list) or bool(rows) != bool(result.returncode):
        raise SystemExit(f"unexpected diagnostic output from {command[0]}")
    for row in rows:
        if command[0] == "ruff":
            path = Path(row["filename"]).relative_to(ROOT)
            line = row["location"]["row"]
            code = row["code"]
        else:
            path = Path(row["file"])
            line = row["line"]
            code = f"SC{row['code']}"
        source = (ROOT / path).read_text().splitlines()[line - 1].strip()
        signature = hashlib.sha256(f"{source}\0{row['message']}".encode()).hexdigest()[:24]
        yield f"{path}:{code}", signature, f"{path}:{line} {code} {row['message']}"


def scan():
    yield from diagnostics(["ruff", "check", "--isolated", "--no-cache", "--select", RULES,
                            "--output-format=json", *tracked("*.py")])
    yield from diagnostics(["shellcheck", "--severity=warning", "--format=json",
                            *tracked("btctl", "*.sh")])


def compare(baseline, rows):
    allowed = Counter((key, item) for key, items in baseline.items() for item in items)
    for key, signature, message in rows:
        if allowed[key, signature] > 0:
            allowed[key, signature] -= 1
        else:
            yield message


def main():
    rows = list(scan())
    new = list(compare(json.loads(BASELINE.read_text()), rows))
    for message in new:
        print(message, file=sys.stderr)
    print(f"Ruff and ShellCheck found {len(rows)} diagnostics, {len(new)} new")
    return int(bool(new))


if __name__ == "__main__":
    sys.exit(main())
