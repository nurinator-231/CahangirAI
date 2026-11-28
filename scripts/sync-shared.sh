#!/usr/bin/env bash
# Copies shared code into the platform trees that cannot import it directly.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
for f in planner.js intelligence.js; do
  cp "$ROOT/shared/planner/$f" "$ROOT/app/src/main/assets/www/js/$f"
done
echo "planner.js + intelligence.js synced to Android assets"
