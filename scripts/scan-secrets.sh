#!/bin/sh
# Scan all fetched history, including diffs introduced by merges. No raw report.
set -eu
version=8.30.1
sha256='551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb'
binary_sha256='88f91962aa2f93ac6ab281d553b9e125f5197bbbce38f9f2437f7299c32e5509'
[ "$(git rev-parse --is-shallow-repository)" = false ] || {
    echo 'Full Git history is required for secret scanning.' >&2
    exit 1
}
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
if command -v gitleaks >/dev/null 2>&1 &&
    printf '%s  %s\n' "$binary_sha256" "$(command -v gitleaks)" | sha256sum --check --status; then
    scanner="$(command -v gitleaks)"
else
    curl -fsSL --retry 2 --max-time 120 \
        "https://github.com/gitleaks/gitleaks/releases/download/v$version/gitleaks_${version}_linux_x64.tar.gz" \
        -o "$work/tool.tar.gz"
    printf '%s  %s\n' "$sha256" "$work/tool.tar.gz" | sha256sum --check
    tar -xzf "$work/tool.tar.gz" -C "$work" gitleaks
    scanner="$work/gitleaks"
    printf '%s  %s\n' "$binary_sha256" "$scanner" | sha256sum --check
fi

# A constructed, deterministic, non-credential control must fail specifically
# with the findings exit code. An unavailable or disabled detector cannot pass.
control=0
printf 'ghp_%.36s\n' "$(printf bth-scanner-proof | sha256sum)" |
    "$scanner" stdin --no-banner --redact=100 --exit-code 23 --log-level error || control=$?
[ "$control" -eq 23 ] || { echo 'Scanner positive control failed.' >&2; exit 1; }
"$scanner" git --no-banner --redact=100 --ignore-gitleaks-allow \
    --log-opts='--all --full-history --diff-merges=first-parent --root' .
