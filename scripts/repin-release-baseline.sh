#!/bin/sh
# Replace only withdrawn Alpine pins in the v2.5.3 rehearsal copy.
# Validate every original pin exactly once before changing any of them.
set -eu
dockerfile="${1:?usage: repin-release-baseline.sh CHECKOUT_DIR}/Dockerfile"
set -- \
    nginx=1.30.8-r2:1.30.9-r0 \
    krb5-libs=1.22.3-r0:1.22.4-r0 \
    busybox=1.37.0-r32:1.37.0-r35 \
    busybox-binsh=1.37.0-r32:1.37.0-r35 \
    ssl_client=1.37.0-r32:1.37.0-r35
for pin in "$@"; do
    withdrawn="${pin%:*}"
    pattern="^    $(printf '%s' "$withdrawn" | sed 's/\./\\./g') \\\\\$"
    if [ "$(grep -c "$pattern" "$dockerfile")" != 1 ]; then
        echo "release baseline does not pin the withdrawn $withdrawn exactly once" >&2
        exit 1
    fi
done
for pin in "$@"; do
    withdrawn="${pin%:*}"
    current="${withdrawn%%=*}=${pin##*:}"
    pattern="^    $(printf '%s' "$withdrawn" | sed 's/\./\\./g') \\\\\$"
    sed -i "s/$pattern/    $current \\\\/" "$dockerfile"
    echo "release baseline: withdrawn $withdrawn re-pinned to ${pin##*:}" >&2
done
