#!/usr/bin/env bash
# Rehearse digest-pinned Community Applications rollback: the combined profile
# on ONE data directory through v2 -> Rust -> v2 -> Rust, every image addressed
# by its immutable image ID (what a template digest pins), never by tag. "v2" is
# the released v2.5.3 image, built from `git archive v2.5.3`; IMAGE (the
# candidate's Python image) only hosts the Python fixtures.
set -euo pipefail

SMOKE_IMAGE="${1:?usage: ca-digest-rollback-smoke.sh IMAGE PREFIX}"
SMOKE_PREFIX="${2:?usage: ca-digest-rollback-smoke.sh IMAGE PREFIX}"
if [[ ! "$SMOKE_PREFIX" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,48}$ ]]; then
    echo "invalid digest rollback smoke prefix: $SMOKE_PREFIX" >&2
    exit 64
fi

ROOT_DIR="$(CDPATH='' cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
TOOLS="$ROOT_DIR/scripts/engine_smoke_tools.py"
APP_CONTAINER="${SMOKE_PREFIX}-app"
CWA_CONTAINER="${SMOKE_PREFIX}-cwa"
PROVIDER_CONTAINER="${SMOKE_PREFIX}-provider"
SMOKE_NETWORK="${SMOKE_PREFIX}-net"
APP_ORIGIN="http://books.example.test:8385"
DATA_DIR=""
WORK_DIR=""
RELEASED_SOURCE=""
APP_PORT=""
RELEASED_TAG="${SMOKE_IMAGE}-v253"
RELEASED_BUILT=0

