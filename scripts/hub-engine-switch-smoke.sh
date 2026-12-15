#!/usr/bin/env bash
# Rehearse ADR-025 on one hub compose-existing install: released v2.5.3 ->
# Rust candidate -> v2.5.3 -> Rust, then a failed switch that must restore the
# v2.5.3 runtime, a final switch back to Rust whose deep doctor and uninstall
# run through the candidate operator, all on one data directory against a
# real Docker daemon.
set -euo pipefail

SMOKE_IMAGE="${1:?usage: hub-engine-switch-smoke.sh IMAGE PREFIX}"
SMOKE_PREFIX="${2:?usage: hub-engine-switch-smoke.sh IMAGE PREFIX}"
if [[ ! "$SMOKE_PREFIX" =~ ^[a-z0-9][a-z0-9.-]{0,40}$ ]]; then
    echo "invalid hub engine switch smoke prefix: $SMOKE_PREFIX" >&2
    exit 64
fi

RELEASE_TAG=v2.5.3
ROOT_DIR="$(CDPATH='' cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
TOOLS="$ROOT_DIR/scripts/engine_smoke_tools.py"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/bt-hub-engine-switch.XXXXXX")"
# Replaced by the full cleanup trap below; the directory is still empty.
trap 'rm -rf -- "$WORK_DIR"' EXIT
STATE_DIR="$WORK_DIR/state"
DATA_DIR="$WORK_DIR/data"
BACKUP_DIR="$WORK_DIR/backup"
ENV_FILE="$WORK_DIR/hub.env"
COOKIE_FILE="$WORK_DIR/session.cookie"
CWA_COOKIE_FILE="$WORK_DIR/cwa-session.cookie"
RELEASE_DIR="$WORK_DIR/release"
SCRATCH_DIR="$WORK_DIR/scratch"
PROVIDER_FIXTURE="$ROOT_DIR/tests/integration/engine_provider_fixture.py"
INSTALL_NAME="${SMOKE_PREFIX}-managed"
HUB_CONTAINER="$INSTALL_NAME"
CWA_NETWORK="${SMOKE_PREFIX}-cwa-net"
CWA_CONTAINER="${SMOKE_PREFIX}-cwa"
CWA_IMAGE="${SMOKE_PREFIX}-cwa-fixture:4.0.6"
KAVITA_NETWORK="${SMOKE_PREFIX}-kavita-net"
KAVITA_CONTAINER="${SMOKE_PREFIX}-kavita"
KAVITA_IMAGE="${SMOKE_PREFIX}-kavita-fixture:0.9.0.2"
PROVIDER_CONTAINER="${SMOKE_PREFIX}-provider"
JOURNAL="$BACKUP_DIR/engine-switch/$INSTALL_NAME/journal.json"
CWA_PORT=""
KAVITA_PORT=""
TRACKED_IMAGES=()

# Operator-built image tags are revision-scoped, not run-scoped, and shared
# runners keep one Docker daemon. Serialize engine switch smokes and remove
# only the tags this run created.
exec 9>"${TMPDIR:-/tmp}/book-translator-hub-engine-switch.lock"
flock 9
PREEXISTING_TAGS="$(docker image ls --format '{{.Repository}}:{{.Tag}}')"

track_image() {
    if [ -n "${1:-}" ]; then
        TRACKED_IMAGES+=("$1")
    fi
}

track_deployment_images() {
    if [ -f "$STATE_DIR/state.json" ]; then
        track_image "$(python3 "$TOOLS" json-get "$STATE_DIR/state.json" image)"
    fi
    if [ -f "$JOURNAL" ]; then
        track_image "$(python3 "$TOOLS" json-get "$JOURNAL" prior.image)"
        track_image "$(python3 "$TOOLS" json-get "$JOURNAL" target.image)"
    fi
}

