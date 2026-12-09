#!/usr/bin/env bash
# Owner-run cold-build qualification for the Rust candidate image
# (ADR-024 section 8, ADR-022 cold source build gate).
#
# Builds Dockerfile.rust from a `git archive` of one exact commit in a fresh
# disposable BuildKit builder (4 CPUs, 8 GiB RAM, no swap, empty cache),
# measures wall/CPU/memory/OOM from the builder cgroup, inspects the OCI
# tarball, then removes every Docker resource it created and prints one
# evidence block to paste into the pull request.
#
# Usage: scripts/rust-cold-build-qualify.sh [COMMIT_ISH] [--discard-artifacts]
#   COMMIT_ISH       Branch, tag, HEAD~n or short SHA resolved with git
#                    rev-parse (default: HEAD). A hand-typed full 40-hex
#                    SHA is refused; the revision always comes from git.
#   --discard-artifacts  Remove the work dir (logs and OCI tar) at the end.
#   BTH_COLD_CPUSET  cpuset for the builder (default: 0-3; four CPUs).
#
# Requires only bash, git, docker with buildx, coreutils and python3
# (host prerequisites: a stock Unraid 7 host ships neither git nor python3;
# install them, e.g. via the Python 3 and git plugins, before running).
# (standard library only, always run as `python3 -I`). No bc, jq or skopeo.
# The default builder and its cache are never touched; nothing is loaded
# into the local image store and nothing is pushed or pruned. On exit the
# trap removes only the builder this run created and verifies that no
# container, volume or builder with its name remains.
#
# No `set -e`: every step is checked explicitly so the evidence block is
# printed exactly once, on success and on failure alike.
set -u
umask 022

ARCHIVE_LIMIT_S=120
BUILD_LIMIT_S=1800
MEMORY_LIMIT_BYTES=8589934592 # 8 GiB

COMMIT_ARG=HEAD
COMMIT_SET=0
DISCARD=0
CPUSET=${BTH_COLD_CPUSET:-0-3}

# Evidence fields (filled as the run proceeds; "-" until known).
SHA=""
WORK=""
SRC=""
BUILDER=""
BUILDER_CREATED=0
BUILDKIT_IMAGE="-"
HOST_LINE="-"
CGROUP_DRIVER="-"
ARCHIVE_SECONDS="-"
ARCHIVE_BYTES="-"
BUILD_EXIT="-"
BUILD_WALL="-"
TOOLCHAIN_S="-"
CARGO_S="-"
CPU_SECONDS="-"
PEAK_BYTES="-"
SWAP_PEAK_BYTES="-"
OOM_VALUE="-"
OOM_KILL_VALUE="-"
CACHE_TOTAL="-"
FREE_BEFORE="-"
FREE_AFTER="-"
OCI_SHA256="-"
IMAGE_DIGEST="-"
LABEL_REVISION="-"
LABEL_ENGINE="-"
LABEL_ABI="-"
IMAGE_USER="-"
COMPRESSED_BYTES="-"
BINARIES_LINE="-"
PYTHON_PATHS_LINE="unknown"
CLEANUP_LINE="not run"
FAIL_REASON=""
CLEANUP_OK=1
EVIDENCE_PRINTED=0

log() { printf '%s\n' "$*" >&2; }

is_uint() {
    case ${1-} in
        '' | *[!0-9]*) return 1 ;;
        *) return 0 ;;
    esac
}

# Elapsed seconds between two `date +%s.%N` stamps, three decimals.
secs_diff() {
    python3 -I -c 'import sys; print(f"{float(sys.argv[2]) - float(sys.argv[1]):.3f}")' "$1" "$2" 2>/dev/null || printf -- '-'
}

# True when float $1 exceeds float $2.
py_float_gt() {
    python3 -I -c 'import sys; sys.exit(0 if float(sys.argv[1]) > float(sys.argv[2]) else 1)' "$1" "$2" 2>/dev/null
}

# Bytes available on the Docker root directory (DockerRootDir, else
# /var/lib/docker), or "unknown".
get_docker_free() {
    local rootdir avail
    rootdir=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || true)
    if [ -z "$rootdir" ] || [ "$rootdir" = "<no value>" ]; then
        rootdir=/var/lib/docker
    fi
    if [ ! -d "$rootdir" ]; then
        printf 'unknown\n'
        return 0
    fi
    avail=$(df -B1 --output=avail "$rootdir" 2>/dev/null | tail -n 1 | tr -d '[:space:]')
    if [ -z "$avail" ]; then
        avail=$(df -B1 "$rootdir" 2>/dev/null | tail -n 1 | awk '{print $4}')
    fi
    if [ -z "$avail" ]; then
        avail=unknown
    fi
    printf '%s\n' "$avail"
}

