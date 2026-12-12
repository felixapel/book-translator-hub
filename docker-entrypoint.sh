#!/bin/sh
# Non-root runtime dispatcher for API, proxy, or legacy combined mode.
set -eu
umask 027

# Normalize ports: support PORT, API_PORT, BT_API_PORT and BT_PROXY_PORT, PROXY_PORT
PORT="${PORT:-${API_PORT:-${BT_API_PORT:-8390}}}"
BT_PROXY_PORT="${BT_PROXY_PORT:-${PROXY_PORT:-8080}}"
API_PORT="$PORT"
PROXY_PORT="$BT_PROXY_PORT"
BT_ROLE="${BT_ROLE:-auto}"
BT_UI_VERSION="$(cat /app/VERSION 2>/dev/null || echo dev)"
BT_UI_ASSET_HASHES="$(sha256sum /app/static/loader.js /app/static/translator.js /app/static/translator.css)"
BT_UI_ASSET_SUFFIX="$(printf '%s\n' "$BT_UI_ASSET_HASHES" | sha256sum | cut -c1-12)"
BT_UI_VERSION="${BT_UI_VERSION}-${BT_UI_ASSET_SUFFIX}"

# Reader upstream normalization: support CWA_URL, CALIBRE_WEB_URL, KAVITA_URL, etc.
CWA_URL="${CWA_URL:-${CALIBRE_WEB_URL:-${CALIBRE_URL:-${CWA_UPSTREAM:-${BT_CWA_READER_UPSTREAM:-}}}}}"
KAVITA_URL="${KAVITA_URL:-${KAVITA_UPSTREAM:-${BT_KAVITA_READER_UPSTREAM:-}}}"
BT_READER_UPSTREAM="${BT_READER_UPSTREAM:-${CWA_UPSTREAM:-${CWA_URL:-${KAVITA_URL:-}}}}"

# Auto-detect reader type if not explicitly configured
if [ -z "${BT_READER_TYPE:-}" ]; then
    if [ -n "$KAVITA_URL" ] && [ -z "$CWA_URL" ]; then
        BT_READER_TYPE="kavita"
    else
        BT_READER_TYPE="cwa"
    fi
fi