diagnose() {
    echo "--- hub engine switch smoke diagnostics ---" >&2
    docker ps -a --filter "name=${SMOKE_PREFIX}" \
        --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}' >&2 || true
    if [ -f "$JOURNAL" ]; then
        cat "$JOURNAL" >&2 || true
    fi
    docker logs --tail 30 "$HUB_CONTAINER" >&2 || true
    for log in "$WORK_DIR"/*.err; do
        if [ -f "$log" ]; then
            echo "--- $log" >&2
            cat "$log" >&2 || true
        fi
    done
}

cleanup() {
    local status=$?
    if [ -n "${1:-}" ]; then
        status="$1"
    fi
    trap - EXIT HUP INT TERM
    set +e
    if [ "$status" -ne 0 ]; then
        diagnose
    fi
    docker rm -f -v \
        "$HUB_CONTAINER" "$PROVIDER_CONTAINER" "$CWA_CONTAINER" "$KAVITA_CONTAINER" \
        >/dev/null 2>&1
    docker network rm "$CWA_NETWORK" "$KAVITA_NETWORK" >/dev/null 2>&1
    docker image rm "$CWA_IMAGE" "$KAVITA_IMAGE" >/dev/null 2>&1
    if [ "${#TRACKED_IMAGES[@]}" -gt 0 ]; then
        track_deployment_images
        for image in "${TRACKED_IMAGES[@]}"; do
            if [ "$image" = "$SMOKE_IMAGE" ] || [ "$image" = "$SMOKE_IMAGE-rust" ]; then
                continue
            fi
            if ! grep -Fxq -- "$image" <<<"$PREEXISTING_TAGS"; then
                docker image rm "$image" >/dev/null 2>&1
            fi
        done
    fi
    if [ -d "$WORK_DIR" ]; then
        docker run --rm --network none --user 0:0 --entrypoint /bin/sh \
            --mount "type=bind,src=${WORK_DIR},dst=/cleanup" \
            "$SMOKE_IMAGE" -ec 'chown -R "$1:$2" /cleanup; chmod -R u+rwX /cleanup' \
            sh "$(id -u)" "$(id -g)" >/dev/null 2>&1
        rm -rf -- "$WORK_DIR"
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'cleanup 129' HUP
trap 'cleanup 130' INT
trap 'cleanup 143' TERM

fail() {
    echo "hub engine switch smoke: $*" >&2
    exit 1
}

tools() {
    python3 "$TOOLS" "$@"
}

free_port() {
    python3 - <<'PY'
import socket
with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    print(listener.getsockname()[1])
PY
}

# Remember the operator-built tags before anything can fail halfway.
VERSION="$(tr -d '\r\n' <"$ROOT_DIR/VERSION")"
CANDIDATE_REVISION="$(git -C "$ROOT_DIR" rev-parse HEAD)"
track_image "local/book-translator-hub:${VERSION}-${CANDIDATE_REVISION:0:12}-rust"

# The released tag must be reachable; CI checks out with fetch-depth 0.
if ! git -C "$ROOT_DIR" rev-parse --verify --quiet "refs/tags/${RELEASE_TAG}^{commit}" >/dev/null; then
    fail "tag ${RELEASE_TAG} is missing; fetch tags (CI checks out with fetch-depth: 0)"
fi
git clone --quiet --no-hardlinks "$ROOT_DIR" "$RELEASE_DIR"
git -C "$RELEASE_DIR" checkout --quiet --detach "$RELEASE_TAG"
test "$(tr -d '\r\n' <"$RELEASE_DIR/VERSION")" = "${RELEASE_TAG#v}"
# The released source no longer builds (Alpine withdrew its nginx and krb5-libs pins). Rehearse
# its code with only those pins replaced, committed so its operator sees a clean
# checkout; RELEASE_REVISION below is that rehearsal commit.
"$ROOT_DIR/scripts/repin-release-baseline.sh" "$RELEASE_DIR"
git -C "$RELEASE_DIR" -c user.name=rehearsal -c user.email=rehearsal@invalid \
    -c commit.gpgsign=false commit --quiet --no-verify -am "rehearsal: re-pin withdrawn packages"
RELEASE_REVISION="$(git -C "$RELEASE_DIR" rev-parse HEAD)"
track_image "local/book-translator-hub:${RELEASE_TAG#v}-${RELEASE_REVISION:0:12}"

RELEASE_OPERATOR=(python3 "$RELEASE_DIR/btctl.py" --repository "$RELEASE_DIR")
CANDIDATE_OPERATOR=("$ROOT_DIR/btctl")

# Reader and provider fixtures. Every role under test runs operator-built
# images; the smoke image only hosts the Python fixtures.
test -r "$PROVIDER_FIXTURE"
test -r "$ROOT_DIR/tests/python/test_kavita_auth_fixture.py"
test -r "$ROOT_DIR/tests/python/test_cwa_strong_fixture.py"

CWA_PORT="$(free_port)"
KAVITA_PORT="$(free_port)"
while [ "$KAVITA_PORT" = "$CWA_PORT" ]; do
    KAVITA_PORT="$(free_port)"
done
docker network create "$CWA_NETWORK" >/dev/null
docker network create "$KAVITA_NETWORK" >/dev/null
docker tag "$SMOKE_IMAGE" "$CWA_IMAGE"
docker tag "$SMOKE_IMAGE" "$KAVITA_IMAGE"
docker run -d --name "$CWA_CONTAINER" --network "$CWA_NETWORK" \
    --read-only --tmpfs /tmp \
    --label org.opencontainers.image.version=4.0.6 \
    --mount "type=bind,src=${ROOT_DIR}/tests/python/test_cwa_strong_fixture.py,dst=/fixture.py,readonly" \
    --entrypoint python "$CWA_IMAGE" /fixture.py >/dev/null
docker run -d --name "$KAVITA_CONTAINER" --network "$KAVITA_NETWORK" \
    --read-only --tmpfs /tmp \
    --label org.opencontainers.image.version=0.9.0.2 \
    --mount "type=bind,src=${ROOT_DIR}/tests/python/test_kavita_auth_fixture.py,dst=/fixture.py,readonly" \
    --entrypoint python "$KAVITA_IMAGE" /fixture.py >/dev/null
docker run -d --name "$PROVIDER_CONTAINER" --network "$KAVITA_NETWORK" \
    --read-only --tmpfs /tmp \
    --mount "type=bind,src=${PROVIDER_FIXTURE},dst=/app/provider.py,readonly" \
    --entrypoint python "$SMOKE_IMAGE" /app/provider.py >/dev/null

fixtures_ready() {
    docker exec "$CWA_CONTAINER" python -c \
        'import socket; socket.create_connection(("127.0.0.1",8083),1).close()' \
        >/dev/null 2>&1 \
        && docker exec "$KAVITA_CONTAINER" python -c \
        'import socket; socket.create_connection(("127.0.0.1",5000),1).close()' \
        >/dev/null 2>&1 \
        && docker exec "$PROVIDER_CONTAINER" python -c \
        'import socket; socket.create_connection(("127.0.0.1",8000),1).close()' \
        >/dev/null 2>&1
}
for _ in $(seq 1 30); do
    if fixtures_ready; then
        break
    fi
    sleep 1
done
fixtures_ready || fail "reader and provider fixtures did not become ready"

# The data directory is caller-owned mode 0700 until the operator normalizes
# it for UID 101, the same fresh-install edge the hub lifecycle smoke covers.
mkdir -m 0700 "$STATE_DIR" "$DATA_DIR" "$BACKUP_DIR"
{
    printf 'BT_TOPOLOGY=hub\n'
    printf 'BT_INSTALL_PROFILE=compose-existing\n'
    printf 'BT_INSTALL_NAME=%s\n' "$INSTALL_NAME"
    printf 'BT_STATE_DIR=%s\n' "$STATE_DIR"
    printf 'BT_DATA_DIR=%s\n' "$DATA_DIR"
    printf 'BT_BACKUP_DIR=%s\n' "$BACKUP_DIR"
    printf 'BT_ENABLE_CWA=true\n'
    printf 'BT_CWA_PUBLIC_ORIGIN=http://127.0.0.1:%s\n' "$CWA_PORT"
    printf 'BT_CWA_READER_UPSTREAM=http://%s:8083\n' "$CWA_CONTAINER"
    printf 'BT_CWA_READER_CONTAINER=%s\n' "$CWA_CONTAINER"
    printf 'BT_CWA_READER_NETWORK=%s\n' "$CWA_NETWORK"
    printf 'BT_CWA_READER_VERSION=4.0.6\n'
    printf 'BT_CWA_AUTH_PROFILE=reader-session\n'
    printf 'BT_CWA_READER_CONNECTOR_ID=01234567-89ab-4cde-8123-0123456789ab\n'
    printf 'BT_CWA_PUBLISHED_PORT=%s\n' "$CWA_PORT"
    printf 'BT_ENABLE_KAVITA=true\n'
    printf 'BT_KAVITA_PUBLIC_ORIGIN=http://127.0.0.1:%s\n' "$KAVITA_PORT"
    printf 'BT_KAVITA_READER_UPSTREAM=http://%s:5000\n' "$KAVITA_CONTAINER"
    printf 'BT_KAVITA_READER_CONTAINER=%s\n' "$KAVITA_CONTAINER"
    printf 'BT_KAVITA_READER_NETWORK=%s\n' "$KAVITA_NETWORK"
    printf 'BT_KAVITA_READER_VERSION=0.9.0.2\n'
    printf 'BT_KAVITA_AUTH_PROFILE=reader-session\n'
    printf 'BT_KAVITA_READER_CONNECTOR_ID=11234567-89ab-4cde-8123-0123456789ab\n'
    printf 'BT_KAVITA_PUBLISHED_PORT=%s\n' "$KAVITA_PORT"
    printf 'LLM_PROVIDER=local\n'
    printf 'LLM_MODEL=smoke-model\n'
    printf 'LLM_API_KEY=\n'
    printf 'BT_LOCAL_URL=http://%s:8000/v1/chat/completions\n' "$PROVIDER_CONTAINER"
    printf 'BT_MAX_CONCURRENT=2\n'
    printf 'BT_MAX_UPSTREAM_INFLIGHT=2\n'
} >"$ENV_FILE"
chmod 0600 "$ENV_FILE"

# -- assertions ---------------------------------------------------------------

api_client() {
    local reader="$1" command="$2" port cookie_file
    shift 2
    case "$reader" in
        cwa) port="$CWA_PORT"; cookie_file="$CWA_COOKIE_FILE" ;;
        kavita) port="$KAVITA_PORT"; cookie_file="$COOKIE_FILE" ;;
        *) fail "unknown reader $reader" ;;
    esac
    tools "$command" \
        --base "http://127.0.0.1:${port}" \
        --origin "http://127.0.0.1:${port}" \
        --cookie-file "$cookie_file" "$@"
}

# A recreated API has no sessions: authenticate afresh, then act.
api_login() {
    case "$1" in
        cwa) api_client cwa login --mode cwa-reader-session ;;
        kavita) api_client kavita login --mode bearer ;;
        *) fail "unknown reader $1" ;;
    esac
}

api_write() {
    local reader
    for reader in cwa kavita; do
        api_login "$reader"
        api_client "$reader" write "$1"
    done
}

api_verify() {
    local reader
    for reader in cwa kavita; do
        api_login "$reader"
        api_client "$reader" verify "$@"
    done
}

api_verify_absent() {
    local reader
    for reader in cwa kavita; do
        api_login "$reader"
        api_client "$reader" verify-absent "$@"
    done
}

assert_doctor() {
    "$@" doctor --env "$ENV_FILE" --json | tools doctor-ok
}

data_inventory() {
    docker run --rm --network none --user 101:102 --read-only \
        --cap-drop ALL --security-opt no-new-privileges:true \
        --entrypoint python \
        --mount "type=bind,src=${DATA_DIR},dst=/data,readonly" \
        --mount "type=bind,src=${TOOLS},dst=/tools.py,readonly" \
        "$SMOKE_IMAGE" /tools.py inventory /data
}

capture_baseline() {
    data_inventory >"$WORK_DIR/inventory-baseline.json"
    tools inventory-require "$WORK_DIR/inventory-baseline.json" \
        ./cwa/translations.db ./cwa/reader_session_key ./cwa/tenant_key \
        ./kavita/translations.db ./kavita/reader_session_key ./kavita/tenant_key
}

assert_data_unchanged() {
    data_inventory >"$WORK_DIR/inventory-current.json"
    tools inventory-compare "$WORK_DIR/inventory-baseline.json" "$WORK_DIR/inventory-current.json"
}

image_engine() {
    docker image inspect "$1" \
        --format '{{with .Config.Labels}}{{index . "io.book-translator.engine"}}{{end}}'
}

# The hub must run exactly the expected image, healthy.
assert_runtime_image() {
    local expected_id="$1"
    local expected_engine="$2"
    test "$(docker inspect --format '{{.Image}}' "$HUB_CONTAINER")" = "$expected_id" \
        || fail "$HUB_CONTAINER does not run image $expected_id"
    test "$(docker inspect --format '{{.State.Health.Status}}' "$HUB_CONTAINER")" = healthy \
        || fail "$HUB_CONTAINER is not healthy"
    if [ "$expected_engine" = rust ]; then
        test "$(image_engine "$expected_id")" = rust || fail "$expected_id is not a rust engine image"
    else
        test "$(image_engine "$expected_id")" != rust || fail "$expected_id is a rust engine image"
    fi
}

journal_field() {
    tools json-get "$JOURNAL" "$1"
}

assert_switched() {
    local attempt="$1"
    tools journal-check "$JOURNAL" --status switched --attempt "$attempt" >/dev/null
    track_deployment_images
    assert_runtime_image "$(journal_field target.image_id)" rust
    tools state-dir "$STATE_DIR" --topology hub
    assert_doctor "${CANDIDATE_OPERATOR[@]}"
    api_verify "${@:2}"
    assert_data_unchanged
}

# After a rollback or failed switch the install must again be exactly what the
# released operator recorded, except for the recreated container IDs.
assert_prior_restored() {
    local status="$1"
    local attempt="$2"
    tools journal-check "$JOURNAL" --status "$status" --attempt "$attempt" >/dev/null
    track_deployment_images
    assert_runtime_image "$(journal_field prior.image_id)" python
    tools state-equals-prior "$STATE_DIR/state.json" \
        "$BACKUP_DIR/engine-switch/$INSTALL_NAME/attempt-${attempt}/prior-artifacts/state.json" \
        --topology hub
    # Independent of the operator's own record: the state v2.5.3 installed.
    tools state-equals-prior "$STATE_DIR/state.json" "$WORK_DIR/installed-state.json" \
        --topology hub
    tools state-dir "$STATE_DIR" --topology hub
    assert_doctor "${RELEASE_OPERATOR[@]}"
    api_verify "${@:3}"
    assert_data_unchanged
}

# -- a. install the released v2.5.3 with its own operator -----------------------

"${RELEASE_OPERATOR[@]}" install --env "$ENV_FILE" --yes --json >/dev/null
track_deployment_images
assert_doctor "${RELEASE_OPERATOR[@]}"
tools state-dir "$STATE_DIR" --topology hub
cp -- "$STATE_DIR/state.json" "$WORK_DIR/installed-state.json"
V2_IMAGE_ID="$(docker inspect --format '{{.Image}}' "$HUB_CONTAINER")"
assert_runtime_image "$V2_IMAGE_ID" python

# -- b. write data under v2 through the API -------------------------------------

api_write v2
api_verify v2
capture_baseline

# -- c. switch to the Rust candidate --------------------------------------------

"${CANDIDATE_OPERATOR[@]}" switch-engine --env "$ENV_FILE" --engine rust \
    --accept-candidate-engine --yes --json >/dev/null
# v2.5.3 keys cache rows by plain provider namespace; v3 binds the model
# (namespace#sha256(model)). Each side reads the other's rows cold once.
assert_switched 1 v2 --cold v2

# -- d. write more data under Rust ---------------------------------------------

api_write rust
api_verify v2 rust
assert_data_unchanged

# -- e. roll back to the recorded v2.5.3 runtime ----------------------------------

"${CANDIDATE_OPERATOR[@]}" rollback-engine --env "$ENV_FILE" --yes --json >/dev/null
test "$(journal_field prior.image_id)" = "$V2_IMAGE_ID" || fail "journal prior image is not the v2.5.3 image"
assert_prior_restored rolled-back 1 v2 rust --cold rust

# -- f. forward again -----------------------------------------------------------

"${CANDIDATE_OPERATOR[@]}" switch-engine --env "$ENV_FILE" --engine rust \
    --accept-candidate-engine --yes --json >/dev/null
assert_switched 2 v2 rust

# -- g. restore the snapshot: discard only the second Rust attempt's writes -----

api_write rust2
api_verify v2 rust rust2
assert_data_unchanged
"${CANDIDATE_OPERATOR[@]}" rollback-engine --env "$ENV_FILE" --restore-snapshot --yes --json \
    | python3 -c 'import json,sys; assert json.load(sys.stdin)["status"] == "installed"'
test "$(journal_field restore_snapshot)" = "true" \
    || fail "journal does not record the snapshot restore"
assert_prior_restored rolled-back 2 v2 rust
api_verify_absent rust2 --present v2 rust

# -- h. failed switch: an unhealthy Rust image must restore v2.5.3 ---------------

git clone --quiet --no-hardlinks "$ROOT_DIR" "$SCRATCH_DIR"
python3 - "$SCRATCH_DIR/Dockerfile.rust" <<'PY'
import sys

path = sys.argv[1]
with open(path, encoding="utf-8") as handle:
    lines = handle.read().split("\n")
output, index, replaced = [], 0, False
while index < len(lines):
    if lines[index].startswith("HEALTHCHECK") and not replaced:
        while lines[index].endswith("\\"):
            index += 1
        output.append("HEALTHCHECK --interval=2s --timeout=2s --start-period=0s --retries=1 CMD false")
        replaced = True
    else:
        output.append(lines[index])
    index += 1
assert replaced, "Dockerfile.rust has no HEALTHCHECK instruction"
with open(path, "w", encoding="utf-8") as handle:
    handle.write("\n".join(output))
PY
git -C "$SCRATCH_DIR" diff --quiet -- Dockerfile.rust && fail "the unhealthy Rust image edit changed nothing"
git -C "$SCRATCH_DIR" -c user.name=smoke -c user.email=smoke@invalid -c commit.gpgsign=false \
    commit --quiet -am "test: make the Rust candidate image unhealthy"
SCRATCH_REVISION="$(git -C "$SCRATCH_DIR" rev-parse HEAD)"
track_image "local/book-translator-hub:${VERSION}-${SCRATCH_REVISION:0:12}-rust"

# The operator waits up to 90 seconds for health before it gives up.
set +e
python3 "$SCRATCH_DIR/btctl.py" --repository "$SCRATCH_DIR" switch-engine \
    --env "$ENV_FILE" --engine rust --accept-candidate-engine --yes --json \
    >"$WORK_DIR/switch-failed.out" 2>"$WORK_DIR/switch-failed.err"
failed_status=$?
set -e
test "$failed_status" -ne 0 || fail "the unhealthy Rust switch unexpectedly succeeded"
assert_prior_restored switch-failed 3 v2 rust
# The failure must come after the prior runtime was replaced, so the restore
# path that recreates it from the recorded artifacts is the one exercised.
test "$(journal_field phase)" = prior-removed || fail "the switch failed before the prior runtime was replaced"

# -- i. forward to Rust again: deep doctor and uninstall run there --------------
#
# The candidate operator must manage a Rust-switched install end to end. Its
# doctor and uninstall load with journaled engine resolution, so the journal
# selects the Rust engine even though the env file still names the Python
# candidate image; the deep provider probe and the reader-key removal then
# run through /app/bt-admin (admin ABI 1) on the Python-free image. This
# uninstall replaces the released operator's closing uninstall: only one
# uninstall can end the install, and the released operator's recovery is
# already proven above by its doctor and API checks on the restored install.

"${CANDIDATE_OPERATOR[@]}" switch-engine --env "$ENV_FILE" --engine rust \
    --accept-candidate-engine --yes --json >/dev/null
assert_switched 4 v2 rust

"${CANDIDATE_OPERATOR[@]}" doctor --env "$ENV_FILE" --deep --json \
    | tools doctor-deep-ok

"${CANDIDATE_OPERATOR[@]}" uninstall --env "$ENV_FILE" --yes --json | python3 -c \
    'import json,sys; assert json.load(sys.stdin)["status"] == "uninstalled"'

# The uninstaller never writes the engine-switch journal: it still records
# the completed switch that authorized this Rust runtime.
tools journal-check "$JOURNAL" --status switched --attempt 4 >/dev/null
if docker container inspect "$HUB_CONTAINER" >/dev/null 2>&1; then
    fail "$HUB_CONTAINER still exists after uninstall"
fi
data_inventory >"$WORK_DIR/inventory-uninstalled.json"
tools inventory-after-uninstall "$WORK_DIR/inventory-baseline.json" \
    "$WORK_DIR/inventory-uninstalled.json" \
    ./cwa/reader_session_key ./kavita/reader_session_key

echo "engine switch: v2.5.3 -> rust -> v2.5.3 -> rust, failed switch restore, rust deep doctor, and candidate uninstall on rust: OK"