# Print the value for key $2 in a cgroup "key value" file ($1), or nothing.
read_cgroup_kv() {
    local file key line k v
    file=$1
    key=$2
    [ -f "$file" ] || return 0
    while IFS= read -r line; do
        k=${line%% *}
        v=${line#* }
        if [ "$k" = "$key" ]; then
            printf '%s\n' "$v"
            return 0
        fi
    done < "$file"
    return 0
}

print_evidence() {
    local peak_gib
    peak_gib="-"
    if is_uint "$PEAK_BYTES"; then
        peak_gib=$(python3 -I -c 'import sys; print(f"{int(sys.argv[1]) / 1073741824:.3f}")' "$PEAK_BYTES" 2>/dev/null || printf -- '-')
    fi
    printf 'Commit: %s\n' "${SHA:--}"
    printf 'Host: %s\n' "$HOST_LINE"
    printf 'Cohort: cpuset=%s, memory=8g, swap=0\n' "$CPUSET"
    printf 'BuildKit image: %s\n' "$BUILDKIT_IMAGE"
    printf 'Archive: %s s, %s bytes (limit %s s)\n' "$ARCHIVE_SECONDS" "$ARCHIVE_BYTES" "$ARCHIVE_LIMIT_S"
    printf 'Cold build wall time: %s s (limit %s s)   toolchain pull: %s s   cargo step: %s s\n' \
        "$BUILD_WALL" "$BUILD_LIMIT_S" "$TOOLCHAIN_S" "$CARGO_S"
    printf 'CPU seconds: %s   Peak RAM: %s GiB   Swap peak: %s bytes   OOM: oom=%s oom_kill=%s\n' \
        "$CPU_SECONDS" "$peak_gib" "$SWAP_PEAK_BYTES" "$OOM_VALUE" "$OOM_KILL_VALUE"
    printf 'Builder cache after build: %s   Docker free before/after: %s/%s bytes\n' \
        "$CACHE_TOTAL" "$FREE_BEFORE" "$FREE_AFTER"
    printf 'OCI archive sha256: %s   image digest: %s\n' "$OCI_SHA256" "$IMAGE_DIGEST"
    printf 'Labels: revision=%s engine=%s admin-abi=%s   User: %s   compressed layers: %s bytes\n' \
        "$LABEL_REVISION" "$LABEL_ENGINE" "$LABEL_ABI" "$IMAGE_USER" "$COMPRESSED_BYTES"
    printf 'Binaries: %s\n' "$BINARIES_LINE"
    printf 'Python paths in image: %s\n' "$PYTHON_PATHS_LINE"
    printf 'Cleanup verified: %s\n' "$CLEANUP_LINE"
    if [ -n "$FAIL_REASON" ]; then
        printf 'Result: FAIL (%s)\n' "$FAIL_REASON"
    else
        printf 'Result: PASS\n'
    fi
}

# Remove only this run's builder (its state volume goes
# with it), then verify no container, volume or builder with the builder
# name remains. Idempotent; also runs from the EXIT trap.
cleanup_builder_and_verify() {
    local leftovers c v
    leftovers=""
    if [ -n "$BUILDER" ]; then
        if [ "$BUILDER_CREATED" -eq 1 ]; then
            docker buildx rm -f "$BUILDER" >/dev/null 2>&1 || true
        fi
        if docker buildx inspect "$BUILDER" >/dev/null 2>&1; then
            leftovers="$leftovers builder:$BUILDER"
        fi
        c=$(docker ps -a --filter "name=$BUILDER" --format '{{.ID}}' 2>/dev/null | head -n 1)
        if [ -n "$c" ]; then
            leftovers="$leftovers container:$c"
        fi
        v=$(docker volume ls --filter "name=$BUILDER" --format '{{.Name}}' 2>/dev/null | head -n 1)
        if [ -n "$v" ]; then
            leftovers="$leftovers volume:$v"
        fi
    fi
    if [ -z "$leftovers" ]; then
        CLEANUP_LINE="builder/containers/volumes absent"
        CLEANUP_OK=1
    else
        CLEANUP_LINE="FAILED, still present:$leftovers"
        CLEANUP_OK=0
        if [ -z "$FAIL_REASON" ]; then
            FAIL_REASON="cleanup verification failed:$leftovers"
        fi
    fi
}

# Run cleanup, print the evidence block once, exit with $1 (or 1 on any
# recorded failure, including a failed cleanup).
finish_and_exit() {
    local want
    want=$1
    if [ "$EVIDENCE_PRINTED" -eq 0 ]; then
        cleanup_builder_and_verify
        print_evidence
        EVIDENCE_PRINTED=1
    fi
    if [ -n "$FAIL_REASON" ] || [ "$CLEANUP_OK" -ne 1 ]; then
        exit 1
    fi
    exit "$want"
}

fail_now() {
    FAIL_REASON=$1
    finish_and_exit 1
}

# First failure wins; later checks still run so the evidence stays complete.
set_fail() {
    if [ -z "$FAIL_REASON" ]; then
        FAIL_REASON=$1
    fi
}

# shellcheck disable=SC2329 # invoked indirectly via the EXIT trap below
on_exit() {
    local rc
    rc=$?
    if [ "$EVIDENCE_PRINTED" -eq 0 ]; then
        cleanup_builder_and_verify
        print_evidence
        EVIDENCE_PRINTED=1
    fi
    if [ "$DISCARD" -eq 1 ] && [ -n "$WORK" ] && [ -d "$WORK" ]; then
        log "Discarding artifacts: $WORK"
        rm -rf -- "$WORK"
    fi
    if [ -n "$FAIL_REASON" ] || [ "$CLEANUP_OK" -ne 1 ]; then
        exit 1
    fi
    exit "$rc"
}

trap on_exit EXIT
trap 'FAIL_REASON="interrupted by SIGINT"; finish_and_exit 130' INT
trap 'FAIL_REASON="interrupted by SIGTERM"; finish_and_exit 130' TERM
trap 'FAIL_REASON="interrupted by SIGHUP"; finish_and_exit 130' HUP

print_usage() {
    cat <<'EOF'
Usage: scripts/rust-cold-build-qualify.sh [COMMIT_ISH] [--discard-artifacts]

Cold-builds Dockerfile.rust from a git archive of COMMIT_ISH (default HEAD)
in a disposable 4-CPU / 8 GiB / no-swap BuildKit builder, inspects the OCI
tarball, cleans up, and prints one evidence block to paste into the PR.

Environment: BTH_COLD_CPUSET (default 0-3), TMPDIR (default /tmp).
Artifacts (logs, image.oci.tar, metadata.json) stay in the printed work
dir unless --discard-artifacts is given.
EOF
}

while [ $# -gt 0 ]; do
    case $1 in
        --discard-artifacts)
            DISCARD=1
            ;;
        -h | --help)
            print_usage
            EVIDENCE_PRINTED=1 # help is not a qualification run
            exit 0
            ;;
        --*)
            fail_now "unknown option: $1"
            ;;
        *)
            if [ "$COMMIT_SET" -eq 1 ]; then
                fail_now "unexpected extra argument"
            fi
            COMMIT_ARG=$1
            COMMIT_SET=1
            ;;
    esac
    shift
