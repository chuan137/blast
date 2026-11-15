#!/usr/bin/env bash
# Regenerate blast/static/tailwind.css (committed, so running blast needs no build step).
# Same major version the dashboard was written against (the Play CDN's v3). Needs node/npm.
set -euo pipefail
cd "$(dirname "$0")/../.."
npx --yes tailwindcss@3.4.17 -c scripts/tailwind/tailwind.config.js -i scripts/tailwind/input.css -o blast/static/tailwind.css --minify
