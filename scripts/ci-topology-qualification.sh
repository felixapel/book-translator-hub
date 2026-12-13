#!/bin/sh
# Only single-job disposable hosts may run the privileged topology fixture.
set -eu
if [ "${CI:-}" != true ] || [ "${BT_TOPOLOGY_SMOKE_DISPOSABLE:-}" != 1 ] ||
   [ "${DOCKER_HOST:-unix:///var/run/docker.sock}" != unix:///var/run/docker.sock ] ||
   [ -n "${DOCKER_CONTEXT:-}" ] || [ ! -S /var/run/docker.sock ]; then
    echo "Topology qualification requires an isolated CI host and its local Docker socket" >&2
    exit 64
fi
# Use the same local daemon as the image build. Do not forward CI tokens,
# environment overrides, Git trust changes or a prefix-only test mode.
run_fixture() {
    "$@" env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
        HOME=/root SUDO_UID="$owner" DOCKER_HOST=unix:///var/run/docker.sock \
        BT_TOPOLOGY_SMOKE_DISPOSABLE=1 ./scripts/topology-migration-smoke.sh "$image" "$prefix"
}
owner="$(id -u)"
image="${1:?missing fixture image}"
prefix="${2:?missing fixture prefix}"
if [ "$owner" -eq 0 ]; then
    run_fixture
else
    run_fixture sudo -n
fi