done

WORK=$(mktemp -d "${TMPDIR:-/tmp}/bth-coldbuild.XXXXXXXXXX" 2>/dev/null || true)
if [ -z "$WORK" ] || [ ! -d "$WORK" ]; then
    fail_now "cannot create work dir under \${TMPDIR:-/tmp}"
fi
chmod 0755 "$WORK" || true
SRC="$WORK/src"
mkdir -p "$WORK/logs" "$SRC" || fail_now "cannot create work dir layout in $WORK"
log "Work dir: $WORK"

for required in git docker python3 timeout df wc; do
    if ! command -v "$required" >/dev/null 2>&1; then
        fail_now "required tool not found: $required"
    fi
done

SERVER_VERSION=$(docker version --format '{{.Server.Version}}' 2>/dev/null || true)
CLIENT_VERSION=$(docker version --format '{{.Client.Version}}' 2>/dev/null || true)
if ! CGROUP_DRIVER=$(docker info --format '{{.CgroupDriver}}' 2>/dev/null); then
    fail_now "docker daemon unreachable (docker info failed)"
fi
if [ -z "$CGROUP_DRIVER" ] || [ "$CGROUP_DRIVER" = "<no value>" ]; then
    CGROUP_DRIVER="-"
fi
HOST_LINE="$(uname -srm), Docker server ${SERVER_VERSION:-unknown}, client ${CLIENT_VERSION:-unknown}, cgroup driver $CGROUP_DRIVER"

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel 2>/dev/null || true)
if [ -z "$REPO_ROOT" ]; then
    fail_now "script is not inside a git checkout"
fi
cd -- "$REPO_ROOT" || fail_now "cannot cd to repository root $REPO_ROOT"

if [ -z "$COMMIT_ARG" ]; then
    fail_now "empty commit-ish argument"
fi
case $COMMIT_ARG in
    *[!0-9a-fA-F]*)
        : # contains a non-hex character, so it cannot be a full SHA
        ;;
    *)
        if [ "${#COMMIT_ARG}" -eq 40 ] || [ "${#COMMIT_ARG}" -eq 64 ]; then
            fail_now "refusing hand-typed full SHA; pass a branch, tag, HEAD or short SHA"
        fi
        ;;
