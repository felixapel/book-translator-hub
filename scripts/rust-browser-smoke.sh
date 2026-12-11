#!/usr/bin/env bash
# Native Rust browser/session smoke (ADR-026 §2): drive Chromium through a
# TLS fixture edge into the Rust image's own retained nginx/proxy route and
# reader-session exchange. The Rust API/proxy roles launch the image's own
# entrypoint; FIXTURE_IMAGE (a Python image) hosts only the CWA reader
# fixture. Refuses non-Rust images the way edge-trust-smoke.sh refuses
# non-Python ones.
set -euo pipefail

SMOKE_IMAGE="${1:?usage: rust-browser-smoke.sh IMAGE PREFIX}"
SMOKE_PREFIX="${2:?usage: rust-browser-smoke.sh IMAGE PREFIX}"
if [[ ! "$SMOKE_PREFIX" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,48}$ ]]; then
    echo "invalid smoke prefix: $SMOKE_PREFIX" >&2
    exit 64
fi

for tool in python3 openssl curl docker node; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "rust browser smoke requires host tool: $tool" >&2
        exit 64
    fi
done

FIXTURE_IMAGE="${FIXTURE_IMAGE:-}"
if [ -z "$FIXTURE_IMAGE" ] || [ "$FIXTURE_IMAGE" = "$SMOKE_IMAGE" ]; then
    echo "FIXTURE_IMAGE must name a Python fixture image for the rust engine" >&2
    exit 64
fi
ENGINE="$(docker image inspect "$SMOKE_IMAGE" \
    --format '{{with .Config.Labels}}{{index . "io.book-translator.engine"}}{{end}}')"
ENGINE="${ENGINE:-python}"
if [ "$ENGINE" != rust ]; then
    echo "rust browser smoke requires the rust engine (engine=${ENGINE})" >&2
    exit 64
fi
FIXTURE_ENGINE="$(docker image inspect "$FIXTURE_IMAGE" \
    --format '{{with .Config.Labels}}{{index . "io.book-translator.engine"}}{{end}}')"
FIXTURE_ENGINE="${FIXTURE_ENGINE:-python}"
if [ "$FIXTURE_ENGINE" != python ]; then
    echo "FIXTURE_IMAGE must name a Python fixture image for the rust engine" >&2
    exit 64
fi
test "$(docker image inspect "$SMOKE_IMAGE" --format '{{.Config.User}}')" = "appuser"

SMOKE_ROOT="$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
CWA_CONTAINER="${SMOKE_PREFIX}-cwa"
API_CONTAINER="${SMOKE_PREFIX}-api"
PROXY_CONTAINER="${SMOKE_PREFIX}-proxy"
EDGE_CONTAINER="${SMOKE_PREFIX}-edge"
SMOKE_NETWORK="${SMOKE_PREFIX}-net"
SMOKE_VOLUME="${SMOKE_PREFIX}-data"
EDGE_DIR=""

remove_resources() {
    docker rm -f -v \
        "$EDGE_CONTAINER" "$PROXY_CONTAINER" "$API_CONTAINER" "$CWA_CONTAINER" \
        >/dev/null 2>&1 || true
    docker volume rm -f "$SMOKE_VOLUME" >/dev/null 2>&1 || true
    docker network rm "$SMOKE_NETWORK" >/dev/null 2>&1 || true
    if [ -n "$EDGE_DIR" ]; then
        rm -rf "$EDGE_DIR"
    fi
}

cleanup() {
    local status=$?
    trap - EXIT
    if [ "$status" -ne 0 ]; then
        echo "--- rust browser smoke diagnostics ---" >&2
        for container in "$EDGE_CONTAINER" "$PROXY_CONTAINER" "$API_CONTAINER" "$CWA_CONTAINER"; do
            echo "--- $container ---" >&2
            docker logs --tail 50 "$container" >&2 2>/dev/null || true
        done
    fi
    remove_resources
    exit "$status"
}
trap cleanup EXIT
remove_resources

STRONG_FIXTURE="${SMOKE_ROOT}/tests/python/test_cwa_strong_fixture.py"
BROWSER_FIXTURE="${SMOKE_ROOT}/tests/integration/rust_browser_fixture.py"
test -r "$STRONG_FIXTURE"
test -r "$BROWSER_FIXTURE"

