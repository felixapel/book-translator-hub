#!/usr/bin/env bash
# ADR-023: run the frozen legacy in-image commands (what an operator at or
# before v2.5.3 sends) and the bt-admin ABI 1 commands against one built image.
set -euo pipefail
cd "$(dirname "$0")/.."

SMOKE_IMAGE="${1:?usage: admin-abi-smoke.sh IMAGE PREFIX}"
SMOKE_PREFIX="${2:?usage: admin-abi-smoke.sh IMAGE PREFIX}"
[[ "$SMOKE_PREFIX" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,48}$ ]] || exit 64
# Only the runtime image is used here; FIXTURE_IMAGE is accepted for a uniform
# CI call but no Python fixture is needed. ENGINE selects the legacy comparison.
ENGINE="$(docker image inspect "$SMOKE_IMAGE" \
    --format '{{with .Config.Labels}}{{index . "io.book-translator.engine"}}{{end}}')"
ENGINE="${ENGINE:-python}"
case "$ENGINE" in
    python|rust) ;;
    *) echo "unsupported runtime engine label: $ENGINE" >&2; exit 64 ;;
esac

CONTAINER="${SMOKE_PREFIX}-admin"
WORK_DIR=""

cleanup() {
    docker rm -f -v "$CONTAINER" >/dev/null 2>&1 || true
    if [ -n "$WORK_DIR" ]; then
        docker run --rm --user 0:0 --entrypoint /bin/sh \
            --mount "type=bind,src=${WORK_DIR},dst=/work" \
            "$SMOKE_IMAGE" -c 'rm -rf /work/* /work/.[!.]* /work/..?*' \
            >/dev/null 2>&1 || true
        rmdir "$WORK_DIR" >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT
cleanup

# The runner owns the parent, so cleanup can remove the 101-owned trees.
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/bt-admin-smoke.XXXXXX")"
DATA_DIR="$WORK_DIR/hub"
mkdir -p "$DATA_DIR/cwa" "$DATA_DIR/kavita" "$WORK_DIR/split"
head -c 32 /dev/urandom > "$DATA_DIR/cwa/reader_session_key"
head -c 32 /dev/urandom > "$DATA_DIR/kavita/reader_session_key"
docker run -d --name "$CONTAINER" --network none --read-only --tmpfs /tmp \
    --mount type=volume,target=/app/data \
    -e BT_ROLE=api -e BT_AUTH_MODE=token -e BT_API_TOKEN=admin-abi-smoke-synthetic-token \
    "$SMOKE_IMAGE" >/dev/null

python3 - "$SMOKE_IMAGE" "$CONTAINER" "$DATA_DIR" "$WORK_DIR/split" "$(cat VERSION)" "$ENGINE" <<'PY'
import subprocess
import sys
import time
from pathlib import Path

from btctl_docker import DockerCLI, DockerCommandError, runtime_image_contract

image, container, data, split, version, engine = sys.argv[1:]
data, split = Path(data), Path(split)
legacy = DockerCLI()
admin = DockerCLI()
inspected = admin.inspect_image(image)
assert runtime_image_contract(inspected["Config"]["Labels"]) == (engine, ("1",))
running = admin.inspect_container(container)
assert running["Image"] == inspected["Id"]
assert container in admin._admin_containers and admin._admin_image(image) == inspected["Id"]
if engine == "rust":
    # The frozen legacy argv runs Python inside the image; the rust image has
    # none, so the legacy comparison is skipped and every call below goes
    # through bt-admin ABI 1 (the label-selected path).
    legacy = admin

for docker in (legacy, admin):
    docker.probe_image_version(image, version)
    try:
        docker.probe_image_version(image, version + "-not")
    except DockerCommandError:
        pass
    else:
        raise SystemExit("image version mismatch was accepted")

# One path prepares the tree; the other must accept it, and the reverse.
readers = ("cwa", "kavita")
for writer, reader in ((legacy, admin), (admin, legacy)):
    writer.prepare_hub_data_directory(image, data, readers)
    reader.verify_hub_data_directory(image, data, readers)
    assert reader.inspect_hub_data_credentials(image, data, readers) == {"cwa": True, "kavita": True}

# Split data: one path prepares the bind, the other removes the API-owned key.
def install_runtime_key():
    """Write a 101-owned 0600 key as the runtime would (prepare-data leaves 0640)."""
    subprocess.run(
        ["docker", "run", "--rm", "--user", "0:0", "--entrypoint", "/bin/sh",
         "--mount", f"type=bind,src={split},dst=/data", image, "-ec",
         "head -c 32 /dev/urandom > /data/reader_session_key; "
         "chown 101 /data/reader_session_key; chmod 0600 /data/reader_session_key"],
        check=True, capture_output=True, timeout=60,
    )

for writer, remover in ((legacy, admin), (admin, legacy)):
    install_runtime_key()
    writer.prepare_data_directory(image, split)
    assert split.stat().st_mode & 0o7777 == 0o2750 and split.stat().st_uid == 101
    install_runtime_key()
    remover.remove_data_credential(image, split, "reader_session_key")
    assert not (split / "reader_session_key").exists()

admin.remove_hub_data_credentials(image, data, ("cwa",))
assert legacy.inspect_hub_data_credentials(image, data, readers) == {"cwa": False, "kavita": True}
legacy.remove_hub_data_credentials(image, data, ("kavita",))
assert admin.inspect_hub_data_credentials(image, data, readers) == {"cwa": False, "kavita": False}

deadline = time.monotonic() + 60
while True:
    try:
        for docker in (legacy, admin):
            docker.probe_http(container, "http://127.0.0.1:8390/ping")
        break
    except DockerCommandError:
        if time.monotonic() > deadline:
            raise
        time.sleep(1)
for docker in (legacy, admin):
    docker.probe_sqlite(container, "/app/data/translations.db")
    try:
        docker.probe_auth(container, "http://127.0.0.1:8390/ping")
    except DockerCommandError:
        pass
    else:
        raise SystemExit("a 200 response passed the auth probe")
print("legacy and bt-admin ABI 1 commands agree on the built image"
      if engine == "python" else "bt-admin ABI 1 commands pass on the rust image")
PY
