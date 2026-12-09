#!/usr/bin/env bash
# Qualify the Python-free Rust image (Dockerfile.rust) offline rebuild:
# retain checksummed inputs outside the repo, rebuild with a
# network-disabled builder twice, build the real Dockerfile.rust online
# once on an equivalent capped builder, and compare the four binaries.
#
# See ADR-022 (Cold source build / Fallback) and the "Retain the
# digest-pinned ..." paragraph in docs/maintainers/rust-runtime-parity.md.
# The vendor tree is placed at the registry src path the online build
# uses, so dependency paths (CARGO_MANIFEST_DIR, panic locations) match
# the online build instead of coming from a separate vendor prefix.
#
# Usage: scripts/rust-offline-rebuild.sh
#   BTH_RETAINED_DIR  retained bundle dir (default /var/tmp/bth-retained-<sha12>)
#   BTH_RETAINED_SHA256SUMS_SHA256  expected sha256 of the bundle's SHA256SUMS,
#                     recorded outside the bundle (the summary prints it).
#                     Without it the manifest only certifies itself.
# A complete retained bundle is verified and reused; a partial one is
# refused (remove it explicitly). Exit 0 only if both offline builds are
# self-reproducible and identical to the online build.
set -euo pipefail

cd "$(dirname "$0")/.."
SHA="$(git rev-parse HEAD)"
SHA12="${SHA:0:12}"
VERSION="$(tr -d '[:space:]' <VERSION)"
RETAINED="${BTH_RETAINED_DIR:-/var/tmp/bth-retained-$SHA12}"
HELPER="scripts/rust-offline-oci.py"
WORK="$(mktemp -d /var/tmp/bth-offline-work.XXXXXX)"
BUILDERS=()
# Binaries produced by `cargo build --package bth-candidate --bins`,
# compared as app/<name> inside the exported images.
BINARIES=(bth-candidate bth-hub bt-admin bth-proxy-config)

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
        'network={{.HostConfig.NetworkMode}} memory={{.HostConfig.Memory}} memory_swap={{.HostConfig.MemorySwap}} cpuset={{.HostConfig.CpusetCpus}}' \
        "$cid" 2>/dev/null || echo unknown
}

for tool in docker python3 tar gzip sha256sum git; do
    command -v "$tool" >/dev/null || { echo "missing tool: $tool" >&2; exit 1; }
done
docker info >/dev/null
python3 "$HELPER" diffstat /dev/null /dev/null >/dev/null 2>&1 || \
    { echo "helper $HELPER not runnable" >&2; exit 1; }

echo "commit=$SHA version=$VERSION"
echo "retained=$RETAINED work=$WORK"

mkdir -p "$WORK/src-offline" "$WORK/src-online" "$WORK/export-context"
git archive "$SHA" | tar -x -C "$WORK/src-offline"
git archive "$SHA" | tar -x -C "$WORK/src-online"
test -f "$WORK/src-online/Dockerfile.rust"
test -f "$WORK/src-online/rust-runtime/Cargo.lock"

FROM_REFS="$(sed -nE 's/^FROM[[:space:]]+([^[:space:]]+).*/\1/p' \
    "$WORK/src-online/Dockerfile.rust")"
BUILDER_REF="$(printf '%s\n' "$FROM_REFS" | sed -n '1p')"
RUNTIME_REF="$(printf '%s\n' "$FROM_REFS" | sed -n '2p')"
case "$BUILDER_REF:$RUNTIME_REF" in
    *@sha256:*@sha256:*) ;;
    *) echo "expected two digest-pinned FROM refs, got: $BUILDER_REF $RUNTIME_REF" >&2; exit 1 ;;
esac

APK_PINS="$(awk '
    /^RUN apk add/ { inapk=1; next }
    inapk {
        line = $0
        gsub(/\\/, "", line)
        n = split(line, parts, /[[:space:]]+/)
        for (i = 1; i <= n; i++) {
            if (parts[i] ~ /=/) print parts[i]
        }
        if ($0 !~ /\\$/) exit
    }' "$WORK/src-online/Dockerfile.rust")"
test -n "$APK_PINS"
while IFS= read -r pin; do
    case "$pin" in
        *[!A-Za-z0-9+_./:=~-]*|"") echo "unsafe apk pin: $pin" >&2; exit 1 ;;
    esac
