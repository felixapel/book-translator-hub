#!/usr/bin/env bash
# ADR-024 inventory gate: the Rust runtime image contains no Python and only
# the compiled runtime, the overlay assets and the nginx configuration in /app.
set -euo pipefail

IMAGE="${1:?usage: rust-image-inventory.sh IMAGE}"

labels="$(docker image inspect "$IMAGE" --format \
    '{{index .Config.Labels "io.book-translator.engine"}} {{index .Config.Labels "io.book-translator.admin-abi"}} {{.Config.User}}')"
test "$labels" = "rust 1 appuser"

inventory() {
    docker run --rm --network none --read-only --user 0:0 --entrypoint /bin/sh \
        "$IMAGE" -c "$1"
}

python_files="$(inventory 'find / -xdev \( -iname "*python*" -o -name site-packages -o -name "*.py" -o -name "*.pyc" -o -name "*gunicorn*" \) -print')"
if [ -n "$python_files" ]; then
    echo "Rust image contains Python artifacts:" >&2
    printf '%s\n' "$python_files" >&2
    exit 1
fi

# Modes follow the checkout, as COPY in the v2 Dockerfile does:
# static/translator.css is committed executable (100755).
expected="$(cat <<'LIST'
/app 755 0:0 d
/app/VERSION 644 0:0 f
/app/bt-admin 755 0:0 f
/app/bth-candidate 755 0:0 f
/app/bth-hub 755 0:0 f
/app/bth-proxy-config 755 0:0 f
/app/data 700 101:102 d
/app/docker-entrypoint.sh 755 0:0 f
/app/proxy 755 0:0 d
/app/proxy/nginx-main.conf 644 0:0 f
/app/proxy/nginx.conf.template 644 0:0 f
/app/static 755 0:0 d
/app/static/loader.js 644 0:0 f
/app/static/translator.css 755 0:0 f
/app/static/translator.js 644 0:0 f
LIST
)"
actual="$(inventory 'find /app | sort | while read -r path; do
    kind=f; [ -d "$path" ] && kind=d
    printf "%s %s %s %s\n" "$path" "$(stat -c %a "$path")" "$(stat -c %u:%g "$path")" "$kind"
done')"
if [ "$actual" != "$expected" ]; then
    echo "Rust image /app inventory differs from the allowlist:" >&2
    diff <(printf '%s\n' "$expected") <(printf '%s\n' "$actual") >&2 || true
    exit 1
fi
inventory '/app/bth-candidate --version >/dev/null && nginx -v 2>&1 | grep -qx "nginx version: nginx/1.30.8"'
echo "Rust image inventory: Python-free, /app allowlist and nginx pin OK"
