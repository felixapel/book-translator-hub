#!/usr/bin/env bash
# Real-daemon synthetic split-to-hub rehearsal. Never run on a production host.
set -euo pipefail
umask 077

SMOKE_IMAGE="${1:?usage: topology-migration-smoke.sh IMAGE PREFIX}"
REQUEST_PREFIX="${2:?usage: topology-migration-smoke.sh IMAGE PREFIX}"
[[ ${#REQUEST_PREFIX} -le 32 && "$REQUEST_PREFIX" =~ ^[a-z0-9]+([.-][a-z0-9]+)*$ ]] || exit 64
if [ "${BT_SMOKE_VALIDATE_PREFIX_ONLY:-0}" = 1 ]; then
    exit 0
fi
if [ "${BT_TOPOLOGY_SMOKE_DISPOSABLE:-0}" != 1 ] || [ "$(id -u)" != 0 ]; then
    echo 'Topology smoke requires explicit disposable-host opt-in and root.' >&2
    exit 64
fi
ROOT_DIR="$(CDPATH= cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
for command in python3 git docker flock seq; do
    command -v "$command" >/dev/null || { printf 'Missing topology smoke prerequisite: %s\n' "$command" >&2; exit 64; }
done
# Use precisely the identity check the native operator performs. Do not alter
# Git trust configuration or start Docker fixtures for an unreadable/dirty tree.
if ! (cd "$ROOT_DIR" && python3 -B - <<'PY'
import sys
from pathlib import Path
assert sys.version_info >= (3, 11), 'host Python 3.11+ required'
from btctl_core import release_identity_from_checkout
release_identity_from_checkout(Path.cwd())
PY
); then
    echo 'Topology smoke requires a clean candidate checkout readable by root.' >&2
    exit 64
fi
docker version >/dev/null
docker compose version >/dev/null
docker image inspect "$SMOKE_IMAGE" >/dev/null
TEMP_ROOT="$(CDPATH= cd -P -- "${TMPDIR:-/tmp}" && pwd -P)"
exec 9>"$TEMP_ROOT/book-translator-topology-smoke.lock"
flock 9
WORK_DIR="$(mktemp -d "$TEMP_ROOT/bt-topology.XXXXXXXX")"
# Before any fixture is created an early failure may remove only this empty
# scratch directory; the full cleanup handler is installed after collision checks.
trap 'rmdir -- "$WORK_DIR" >/dev/null 2>&1 || true' EXIT
# Unique per run, even if the caller reuses a CI prefix. The source operator
# builds revision-scoped images; leave those shared tags untouched.
suffix="${WORK_DIR##*.}"
PREFIX="$REQUEST_PREFIX-${suffix,,}"
printf 'Topology rehearsal resource prefix: %s\n' "$PREFIX"
CWA_NETWORK="$PREFIX-cwa-net"
KAVITA_NETWORK="$PREFIX-kavita-net"
CWA_CONTAINER="$PREFIX-cwa"
KAVITA_CONTAINER="$PREFIX-kavita"
PROVIDER_CONTAINER="$PREFIX-provider"
CWA_IMAGE="$PREFIX-cwa-fixture:4.0.6"
KAVITA_IMAGE="$PREFIX-kavita-fixture:0.9.0.2"
HUB_CONTAINER="$PREFIX-hub"
CWA_INSTALL="$PREFIX-cwa-split"
KAVITA_INSTALL="$PREFIX-kavita-split"
HUB_ENV="$WORK_DIR/hub.env"
HUB_STATE="$WORK_DIR/hub/state"
HUB_DATA="$WORK_DIR/hub/data"
JOURNAL="$HUB_STATE/topology-migration.json"
declare -a CONTAINERS=("$CWA_CONTAINER" "$KAVITA_CONTAINER" "$PROVIDER_CONTAINER" "$HUB_CONTAINER"
    "$CWA_INSTALL-api" "$CWA_INSTALL-proxy" "$KAVITA_INSTALL-api" "$KAVITA_INSTALL-proxy")
declare -a NETWORKS=("$CWA_NETWORK" "$KAVITA_NETWORK" "$CWA_INSTALL-private" "$KAVITA_INSTALL-private")

# Check for collisions before registering any cleanup. A disposable host is a
# prerequisite, not something that can be established from a Docker API label.
for name in "${CONTAINERS[@]}"; do
    if docker container inspect "$name" >/dev/null 2>&1; then
        echo 'Topology smoke container name already exists' >&2; exit 64
    fi
done
for name in "${NETWORKS[@]}"; do
    if docker network inspect "$name" >/dev/null 2>&1; then
        echo 'Topology smoke network name already exists' >&2; exit 64
    fi
done
for name in "$CWA_IMAGE" "$KAVITA_IMAGE"; do
    if docker image inspect "$name" >/dev/null 2>&1; then
        echo 'Topology smoke image tag already exists' >&2; exit 64
    fi
done

cleanup() {
    local status=$?
    trap - EXIT
    set +e
    if [ "$status" -ne 0 ]; then
        # Preserve the private scratch evidence and fixture resources on a
        # failed disposable-host run; never print env files, keys or cookies.
        printf 'Topology smoke failed; scratch directory: %s; resource prefix: %s\n' "$WORK_DIR" "$PREFIX" >&2
        exit "$status"
    fi
    # Both managed split installs must already have been uninstalled, and
    # the rollback removed the hub. Only remove our synthetic upstreams.
    if ! docker rm -f "$CWA_CONTAINER" "$KAVITA_CONTAINER" "$PROVIDER_CONTAINER" >/dev/null \
        || ! docker network rm "$CWA_NETWORK" "$KAVITA_NETWORK" >/dev/null \
        || ! docker image rm "$CWA_IMAGE" "$KAVITA_IMAGE" >/dev/null; then
        printf 'Topology fixture cleanup failed; retained scratch directory: %s\n' "$WORK_DIR" >&2
        exit 1
    fi
    rm -rf -- "$WORK_DIR" || exit 1
    printf 'split-to-hub topology migration and rollback: OK\n'
    exit 0
}
trap cleanup EXIT

tools() { python3 "$ROOT_DIR/scripts/engine_smoke_tools.py" "$@"; }
operator() { "$ROOT_DIR/btctl" --repository "$ROOT_DIR" "$@"; }
doctor() {
    operator doctor --env "$1" --json | tools doctor-ok
    operator doctor --env "$1" --deep --json | tools doctor-deep-ok
}

# Reserve four distinct port numbers in one operation, closing them before the
# fixture launches. Managed install preflight fails if another process wins one.
read -r CWA_PORT KAVITA_PORT HUB_CWA_PORT HUB_KAVITA_PORT < <(python3 - <<'PY'
import socket
from contextlib import ExitStack
with ExitStack() as stack:
    sockets = [stack.enter_context(socket.socket()) for _ in range(4)]
    for listener in sockets:
        listener.bind(("127.0.0.1", 0))
    print(*(listener.getsockname()[1] for listener in sockets))
PY
)
for reader in cwa kavita hub; do
    mkdir -p "$WORK_DIR/$reader"/{state,data,backup}
done

docker network create "$CWA_NETWORK" >/dev/null
docker network create "$KAVITA_NETWORK" >/dev/null
docker tag "$SMOKE_IMAGE" "$CWA_IMAGE"
docker tag "$SMOKE_IMAGE" "$KAVITA_IMAGE"
docker run -d --name "$CWA_CONTAINER" --network "$CWA_NETWORK" --read-only --tmpfs /tmp \
    --label org.opencontainers.image.version=4.0.6 \
    --mount "type=bind,src=$ROOT_DIR/tests/python/test_cwa_strong_fixture.py,dst=/fixture.py,readonly" \
    --entrypoint python "$CWA_IMAGE" /fixture.py >/dev/null
docker run -d --name "$KAVITA_CONTAINER" --network "$KAVITA_NETWORK" --read-only --tmpfs /tmp \
    --label org.opencontainers.image.version=0.9.0.2 \
    --mount "type=bind,src=$ROOT_DIR/tests/python/test_kavita_auth_fixture.py,dst=/fixture.py,readonly" \
    --entrypoint python "$KAVITA_IMAGE" /fixture.py >/dev/null
docker run -d --name "$PROVIDER_CONTAINER" --network "$KAVITA_NETWORK" --read-only --tmpfs /tmp \
    --mount "type=bind,src=$ROOT_DIR/tests/integration/engine_provider_fixture.py,dst=/fixture.py,readonly" \
    --entrypoint python "$SMOKE_IMAGE" /fixture.py >/dev/null
docker network connect "$CWA_NETWORK" "$PROVIDER_CONTAINER"
wait_port() {
    local name="$1" port="$2"
    for _ in $(seq 1 30); do
        if docker exec "$name" python -c 'import socket,sys; socket.create_connection(("127.0.0.1",int(sys.argv[1])),1).close()' "$port" >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
    done
    return 1
}
wait_port "$CWA_CONTAINER" 8083
wait_port "$KAVITA_CONTAINER" 5000
wait_port "$PROVIDER_CONTAINER" 8000

provider_env() {
    printf 'LLM_PROVIDER=local\nLLM_MODEL=smoke-model\nLLM_API_KEY=\nBT_LOCAL_URL=http://%s:8000/v1/chat/completions\n' "$PROVIDER_CONTAINER"
}
split_env() {
    local reader="$1" name="$2" port="$3" upstream="$4" container="$5" network="$6" version="$7"
    printf 'BT_INSTALL_PROFILE=compose-existing\nBT_INSTALL_NAME=%s\nBT_INGRESS_MODE=published\nBT_PROXY_PORT=%s\nBT_AUTH_PROFILE=reader-session\nBT_PUBLIC_ORIGIN=http://127.0.0.1:%s\n' "$name" "$port" "$port"
    printf 'BT_READER_TYPE=%s\nBT_READER_UPSTREAM=http://%s\nBT_READER_CONTAINER=%s\nBT_READER_NETWORK=%s\nBT_READER_VERSION=%s\n' "$reader" "$upstream" "$container" "$network" "$version"
    printf 'BT_STATE_DIR=%s/state\nBT_DATA_DIR=%s/data\nBT_BACKUP_DIR=%s/backup\n' "$WORK_DIR/$reader" "$WORK_DIR/$reader" "$WORK_DIR/$reader"
    provider_env
}
split_env cwa "$CWA_INSTALL" "$CWA_PORT" "$CWA_CONTAINER:8083" "$CWA_CONTAINER" "$CWA_NETWORK" 4.0.6 > "$WORK_DIR/cwa.env"
split_env kavita "$KAVITA_INSTALL" "$KAVITA_PORT" "$KAVITA_CONTAINER:5000" "$KAVITA_CONTAINER" "$KAVITA_NETWORK" 0.9.0.2 > "$WORK_DIR/kavita.env"

api() {
    local reader="$1" port="$2" action="$3"; shift 3
    local mode=bearer
    local -a cookie=()
    [ "$reader" != cwa ] || mode=cwa-reader-session
    # The split CWA install issues the default bt-session; the hub issues bt-cwa-session.
    [ "$reader" != cwa ] || [ "$port" != "$CWA_PORT" ] || cookie=(--session-cookie bt-session)
    local -a connection=(--base "http://127.0.0.1:$port" --origin "http://127.0.0.1:$port" --cookie-file "$WORK_DIR/$reader.cookie")
    tools login "${connection[@]}" --mode "$mode" "${cookie[@]}"
    tools "$action" "${connection[@]}" "$@"
}
for reader in cwa kavita; do
    operator install --env "$WORK_DIR/$reader.env" --yes --json >/dev/null
    doctor "$WORK_DIR/$reader.env"
    cp "$WORK_DIR/$reader/state/state.json" "$WORK_DIR/$reader-prior.json"
done
api cwa "$CWA_PORT" write cwa-split
api kavita "$KAVITA_PORT" write kavita-split

hub_reader_env() {
    local upper="$1" reader="$2" port="$3" upstream="$4" container="$5" network="$6" version="$7"
    printf 'BT_ENABLE_%s=true\nBT_%s_PUBLIC_ORIGIN=http://127.0.0.1:%s\nBT_%s_PUBLISHED_PORT=%s\n' "$upper" "$upper" "$port" "$upper" "$port"
    printf 'BT_%s_READER_UPSTREAM=http://%s\nBT_%s_READER_CONTAINER=%s\nBT_%s_READER_NETWORK=%s\nBT_%s_READER_VERSION=%s\n' "$upper" "$upstream" "$upper" "$container" "$upper" "$network" "$upper" "$version"
    printf 'BT_%s_AUTH_PROFILE=reader-session\nBT_%s_READER_CONNECTOR_ID=%s\n' "$upper" "$upper" "$(tools json-get "$WORK_DIR/$reader-prior.json" install_id)"
}
{
    printf 'BT_TOPOLOGY=hub\nBT_INSTALL_PROFILE=compose-existing\nBT_INSTALL_NAME=%s\nBT_STATE_DIR=%s\nBT_DATA_DIR=%s\nBT_BACKUP_DIR=%s/backup\n' "$HUB_CONTAINER" "$HUB_STATE" "$HUB_DATA" "$WORK_DIR/hub"
    hub_reader_env CWA cwa "$HUB_CWA_PORT" "$CWA_CONTAINER:8083" "$CWA_CONTAINER" "$CWA_NETWORK" 4.0.6
    hub_reader_env KAVITA kavita "$HUB_KAVITA_PORT" "$KAVITA_CONTAINER:5000" "$KAVITA_CONTAINER" "$KAVITA_NETWORK" 0.9.0.2
    provider_env
} > "$HUB_ENV"

source_status() {
    local expected="$1" reader role id actual
    for reader in cwa kavita; do
        for role in api proxy; do
            id="$(tools json-get "$WORK_DIR/$reader-prior.json" "resources.$role.id")"
            actual="$(docker container inspect --format '{{.Id}} {{.State.Status}}' "$id")"
            test "$actual" = "$id $expected"
            if [ -f "$JOURNAL" ]; then
                test "$(tools json-get "$JOURNAL" "sources.$reader.${role}_id")" = "$id"
                test "$(tools json-get "$JOURNAL" "initial_statuses.$reader.$role")" = running
            fi
        done
        cmp "$WORK_DIR/$reader-prior.json" "$WORK_DIR/$reader/state/state.json"
    done
}
source_status running
operator migrate-topology --env "$HUB_ENV" --from-state "$WORK_DIR/cwa/state" --from-state "$WORK_DIR/kavita/state" --yes --json >/dev/null
source_status exited
tools topology-journal-check "$JOURNAL" "$HUB_STATE/state.json" --status committed
cp "$JOURNAL" "$WORK_DIR/committed.json"
doctor "$HUB_ENV"
api cwa "$HUB_CWA_PORT" verify cwa-split
api kavita "$HUB_KAVITA_PORT" verify kavita-split
api cwa "$HUB_CWA_PORT" write cwa-hub
api kavita "$HUB_KAVITA_PORT" write kavita-hub
api cwa "$HUB_CWA_PORT" verify cwa-split cwa-hub
api kavita "$HUB_KAVITA_PORT" verify kavita-split kavita-hub

operator rollback-topology --env "$HUB_ENV" --yes --json >/dev/null
tools topology-journal-check "$JOURNAL" "$HUB_STATE/state.json" --status rolled_back --prior "$WORK_DIR/committed.json"
source_status running
if docker container inspect "$HUB_CONTAINER" >/dev/null 2>&1; then
    echo 'Managed hub container survived rollback' >&2; exit 1
fi
for reader in cwa kavita; do
    test -f "$HUB_DATA/$reader/translations.db"
    test -f "$HUB_DATA/$reader/tenant_key"
    test ! -e "$HUB_DATA/$reader/reader_session_key"
    cmp "$WORK_DIR/$reader/data/tenant_key" "$HUB_DATA/$reader/tenant_key"
done
api cwa "$CWA_PORT" verify-absent cwa-hub --present cwa-split
api kavita "$KAVITA_PORT" verify-absent kavita-hub --present kavita-split
source_start_times() {
    for name in "$CWA_INSTALL-api" "$CWA_INSTALL-proxy" "$KAVITA_INSTALL-api" "$KAVITA_INSTALL-proxy"; do
        docker container inspect --format '{{.Id}} {{.State.Status}} {{.State.StartedAt}}' "$name"
    done
}
before="$(source_start_times)"
operator rollback-topology --env "$HUB_ENV" --yes --json >/dev/null
test "$(source_start_times)" = "$before"
tools topology-journal-check "$JOURNAL" "$HUB_STATE/state.json" --status rolled_back --prior "$WORK_DIR/committed.json"
for reader in cwa kavita; do
    doctor "$WORK_DIR/$reader.env"
    operator uninstall --env "$WORK_DIR/$reader.env" --yes --json >/dev/null
done
for name in "$CWA_INSTALL-private" "$KAVITA_INSTALL-private"; do
    if docker network inspect "$name" >/dev/null 2>&1; then
        echo 'Managed private fixture network survived teardown' >&2; exit 1
    fi
done
for name in "$CWA_INSTALL-api" "$CWA_INSTALL-proxy" "$KAVITA_INSTALL-api" "$KAVITA_INSTALL-proxy" "$HUB_CONTAINER"; do
    if docker container inspect "$name" >/dev/null 2>&1; then
        echo 'Managed fixture container survived teardown' >&2; exit 1
    fi
done
