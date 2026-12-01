#!/usr/bin/env bash
# Starts a throw-away backend and runs the cross-component integration tests:
#   - Rust desktop sync engine + P2P against the live FastAPI server
#   - Android (Kotlin) sync protocol test against the same server (if Gradle/SDK available)
#   - Cahangir Launcher protocol + QR approval tests (set LAUNCHER_DIR=/path/to/cahangir-launcher; SKIP_DESKTOP=1 skips Rust)
#   - Cahangir Copilot QR registration live test (set COPILOT_DIR=/path/to/cahangir-copilot and COPILOT_PYTHON)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PYTHON:-python3}"
TMP="$(mktemp -d)"
PORT="${CAHANGIR_TEST_PORT:-8899}"
export CAHANGIR_DATA_DIR="$TMP/data" CAHANGIR_BACKUP_DIR="$TMP/backups" CAHANGIR_ADMIN_TOKEN="it_admin_$RANDOM$RANDOM" CAHANGIR_BACKUP_INTERVAL_HOURS=0
# Plain-http test server: the owner session cookie cannot be Secure here. Never set this in production.
export CAHANGIR_PORTAL_COOKIE_SECURE=0
OWNER_PW="it-owner-$RANDOM$RANDOM-passphrase"
cd "$ROOT/backend"
"$PY" -c "
from app.database import init_db, get_db
from app import account
init_db()
with get_db() as c: account.create_owner(c, 'owner', '$OWNER_PW')
"
"$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" --log-level warning &
PID=$!
trap 'kill $PID 2>/dev/null; rm -rf "$TMP"' EXIT
for i in $(seq 1 30); do curl -fsS "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1 && break; sleep 0.5; done
export CAHANGIR_TEST_SERVER="http://127.0.0.1:$PORT" CAHANGIR_TEST_ADMIN="$CAHANGIR_ADMIN_TOKEN"
if [ "${SKIP_DESKTOP:-0}" != "1" ]; then
  echo "== Desktop (Rust) integration =="
  (cd "$ROOT/desktop/src-tauri" && cargo test --test integration -- --nocapture)
fi
if [ "${SKIP_ANDROID:-0}" != "1" ]; then
  echo "== Android (Kotlin JVM) protocol integration =="
  (cd "$ROOT" && bash ./gradlew --no-daemon -q :app:testDebugUnitTest --tests '*SyncIntegrationTest*' -Pcahangir.testServer="$CAHANGIR_TEST_SERVER" -Pcahangir.testAdmin="$CAHANGIR_TEST_ADMIN" ${GRADLE_EXTRA:-})
fi
if [ -n "${LAUNCHER_DIR:-}" ]; then
  echo "== Cahangir Launcher (Kotlin JVM) integration =="
  (cd "$LAUNCHER_DIR" && bash ./gradlew --no-daemon -q :app:testDebugUnitTest --tests '*SyncIntegrationTest*' --tests '*OwnerApprovalIntegrationTest*' \
    -Pcahangir.testServer="$CAHANGIR_TEST_SERVER" -Pcahangir.testAdmin="$CAHANGIR_TEST_ADMIN" "-Pcahangir.testOwner=owner:$OWNER_PW" ${GRADLE_EXTRA:-})
fi
if [ -n "${COPILOT_DIR:-}" ]; then
  echo "== Cahangir Copilot QR registration (live) =="
  (cd "$COPILOT_DIR" && CAHANGIR_AI_TEST_URL="$CAHANGIR_TEST_SERVER" CAHANGIR_AI_TEST_OWNER="owner:$OWNER_PW" "${COPILOT_PYTHON:-python3}" -m pytest -q tests/test_registration.py -k live)
fi
echo "Integration tests passed."