esac

if ! SHA=$(git rev-parse --verify "${COMMIT_ARG}^{commit}" 2>"$WORK/logs/revparse.log"); then
    fail_now "cannot resolve commit-ish '$COMMIT_ARG' with git rev-parse"
fi
SHA=$(git rev-parse "$SHA" 2>/dev/null || true)
case $SHA in
    *[!0-9a-f]*)
        fail_now "git rev-parse returned an unexpected revision value"
        ;;
esac
if [ "${#SHA}" -ne 40 ]; then
    fail_now "git rev-parse returned an unexpected revision value"
fi
log "Resolved commit: $SHA"

SUFFIX=$(python3 -I -c 'import secrets; print(secrets.token_hex(4))' 2>/dev/null || printf '%s%s' "$RANDOM" "$RANDOM")
BUILDER="bth-cold-${SHA:0:12}-${SUFFIX}"
log "Builder: $BUILDER (memory=8g, memory-swap=8g, cpuset-cpus=$CPUSET)"

log "Archiving $SHA (limit ${ARCHIVE_LIMIT_S} s) ..."
A_START=$(date +%s.%N)
timeout -k 30 "$ARCHIVE_LIMIT_S" git archive --format=tar "$SHA" > "$WORK/source.tar" 2> "$WORK/logs/archive.log"
ARC_RC=$?
A_END=$(date +%s.%N)
ARCHIVE_SECONDS=$(secs_diff "$A_START" "$A_END")
if [ -f "$WORK/source.tar" ]; then
    ARCHIVE_BYTES=$(wc -c < "$WORK/source.tar" | tr -d '[:space:]')
fi
if [ -z "$ARCHIVE_BYTES" ]; then
    ARCHIVE_BYTES="-"
fi
if [ "$ARC_RC" -ne 0 ]; then
    fail_now "git archive failed with exit $ARC_RC (see logs/archive.log)"
fi
if [ "$ARCHIVE_SECONDS" != "-" ] && py_float_gt "$ARCHIVE_SECONDS" "$ARCHIVE_LIMIT_S"; then
    fail_now "archive exceeded ${ARCHIVE_LIMIT_S} s limit (${ARCHIVE_SECONDS} s)"
fi

# Extract with stdlib python only (no tar binary assumed). Paths escaping
# the work dir and unsupported member types abort the run.
log "Extracting archive into $SRC ..."
python3 -I - "$WORK/source.tar" "$SRC" > "$WORK/logs/extract.log" 2>&1 <<'PYEOF'
import os, sys, tarfile
tar_path, dest_root = sys.argv[1], sys.argv[2]
root = os.path.abspath(dest_root)
os.makedirs(root, exist_ok=True)
def inside(p):
    return p == root or p.startswith(root + os.sep)
with tarfile.open(tar_path, "r:") as tf:
    for m in tf.getmembers():
        target = os.path.normpath(os.path.join(root, m.name))
        if not inside(target):
            raise SystemExit(f"unsafe tar path: {m.name!r}")
        if m.isdir():
            os.makedirs(target, exist_ok=True)
        elif m.isreg():
            os.makedirs(os.path.dirname(target), exist_ok=True)
            data = tf.extractfile(m).read()
            with open(target, "wb") as f:
                f.write(data)
            os.chmod(target, m.mode & 0o777)
        elif m.issym():
            resolved = os.path.normpath(os.path.join(os.path.dirname(target), m.linkname))
            if not inside(resolved):
                raise SystemExit(f"symlink escapes work dir: {m.name!r}")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.lexists(target):
                os.unlink(target)
            os.symlink(m.linkname, target)
        elif m.islnk():
            srcp = os.path.normpath(os.path.join(root, m.linkname))
            if not inside(srcp):
                raise SystemExit(f"hardlink escapes work dir: {m.name!r}")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.lexists(target):
                os.unlink(target)
            os.link(srcp, target)
        else:
            raise SystemExit(f"unsupported tar member {m.name!r} type={m.type!r}")
PYEOF
EXTRACT_RC=$?
if [ "$EXTRACT_RC" -ne 0 ]; then
    fail_now "extracting git archive failed with exit $EXTRACT_RC (see logs/extract.log)"
fi
if [ ! -f "$SRC/Dockerfile.rust" ]; then
    fail_now "Dockerfile.rust missing in git archive of resolved commit"
fi

FREE_BEFORE=$(get_docker_free)

log "Creating disposable builder $BUILDER ..."
if docker buildx inspect "$BUILDER" >/dev/null 2>&1; then
    fail_now "builder $BUILDER already exists; refusing to reuse or remove it"