# The __Host- proof is Secure, so the public origin must be a real HTTPS
# origin for the browser. A throwaway TLS edge (the Rust image's nginx with
# a fixture certificate) terminates HTTPS in front of the retained proxy;
# Chromium ignores only this fixture certificate. The edge publishes an
# ephemeral loopback port (`-p 127.0.0.1::8443`); `docker port` discovers
# it after the edge starts, so there is no bind-close-rebind race. The
# edge therefore starts before the API/proxy roles, whose
# BT_PUBLIC_ORIGIN needs the discovered port; its upstream resolves
# lazily through Docker's embedded DNS (see nginx.conf below).

EDGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/rust-browser-edge.XXXXXX")"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=127.0.0.1 \
    -addext subjectAltName=IP:127.0.0.1 \
    -keyout "$EDGE_DIR/tls.key" -out "$EDGE_DIR/tls.crt" >/dev/null 2>&1
cat > "$EDGE_DIR/nginx.conf" <<EOF
worker_processes 1;
error_log /dev/stderr warn;
pid /tmp/nginx.pid;
events { worker_connections 128; }
http {
    access_log off;
    client_body_temp_path /tmp/nginx/client_temp;
    proxy_temp_path /tmp/nginx/proxy_temp;
    fastcgi_temp_path /tmp/nginx/fastcgi_temp;
    uwsgi_temp_path /tmp/nginx/uwsgi_temp;
    scgi_temp_path /tmp/nginx/scgi_temp;
    server {
        listen 8443 ssl;
        server_name 127.0.0.1;
        ssl_certificate /edge/tls.crt;
        ssl_certificate_key /edge/tls.key;
        location / {
            # Variable upstream + resolver: nginx resolves the proxy
            # container name per request, so the edge may start first.
            resolver 127.0.0.11 valid=5s ipv6=off;
            set \$bt_proxy_upstream "http://${PROXY_CONTAINER}:8080";
            proxy_pass \$bt_proxy_upstream;
            proxy_http_version 1.1;
            proxy_set_header Host \$http_host;
            proxy_set_header X-Forwarded-For \$remote_addr;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header Upgrade \$http_upgrade;
            proxy_set_header Connection "";
        }
    }
}
EOF
# The edge container runs as the host uid/gid (below), so the throwaway
# key only needs owner access: 0700 directory, 0400 files.
chmod 0700 "$EDGE_DIR"
chmod 0400 "$EDGE_DIR/tls.key" "$EDGE_DIR/tls.crt" "$EDGE_DIR/nginx.conf"

docker network create "$SMOKE_NETWORK" >/dev/null
docker volume create "$SMOKE_VOLUME" >/dev/null

sandbox=(
    --read-only
    --tmpfs "/tmp:rw,noexec,nosuid,size=64m,uid=101,gid=102,mode=700"
    --cap-drop ALL
    --security-opt no-new-privileges:true
    --pids-limit 128 --memory 512m
)

# Reader fixture (native strong session + minimal reader pages), Python only.
docker run -d --name "$CWA_CONTAINER" --network "$SMOKE_NETWORK" \
    "${sandbox[@]}" \
    --mount "type=bind,src=${STRONG_FIXTURE},dst=/fixture/test_cwa_strong_fixture.py,readonly" \
    --mount "type=bind,src=${BROWSER_FIXTURE},dst=/fixture/rust_browser_fixture.py,readonly" \
    --entrypoint python \
    "$FIXTURE_IMAGE" /fixture/rust_browser_fixture.py >/dev/null

cwa_ready=false
for _ in $(seq 1 30); do
    if docker exec "$CWA_CONTAINER" python -c \
        'import socket; socket.create_connection(("127.0.0.1", 8083), 1).close()' \
        >/dev/null 2>&1; then
        cwa_ready=true
        break
    fi
    sleep 1
done
if [ "$cwa_ready" != true ]; then
    echo "CWA reader fixture did not become ready" >&2
    exit 1
fi

