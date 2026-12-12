#!/usr/bin/env bash
# Bootstrap or verify from any directory. CI invokes the same gate scripts.
set -euo pipefail
cd "$(dirname "$0")/.."
mode="${1:-all}"
case "$mode" in
    bootstrap|verify|all) ;;
    *) echo "usage: bash scripts/dev.sh [bootstrap|verify|all]" >&2; exit 2 ;;
esac
if [ "$(node -p 'process.versions.node')" != "$(cat .node-version)" ]; then
    echo "Select Node $(cat .node-version) before running this command." >&2
    exit 1
fi

check_python() {
    .venv/bin/python -c 'import sys
if sys.version_info[:2] != (3, 11) or sys.prefix == sys.base_prefix:
    sys.exit("Expected a Python 3.11 virtual environment in .venv")'
}

if [ "$mode" != verify ]; then
    if [ "${BTH_DEV_OFFLINE:-0}" = 1 ]; then
        export UV_OFFLINE=1 npm_config_offline=true
    fi
    if [ ! -e .venv ]; then
        uv venv --no-python-downloads --python 3.11 .venv
    fi
    check_python
    uv pip install --python .venv/bin/python --require-hashes --only-binary=:all: \
        -r requirements/requirements.txt -r requirements/requirements-audit.txt \
        -r requirements/requirements-quality.txt
    npm ci --no-audit --no-fund
    if [ "${BTH_DEV_OFFLINE:-0}" != 1 ] && [ -z "${PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH:-}" ]; then
        node_modules/.bin/playwright install --only-shell chromium
    fi
fi
if [ "$mode" = bootstrap ]; then exit 0; fi
if [ ! -x .venv/bin/python3 ] || [ ! -x node_modules/.bin/playwright ]; then
    echo "Run bash scripts/dev.sh bootstrap first." >&2
    exit 1
fi
if [ "$mode" = verify ]; then check_python; fi
export PATH="$PWD/.venv/bin:$PATH"
export BT_COVERAGE_FAIL_UNDER=80.5
git diff --check
git diff --cached --check
bash scripts/ci-backend.sh
bash scripts/ci-frontend.sh
npm run test:e2e