fi
BUILDER_CREATED=1
docker buildx create --name "$BUILDER" --driver docker-container \
    --driver-opt "memory=8g,memory-swap=8g,cpuset-cpus=$CPUSET" --bootstrap \
    > "$WORK/logs/builder-create.log" 2>&1
CREATE_RC=$?
if [ "$CREATE_RC" -ne 0 ]; then
    fail_now "docker buildx create --bootstrap failed with exit $CREATE_RC (see logs/builder-create.log)"
fi

# Record the BuildKit image name and digest from the builder container.
CID=$(docker ps -a --filter "name=$BUILDER" --format '{{.ID}}' 2>/dev/null | head -n 1)
FULL_ID=""
IMAGE_REF=""
IMAGE_DIGEST_RAW=""
if [ -n "$CID" ] && [ "$(docker inspect -f '{{.Name}}' "$CID" 2>/dev/null)" != "/buildx_buildkit_${BUILDER}0" ]; then
    fail_now "builder container identity mismatch for $BUILDER"
fi
if [ -n "$CID" ]; then
    FULL_ID=$(docker inspect -f '{{.Id}}' "$CID" 2>/dev/null || true)
    IMAGE_REF=$(docker inspect -f '{{.Config.Image}}' "$CID" 2>/dev/null || true)
    if [ -n "$IMAGE_REF" ]; then
        IMAGE_DIGEST_RAW=$(docker image inspect -f '{{join .RepoDigests ","}}' "$IMAGE_REF" 2>/dev/null || true)
        if [ -z "$IMAGE_DIGEST_RAW" ] || [ "$IMAGE_DIGEST_RAW" = "<no value>" ]; then
            IMAGE_DIGEST_RAW=$(docker image inspect -f '{{.Id}}' "$IMAGE_REF" 2>/dev/null || true)
        fi
    fi
fi
if [ -z "$FULL_ID" ]; then
    fail_now "cannot locate buildkit container for builder $BUILDER"
fi
if [ -z "$IMAGE_REF" ]; then
    IMAGE_REF="unknown"
fi
if [ -z "$IMAGE_DIGEST_RAW" ] || [ "$IMAGE_DIGEST_RAW" = "<no value>" ]; then
    IMAGE_DIGEST_RAW="unknown"
fi
BUILDKIT_IMAGE="$IMAGE_REF $IMAGE_DIGEST_RAW"
log "BuildKit image: $BUILDKIT_IMAGE"

# Locate the container cgroup v2 dir. Unraid runs the cgroupfs driver, so
# the driver picks the preferred layout; the other layout is still tried.
SHORT_ID=${FULL_ID:0:12}
if [ "$CGROUP_DRIVER" = "cgroupfs" ]; then
    CG_CANDIDATES=(
        "/sys/fs/cgroup/docker/$FULL_ID"
        "/sys/fs/cgroup/system.slice/docker-$FULL_ID.scope"
        "/sys/fs/cgroup/docker/$SHORT_ID"
        "/sys/fs/cgroup/system.slice/docker-$SHORT_ID.scope"
    )
else
    CG_CANDIDATES=(
        "/sys/fs/cgroup/system.slice/docker-$FULL_ID.scope"
        "/sys/fs/cgroup/docker/$FULL_ID"
        "/sys/fs/cgroup/system.slice/docker-$SHORT_ID.scope"
        "/sys/fs/cgroup/docker/$SHORT_ID"
    )
fi
CG_DIR=""
for cand in "${CG_CANDIDATES[@]}"; do
    if [ -f "$cand/cpu.stat" ] && [ -f "$cand/memory.current" ]; then
        CG_DIR=$cand
        break
    fi
done
if [ -z "$CG_DIR" ]; then
    fail_now "buildkit cgroup v2 directory not found for container $FULL_ID (cgroup driver $CGROUP_DRIVER)"
fi
log "BuildKit cgroup: $CG_DIR"

CPU_BEFORE=$(read_cgroup_kv "$CG_DIR/cpu.stat" usage_usec)
if ! is_uint "$CPU_BEFORE"; then
    fail_now "cannot read cpu.stat usage_usec from $CG_DIR"
fi

log "Cold build (limit ${BUILD_LIMIT_S} s) ..."
B_START=$(date +%s.%N)
timeout -k 30 "$BUILD_LIMIT_S" docker buildx build --builder "$BUILDER" --platform linux/amd64 \
    -f "$SRC/Dockerfile.rust" --build-arg "BUILD_REVISION=$SHA" \
    --output "type=oci,dest=$WORK/image.oci.tar" \
    --metadata-file "$WORK/metadata.json" --progress plain "$SRC" \
    > "$WORK/logs/build.log" 2>&1
