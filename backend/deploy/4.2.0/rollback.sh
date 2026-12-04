#!/bin/bash
# Roll back to 4.1.0 from a pre-deploy backup. Run as `user`:
#   bash ~/cahangir-deploy-4.2.0/rollback.sh <TS>        (TS = the timestamp printed by deploy.sh; default: LAST_PREDEPLOY)
# Restores a consistent pair: the 4.1.0 code + the database exactly as it was at <TS> (service stopped at that moment).
# WARNING: data written to 4.2.0 after <TS> is not in the restored database; the current database is first saved as
# data/cahangir.db.before-rollback-<now> (SQLite backup API, includes WAL) so nothing is lost. The backup is only read.
# Safe to re-run after an interruption: the code being replaced is moved aside (named by its version), never deleted.
set -euo pipefail
B=/opt/cahangir-backend
DB="$B/data/cahangir.db"
H="$(cd "$(dirname "$0")" && pwd)"
TS="${1:-$(cat "$H/LAST_PREDEPLOY")}"
PB="$H/predeploy-$TS"
NOW=$(date +%Y%m%d_%H%M%S)
[ -f "$PB/cahangir.db" ] && [ -d "$PB/app-4.1.0" ] || { echo "no backup at $PB"; exit 1; }
(cd "$PB" && sha256sum -c --quiet MANIFEST.sha256) || { echo "backup at $PB does not match its manifest: STOP"; exit 1; }
sudo -v
sudo systemctl stop cahangir-backend
MOVED="none"
if [ -d "$B/app" ]; then
  V=$(grep -o 'APP_VERSION = "[0-9.]*"' "$B/app/config.py" 2>/dev/null | grep -o '[0-9][0-9.]*' || echo unknown)
  MOVED="$B/app.replaced-$V-$NOW"; mv "$B/app" "$MOVED"
fi
if [ -d "$B/app.prev-4.1.0" ]; then mv "$B/app.prev-4.1.0" "$B/app"; else cp -a "$PB/app-4.1.0" "$B/app"; fi
cp -a "$PB/requirements-4.1.0.txt" "$B/requirements.txt"
KEEP="$DB.before-rollback-$NOW"
"$B/venv/bin/python" - "$PB/cahangir.db" "$DB" "$KEEP" <<'PY'
import sqlite3, sys
backup, live, keep = sys.argv[1:4]
cur = sqlite3.connect(live); k = sqlite3.connect(keep); cur.backup(k); k.close(); cur.close()   # keep the 4.2.0 state
src = sqlite3.connect(f"file:{backup}?mode=ro", uri=True); dst = sqlite3.connect(live); src.backup(dst)
assert dst.execute("pragma integrity_check").fetchone()[0] == "ok"
print("database restored; schema_version max:", dst.execute("select max(version) from schema_version").fetchone()[0])
PY
sudo systemctl start cahangir-backend
for i in $(seq 1 60); do
  if curl -s -m 5 http://100.114.91.32:8000/api/health | grep -q '"version":"4.1.0","schema_version":3'; then
    echo "ROLLED BACK to 4.1.0 (replaced code moved to: $MOVED; database before rollback kept as: $KEEP)"; exit 0
  fi
  sleep 1
done
echo "4.1.0 did not come up after rollback: check  sudo journalctl -u cahangir-backend -n 50"; exit 1
