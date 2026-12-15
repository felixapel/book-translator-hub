#!/bin/sh
# Isolated, source-only qualification of the immutable v2 reference.
set -eu
cd "$(dirname "$0")/.."
python_bin="${PYTHON:-}"
if [ -z "$python_bin" ]; then
    # Reuse the runner's installed toolchain without introducing a new
    # external action or downloading an unreviewed interpreter bootstrap.
    if [ -n "${RUNNER_TOOL_CACHE:-}" ]; then
        for candidate in "$RUNNER_TOOL_CACHE"/Python/3.11.*/x64/bin/python3.11; do
            # A host tool-cache build may not load inside a job container
            # (its libpython is outside the container's library path).
            if [ -x "$candidate" ] && "$candidate" -c '' 2>/dev/null; then
                python_bin="$candidate"
                break
            fi
        done
    fi
    if [ -z "$python_bin" ]; then
        python_bin="$(command -v python3.11 || command -v python3)"
    fi
fi
reference=ddcaa33fe59b3e2785658202a48a308776c4b0d0
# GitHub container jobs run as root on a checkout owned by the runner user, so
# Git refuses it as dubious. Trust only this checkout, for this script and its
# children, without writing any global Git configuration.
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0="$(pwd -P)"
export GIT_CONFIG_COUNT GIT_CONFIG_KEY_0 GIT_CONFIG_VALUE_0
git cat-file -e "$reference^{commit}"
"$python_bin" -c 'import sys, unicodedata; assert sys.version_info[:2] == (3, 11) and unicodedata.unidata_version == "14.0.0", "reference requires Python 3.11 / Unicode 14"'
"$python_bin" --version

if [ "${1:-}" = --installed ]; then
    # Local developers may use an already installed exact lock; the source
    # runner still verifies every distribution version and source hash.
    shift
else
    work="$(mktemp -d "${TMPDIR:-/tmp}/bth-reference-ci.XXXXXX")"
    trap 'rm -rf -- "$work"' EXIT HUP INT TERM
    git show "$reference:requirements/requirements.txt" > "$work/requirements.txt"
    "$python_bin" -m venv "$work/venv"
    python_bin="$work/venv/bin/python"
    "$python_bin" -m pip install --require-hashes --only-binary=:all: -r "$work/requirements.txt"
fi
if [ "${1:-}" = --m2-roundtrip ]; then
    shift
    test "$#" -eq 1
    "$python_bin" -B -m tools.parity.m2_roundtrip --binary "$1"
    exit
fi
if [ "$#" -ne 0 ]; then
    echo 'unexpected parity gate arguments' >&2
    exit 2
fi
"$python_bin" -m unittest discover -v -s tests/parity -t .
"$python_bin" -m unittest -v tests.parity.test_m45_protocol
"$python_bin" -m tools.parity.reference --check tests/parity/fixtures/reference-http.json
"$python_bin" -B -m tools.parity.m3_scenarios --check
"$python_bin" -B -m tools.parity.m4_vectors --check
"$python_bin" -B -m tools.parity.m4_scenarios --check
"$python_bin" -B -m tools.parity.m4_proxy --check

# Admin image ABI (ADR-023): re-record the frozen in-image commands and replay
# the v2 bt-admin. Operations switch between root and 101:102, so this needs
# root or a user namespace that maps those IDs; uid 101 must be able to run
# the reference interpreter.
as_root=""
if [ "$(id -u)" -ne 0 ]; then
    as_root="unshare --map-auto --map-root-user"
fi
reference_interpreter="$("$python_bin" -c 'import sys; print(sys._base_executable)')"
$as_root "$python_bin" -B -m tools.parity.m45_admin --check
$as_root "$python_bin" -B -m tools.parity.m45_admin --candidate bt_admin.py --interpreter "$reference_interpreter"
"$python_bin" -B -m tools.parity.m5_networks --check

# Hub supervisor (ADR-024): re-record the frozen hub configuration projection
# (environment validation, allocations, per-reader and nginx environments).
"$python_bin" -B -m tools.parity.m5_hub --check
