#!/usr/bin/env bash
# Copies shared code into the platform trees that cannot import it directly.
#   scripts/sync-shared.sh                       Android app copy only
#   scripts/sync-shared.sh ../cahangir-launcher  also the Cahangir Launcher checkout
# Tests in each tree fail if a copy is stale (planner hash pinned in fixtures/expected.json).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
node "$ROOT/shared/planner/fixtures/generate.js"
cp "$ROOT/shared/planner/planner.js" "$ROOT/app/src/main/assets/www/js/planner.js"
echo "planner.js synced to Android assets"
if [ "${1:-}" != "" ]; then
  L="$(cd "$1" && pwd)"
  mkdir -p "$L/app/src/main/assets/planner" "$L/app/src/test/resources/planner" "$L/app/src/test/resources/contract" "$L/docs/contract"
  cp "$ROOT/shared/planner/planner.js" "$L/app/src/main/assets/planner/planner.js"
  cp "$ROOT/shared/planner/fixtures/harness.js" "$ROOT/shared/planner/fixtures/cases.json" "$ROOT/shared/planner/fixtures/expected.json" "$ROOT/shared/planner/fixtures/smart.json" "$L/app/src/test/resources/planner/"
  cp "$ROOT/docs/contract/launcher-contract.json" "$L/app/src/test/resources/contract/launcher-contract.json"
  cp "$ROOT/docs/contract/launcher-contract.json" "$L/docs/contract/launcher-contract.json"
  echo "planner, fixtures and contract synced to $L"
fi