done <<EOF
$APK_PINS
EOF
APK_PINS_JOINED=""
while IFS= read -r pin; do
    [ -n "$pin" ] || continue
    if [ -n "$APK_PINS_JOINED" ]; then APK_PINS_JOINED="$APK_PINS_JOINED $pin"
    else APK_PINS_JOINED="$pin"; fi
done <<EOF
$APK_PINS
EOF

TOOLCHAIN_CHANNEL="$(sed -nE 's/^channel[[:space:]]*=[[:space:]]*"([^"]+)".*/\1/p' \
    "$WORK/src-online/rust-runtime/rust-toolchain.toml" | head -n 1)"
test -n "$TOOLCHAIN_CHANNEL"
# The rustup proxies in the builder image honour rust-toolchain.toml and
# try to download its rustfmt/clippy components before running cargo.
# The offline Dockerfile pins RUSTUP_TOOLCHAIN to the toolchain already
# installed in the retained builder image, which skips that sync;
# `cargo build` does not use the lint components. See the parity guide.
RUSTUP_TOOLCHAIN_PINNED="$TOOLCHAIN_CHANNEL-x86_64-unknown-linux-musl"
CARGO_LOCK_SHA256="$(sha256sum "$WORK/src-online/rust-runtime/Cargo.lock" | cut -d' ' -f1)"

echo "builder_ref=$BUILDER_REF"
echo "runtime_ref=$RUNTIME_REF"
echo "apk_pins: $APK_PINS_JOINED"

# --- retain inputs (or verify and reuse a complete bundle) -----------------
reuse=0
if [ -f "$RETAINED/SHA256SUMS" ] && [ -f "$RETAINED/vendor.tar.gz" ]; then
    echo "verifying retained bundle in $RETAINED"
    (cd "$RETAINED" && sha256sum -c SHA256SUMS >/dev/null) || {
        echo "retained bundle checksums FAILED: $RETAINED" >&2; exit 1; }
    # Every consumed input must be listed: no unlisted apk or OCI file.
    listed="$(cd "$RETAINED" && awk '{print $2}' SHA256SUMS | LC_ALL=C sort)"
    present="$(cd "$RETAINED" && find vendor.tar.gz oci apk base-images.txt \
        registry-src-path.txt cargo-config.toml \( -type f -o -type l \) | LC_ALL=C sort)"
    if [ "$listed" != "$present" ]; then
        echo "retained bundle has files missing from SHA256SUMS: $RETAINED" >&2
        exit 1
    fi
    # The manifest certifies itself; anchor it from outside when given.
    if [ -n "${BTH_RETAINED_SHA256SUMS_SHA256:-}" ]; then
        got="$(sha256sum "$RETAINED/SHA256SUMS" | cut -d' ' -f1)"
        if [ "$got" != "$BTH_RETAINED_SHA256SUMS_SHA256" ]; then
            echo "SHA256SUMS digest $got != BTH_RETAINED_SHA256SUMS_SHA256" >&2
            exit 1
        fi
    fi
    python3 "$HELPER" check "$RETAINED/oci/rust-builder" \
        "$RETAINED/oci/alpine-runtime" >/dev/null
    # A reused bundle must match the pins Dockerfile.rust declares now.
    for want in "builder=$BUILDER_REF" "runtime=$RUNTIME_REF" "apk_pins=$APK_PINS_JOINED" \
        "cargo_lock_sha256=$CARGO_LOCK_SHA256"; do
        if ! grep -qxF -- "$want" "$RETAINED/base-images.txt"; then
            echo "retained bundle does not match current pin: $want" >&2
            echo "use a fresh BTH_RETAINED_DIR for these pins" >&2
            exit 1
        fi
    done
    reuse=1
    echo "retained bundle verified, reusing it"
elif [ -e "$RETAINED" ] && [ -n "$(ls -A "$RETAINED" 2>/dev/null)" ]; then
    echo "retained dir exists but is incomplete: $RETAINED" >&2
    echo "inspect and remove it explicitly, then rerun" >&2
    exit 1
fi

if [ "$reuse" -eq 0 ]; then
    mkdir -p "$RETAINED/oci" "$RETAINED/apk" "$RETAINED/vendor-stage"

    # Cargo vendor bundle, in the pinned builder image (throwaway run).
    echo "cargo vendor (pinned builder image) ..."
    if ! docker run --rm --cpuset-cpus=0-3 --memory=8g --memory-swap=8g \
        --name "bth-vendor-$SHA12-$$" \
        -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
        -v "$WORK/src-online/rust-runtime:/source/rust-runtime:ro" \
        -v "$RETAINED/vendor-stage:/out" \
        "$BUILDER_REF" sh -c '
            cd /source/rust-runtime \
            && cargo vendor --locked --versioned-dirs /out/vendor \
            && chown -R "$HOST_UID:$HOST_GID" /out/vendor
        ' >"$WORK/vendor.log" 2>&1; then
        tail -n 50 "$WORK/vendor.log" >&2
        exit 1
    fi
    REGISTRY_SRC_PATH="$(grep -m1 -oE '/[^[:space:]]+/registry/src/index\.crates\.io-[0-9a-f]+' \
        "$WORK/vendor.log" || true)"
    if [ -z "$REGISTRY_SRC_PATH" ]; then
        echo "could not parse registry src path from vendor log" >&2
        exit 1
    fi
    printf '%s\n' "$REGISTRY_SRC_PATH" >"$RETAINED/registry-src-path.txt"
    echo "registry_src_path=$REGISTRY_SRC_PATH"

    # Deterministic tar of the vendored tree (sorted, owner 0, fixed mtime).
    tar --sort=name --numeric-owner --owner=0 --group=0 \
        --mtime='2020-01-01 00:00:00 UTC' \
        -C "$RETAINED/vendor-stage" -cf - vendor \
        | gzip -n >"$RETAINED/vendor.tar.gz.tmp"
    mv "$RETAINED/vendor.tar.gz.tmp" "$RETAINED/vendor.tar.gz"
    rm -rf -- "$RETAINED/vendor-stage"

    # Both digest-pinned base images as OCI layouts, via a disposable
    # builder. Nothing is loaded into the default image store.
    export_builder="bth-export-$SHA12-$$-$RANDOM"
    docker buildx create --name "$export_builder" \
        --driver docker-container \
        --driver-opt memory=8g,memory-swap=8g,cpuset-cpus=0-3 >/dev/null
    BUILDERS+=("$export_builder")
    docker buildx inspect "$export_builder" --bootstrap >/dev/null 2>&1 || true
    for spec in "rust-builder $BUILDER_REF" "alpine-runtime $RUNTIME_REF"; do
        name="${spec%% *}"
        ref="${spec#* }"
        echo "exporting $name from $ref"
        printf 'FROM %s\n' "$ref" >"$WORK/Dockerfile.export-$name"
        if ! docker buildx build --builder "$export_builder" \
            --platform linux/amd64 --provenance=false --sbom=false \
            --output "type=oci,tar=false,dest=$RETAINED/oci/$name" \
            -f "$WORK/Dockerfile.export-$name" \
            "$WORK/export-context" >"$WORK/export-$name.log" 2>&1; then
            tail -n 50 "$WORK/export-$name.log" >&2
            exit 1
        fi
        python3 "$HELPER" check "$RETAINED/oci/$name"
    done
    cleanup_builder "$export_builder"

    # Alpine runtime packages: fetch the exact Dockerfile.rust pins
    # (plus their dependencies) inside the pinned runtime image.
    echo "apk fetch (pinned runtime image) ..."
    mkdir -p "$RETAINED/apk-stage"
    if ! docker run --rm --cpuset-cpus=0-3 --memory=8g --memory-swap=8g \
        --name "bth-apk-$SHA12-$$" \
        -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
        -e APK_PINS="$APK_PINS_JOINED" \
        -v "$RETAINED/apk-stage:/out" \
        "$RUNTIME_REF" sh -c '
            mkdir -p /out/apk && cd /out/apk \
            && apk update >/dev/null \
            && apk fetch --recursive $APK_PINS \
            && chown -R "$HOST_UID:$HOST_GID" /out/apk
        ' >"$WORK/apk-fetch.log" 2>&1; then
        tail -n 50 "$WORK/apk-fetch.log" >&2
        exit 1
    fi
    while IFS= read -r pin; do
        [ -n "$pin" ] || continue
        pkg="${pin%%=*}"; ver="${pin#*=}"
        if [ ! -f "$RETAINED/apk-stage/apk/$pkg-$ver.apk" ]; then
            echo "apk fetch did not retain pinned package: $pin" >&2; exit 1
        fi
    done <<EOF
$APK_PINS
EOF
    mv "$RETAINED/apk-stage/apk"/*.apk "$RETAINED/apk/"
    rm -rf -- "$RETAINED/apk-stage"

    cat >"$RETAINED/base-images.txt" <<EOF
builder=$BUILDER_REF
runtime=$RUNTIME_REF
commit=$SHA
apk_pins=$APK_PINS_JOINED
cargo_lock_sha256=$CARGO_LOCK_SHA256
EOF

    REGISTRY_SRC_PATH="$(cat "$RETAINED/registry-src-path.txt")"
    cat >"$RETAINED/cargo-config.toml" <<EOF
[source.crates-io]
replace-with = "vendored-sources"
[source.vendored-sources]
directory = "$REGISTRY_SRC_PATH"
EOF

    (cd "$RETAINED" && find vendor.tar.gz oci apk base-images.txt \
        registry-src-path.txt cargo-config.toml -type f \
        | LC_ALL=C sort | xargs sha256sum >SHA256SUMS)
    if [ -n "${BTH_RETAINED_SHA256SUMS_SHA256:-}" ]; then
        got="$(sha256sum "$RETAINED/SHA256SUMS" | cut -d' ' -f1)"
        if [ "$got" != "$BTH_RETAINED_SHA256SUMS_SHA256" ]; then
            echo "fresh SHA256SUMS digest $got != BTH_RETAINED_SHA256SUMS_SHA256" >&2
            exit 1
        fi
    fi
    echo "retention complete:"
    (cd "$RETAINED" && sha256sum vendor.tar.gz && du -sb vendor.tar.gz oci apk)
fi

REGISTRY_SRC_PATH="$(cat "$RETAINED/registry-src-path.txt")"
case "$REGISTRY_SRC_PATH" in
    */registry/src/index.crates.io-*) ;;
    *) echo "bad registry src path: $REGISTRY_SRC_PATH" >&2; exit 1 ;;