# TLS fixture edge in front of the retained proxy route. It starts first
# (its upstream resolves lazily) so the ephemeral port is known before the
# API/proxy roles are configured with the public origin. It runs as the
# host uid/gid — fixture material only — so the 0700/0400 TLS files stay
# owner-only; the API/proxy roles below still run as the image's appuser.
docker run -d --name "$EDGE_CONTAINER" --network "$SMOKE_NETWORK" \
    --user "$(id -u):$(id -g)" \
    --read-only --tmpfs "/tmp:rw,noexec,nosuid,size=64m,uid=$(id -u),gid=$(id -g),mode=700" \
    --cap-drop ALL --security-opt no-new-privileges:true \
    --pids-limit 128 --memory 256m \
    -p "127.0.0.1::8443" \
    --mount "type=bind,src=${EDGE_DIR},dst=/edge,readonly" \
    --entrypoint /bin/sh "$SMOKE_IMAGE" -c \
    'mkdir -p /tmp/nginx/client_temp /tmp/nginx/proxy_temp /tmp/nginx/fastcgi_temp /tmp/nginx/uwsgi_temp /tmp/nginx/scgi_temp; exec nginx -c /edge/nginx.conf -e /dev/stderr -g "daemon off;"' \
    >/dev/null

EDGE_PORT=""
for _ in $(seq 1 30); do
    mapped_port="$(docker port "$EDGE_CONTAINER" 8443/tcp 2>/dev/null || true)"
    if [ -n "$mapped_port" ]; then
        EDGE_PORT="${mapped_port##*:}"
        break
    fi
    sleep 1
done
if [ -z "$EDGE_PORT" ]; then
    echo "TLS edge did not publish a loopback port" >&2
    exit 1
fi
PUBLIC_ORIGIN="https://127.0.0.1:${EDGE_PORT}"

# Rust API in reader_session mode, launched by the image's own entrypoint.
docker run -d --name "$API_CONTAINER" --network "$SMOKE_NETWORK" \
    "${sandbox[@]}" \
    --mount "type=volume,source=${SMOKE_VOLUME},target=/app/data" \
    -e BT_ROLE=api \
    -e BT_AUTH_MODE=reader_session \
    -e BT_READER_TYPE=cwa \
    -e "BT_READER_AUTH_URL=http://${CWA_CONTAINER}:8083/ajax/emailstat" \
    -e BT_READER_VERSION=4.0.6 \
    -e BT_READER_CONTRACT_VERSION=cwa-epub-v1 \
    -e BT_READER_CONNECTOR_ID=00000000-0000-4000-8000-000000000001 \
    -e "BT_PUBLIC_ORIGIN=${PUBLIC_ORIGIN}" \
    -e "BT_ALLOWED_ORIGINS=${PUBLIC_ORIGIN}" \
    -e BT_SESSION_KEY_PATH=/app/data/reader_session_key \
    -e "BT_TRUSTED_PROXY_HOST=${PROXY_CONTAINER}" \
    "$SMOKE_IMAGE" >/dev/null

# Rust retained proxy (executes the image entrypoint's proxy role), serving
# the reader-session browser contract.
docker run -d --name "$PROXY_CONTAINER" --network "$SMOKE_NETWORK" \
    "${sandbox[@]}" \
    -e BT_ROLE=proxy \
    -e BT_READER_TYPE=cwa \
    -e "BT_READER_UPSTREAM=http://${CWA_CONTAINER}:8083" \
    -e "BT_API_UPSTREAM=http://${API_CONTAINER}:8390" \
    -e "BT_PUBLIC_ORIGIN=${PUBLIC_ORIGIN}" \
    -e BT_READER_VERSION=4.0.6 \
    -e BT_READER_CONTRACT_VERSION=cwa-epub-v1 \
    -e BT_BROWSER_AUTH_MODE=reader_session \
    -e BT_BROWSER_CREDENTIALS=same-origin \
    "$SMOKE_IMAGE" >/dev/null

ready=false
for _ in $(seq 1 30); do
    if curl -ksf "https://127.0.0.1:${EDGE_PORT}/bt-api/ping" >/dev/null 2>&1; then
        ready=true
        break
    fi
    sleep 1
done
if [ "$ready" != true ]; then
    echo "Rust retained proxy did not become ready through the TLS edge" >&2
    exit 1
fi
# Capture before matching: under pipefail, curl piped to grep -q can SIGPIPE-fail.
bt_config="$(curl -ksf "https://127.0.0.1:${EDGE_PORT}/bt-config.json")" \
    || { echo "retained proxy did not render the reader_session browser contract" >&2; exit 1; }
case "$bt_config" in
    *reader_session*) ;;
    *) echo "retained proxy did not render the reader_session browser contract" >&2; exit 1 ;;
esac

node "$SMOKE_ROOT/tests/integration/rust_browser_smoke.cjs" "$PUBLIC_ORIGIN"

echo "native Rust browser session over the retained proxy: OK"
