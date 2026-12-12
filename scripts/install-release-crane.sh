#!/bin/sh
set -eu
: "${RUNNER_TEMP:?}" "${GITHUB_PATH:?}"
archive="$RUNNER_TEMP/crane.tar.gz"
curl -fsSL --retry 2 --max-time 120 \
  https://github.com/google/go-containerregistry/releases/download/v0.22.1/go-containerregistry_Linux_x86_64.tar.gz \
  -o "$archive"
printf '%s  %s\n' 0ab7a1d6932a213aed964ce97666c3077fe691c8606413674a8b3e0b9ec4cda0 "$archive" | sha256sum --check
mkdir -p "$RUNNER_TEMP/release-tools"
tar -xzf "$archive" -C "$RUNNER_TEMP/release-tools" crane
printf '%s\n' "$RUNNER_TEMP/release-tools" >> "$GITHUB_PATH"
