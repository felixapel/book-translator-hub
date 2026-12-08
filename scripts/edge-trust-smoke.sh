#!/usr/bin/env bash
# Candidate-only nginx/API and native Chromium contract fixtures.
set -euo pipefail

SMOKE_IMAGE="${1:?usage: edge-trust-smoke.sh IMAGE}"
SMOKE_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
# python-engine-only: edge_trust_smoke.py imports the Python image's own API
# (/app/server.py), HubConfig and proxy renderer and runs its nginx in one
# process, so FIXTURE_IMAGE has no separate role here and the rust image has
# nothing to run it against. Its nginx is the same apk pin; rendering is covered
# by the M4 proxy corpus.
ENGINE="$(docker image inspect "$SMOKE_IMAGE" \
    --format '{{with .Config.Labels}}{{index . "io.book-translator.engine"}}{{end}}')"
ENGINE="${ENGINE:-python}"
if [ "$ENGINE" != python ]; then
    echo "edge-trust smoke skipped: python-engine-only (engine=${ENGINE})" >&2
    exit 0
fi
docker run --rm --network none --read-only \
    --tmpfs /tmp:rw,noexec,nosuid,size=128m,uid=101,gid=102,mode=700 \
    --cap-drop ALL --security-opt no-new-privileges:true \
    --pids-limit 128 --memory 512m \
    --mount "type=bind,src=${SMOKE_ROOT}/tests,dst=/fixture,readonly" \
    --entrypoint python "$SMOKE_IMAGE" /fixture/integration/edge_trust_smoke.py
node "$SMOKE_ROOT/tests/integration/edge_trust_browser.cjs" "$SMOKE_IMAGE"
