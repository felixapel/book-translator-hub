#!/bin/sh
# Make the v2.5.3 rehearsal baseline buildable again. Its Dockerfile pins
# nginx=1.30.8-r2, krb5-libs=1.22.3-r0 and busybox/busybox-binsh/ssl_client
# 1.37.0-r32, which Alpine withdrew, so the released source no longer builds. Swap only those pins for the ones current
# images use; the baseline is otherwise the released code. Fail if the release
# no longer pins each of them exactly once.
set -eu
dockerfile="${1:?usage: repin-release-baseline.sh CHECKOUT_DIR}/Dockerfile"
for pin in nginx=1.30.8-r2:1.30.9-r0 krb5-libs=1.22.3-r0:1.22.4-r0 busybox=1.37.0-r32:1.37.0-r34 busybox-binsh=1.37.0-r32:1.37.0-r34 ssl_client=1.37.0-r32:1.37.0-r34; do
    withdrawn="${pin%:*}"
    pattern="^    $(printf '%s' "$withdrawn" | sed 's/\./\\./g') \\\\\$"
    if [ "$(grep -c "$pattern" "$dockerfile")" != 1 ]; then
        echo "release baseline does not pin the withdrawn $withdrawn exactly once" >&2
        exit 1
    fi
done
for pin in nginx=1.30.8-r2:1.30.9-r0 krb5-libs=1.22.3-r0:1.22.4-r0 busybox=1.37.0-r32:1.37.0-r34 busybox-binsh=1.37.0-r32:1.37.0-r34 ssl_client=1.37.0-r32:1.37.0-r34; do
    withdrawn="${pin%:*}"
    current="${withdrawn%%=*}=${pin##*:}"
    pattern="^    $(printf '%s' "$withdrawn" | sed 's/\./\\./g') \\\\\$"
    sed -i "s/$pattern/    $current \\\\/" "$dockerfile"
    echo "release baseline: withdrawn $withdrawn re-pinned to ${pin##*:}" >&2
done