esac

# --- prepare the offline build tree and test-only Dockerfile ---------------
# The vendored tree comes from the retained tarball, so the offline build
# uses exactly the checksummed bytes. Dockerfile.rust is not modified.
mkdir -p "$WORK/src-offline/rust-runtime/.cargo" "$WORK/src-offline/apkpkgs"
# The repo .dockerignore must not filter vendored/apk files out of the
# offline context; the online tree keeps the original file untouched.
printf '.git/\n' >"$WORK/src-offline/.dockerignore"
tar -xzf "$RETAINED/vendor.tar.gz" -C "$WORK/src-offline/rust-runtime"
cp "$RETAINED/cargo-config.toml" "$WORK/src-offline/rust-runtime/.cargo/config.toml"
cp "$RETAINED"/apk/*.apk "$WORK/src-offline/apkpkgs/"

cat >"$WORK/Dockerfile.offline" <<EOF
# Test-only offline variant of Dockerfile.rust, generated by
# scripts/rust-offline-rebuild.sh. Base images come from oci-layout
# build contexts; crates and apk packages come from retained inputs.
FROM rustbuilder AS build
WORKDIR /source/rust-runtime
COPY rust-runtime/Cargo.toml rust-runtime/Cargo.lock rust-runtime/rust-toolchain.toml ./
COPY rust-runtime/crates/candidate/Cargo.toml crates/candidate/Cargo.toml
COPY rust-runtime/crates/candidate/src/ crates/candidate/src/
COPY rust-runtime/vendor $REGISTRY_SRC_PATH
COPY rust-runtime/.cargo/config.toml .cargo/config.toml
ENV RUSTUP_TOOLCHAIN=$RUSTUP_TOOLCHAIN_PINNED
RUN test -d "\$RUSTUP_HOME/toolchains/$RUSTUP_TOOLCHAIN_PINNED" \\
 || { echo "pinned toolchain not installed in builder image" >&2; exit 43; }
RUN routes="\$(awk 'NR > 1' /proc/net/route)" || exit 45; \\
    if [ -n "\$routes" ]; then \\
        echo "offline build has a network route" >&2; exit 44; \\
    fi
RUN if wget -T 3 -qO /dev/null https://example.com/; then \\
        echo "offline probe reached the network" >&2; exit 42; \\
    fi
RUN cargo build --release --frozen --offline --package bth-candidate --bins

FROM alpinebase
WORKDIR /app
ARG BUILD_VERSION=dev
ARG BUILD_REVISION=unknown
LABEL org.opencontainers.image.title="Book Translator Hub" \\
      org.opencontainers.image.description="Bilingual LLM translation overlay for stock Calibre-Web-Automated and versioned Kavita EPUB readers" \\
      org.opencontainers.image.source="https://github.com/felixapel/book-translator-hub" \\
      org.opencontainers.image.url="https://github.com/felixapel/book-translator-hub" \\
      org.opencontainers.image.documentation="https://github.com/felixapel/book-translator-hub#readme" \\
      org.opencontainers.image.licenses="GPL-3.0-only" \\
      org.opencontainers.image.version="\$BUILD_VERSION" \\
      org.opencontainers.image.revision="\$BUILD_REVISION"
LABEL io.book-translator.engine="rust" \\
      io.book-translator.admin-abi="1"
RUN addgroup -S -g 102 appuser \\
 && adduser -S -D -H -u 101 -G appuser appuser
COPY apkpkgs/. /retained-apk-src/
RUN mkdir -p /retained-apk/x86_64 /retained-apk/noarch \\
 && cp /retained-apk-src/*.apk /retained-apk/x86_64/ \\
 && cp /retained-apk-src/*.apk /retained-apk/noarch/ \\
 && (cd /retained-apk/x86_64 && apk index --allow-untrusted -o APKINDEX.tar.gz *.apk) \\
 && cp /retained-apk/x86_64/APKINDEX.tar.gz /retained-apk/noarch/APKINDEX.tar.gz \\
 && printf '/retained-apk\\n' > /etc/apk/repositories \\
 && apk add --no-cache --allow-untrusted $APK_PINS_JOINED \\
 && rm -rf /retained-apk /retained-apk-src
COPY --from=build /source/rust-runtime/target/release/bth-candidate \\
     /source/rust-runtime/target/release/bth-hub \\
     /source/rust-runtime/target/release/bth-proxy-config \\
     /source/rust-runtime/target/release/bt-admin ./
COPY VERSION ./
COPY static/loader.js static/translator.css static/translator.js ./static/
COPY proxy/nginx-main.conf proxy/nginx.conf.template ./proxy/
COPY docker-entrypoint.rust.sh ./docker-entrypoint.sh
RUN chmod 755 docker-entrypoint.sh bth-candidate bth-hub bth-proxy-config bt-admin
RUN chmod -R a+rX /app \\
 && mkdir -p /app/data \\
 && chown appuser:appuser /app/data \\
 && chmod 755 /app \\
 && chmod 700 /app/data
ENV DB_PATH="/app/data/translations.db"
ENV BT_CACHE_TTL_DAYS="90"
ENV BT_CACHE_MAX_ENTRIES="100000"
ENV BT_CACHE_HARDEN_EXISTING_DIR="true"
ENV PORT=8390
ENV LLM_PROVIDER="local"
ENV LLM_MODEL="gemma4-12b"
ENV BT_MAX_CONCURRENT="2"
ENV BT_TIMEOUT="60"
ENV BT_BATCH_SIZE="5"
EXPOSE 8390 8080 8081
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \\
    CMD if [ "\${BT_ROLE:-auto}" = hub ]; then /app/bth-hub --healthcheck; else /app/bth-candidate healthcheck; fi
USER appuser
ENTRYPOINT ["/app/docker-entrypoint.sh"]
EOF

# --- builds ------------------------------------------------------------------
# build_one LABEL DOCKERFILE CONTEXT OUTPUT_TAR [extra buildx args...]
# Offline builds use --driver-opt network=none plus the same memory and
# cpuset caps as the online reference build. Results land in
# $WORK/result-<label>.txt (seconds, peak memory, limits, network proof).
build_one() {
    local label="$1" dockerfile="$2" context="$3" output="$4"
    shift 4
    local builder="bth-$label-$SHA12-$$-$RANDOM"
    local driver_opt="memory=8g,memory-swap=8g,cpuset-cpus=0-3"
    case "$label" in
        offline*) driver_opt="network=none,$driver_opt" ;;
    esac
    docker buildx create --name "$builder" \
        --driver docker-container \
        --driver-opt "$driver_opt" >/dev/null
    BUILDERS+=("$builder")
    docker buildx inspect "$builder" --bootstrap >/dev/null 2>&1 || true
    local start end seconds peak limits want
    limits="$(builder_limits "$builder")"
    want="memory=8589934592 memory_swap=8589934592 cpuset=0-3"
    case "$label" in
        offline*)
            want="network=none $want"
            [ "$limits" = "$want" ] || {
                echo "builder $builder limits '$limits' do not match '$want'" >&2; exit 1; }
            ;;
        *)
            case "$limits" in
                network=*" $want") ;;
                *) echo "builder $builder limits '$limits' do not match '$want'" >&2; exit 1 ;;
            esac
            ;;
    esac
    start="$(date +%s)"
    if ! docker buildx build --builder "$builder" \
        --platform linux/amd64 --provenance=false --sbom=false --no-cache \
        --build-arg BUILD_VERSION="$VERSION" \
        --build-arg BUILD_REVISION="$SHA" \
        --output "type=oci,dest=$output" \
        "$@" -f "$dockerfile" "$context" \
        >"$WORK/build-$label.log" 2>&1; then
        end="$(date +%s)"
        echo "BUILD FAILED label=$label seconds=$((end - start))" >&2
        tail -n 50 "$WORK/build-$label.log" >&2
        exit 1
    fi
    end="$(date +%s)"
    seconds=$((end - start))
    peak="$(builder_peak "$builder")"
    echo "BUILD label=$label seconds=$seconds peak_memory_bytes=$peak $limits"
    {
        echo "label=$label"
        echo "seconds=$seconds"
        echo "peak_memory_bytes=$peak"
        echo "limits=$limits"
    } >"$WORK/result-$label.txt"
    cleanup_builder "$builder"
}

build_one offline1 "$WORK/Dockerfile.offline" "$WORK/src-offline" \
    "$WORK/offline1.tar" \
    --build-context "rustbuilder=oci-layout://$RETAINED/oci/rust-builder" \
    --build-context "alpinebase=oci-layout://$RETAINED/oci/alpine-runtime"
build_one offline2 "$WORK/Dockerfile.offline" "$WORK/src-offline" \
    "$WORK/offline2.tar" \
    --build-context "rustbuilder=oci-layout://$RETAINED/oci/rust-builder" \
    --build-context "alpinebase=oci-layout://$RETAINED/oci/alpine-runtime"
build_one online "$WORK/src-online/Dockerfile.rust" "$WORK/src-online" \
    "$WORK/online.tar"

# --- extract binaries and compare -------------------------------------------
TARGETS=()
for bin in "${BINARIES[@]}"; do TARGETS+=("app/$bin"); done
for label in offline1 offline2 online; do
    mkdir -p "$WORK/extract-$label"
    python3 "$HELPER" extract "$WORK/$label.tar" "$WORK/extract-$label" \
        "${TARGETS[@]}" >"$WORK/hashes-$label.txt"
done

: >"$WORK/hash-table.txt"
printf '%-16s %-64s %s\n' "binary" "sha256" "size=label:bytes" >>"$WORK/hash-table.txt"
for bin in "${BINARIES[@]}"; do
    for label in offline1 offline2 online; do
        f="$WORK/extract-$label/$bin"
        printf '%-16s %s %s=%s\n' "$bin" "$(sha256sum "$f" | cut -d' ' -f1)" \
            "$label" "$(stat -c %s "$f")" >>"$WORK/hash-table.txt"
    done
done
cat "$WORK/hash-table.txt"

mismatch=0
compare_two() {
    local la="$1" lb="$2" bin f diff_line
    for bin in "${BINARIES[@]}"; do
        if ! cmp -s "$WORK/extract-$la/$bin" "$WORK/extract-$lb/$bin"; then
            mismatch=1
            diff_line="$(python3 "$HELPER" diffstat \
                "$WORK/extract-$la/$bin" "$WORK/extract-$lb/$bin")"
            echo "DIFF $bin $la-vs-$lb: $diff_line"
            if command -v strings >/dev/null; then
                for side in "$la" "$lb"; do
                    f="$WORK/extract-$side/$bin"
                    echo "strings($side/$bin) registry/vendor paths:"
                    { strings "$f" \
                        | grep -E 'registry/src|/vendor[/-]' \
                        | sort -u | head -n 5; } || true
                done
            fi
        fi
    done
}
compare_two offline1 offline2
self_ok=$((1 - mismatch))
mismatch=0
compare_two offline1 online
online_ok=$((1 - mismatch))

if [ "$self_ok" -eq 1 ]; then
    echo "VERDICT offline-vs-offline: reproducible (bit-for-bit)"
else
    echo "VERDICT offline-vs-offline: NOT reproducible"
fi
if [ "$online_ok" -eq 1 ]; then
    echo "VERDICT offline-vs-online: reproducible (bit-for-bit)"
else
    echo "VERDICT offline-vs-online: NOT bit-identical (see DIFF lines above)"
fi

# --- evidence summary ---------------------------------------------------------
{
    echo "commit=$SHA"
    echo "version=$VERSION"
    echo "retained=$RETAINED"
    echo "builder_ref=$BUILDER_REF"
    echo "runtime_ref=$RUNTIME_REF"
    echo "registry_src_path=$REGISTRY_SRC_PATH"
    echo "vendor_tar_sha256=$(sha256sum "$RETAINED/vendor.tar.gz" | cut -d' ' -f1)"
    echo "vendor_tar_bytes=$(stat -c %s "$RETAINED/vendor.tar.gz")"
    echo "oci_rust_builder_bytes=$(du -sb "$RETAINED/oci/rust-builder" | cut -f1)"
    echo "oci_alpine_runtime_bytes=$(du -sb "$RETAINED/oci/alpine-runtime" | cut -f1)"
    echo "apk_file_count=$(find "$RETAINED/apk" -name '*.apk' | wc -l)"
    echo "apk_bytes=$(du -sb "$RETAINED/apk" | cut -f1)"
    echo "apk_pins=$APK_PINS_JOINED"
    echo "sha256sums_sha256=$(sha256sum "$RETAINED/SHA256SUMS" | cut -d' ' -f1)"
    echo "--- build results (seconds, cgroup memory.peak, limits) ---"
    for label in offline1 offline2 online; do
        cat "$WORK/result-$label.txt"
    done
    echo "--- binary hashes ---"
    cat "$WORK/hash-table.txt"
    echo "offline_vs_offline_reproducible=$self_ok"
    echo "offline_vs_online_identical=$online_ok"
    echo "--- retained / not retained ---"
    echo "retained: cargo vendor tarball (deterministic, in SHA256SUMS),"
    echo "  both digest-pinned base images as OCI layouts, fetched apk"
    echo "  packages for every Dockerfile.rust pin (plus dependencies),"
    echo "  cargo source-replacement config, base-images.txt, SHA256SUMS."
    echo "trust: retained .apk files are installed with --allow-untrusted;"
    echo "  their integrity rests on SHA256SUMS (record its own hash below)."
    echo "scope: the four binaries are compared, not the whole runtime image."
    echo "not retained: the buildx/buildkit frontend image and the docker"
    echo "  daemon itself (assumed on the rebuild host); the rustfmt/clippy"
    echo "  components named in rust-toolchain.toml (the builder OCI"
    echo "  includes the installed $RUSTUP_TOOLCHAIN_PINNED toolchain;"
    echo "  the offline Dockerfile pins RUSTUP_TOOLCHAIN to it so the"
    echo "  rustup proxy does not download components cargo build does"
    echo "  not use, while the online build syncs them)."
} >"$WORK/summary.txt"
cat "$WORK/summary.txt"

EVIDENCE="$RETAINED/evidence/$(date -u +%Y%m%dT%H%M%SZ)-$SHA12-$$-$RANDOM"
mkdir -p "$EVIDENCE"
cp "$WORK/summary.txt" "$WORK/hash-table.txt" "$WORK/Dockerfile.offline" \
    "$EVIDENCE/"
for label in offline1 offline2 online; do
    cp "$WORK/result-$label.txt" "$WORK/build-$label.log" \
        "$WORK/hashes-$label.txt" "$EVIDENCE/"
done
echo "evidence copied to $EVIDENCE"

if [ "$self_ok" -ne 1 ] || [ "$online_ok" -ne 1 ]; then
    exit 1
fi
echo "offline Rust rebuild qualification: PASS"
