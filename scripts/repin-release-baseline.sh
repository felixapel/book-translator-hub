#!/bin/sh
# Make the v2.5.3 rehearsal baseline buildable again. Its Dockerfile pins
# nginx=1.30.8-r2, which Alpine withdrew, so the released source no longer
# builds. Swap only that pin for the one current images use; the baseline is
# otherwise the released code. Fail if the release no longer pins it.
set -eu
dockerfile="${1:?usage: repin-release-baseline.sh CHECKOUT_DIR}/Dockerfile"
withdrawn='^    nginx=1\.30\.8-r2 \\$'
if [ "$(grep -c "$withdrawn" "$dockerfile")" != 1 ]; then
    echo "release baseline does not pin the withdrawn nginx=1.30.8-r2 exactly once" >&2
    exit 1
fi
sed -i "s/$withdrawn/    nginx=1.30.9-r0 \\\\/" "$dockerfile"
echo "release baseline: withdrawn nginx=1.30.8-r2 re-pinned to 1.30.9-r0" >&2