# Local LLM URL aliases & normalization
BT_LOCAL_URL="${BT_LOCAL_URL:-${LOCAL_LLM_URL:-${LOCAL_URL:-${VLLM_URL:-${OLLAMA_URL:-}}}}}"
if [ -n "$BT_LOCAL_URL" ]; then
    case "$BT_LOCAL_URL" in
        */v1/chat/completions) ;;
        */v1/chat/completions/) BT_LOCAL_URL="${BT_LOCAL_URL%/}" ;;
        */v1) BT_LOCAL_URL="${BT_LOCAL_URL}/chat/completions" ;;
        */v1/) BT_LOCAL_URL="${BT_LOCAL_URL}chat/completions" ;;
        *://*)
            # Appending is only safe when nothing follows the authority:
            # a bare origin, with or without a trailing slash, port or
            # portless, IPv6 bracket literal included. Anything else keeps
            # its exact spelling for the API to reject fail-closed by name.
            origin="${BT_LOCAL_URL%/}"
            case "${origin#*://}" in
                */*) ;;
                *) BT_LOCAL_URL="${origin}/v1/chat/completions" ;;
            esac
            ;;
    esac
    export BT_LOCAL_URL
fi

# Auto-derive auth endpoints if missing. The upstream base may carry a
# trailing slash; strip it per concatenation so the derived URL keeps a
# single path slash.
if [ "${BT_AUTH_MODE:-token}" = "cwa_session" ] && [ -z "${BT_CWA_AUTH_URL:-}" ] && [ -n "$BT_READER_UPSTREAM" ]; then
    BT_CWA_AUTH_URL="${BT_READER_UPSTREAM%/}/ajax/emailstat"
    export BT_CWA_AUTH_URL
fi

if [ "${BT_AUTH_MODE:-token}" = "reader_session" ] && [ -z "${BT_READER_AUTH_URL:-}" ] && [ -n "$BT_READER_UPSTREAM" ]; then
    if [ "$BT_READER_TYPE" = "kavita" ]; then
        BT_READER_AUTH_URL="${BT_READER_UPSTREAM%/}/api/Account"
    else
        BT_READER_AUTH_URL="${BT_READER_UPSTREAM%/}/ajax/emailstat"
    fi
    export BT_READER_AUTH_URL
fi


export PORT API_PORT BT_API_PORT BT_PROXY_PORT PROXY_PORT BT_ROLE BT_UI_VERSION     BT_READER_UPSTREAM BT_READER_TYPE CWA_URL KAVITA_URL

if [ "$BT_ROLE" = "auto" ]; then
    if [ -n "${BT_READER_UPSTREAM:-${CWA_UPSTREAM:-}}" ]; then
        BT_ROLE="all"
    else
        BT_ROLE="api"
    fi
    export BT_ROLE
fi

case "$BT_ROLE" in
    api|proxy|all|hub) ;;
    *)
        echo "[entrypoint] ERROR: BT_ROLE must be api, proxy, all, hub, or auto" >&2
        exit 64
        ;;
esac

if [ "$BT_ROLE" = "hub" ]; then
    exec python /app/hub_runtime.py
fi

if [ "$BT_ROLE" = "all" ]; then
    export BT_TRUSTED_PROXIES="${BT_TRUSTED_PROXIES:-127.0.0.1/32}"
fi

validate_ports() {
    for port_spec in "PORT=$PORT" "BT_PROXY_PORT=$BT_PROXY_PORT"; do
        port_name="${port_spec%%=*}"
        port_value="${port_spec#*=}"
        case "$port_value" in
            ''|*[!0-9]*|??????*)
                echo "[entrypoint] ERROR: $port_name must be a decimal port from 1 to 65535" >&2
                exit 78
                ;;
        esac
        if [ "$port_value" -lt 1 ] || [ "$port_value" -gt 65535 ]; then
            echo "[entrypoint] ERROR: $port_name must be a decimal port from 1 to 65535" >&2
            exit 78
        fi
    done
}

validate_network_list() {
    list_name="$1"
    list_value="$2"
    [ -n "$list_value" ] || return 0
    if ! python3 -c 'import ipaddress,sys; [ipaddress.ip_network(c, strict=False) for c in sys.argv[1].split(",") if c.strip()] or True' "$list_value" >/dev/null 2>&1; then
        echo "[entrypoint] ERROR: $list_name must be a comma-separated list of IP networks" >&2
        exit 78
    fi
}

validate_trusted_proxies() {
    validate_network_list BT_TRUSTED_PROXIES "${BT_TRUSTED_PROXIES:-}"
    if [ "${BT_AUTH_MODE:-token}" = "forwarded" ]; then
        validate_network_list BT_IDENTITY_TRUSTED_PROXIES "${BT_IDENTITY_TRUSTED_PROXIES:-}"
    fi
}

check_data_dir() {
    if [ ! -d /app/data ]; then
        echo "[entrypoint] ERROR: /app/data is missing" >&2
        exit 78
    fi
    data_mode="$(stat -c %a /app/data 2>/dev/null || true)"
    case "$data_mode" in
        700|750|2700|2750) ;;
        *)
            echo "[entrypoint] ERROR: /app/data must have private mode 0700 or 2750" >&2
            exit 78
            ;;
    esac
    probe="/app/data/.write-probe.$$"
    if ! (umask 027 && : > "$probe") 2>/dev/null; then
        echo "[entrypoint] ERROR: /app/data must be writable by uid 101 gid 102" >&2
        exit 78
    fi
    rm -f "$probe"
}

validate_api_auth() {
    mode="${BT_AUTH_MODE:-token}"
    case "$mode" in
        token)
            if [ -z "${BT_API_TOKEN:-}" ]; then
                echo "[entrypoint] ERROR: BT_API_TOKEN is required when BT_AUTH_MODE=token" >&2
                exit 78
            fi
            ;;
        cwa_session)
            if [ -z "${BT_CWA_AUTH_URL:-}" ]; then
                echo "[entrypoint] ERROR: BT_CWA_AUTH_URL is required when BT_AUTH_MODE=cwa_session" >&2
                exit 78
            fi
            ;;
        reader_session)
            if [ -z "${BT_READER_TYPE:-}" ] \
                || [ -z "${BT_READER_AUTH_URL:-}" ] \
                || [ -z "${BT_READER_VERSION:-}" ] \
                || [ -z "${BT_READER_CONNECTOR_ID:-}" ] \
                || [ -z "${BT_PUBLIC_ORIGIN:-}" ] \
                || [ -z "${BT_SESSION_KEY_PATH:-}" ]; then
                echo "[entrypoint] ERROR: reader_session configuration is incomplete" >&2
                exit 78
            fi
            ;;
        forwarded)
            if [ -z "${BT_IDENTITY_TRUSTED_PROXIES:-}" ]; then
                echo "[entrypoint] ERROR: BT_IDENTITY_TRUSTED_PROXIES is required when BT_AUTH_MODE=forwarded" >&2
                exit 78
            fi
            ;;
        disabled)
            if [ "${BT_ALLOW_INSECURE_AUTH:-false}" != "true" ]; then
                echo "[entrypoint] ERROR: disabled auth requires BT_ALLOW_INSECURE_AUTH=true" >&2
                exit 78
            fi
            echo "[entrypoint] WARNING: authentication disabled; development only" >&2
            ;;
        *)
            echo "[entrypoint] ERROR: unsupported BT_AUTH_MODE: $mode" >&2
            exit 78
            ;;
    esac
}

initialize_cache() {
    if ! python -c 'from cache import init_db; init_db()' >/dev/null 2>&1; then
        echo "[entrypoint] ERROR: cache database initialization failed" >&2
        exit 78
    fi
}

configure_proxy() {
    BT_READER_UPSTREAM="${BT_READER_UPSTREAM:-${CWA_UPSTREAM:-}}"
    BT_READER_TYPE="${BT_READER_TYPE:-cwa}"
    if [ -z "$BT_READER_UPSTREAM" ]; then
        echo "[entrypoint] ERROR: BT_READER_UPSTREAM is required for the proxy role" >&2
        exit 64
    fi
    BT_API_UPSTREAM="${BT_API_UPSTREAM:-http://127.0.0.1:${PORT}}"
    BT_CWA_MAX_BODY_SIZE="${BT_CWA_MAX_BODY_SIZE:-2g}"
    # CWA's configurable reverse-proxy login header is an authentication
    # credential. The injection proxy is not an identity authority, so it
    # always removes that client-supplied header before forwarding to CWA.
    BT_CWA_IDENTITY_HEADER="${BT_CWA_IDENTITY_HEADER:-Remote-User}"
    export BT_API_UPSTREAM BT_CWA_MAX_BODY_SIZE BT_CWA_IDENTITY_HEADER \
        BT_READER_UPSTREAM BT_READER_TYPE

    if [ -L /tmp/nginx ]; then
        echo "[entrypoint] ERROR: /tmp/nginx must not be a symlink" >&2
        exit 78
    fi
    mkdir -p \
        /tmp/nginx/client_temp \
        /tmp/nginx/proxy_temp \
        /tmp/nginx/fastcgi_temp \
        /tmp/nginx/uwsgi_temp \
        /tmp/nginx/scgi_temp
    chmod 700 /tmp/nginx
    python /app/proxy/render_config.py \
        /app/proxy/nginx.conf.template /tmp/nginx/proxy.conf \
        /tmp/nginx/browser-config.json
    nginx -t -c /app/proxy/nginx-main.conf -e /dev/stderr
}

# The combined role's nginx reaches the API on loopback; nothing else may.
# Gunicorn must outlive the requests it serves: keep the worker timeout
# above the request deadline so a wedged worker is only reaped after the
# API has already failed the request itself. Only plain whole seconds
# derive a value: POSIX shells read leading-zero integers as octal, so
# zero-padded spellings (08, 090) fall back to the stock floor instead
# of aborting on an arithmetic syntax error; the API still parses them
# as decimal, and anything malformed fails closed by name at import.
worker_timeout=120
case "${BT_REQUEST_DEADLINE_SECONDS:-}" in
    *[!0-9]*|0[0-9]*) ;;
    ?*)
        worker_timeout=$((BT_REQUEST_DEADLINE_SECONDS + 30))
        [ "$worker_timeout" -ge 120 ] || worker_timeout=120
        ;;
esac
start_api() {
    gunicorn --bind "127.0.0.1:${PORT}" --workers 1 --threads 8 \
        --worker-tmp-dir /dev/shm \
        --timeout "$worker_timeout" \
        --graceful-timeout "$((worker_timeout + 60))" server:app
}

start_proxy() {
    nginx -c /app/proxy/nginx-main.conf -e /dev/stderr -g 'daemon off;'
}

case "$BT_ROLE" in
    api)
        check_data_dir
        validate_ports
        validate_trusted_proxies
        validate_api_auth
        initialize_cache
        echo "[entrypoint] API role on :${PORT}"
        exec gunicorn --bind "0.0.0.0:${PORT}" --workers 1 --threads 8 \
            --worker-tmp-dir /dev/shm \
            --timeout "$worker_timeout" \
            --graceful-timeout "$((worker_timeout + 60))" server:app
        ;;
    proxy)
        validate_ports
        configure_proxy
        echo "[entrypoint] proxy role on :${BT_PROXY_PORT} -> ${BT_READER_UPSTREAM}"
        exec nginx -c /app/proxy/nginx-main.conf -e /dev/stderr -g 'daemon off;'
        ;;
esac

# Legacy one-container compatibility. It is non-root, but the recommended
# topology uses two role-specific containers so each has its own health and
# restart lifecycle.
check_data_dir
validate_ports
validate_trusted_proxies
validate_api_auth
initialize_cache
configure_proxy
echo "[entrypoint] combined role: API 127.0.0.1:${PORT}, proxy :${BT_PROXY_PORT}"
start_api &
API_PID=$!
start_proxy &
NGINX_PID=$!

# One shared stop budget for both children (signalled together), above
# the API child's own drain allowance; expiry is a logged forced kill.
stop_budget=$((worker_timeout + 90))

wait_bounded() {
    while kill -0 "$1" 2>/dev/null && [ "$stop_budget" -gt 0 ]; do
        sleep 1
        stop_budget=$((stop_budget - 1))
    done
    if kill -0 "$1" 2>/dev/null; then
        echo "[entrypoint] event=forced_kill name=$2 budget=$((worker_timeout + 90))" >&2
        kill -KILL "$1" 2>/dev/null || true
    fi
    wait "$1" 2>/dev/null || true
}

stop_children() {
    stop_budget=$((worker_timeout + 90))
    # gunicorn always gets SIGTERM: that is its graceful-drain signal.
    # nginx only drains on the deliberate stop ("$1" = drain); when a
    # child already died ("$1" = fast) there is nothing left to drain,
    # and an active reader passthrough could hold a QUIT drain open
    # indefinitely with no docker stop grace period pending, so nginx
    # gets a fast TERM there too.
    kill -TERM "$API_PID" 2>/dev/null || true
    case "${1:-fast}" in
        drain) kill -QUIT "$NGINX_PID" 2>/dev/null || true ;;
        *) kill -TERM "$NGINX_PID" 2>/dev/null || true ;;
    esac
    wait_bounded "$API_PID" api
    wait_bounded "$NGINX_PID" nginx
}

shutdown() {
    stop_children drain
    exit 0
}
trap shutdown TERM INT

while :; do
    if ! kill -0 "$API_PID" 2>/dev/null; then
        echo "[entrypoint] gunicorn exited; stopping combined container" >&2
        stop_children fast
        exit 1
    fi
    if ! kill -0 "$NGINX_PID" 2>/dev/null; then
        echo "[entrypoint] nginx exited; stopping combined container" >&2
        stop_children fast
        exit 1
    fi
    sleep 5 &
    wait $! || true
done
