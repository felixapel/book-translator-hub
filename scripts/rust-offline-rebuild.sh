#!/usr/bin/env bash
# Exact-revision retention and replay for the Rust, Python and operator images.
# See docs/maintainers/rust-runtime-parity.md for the approval and host boundary.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
mode="${1:-}"
case "$mode" in
    prepare) ;;
    verify|rebuild-offline) : "${BTH_RETAINED_SHA256SUMS_SHA256:?external digest required}" ;;
    *) echo "usage: $0 prepare|verify|rebuild-offline" >&2; exit 2 ;;
esac
: "${BTH_RETAINED_DIR:?absolute external bundle directory required}"
: "${BTH_BUILDKIT_IMAGE:?approved digest-pinned BuildKit image required}"
RETAINED="$BTH_RETAINED_DIR"
if [[ ! "$RETAINED" =~ ^/[a-zA-Z0-9._/-]+$ || "$(realpath -m "$RETAINED")" != "$RETAINED" ||
      "$RETAINED/" == "$PWD/"* || "$RETAINED" == / ]]; then
    echo "expected a canonical external retained directory" >&2
    exit 2
fi
SHA="$(git rev-parse HEAD)"
SHA12="${SHA:0:12}"
WORK="$(mktemp -d /var/tmp/bth-offline-work.XXXXXX)"
BUILDERS=()

cleanup_builder() {
    local name="$1" b
    local -a keep=()
    docker buildx rm -f "$name" >/dev/null 2>&1 || true
    if docker ps -a --format '{{.Names}}' | grep -qx "buildx_buildkit_${name}0"; then
        echo "WARNING: builder container still present: $name" >&2
    fi
    for b in ${BUILDERS[@]+"${BUILDERS[@]}"}; do
        if [ "$b" != "$name" ]; then keep+=("$b"); fi
    done
    BUILDERS=()
    if [ "${#keep[@]}" -gt 0 ]; then BUILDERS=("${keep[@]}"); fi
}

cleanup() {
    local rc=$?
    trap - EXIT INT TERM
    local b
    for b in ${BUILDERS[@]+"${BUILDERS[@]}"}; do
        cleanup_builder "$b" || true
    done
    case "$WORK" in
        /var/tmp/bth-offline-work.*) rm -rf -- "$WORK" ;;
        *) echo "refusing to remove unexpected work dir: $WORK" >&2 ;;
    esac
    exit "$rc"
}
trap cleanup EXIT INT TERM

builder_cid() {
    docker ps -aq --filter "name=buildx_buildkit_$1" | head -n 1
}

builder_peak() {
    local cid
    cid="$(builder_cid "$1")"
    if [ -z "$cid" ]; then echo unknown; return; fi
    docker exec "$cid" cat /sys/fs/cgroup/memory.peak 2>/dev/null || echo unknown
}

builder_limits() {
    local cid
    cid="$(builder_cid "$1")"
    if [ -z "$cid" ]; then echo "unknown"; return; fi
    docker inspect --format \
        'network={{.HostConfig.NetworkMode}} memory={{.HostConfig.Memory}} memory_swap={{.HostConfig.MemorySwap}} cpuset={{.HostConfig.CpusetCpus}} image={{.Image}}' \
        "$cid" 2>/dev/null || echo unknown
}


SRC="$WORK/source"
mkdir "$SRC"
git archive "$SHA" | tar -xf - -C "$SRC"
VERSION="$(tr -d '[:space:]' <"$SRC/VERSION")"
HELPER="$SRC/scripts/rust-offline-oci.py"
inputs() {
    local action=$1
    shift
    python3 "$SRC/scripts/retained_inputs.py" "$action" "$SRC" "$SHA" "$BTH_BUILDKIT_IMAGE" "$RETAINED" "$@"
}
check_layouts() {
    python3 "$HELPER" check "$RETAINED"/oci/{rustbuilder,alpinebase,pythonbase}
}
inputs capture-plan >"$WORK/plan"
if [ "$mode" != prepare ]; then
    inputs verify "$BTH_RETAINED_SHA256SUMS_SHA256"
    check_layouts
    echo "retained inputs verified for $SHA"
    if [ "$mode" = verify ]; then exit 0; fi
fi