# Resolve both images once. From here on nothing refers to a tag, so a moved or
# removed tag cannot change what runs.
V2_IMAGE_ID="$(docker image inspect "$SMOKE_IMAGE" --format '{{.Id}}')"
RUST_IMAGE_ID="$(docker image inspect "$SMOKE_IMAGE-rust" --format '{{.Id}}')"
[[ "$V2_IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "v2 image ID is not immutable" >&2; exit 1; }
[[ "$RUST_IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "rust image ID is not immutable" >&2; exit 1; }
if [ "$V2_IMAGE_ID" = "$RUST_IMAGE_ID" ]; then
    echo "the v2 and rust smoke images are the same image" >&2
    exit 1
fi

image_engine() {
    docker image inspect "$1" \
        --format '{{with .Config.Labels}}{{index . "io.book-translator.engine"}}{{end}}'
}
test "$(image_engine "$V2_IMAGE_ID")" != rust
test "$(image_engine "$RUST_IMAGE_ID")" = rust
test "$(docker image inspect "$V2_IMAGE_ID" --format '{{.Config.User}}')" = appuser
test "$(docker image inspect "$RUST_IMAGE_ID" --format '{{.Config.User}}')" = appuser

cleanup() {
    local status=$?
    if [ -n "${1:-}" ]; then
        status="$1"
    fi
    trap - EXIT HUP INT TERM
    set +e
    if [ "$status" -ne 0 ]; then
        echo "--- digest rollback smoke diagnostics ---" >&2
        docker ps -a --filter "name=${SMOKE_PREFIX}" \
            --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}' >&2
        docker logs --tail 30 "$APP_CONTAINER" >&2
    fi
    docker rm -f -v "$APP_CONTAINER" "$CWA_CONTAINER" "$PROVIDER_CONTAINER" \
        >/dev/null 2>&1
    docker network rm "$SMOKE_NETWORK" >/dev/null 2>&1
    if [ "$RELEASED_BUILT" = 1 ]; then
        docker image rm "$RELEASED_TAG" >/dev/null 2>&1
    fi
    if [ -n "$DATA_DIR" ] && [ -d "$DATA_DIR" ]; then
        docker run --rm --user 0:0 --network none \
            --read-only --cap-drop ALL \
            --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER \
            --security-opt no-new-privileges:true \
            --mount "type=bind,src=${DATA_DIR},dst=/data" \
            --entrypoint /bin/sh "$V2_IMAGE_ID" \
            -ec 'chown -R "$1:$2" /data; chmod -R u+rwX /data' \
            sh "$(id -u)" "$(id -g)" >/dev/null 2>&1
        rm -rf -- "$DATA_DIR"
    fi
    if [ -n "$WORK_DIR" ] && [ -d "$WORK_DIR" ]; then
        rm -rf -- "$WORK_DIR"
    fi
    if [ -n "$RELEASED_SOURCE" ] && [ -d "$RELEASED_SOURCE" ]; then
        rm -rf -- "$RELEASED_SOURCE"
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'cleanup 129' HUP
trap 'cleanup 130' INT
trap 'cleanup 143' TERM

fail() {
    echo "digest rollback smoke: $*" >&2
    exit 1
}

tools() {
    python3 "$TOOLS" "$@"
}

# The released v2.5.3 image, as a Community Applications rollback restores it.
git -C "$ROOT_DIR" rev-parse --verify --quiet 'refs/tags/v2.5.3^{commit}' >/dev/null \
    || fail "release tag v2.5.3 is missing (CI checks out with fetch-depth 0)"
if docker image inspect "$RELEASED_TAG" >/dev/null 2>&1; then
    fail "$RELEASED_TAG already exists"
fi
RELEASED_BUILT=1
# The released source no longer builds (Alpine withdrew its nginx and krb5-libs pins); build
# its code with only those pins replaced.
RELEASED_SOURCE="$(mktemp -d "${TMPDIR:-/tmp}/cwa-ca-digest-release.XXXXXX")"
git -C "$ROOT_DIR" archive --format=tar v2.5.3 | tar -x -C "$RELEASED_SOURCE"
"$ROOT_DIR/scripts/repin-release-baseline.sh" "$RELEASED_SOURCE"
docker build --pull=false --quiet --tag "$RELEASED_TAG" "$RELEASED_SOURCE" >/dev/null
RELEASED_IMAGE_ID="$(docker image inspect "$RELEASED_TAG" --format '{{.Id}}')"
[[ "$RELEASED_IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]] || fail "released image ID is not immutable"
test "$(image_engine "$RELEASED_IMAGE_ID")" != rust
test "$RELEASED_IMAGE_ID" != "$RUST_IMAGE_ID"
test "$(docker image inspect "$RELEASED_IMAGE_ID" --format '{{.Config.User}}')" = appuser

docker network create "$SMOKE_NETWORK" >/dev/null
DATA_DIR="$(mktemp -d "${TMPDIR:-/tmp}/cwa-ca-digest-data.XXXXXX")"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/cwa-ca-digest-work.XXXXXX")"
COOKIE_FILE="$WORK_DIR/session.cookie"
PROVIDER_FIXTURE="$WORK_DIR/provider.py"

sandbox=(
    --read-only
    --tmpfs "/tmp:rw,noexec,nosuid,size=64m,uid=101,gid=102,mode=700"
    --cap-drop ALL
    --security-opt no-new-privileges:true
)
app_sandbox=(
    --user 101:102
    "${sandbox[@]}"
)

FIXTURE_SOURCE="$ROOT_DIR/tests/python/test_cwa_strong_fixture.py"
test -r "$FIXTURE_SOURCE"
docker run -d --name "$CWA_CONTAINER" --network "$SMOKE_NETWORK" \
    "${sandbox[@]}" \
    --mount "type=bind,src=${FIXTURE_SOURCE},dst=/fixture/test_cwa_strong_fixture.py,readonly" \
    --entrypoint python "$V2_IMAGE_ID" \
    /fixture/test_cwa_strong_fixture.py >/dev/null

# A deterministic local OpenAI-compatible provider keeps this smoke offline.
cat >"$PROVIDER_FIXTURE" <<'PY'
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            system = payload["messages"][0]["content"]
            user = payload["messages"][-1]["content"]
            if "cwa-translate-segments/v1" in system:
                envelope = json.loads(user)
                content = json.dumps({
                    "protocol": "cwa-translate-segments/v1",
                    "translations": [
                        {"id": segment["id"], "text": "translated:" + segment["text"]}
                        for segment in envelope["segments"]
                    ],
                })
            else:
                content = "translated:" + user
            body = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": content}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, *args):
        pass

HTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
PY
chmod 0644 "$PROVIDER_FIXTURE"
docker run -d --name "$PROVIDER_CONTAINER" --network "$SMOKE_NETWORK" \
    --read-only --tmpfs /tmp \
    --mount "type=bind,src=${PROVIDER_FIXTURE},dst=/app/provider.py,readonly" \
    --entrypoint python "$V2_IMAGE_ID" /app/provider.py >/dev/null

fixtures_ready() {
    docker exec "$CWA_CONTAINER" python -c \
        'import socket; socket.create_connection(("127.0.0.1", 8083), 1).close()' \
        >/dev/null 2>&1 \
        && docker exec "$PROVIDER_CONTAINER" python -c \
        'import socket; socket.create_connection(("127.0.0.1", 8000), 1).close()' \
        >/dev/null 2>&1
}
for _ in $(seq 1 30); do
    if fixtures_ready; then
        break
    fi
    sleep 1
done
fixtures_ready || fail "reader and provider fixtures did not become ready"

app_environment=(
    -e BT_ROLE=all
    -e "CWA_UPSTREAM=http://${CWA_CONTAINER}:8083"
    -e "BT_PUBLIC_ORIGIN=${APP_ORIGIN}"
    -e BT_BROWSER_AUTH_MODE=cwa_session
    -e BT_BROWSER_CREDENTIALS=same-origin
    -e BT_AUTH_MODE=cwa_session
    -e "BT_CWA_AUTH_URL=http://${CWA_CONTAINER}:8083/ajax/emailstat"
    -e LLM_PROVIDER=local
    -e LLM_MODEL=ca-smoke-model
    -e "BT_LOCAL_URL=http://${PROVIDER_CONTAINER}:8000/v1/chat/completions"
)

# The documented Community Applications pre-step: a private directory owned by
# the runtime identity. Nothing else touches the volume between images.
docker run --rm --user 0:0 --network none \
    --mount "type=bind,src=${DATA_DIR},dst=/data" \
    --entrypoint /bin/sh "$V2_IMAGE_ID" \
    -ec 'chown 101:102 /data; chmod 0700 /data'
test "$(stat -c '%u:%g:%a' "$DATA_DIR")" = "101:102:700"

# Start the combined profile from one immutable image ID, as a template that
# pins a digest would, and wait until Docker reports it healthy.
start_app() {
    local image_id="$1"
    docker rm -f -v "$APP_CONTAINER" >/dev/null
    docker run -d --name "$APP_CONTAINER" --network "$SMOKE_NETWORK" \
        "${app_sandbox[@]}" \
        --mount "type=bind,src=${DATA_DIR},dst=/app/data" \
        "${app_environment[@]}" \
        -p 127.0.0.1::8080 \
        "$image_id" >/dev/null
    test "$(docker inspect "$APP_CONTAINER" --format '{{.Image}}')" = "$image_id" \
        || fail "the app container does not run image $image_id"
    for _ in $(seq 1 60); do
        if [ "$(docker inspect "$APP_CONTAINER" --format '{{.State.Health.Status}}')" = healthy ]; then
            break
        fi
        sleep 1
    done
    test "$(docker inspect "$APP_CONTAINER" --format '{{.State.Health.Status}}')" = healthy \
        || fail "the app container did not become healthy on image $image_id"
    APP_PORT="$(docker port "$APP_CONTAINER" 8080/tcp | sed 's/.*://')"
    test -n "$APP_PORT"
    test -z "$(docker port "$APP_CONTAINER" 8390/tcp 2>/dev/null || true)"
    test "$(docker inspect "$APP_CONTAINER" --format '{{.Config.User}}')" = "101:102"
    test "$(docker inspect "$APP_CONTAINER" --format '{{range .Mounts}}{{if eq .Destination "/app/data"}}{{.Type}} {{.Source}}{{end}}{{end}}')" = "bind $DATA_DIR"
    curl -sf "http://127.0.0.1:${APP_PORT}/bt-api/ping" | grep -q '"status":"ok"'
}

api_client() {
    local command="$1"
    shift
    tools "$command" \
        --base "http://127.0.0.1:${APP_PORT}" \
        --origin "$APP_ORIGIN" \
        --cookie-file "$COOKIE_FILE" "$@"
}

# A recreated container has no sessions: authenticate afresh, then act.
api_write() {
    api_client login --mode cwa
    api_client write "$1"
}

api_verify() {
    api_client login --mode cwa
    api_client verify "$@"
}

data_inventory() {
    docker run --rm --network none --user 101:102 --read-only \
        --cap-drop ALL --security-opt no-new-privileges:true \
        --entrypoint python \
        --mount "type=bind,src=${DATA_DIR},dst=/data,readonly" \
        --mount "type=bind,src=${TOOLS},dst=/tools.py,readonly" \
        "$V2_IMAGE_ID" /tools.py inventory /data
}

# After every image change: same entries (no unexpected ones), same owners and
# modes, same key-file bytes; only database contents may differ.
assert_data_unchanged() {
    data_inventory >"$WORK_DIR/inventory-current.json"
    tools inventory-compare "$WORK_DIR/inventory-baseline.json" "$WORK_DIR/inventory-current.json"
}

# -- v2: first write ------------------------------------------------------------

start_app "$RELEASED_IMAGE_ID"
api_write v2a
api_verify v2a
data_inventory >"$WORK_DIR/inventory-baseline.json"
tools inventory-require "$WORK_DIR/inventory-baseline.json" ./translations.db ./cwa_tenant_key

# -- v2 -> Rust -----------------------------------------------------------------

start_app "$RUST_IMAGE_ID"
# v2.5.3 keys cache rows by plain provider namespace; v3 binds the model
# (namespace#sha256(model)). Each side reads the other's rows cold once.
api_verify v2a --cold v2a
api_write rust
api_verify v2a rust
assert_data_unchanged

# -- Rust -> v2 (digest rollback) -------------------------------------------------

start_app "$RELEASED_IMAGE_ID"
api_verify v2a rust --cold rust
api_write v2b
api_verify v2a rust v2b
assert_data_unchanged

# -- v2 -> Rust again -----------------------------------------------------------

start_app "$RUST_IMAGE_ID"
api_verify v2a rust v2b --cold v2b
assert_data_unchanged

echo "Community Applications digest rollback v2.5.3 -> rust -> v2.5.3 -> rust by image ID: OK"