BUILD_EXIT=$?
B_END=$(date +%s.%N)
BUILD_WALL=$(secs_diff "$B_START" "$B_END")
log "Build exited $BUILD_EXIT after ${BUILD_WALL} s (log: $WORK/logs/build.log)."

CPU_AFTER=$(read_cgroup_kv "$CG_DIR/cpu.stat" usage_usec)
if is_uint "$CPU_BEFORE" && is_uint "$CPU_AFTER"; then
    CPU_SECONDS=$(python3 -I -c 'import sys; print(f"{(int(sys.argv[2]) - int(sys.argv[1])) / 1e6:.1f}")' "$CPU_BEFORE" "$CPU_AFTER" 2>/dev/null || printf -- '-')
fi
PEAK_BYTES=$(cat "$CG_DIR/memory.peak" 2>/dev/null | tr -d '[:space:]')
if ! is_uint "$PEAK_BYTES"; then
    PEAK_BYTES="-"
fi
SWAP_PEAK_BYTES=$(cat "$CG_DIR/memory.swap.peak" 2>/dev/null | tr -d '[:space:]')
if ! is_uint "$SWAP_PEAK_BYTES"; then
    SWAP_PEAK_BYTES="-"
fi
OOM_VALUE=$(read_cgroup_kv "$CG_DIR/memory.events" oom)
if [ -z "$OOM_VALUE" ]; then
    OOM_VALUE="-"
fi
OOM_KILL_VALUE=$(read_cgroup_kv "$CG_DIR/memory.events" oom_kill)
if [ -z "$OOM_KILL_VALUE" ]; then
    OOM_KILL_VALUE="-"
fi
FREE_AFTER=$(get_docker_free)

docker buildx du --builder "$BUILDER" > "$WORK/logs/cache-du.txt" 2>&1 || true
CACHE_TOTAL=$(grep '^Total:' "$WORK/logs/cache-du.txt" 2>/dev/null | head -n 1 | tr -s '[:space:]' ' ')
if [ -z "$CACHE_TOTAL" ]; then
    CACHE_TOTAL="unavailable (see logs/cache-du.txt)"
fi

# Per-step durations from the plain progress log: the rust toolchain pull
# ([build 1/6] FROM rust...) and the cargo RUN ([build 6/6] RUN ...cargo...).
python3 -I - "$WORK/logs/build.log" > "$WORK/logs/steps.txt" 2> "$WORK/logs/steps.err" <<'PYEOF'
import re, sys
lines = open(sys.argv[1], errors="replace").read().splitlines()
def done_seconds(step_id):
    pat = re.compile(r"^#" + re.escape(step_id) + r" DONE ([\d.]+)s\s*$")
    for line in lines:
        m = pat.match(line)
        if m:
            return m.group(1)
    return None
def find(pattern):
    for line in lines:
        m = re.match(pattern, line)
        if m:
            return m.group(1)
    return None
def show(name, step_id):
    val = done_seconds(step_id) if step_id else None
    print(f"{name}={val if val else '-'}")
toolchain_id = find(r"^#(\d+) \[build 1/6\] FROM .*rust") or find(r"^#(\d+) .*FROM .*rust:")
cargo_id = find(r"^#(\d+) \[build 6/6\] RUN .*cargo") or find(r"^#(\d+) .*RUN .*cargo build")
show("toolchain", toolchain_id)
show("cargo", cargo_id)
PYEOF
if [ -f "$WORK/logs/steps.txt" ]; then
    while IFS='=' read -r step_key step_val; do
        case $step_key in
            toolchain) TOOLCHAIN_S=$step_val ;;
            cargo) CARGO_S=$step_val ;;
        esac
    done < "$WORK/logs/steps.txt"
fi

if [ "$BUILD_EXIT" != "0" ]; then
    set_fail "docker buildx build exited $BUILD_EXIT (limit ${BUILD_LIMIT_S} s, see logs/build.log)"
fi
if [ "$BUILD_WALL" != "-" ] && py_float_gt "$BUILD_WALL" "$BUILD_LIMIT_S"; then
    set_fail "cold build exceeded ${BUILD_LIMIT_S} s limit (${BUILD_WALL} s)"
fi
if is_uint "$OOM_VALUE" && [ "$OOM_VALUE" -gt 0 ]; then
    set_fail "OOM events recorded (oom=$OOM_VALUE)"
fi
if is_uint "$OOM_KILL_VALUE" && [ "$OOM_KILL_VALUE" -gt 0 ]; then
    set_fail "OOM kills recorded (oom_kill=$OOM_KILL_VALUE)"
fi
if is_uint "$SWAP_PEAK_BYTES" && [ "$SWAP_PEAK_BYTES" -gt 0 ]; then
    set_fail "swap peak ${SWAP_PEAK_BYTES} bytes breached swap=0 cohort"