# Evidence is never a mutable subdirectory of the approved inputs.
EVIDENCE="$(mktemp -d "/var/tmp/bth-evidence-$SHA12.XXXXXX")"
echo "mode=$mode revision=$SHA evidence=$EVIDENCE"
limits="memory=8g,memory-swap=8g,cpuset-cpus=0-3"
constrained=(--rm --platform linux/amd64 --cpuset-cpus=0-3 --memory=8g --memory-swap=8g)
owner="$(id -u):$(id -g)"

new_builder() {
    local name="$1" network="$2" opts="$limits"
    if [ "$network" = offline ]; then opts="network=none,$opts"; fi
    docker buildx create --name "$name" --driver docker-container \
        --driver-opt "image=$BUILDKIT_ID,$opts" >/dev/null
    BUILDERS+=("$name")
    docker buildx inspect "$name" --bootstrap >/dev/null
    local actual expected="memory=8589934592 memory_swap=8589934592 cpuset=0-3 image=$BUILDKIT_ID"
    actual="$(builder_limits "$name")"
    if [[ "$actual" != "network="*" $expected" ||
          ( "$network" = offline && "$actual" != "network=none $expected" ) ]]; then
        echo "unexpected builder identity or limits: $actual" >&2
        exit 1
    fi
    echo "$name $actual" >>"$EVIDENCE/limits.txt"
}

capture() {
    # Never overwrite or resume a partial capture.
    mkdir "$RETAINED"
    mkdir "$RETAINED"/{oci,apk,wheels} "$WORK"/{export,vendor-stage}
    docker pull --platform linux/amd64 "$BTH_BUILDKIT_IMAGE"
    BUILDKIT_ID="$(docker image inspect --format '{{.Id}}' "$BTH_BUILDKIT_IMAGE")"
    printf '%s\n' "$BUILDKIT_ID" >"$RETAINED/buildkit.id"
    docker image save -o "$RETAINED/buildkit.tar" "$BUILDKIT_ID"
    local builder="bth-export-$SHA12-$$-$RANDOM" kind group ref pins
    local -a packages
    new_builder "$builder" online
    while read -r kind group ref pins; do
        if [ "$kind" = base ]; then
            printf 'FROM %s\n' "$ref" >"$WORK/Dockerfile.export"
            docker buildx build --builder "$builder" --platform linux/amd64 \
                --provenance=false --sbom=false --no-cache \
                --output "type=oci,tar=false,dest=$RETAINED/oci/$group" \
                -f "$WORK/Dockerfile.export" "$WORK/export"
        else
            mkdir "$RETAINED/apk/$group"
            read -ra packages <<<"$pins"
            docker run "${constrained[@]}" -v "$RETAINED/apk/$group:/out" "$ref" \
                sh -ec 'cd /out; apk update; apk fetch --recursive "$@"' sh "${packages[@]}"
        fi
    done <"$WORK/plan"
    cleanup_builder "$builder"
    check_layouts

    local python_ref rust_ref
    python_ref="$(awk '$2 == "pythonbase" {print $3}' "$WORK/plan")"
    rust_ref="$(awk '$2 == "rustbuilder" {print $3}' "$WORK/plan")"
    docker run "${constrained[@]}" --user "$owner" -v "$SRC/requirements:/locks:ro" \
        -v "$RETAINED/wheels:/out" "$python_ref" python3 -m pip download --disable-pip-version-check \
        --no-cache-dir --require-hashes --only-binary=:all: -r /locks/requirements.txt -d /out
    docker run "${constrained[@]}" -e HOST_OWNER="$owner" \
        -v "$SRC/rust-runtime:/source/rust-runtime:ro" -v "$WORK/vendor-stage:/out" \
        "$rust_ref" sh -ec 'cd /source/rust-runtime
            cargo vendor --locked --versioned-dirs /out/vendor
            chown -R "$HOST_OWNER" /out/vendor' >"$EVIDENCE/vendor.log" 2>&1
    grep -m1 -oE '/usr/local/cargo/registry/src/index\.crates\.io-[0-9a-f]+' \
        "$EVIDENCE/vendor.log" >"$RETAINED/registry-src-path.txt"
    tar --sort=name --numeric-owner --owner=0 --group=0 --mtime='2020-01-01 00:00:00 UTC' \
        -C "$WORK/vendor-stage" -cf - vendor | gzip -n >"$RETAINED/vendor.tar.gz"
}

