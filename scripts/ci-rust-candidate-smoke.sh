#!/bin/sh
# Run from the repository checkout. Only synthetic reference fixtures and
# the built candidate are copied to an isolated, readable test directory.
set -eu
cd "$(dirname "$0")/.."
command -v python3 >/dev/null
binary="${1:-rust-runtime/target/release/bth-candidate}"
test -x "$binary"
proxy_binary="$(dirname "$binary")/bth-proxy-config"
test -x "$proxy_binary"
admin_binary="$(dirname "$binary")/bt-admin"
test -x "$admin_binary"
hub_binary="$(dirname "$binary")/bth-hub"
test -x "$hub_binary"
work="$(mktemp -d "${TMPDIR:-/tmp}/bth-candidate-ci.XXXXXX")"
trap 'rm -rf -- "$work"' EXIT HUP INT TERM
chmod 0755 "$work"
mkdir -p "$work/tools/parity" "$work/tests/parity/fixtures" "$work/bin"
chmod 0755 "$work/tools" "$work/tools/parity" "$work/tests" "$work/tests/parity" "$work/tests/parity/fixtures" "$work/bin"
install -m 0755 "$binary" "$work/bin/bth-candidate"
install -m 0755 "$proxy_binary" "$work/bin/bth-proxy-config"
install -m 0755 "$admin_binary" "$work/bin/bt-admin"
install -m 0644 tools/__init__.py "$work/tools/"
install -m 0644 tools/parity/__init__.py tools/parity/candidate_smoke.py tools/parity/m2_candidate.py \
    tools/parity/m3_scenarios.py tools/parity/m4_scenarios.py tools/parity/m4_proxy.py tools/parity/m45_admin.py tools/parity/reference.py tools/parity/source.py "$work/tools/parity/"
install -m 0644 tests/parity/fixtures/reference-http.json tests/parity/fixtures/reference-m1-shell.json \
    tests/parity/fixtures/reference-configuration.json tests/parity/fixtures/reference-validation.json \
    tests/parity/fixtures/model-bound-m3-keys.json \
    tests/parity/fixtures/reference-m2-export.json tests/parity/fixtures/reference-m3-scenarios.json \
    tests/parity/fixtures/reference-m4-scenarios.json tests/parity/fixtures/reference-m4-proxy.json \
    tests/parity/fixtures/reference-m45-admin.json tests/parity/fixtures/reference-source.json "$work/tests/parity/fixtures/"
if [ "$(id -u)" -eq 0 ]; then
    command -v setpriv >/dev/null
    setpriv --reuid=101 --regid=102 --clear-groups --no-new-privs \
        python3 -B "$work/tools/parity/candidate_smoke.py" --binary "$work/bin/bth-candidate" --lifecycle --watchdog
else
    python3 -B "$work/tools/parity/candidate_smoke.py" --binary "$work/bin/bth-candidate" --lifecycle --watchdog
fi

if [ "$(id -u)" -eq 0 ]; then
    setpriv --reuid=101 --regid=102 --clear-groups --no-new-privs \
        python3 -B "$work/tools/parity/m2_candidate.py" --binary "$work/bin/bth-candidate"
else
    python3 -B "$work/tools/parity/m2_candidate.py" --binary "$work/bin/bth-candidate"
fi

# Shared M3 scenarios: one scripted loopback provider, synthetic keys only.
if [ "$(id -u)" -eq 0 ]; then
    (cd "$work" && setpriv --reuid=101 --regid=102 --clear-groups --no-new-privs \
        python3 -B -m tools.parity.m3_scenarios --candidate "$work/bin/bth-candidate")
else
    (cd "$work" && python3 -B -m tools.parity.m3_scenarios --candidate "$work/bin/bth-candidate")
fi

# Shared M4 auth/session/proxy scenarios: one scripted loopback authority,
# synthetic credentials and keys only.
if [ "$(id -u)" -eq 0 ]; then
    (cd "$work" && setpriv --reuid=101 --regid=102 --clear-groups --no-new-privs \
        python3 -B -m tools.parity.m4_scenarios --candidate "$work/bin/bth-candidate")
else
    (cd "$work" && python3 -B -m tools.parity.m4_scenarios --candidate "$work/bin/bth-candidate")
fi

# Renderer cases that do not depend on the host's resolver, hosts or route
# files replay through the real binary; the rest run in proxy_contract.rs.
if [ "$(id -u)" -eq 0 ]; then
    (cd "$work" && setpriv --reuid=101 --regid=102 --clear-groups --no-new-privs \
        python3 -B -m tools.parity.m4_proxy --candidate "$work/bin/bth-proxy-config")
else
    (cd "$work" && python3 -B -m tools.parity.m4_proxy --candidate "$work/bin/bth-proxy-config")
fi

# Admin image ABI cases (ADR-023): synthetic trees, loopback authorities and
# SQLite files. Operations switch between root and 101:102, so the replay
# runs as root or in a user namespace that maps those IDs.
if [ "$(id -u)" -eq 0 ]; then
    (cd "$work" && python3 -B -m tools.parity.m45_admin --candidate "$work/bin/bt-admin")
else
    (cd "$work" && unshare --map-auto --map-root-user python3 -B -m tools.parity.m45_admin --candidate "$work/bin/bt-admin")
fi