fi
if is_uint "$PEAK_BYTES" && [ "$PEAK_BYTES" -gt "$MEMORY_LIMIT_BYTES" ]; then
    set_fail "peak RAM ${PEAK_BYTES} bytes exceeded 8 GiB cohort"
fi
is_uint "$PEAK_BYTES" || set_fail "peak RAM measurement missing"
is_uint "$SWAP_PEAK_BYTES" || set_fail "swap peak measurement missing"
is_uint "$OOM_VALUE" || set_fail "OOM event measurement missing"
is_uint "$OOM_KILL_VALUE" || set_fail "OOM kill measurement missing"
[ "$CPU_SECONDS" != "-" ] || set_fail "CPU seconds measurement missing"
if ! is_uint "$FREE_BEFORE"; then
    set_fail "Docker storage measurement missing"
elif [ "$FREE_BEFORE" -lt 21474836480 ]; then
    set_fail "Docker storage below the 20 GiB cohort ($FREE_BEFORE bytes free)"
fi
if [ "$TOOLCHAIN_S" = "-" ] || [ "$CARGO_S" = "-" ]; then
    set_fail "could not parse toolchain/cargo step durations from build log"
fi

# Inspect the OCI tarball with stdlib python: tarball sha256, image digest
# from metadata.json, config User and labels, compressed layer bytes, the
# four runtime binaries, and any Python path in any layer.
if [ -f "$WORK/image.oci.tar" ] && [ -f "$WORK/metadata.json" ]; then
    log "Inspecting OCI tarball ..."
    python3 -I - "$WORK/image.oci.tar" "$WORK/metadata.json" \
        > "$WORK/logs/inspect.txt" 2> "$WORK/logs/inspect.err" <<'PYEOF'
import hashlib, io, json, sys, tarfile
tar_path, meta_path = sys.argv[1], sys.argv[2]
def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
print("sha256=" + sha256_file(tar_path))
with open(meta_path) as f:
    meta = json.load(f)
digest = meta.get("containerimage.digest") or (meta.get("containerimage.descriptor") or {}).get("digest") or ""
print("image_digest=" + digest)
def norm(name):
    while name.startswith("./"):
        name = name[2:]
    return name.lstrip("/")
def blob_name(d):
    algo, hexpart = d.split(":", 1)
    return f"blobs/{algo}/{hexpart}"
WANTED = ["app/bth-candidate", "app/bth-hub", "app/bt-admin", "app/bth-proxy-config"]
found = {}
python_paths = []
with tarfile.open(tar_path, "r:*") as outer:
    members = {norm(m.name): m for m in outer.getmembers() if m.isfile()}
    def read_member(name):
        return outer.extractfile(members[name]).read()
    index = json.loads(read_member("index.json"))
    manifest = json.loads(read_member(blob_name(index["manifests"][0]["digest"])))
    if "manifests" in manifest:
        pick = None
        for entry in manifest["manifests"]:
            if entry.get("platform", {}).get("architecture") == "amd64":
                pick = entry
                break
        if pick is None:
            pick = manifest["manifests"][0]
        manifest = json.loads(read_member(blob_name(pick["digest"])))
    cfg = json.loads(read_member(blob_name(manifest["config"]["digest"])))
    conf = cfg.get("config") or {}
    labels = conf.get("Labels") or {}
    print("user=" + (conf.get("User") or ""))
    print("revision=" + (labels.get("org.opencontainers.image.revision") or ""))
    print("engine=" + (labels.get("io.book-translator.engine") or ""))
    print("admin_abi=" + (labels.get("io.book-translator.admin-abi") or ""))
    layers = manifest.get("layers") or []
    print("compressed_layers_bytes=" + str(sum(l["size"] for l in layers)))
    for layer in layers:
        raw = read_member(blob_name(layer["digest"]))
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as lt:
            for mem in lt.getmembers():
                name = norm(mem.name)
                lname = name.lower()
                if "python" in lname or lname.endswith((".py", ".pyc")):
                    python_paths.append(name)
                if name in WANTED and mem.isfile():
                    data = lt.extractfile(mem).read()
                    found[name] = (mem.size, format(mem.mode & 0o7777, "04o"),
                                   hashlib.sha256(data).hexdigest())
                    if mem.size == 0 or not mem.mode & 0o100:
                        print("binary_bad=" + name)
for name in WANTED:
    if name in found:
        size, mode, sha = found[name]
        print(f"binary={name} {size} {mode} {sha}")
    else:
        print(f"binary_missing={name}")
print("python_path_count=" + str(len(python_paths)))
for p in python_paths:
    print("python_path=" + p)