build_one() {
    local profile="$1" label="$2" source="$SRC" file builder="bth-$1-$2-$SHA12-$$-$RANDOM"
    local start settings=() network=online
    case "$profile" in
        rust) file=Dockerfile.rust ;;
        python) file=Dockerfile ;;
        operator) file=Dockerfile.btctl; settings+=(--target operator) ;;
    esac
    file="$SRC/$file"
    if [ "$label" != online ]; then
        network=offline
        source="$WORK/offline"
        file="$EVIDENCE/Dockerfile.$profile"
        settings+=(--network=none)
        if [ "$profile" = rust ]; then
            settings+=(--build-context "rustbuilder=oci-layout://$RETAINED/oci/rustbuilder"
                       --build-context "alpinebase=oci-layout://$RETAINED/oci/alpinebase")
        else
            settings+=(--build-context "pythonbase=oci-layout://$RETAINED/oci/pythonbase")
        fi
    fi
    new_builder "$builder" "$network"
    start=$SECONDS
    docker buildx build --builder "$builder" --platform linux/amd64 --no-cache \
        --provenance=false --sbom=false --build-arg BUILD_VERSION="$VERSION" --build-arg BUILD_REVISION="$SHA" \
        --build-arg BTCTL_SOURCE_VERSION="$VERSION" --build-arg BTCTL_SOURCE_REVISION="$SHA" \
        --output "type=oci,dest=$WORK/image.tar" "${settings[@]}" -f "$file" "$source" \
        >"$EVIDENCE/$profile-$label.log" 2>&1
    echo "$profile $label seconds=$((SECONDS - start)) peak_bytes=$(builder_peak "$builder")" \
        | tee -a "$EVIDENCE/results.txt"
    cleanup_builder "$builder"
    inputs targets "$profile" >"$WORK/targets"
    local -a targets
    mapfile -t targets <"$WORK/targets"
    python3 "$HELPER" extract "$WORK/image.tar" "$WORK/extract-$profile-$label" \
        "${targets[@]}" >"$EVIDENCE/$profile-$label.txt"
    rm -f -- "$WORK/image.tar"
}

profiles=(python operator rust)
if [ "$mode" = prepare ]; then
    capture
    for profile in "${profiles[@]}"; do
        build_one "$profile" online
        cp "$EVIDENCE/$profile-online.txt" "$RETAINED/reference-$profile.txt"
    done
    anchor="$(inputs seal)"
    inputs verify "$anchor"
else
    anchor="$BTH_RETAINED_SHA256SUMS_SHA256"
    BUILDKIT_ID="$(cat "$RETAINED/buildkit.id")"
fi
# The isolated host must already have the exact saved BuildKit image. Never
# import images into an operator's daemon as a side effect of verification.
if [ "$(docker image inspect --format '{{.Id}}' "$BUILDKIT_ID")" != "$BUILDKIT_ID" ]; then
    echo "approved BuildKit image missing from this host" >&2
    exit 1
fi
inputs recipes "$EVIDENCE"
mkdir "$WORK/offline"
git archive "$SHA" | tar -xf - -C "$WORK/offline"
# Reserve a fresh subtree. Development ignores such as *.db can otherwise
# drop a vendored crate fixture and invalidate Cargo's directory checksums.
mkdir "$WORK/offline/retained"
printf '\n!retained/\n!retained/**\n' >>"$WORK/offline/.dockerignore"
cp -R "$RETAINED"/{apk,wheels} "$EVIDENCE/cargo-config.toml" "$WORK/offline/retained/"
tar --no-same-owner -xzf "$RETAINED/vendor.tar.gz" -C "$WORK/offline/retained"
for profile in "${profiles[@]}"; do
    build_one "$profile" offline1
    build_one "$profile" offline2
    diff -u "$EVIDENCE/$profile-offline1.txt" "$EVIDENCE/$profile-offline2.txt"
    diff -u "$RETAINED/reference-$profile.txt" "$EVIDENCE/$profile-offline1.txt"
done
inputs verify "$anchor"
printf 'revision=%s\nbuildkit=%s\nsha256sums_sha256=%s\n' "$SHA" "$BUILDKIT_ID" "$anchor" \
    | tee "$EVIDENCE/summary.txt"
echo "cold build comparison passed for the recorded targets"
