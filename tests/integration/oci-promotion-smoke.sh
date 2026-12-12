#!/bin/sh
# Rehearse OCI verification and promotion with synthetic layers on loopback.
set -eu
cd "$(dirname "$0")/../.."
work=$(mktemp -d)
pid=
cleanup() {
    if [ -n "$pid" ]; then
        kill "$pid" 2>/dev/null || true
        wait "$pid" || true
    fi
    rm -rf "$work"
}
trap cleanup EXIT
export DOCKER_CONFIG="$work/credentials" NO_PROXY=127.0.0.1 no_proxy=127.0.0.1
mkdir "$DOCKER_CONFIG"
test "$(crane version)" = 0.22.1
port=$(python3 -c 'import socket
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    print(s.getsockname()[1])')
host="127.0.0.1:$port"
crane registry serve --address "$host" >"$work/registry.log" 2>&1 &
pid=$!
curl -fsS --retry-connrefused --retry 5 --retry-delay 1 "http://$host/v2/" >/dev/null
kill -0 "$pid"
IMAGE="$host/release"
VERSION=1.0.0
sha=$(printf '%040d' 0)
DIGEST=$(python3 -B -c 'from pathlib import Path
import sys
from tests.python.test_oci_release import fixture
print(fixture(Path(sys.argv[1]), revision=sys.argv[2]))' "$work/oci" "$sha")
python3 -B scripts/oci_release.py "$work/oci" "$VERSION" "$sha" --digest "$DIGEST"
crane push --index "$work/oci" "$host/check:build"
test "$(crane digest "$host/check:build")" = "$DIGEST"
crane validate --remote "$host/check@$DIGEST"

promote() {
    python3 -B scripts/oci_release.py "$work/oci" "$VERSION" "$1" --digest "$DIGEST" &&
        crane push --index "$work/oci" "$IMAGE@$DIGEST" &&
        test "$(crane digest "$IMAGE@$DIGEST")" = "$DIGEST" &&
        crane copy --no-clobber "$IMAGE@$DIGEST" "$IMAGE:$VERSION" &&
        test "$(crane digest "$IMAGE:$VERSION")" = "$DIGEST"
}
if promote "$(printf '%040d' 1)" >"$work/invalid.log" 2>&1; then
    echo "Mismatched revision passed validation" >&2
    exit 1
fi
grep -q 'invalid release image identity' "$work/invalid.log"
if crane digest "$IMAGE:$VERSION" >"$work/tag.log" 2>&1; then
    echo "Failed candidate acquired a version tag" >&2
    exit 1
fi
grep -Eq 'MANIFEST_UNKNOWN|NAME_UNKNOWN|404 Not Found' "$work/tag.log"
promote "$sha"
printf 'Verified and promoted the same synthetic index %s\n' "$DIGEST"
