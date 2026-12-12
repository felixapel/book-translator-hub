#!/usr/bin/env bash
# Shared by the local verification entrypoint and both forges.
set -euo pipefail
git ls-files -z -- '*.py' | xargs -0 -r python3 -m py_compile
git ls-files -z -- btctl '*.sh' | xargs -0 -r -n 1 bash -n
python3 -m tests.python.test_translation
python3 -m tests.python.test_hardening
python3 tests/integration/gunicorn_maintenance.py
python3 scripts/check_docs.py
python3 scripts/check_quality.py
python3 -m coverage erase
python3 -m coverage run --branch --source=. --omit='.venv/*,tests/*,tools/*' -m unittest discover -v -s tests/python -t .
python3 -m coverage report --precision=1 --show-missing --fail-under="$BT_COVERAGE_FAIL_UNDER"
python3 scripts/check_coverage.py
