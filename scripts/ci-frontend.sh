#!/usr/bin/env bash
# Shared by the local verification entrypoint and both forges.
set -euo pipefail
node -c static/translator.js
node -c static/loader.js
npm run lint
npm run typecheck
npm test