PYEOF
    INSPECT_RC=$?
    if [ "$INSPECT_RC" -ne 0 ]; then
        set_fail "OCI inspection failed with exit $INSPECT_RC (see logs/inspect.err)"
    else
        BINARY_PARTS=""
        MISSING_PARTS=""
        PY_COUNT=0
        PY_LIST=""
        PY_SEEN=0
        while IFS= read -r iline; do
            ikey=${iline%%=*}
            ival=${iline#*=}
            if [ "$ikey" = "$iline" ]; then
                continue
            fi
            case $ikey in
                sha256) OCI_SHA256=$ival ;;
                image_digest) IMAGE_DIGEST=$ival ;;
                user) IMAGE_USER=$ival ;;
                revision) LABEL_REVISION=$ival ;;
                engine) LABEL_ENGINE=$ival ;;
                admin_abi) LABEL_ABI=$ival ;;
                compressed_layers_bytes) COMPRESSED_BYTES=$ival ;;
                binary)
                    if [ -n "$BINARY_PARTS" ]; then
                        BINARY_PARTS="$BINARY_PARTS; $ival"
                    else
                        BINARY_PARTS=$ival
                    fi
                    ;;
                binary_missing)
                    if [ -n "$MISSING_PARTS" ]; then
                        MISSING_PARTS="$MISSING_PARTS, $ival"
                    else
                        MISSING_PARTS=$ival
                    fi
                    ;;
                binary_bad) set_fail "empty or non-executable binary in image: $ival" ;;
                python_path_count) PY_COUNT=$ival ;;
                python_path)
                    PY_SEEN=$((PY_SEEN + 1))
                    if [ "$PY_SEEN" -le 3 ]; then
                        if [ -n "$PY_LIST" ]; then
                            PY_LIST="$PY_LIST, $ival"
                        else
                            PY_LIST=$ival
                        fi
                    fi
                    ;;
            esac
        done < "$WORK/logs/inspect.txt"
        if [ -n "$BINARY_PARTS" ]; then
            BINARIES_LINE=$BINARY_PARTS
        fi
        if [ -n "$MISSING_PARTS" ]; then
            set_fail "missing binaries in image: $MISSING_PARTS"
        fi
        if is_uint "$PY_COUNT"; then
            if [ "$PY_COUNT" -eq 0 ]; then
                PYTHON_PATHS_LINE="none"
            else
                PYTHON_PATHS_LINE="found $PY_COUNT: $PY_LIST"
                if [ "$PY_SEEN" -gt 3 ]; then
                    PYTHON_PATHS_LINE="$PYTHON_PATHS_LINE (+$((PY_SEEN - 3)) more)"
                fi
                set_fail "Python paths in image: $PY_LIST"
            fi
        else
            PYTHON_PATHS_LINE="unknown (inspection incomplete)"
            set_fail "Python path inspection incomplete"
        fi
        if [ "$LABEL_REVISION" != "$SHA" ]; then
            set_fail "label org.opencontainers.image.revision does not equal resolved commit"
        fi
        if [ "$IMAGE_USER" != "appuser" ]; then
            set_fail "unexpected image User '${IMAGE_USER:-missing}' (expected appuser)"
        fi
        if [ -z "$OCI_SHA256" ] || [ "$OCI_SHA256" = "-" ] || [ -z "$IMAGE_DIGEST" ] || [ "$IMAGE_DIGEST" = "-" ]; then
            set_fail "OCI archive sha256 or image digest missing"
        fi
        if [ "$LABEL_ENGINE" != "rust" ] || [ "$LABEL_ABI" != "1" ]; then
            set_fail "unexpected labels engine='${LABEL_ENGINE:-missing}' admin-abi='${LABEL_ABI:-missing}' (expected rust/1)"
        fi
    fi
else
    set_fail "OCI tarball or metadata missing (build did not produce image.oci.tar/metadata.json)"
fi

if [ -z "$OCI_SHA256" ]; then OCI_SHA256="-"; fi
if [ -z "$IMAGE_DIGEST" ]; then IMAGE_DIGEST="-"; fi
if [ -z "$LABEL_REVISION" ]; then LABEL_REVISION="-"; fi
if [ -z "$LABEL_ENGINE" ]; then LABEL_ENGINE="-"; fi
if [ -z "$LABEL_ABI" ]; then LABEL_ABI="-"; fi
if [ -z "$IMAGE_USER" ]; then IMAGE_USER="-"; fi
if [ -z "$COMPRESSED_BYTES" ]; then COMPRESSED_BYTES="-"; fi

log "Artifacts: $WORK (logs/, source.tar, image.oci.tar, metadata.json)"
if [ -n "$FAIL_REASON" ]; then
    finish_and_exit 1
else
    finish_and_exit 0
fi
