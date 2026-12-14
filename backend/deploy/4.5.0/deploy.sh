#!/bin/bash
# CahangirAI 4.4.0 -> 4.5.0 (schema 7 -> 8) on homedebian. Run as `user` (NOT root):
#   bash ~/cahangir-deploy-4.5.0/deploy.sh
# sudo is asked ONCE; it is used only for: reading /etc/cahangir/cahangir.env (path variables, names, checksum, a
# root-only copy into the backup folder), systemctl stop/start/status cahangir-backend and journalctl for that unit.
# Before the stop: any failed check ends the script with production untouched (except: pip install of requirements.txt, which adds nothing new in 4.5.0).
# After the stop: any error triggers recovery (restart 4.4.0 if the code was not swapped yet, otherwise rollback.sh).
set -Eeuo pipefail
B=/opt/cahangir-backend
DB="$B/data/cahangir.db"
ENVF=/etc/cahangir/cahangir.env
H="$(cd "$(dirname "$0")" && pwd)"
TAR="$H/cahangir-backend-4.5.0.tar"
TS=$(date +%Y%m%d_%H%M%S)
PB="$H/predeploy-$TS"
URL=http://100.114.91.32:8000/api/health
say() { printf '\n[%s] %s\n' "$(date +%T)" "$*"; }
health() { curl -s -m 5 "$URL" || true; }

say "1/9 pre-checks (read-only)"
[ "$(id -un)" = "user" ] || { echo "run as user 'user'"; exit 1; }
(cd "$H" && sha256sum -c SHA256SUMS)
grep -q 'APP_VERSION = "4.4.0"' "$B/app/config.py" || { echo "production is not 4.4.0: STOP"; exit 1; }
[ ! -e "$B/app.prev-4.4.0" ] || { echo "$B/app.prev-4.4.0 already exists: STOP (earlier attempt?)"; exit 1; }
[ -f "$DB" ] || { echo "$DB missing: STOP"; exit 1; }
ip -4 -o addr show | grep -q ' 100\.114\.91\.32/' || { echo "Tailscale address 100.114.91.32 not present: STOP"; exit 1; }
health | grep -q '"version":"4.4.0","schema_version":7' || { echo "health is not 4.4.0/schema 7: STOP"; exit 1; }
N="$H/new-$TS"; mkdir -p "$N" && tar -xf "$TAR" -C "$N"     # staging dir in ~ only
grep -q 'APP_VERSION = "4.5.0"' "$N/app/config.py"
echo "ok"

say "2/9 sudo (asked once) + effective database path of the service (only path variables are printed)"
sudo -v
UNIT=cahangir-backend.service
stop_() { echo "STOP: $*"; exit 1; }
trim() { local s="$1"; s="${s#"${s%%[![:space:]]*}"}"; s="${s%"${s##*[![:space:]]}"}"; printf '%s' "$s"; }
unq() { local s; s="$(trim "$1")"
  if [ "${#s}" -ge 2 ]; then
    if { [ "${s:0:1}" = '"' ] && [ "${s: -1}" = '"' ]; } || { [ "${s:0:1}" = "'" ] && [ "${s: -1}" = "'" ]; }; then s="${s:1:${#s}-2}"; fi
  fi
  printf '%s' "$s"; }
norm() { local p="$1"; while [ "${#p}" -gt 1 ] && [ "${p%/}" != "$p" ]; do p="${p%/}"; done; printf '%s' "$p"; }
# effective DB path exactly as app/config.py resolves it (identical in 4.4.0 and 4.5.0; BASE_DIR = $B)
eff_db() { if [ -n "$1" ]; then norm "$1"; elif [ -n "$2" ]; then printf '%s/cahangir.db' "$(norm "$2")"; else printf '%s' "$DB"; fi; }

# (a) unit definition: working directory, ExecStart, exactly one EnvironmentFile, drop-ins
[ "$(systemctl show -p WorkingDirectory --value $UNIT)" = "$B" ] || stop_ "WorkingDirectory is not $B"
systemctl show -p ExecStart --value $UNIT | grep -q "path=$B/venv/bin/uvicorn" || stop_ "ExecStart is not $B/venv/bin/uvicorn"
EFILES="$(systemctl show -p EnvironmentFiles --value $UNIT)"
case "$EFILES" in "$ENVF (ignore_errors=yes)"|"$ENVF (ignore_errors=no)") ;; *) stop_ "unexpected EnvironmentFiles: $EFILES";; esac
echo "  unit: WorkingDirectory=$B, EnvironmentFile=$ENVF, drop-ins: $(systemctl show -p DropInPaths --value $UNIT)"
# (b) Environment= of unit + drop-ins (no secrets there; parsed in this shell)
# Production's unit does not set them. Any mention (quoted, with spaces, ...) is not parsed but refused: fail-closed.
U_DBP=""; U_DD=""
UENVSTR="$(systemctl show -p Environment --value $UNIT)"
case "$UENVSTR" in *CAHANGIR_DB_PATH*|*CAHANGIR_DATA_DIR*)
  stop_ "the unit/drop-ins set CAHANGIR_DB_PATH or CAHANGIR_DATA_DIR (not expected): resolve manually";; esac
# (c) EnvironmentFile, parsed in this shell (systemd: KEY=VALUE, # and ; comments, last assignment wins)
sudo test -r "$ENVF" || stop_ "$ENVF not readable"
ENVTXT="$(sudo cat "$ENVF")"
F_DBP=""; F_DD=""; NAMES=""
while IFS= read -r line || [ -n "$line" ]; do
  line="$(trim "$line")"; case "$line" in ""|\#*|\;*) continue;; esac
  [[ "$line" == *=* ]] || continue
  k="$(trim "${line%%=*}")"; v="$(unq "${line#*=}")"
  case "$k" in export[[:space:]]*) k="$(trim "${k#export}")";; esac   # not systemd syntax; treated as set (fail-closed)
  NAMES="$NAMES $k"
  case "$k" in CAHANGIR_DB_PATH) F_DBP="$v";; CAHANGIR_DATA_DIR) F_DD="$v";; esac
done <<< "$ENVTXT"
unset ENVTXT line v
echo "  variable names in $ENVF:$NAMES"
# values the service will get after the restart (EnvironmentFile overrides Environment= when it sets the variable)
N_DBP="${F_DBP:-$U_DBP}"; N_DD="${F_DD:-$U_DD}"
NEXT_DB="$(eff_db "$N_DBP" "$N_DD")"
# (d) the RUNNING 4.4.0 process: its actual environment and working directory
PID="$(systemctl show -p MainPID --value $UNIT)"; [ "${PID:-0}" -gt 0 ] || stop_ "service has no main PID"
[ "$(sudo readlink "/proc/$PID/cwd")" = "$B" ] || stop_ "running process cwd is not $B"
sudo test -r "/proc/$PID/environ" || stop_ "cannot read the running process environment"
P_DBP=""; P_DD=""; PN=0; PHOST=0                         # read in this shell; nothing written to disk or printed
while IFS= read -r -d '' kv; do
  PN=$((PN+1))
  case "$kv" in
    CAHANGIR_DB_PATH=*) P_DBP="${kv#*=}";; CAHANGIR_DATA_DIR=*) P_DD="${kv#*=}";;
    CAHANGIR_HOST=100.114.91.32) PHOST=1;;
  esac
done < <(sudo cat "/proc/$PID/environ")
unset kv
[ "$PN" -gt 0 ] || stop_ "running process environment is empty/unreadable"
[ "$PHOST" = 1 ] || stop_ "running process environment does not look like the service (CAHANGIR_HOST)"
RUN_DB="$(eff_db "$P_DBP" "$P_DD")"
echo "  running process: CAHANGIR_DB_PATH='${P_DBP}' CAHANGIR_DATA_DIR='${P_DD}' -> $RUN_DB"
echo "  after restart:   CAHANGIR_DB_PATH='${N_DBP}' CAHANGIR_DATA_DIR='${N_DD}' -> $NEXT_DB"
[ "$RUN_DB" = "$DB" ] || stop_ "the running service uses $RUN_DB, not $DB"
[ "$NEXT_DB" = "$DB" ] || stop_ "after a restart the service would use $NEXT_DB, not $DB"
echo "  effective database (now and after restart): $DB"
# (e) ownership / writability needed for the swap, the backup and the start-up migration backup
for p in "$B" "$B/app" "$B/data" "$DB" "$B/backups"; do
  [ "$(stat -c %U "$p")" = user ] || stop_ "$p is not owned by user"
done
[ -w "$B" ] && [ -w "$B/data" ] && [ -w "$B/backups" ] || stop_ "$B, data or backups not writable"
ENV_SUM=$(sudo sha256sum "$ENVF" | cut -d' ' -f1)

say "ALL CHECKS PASSED. Nothing has been changed yet."
echo "Next: check the venv packages, stop 4.4.0 (the server is down for about a minute), back up the database and"
echo "the 4.4.0 code to $PB, start 4.5.0, which migrates the database 7 -> 8 (adds tables and columns only)."
read -r -p "Type YES to go ahead (anything else stops here, nothing changed): " ANSWER
[ "$ANSWER" = YES ] || { echo "stopped by you: production untouched"; rm -rf "$N"; exit 0; }

say "3/9 make sure the venv has the 4.5.0 requirements (old service keeps running; 4.5.0 adds no new packages)"
"$B/venv/bin/pip" freeze > "$H/pip-freeze-before-$TS.txt"
"$B/venv/bin/pip" install -q -r "$N/requirements.txt"
"$B/venv/bin/python" -c "import cryptography; print('cryptography', cryptography.__version__)"

recover() {
  local rc=$?; trap - ERR
  echo "ERROR (exit $rc) after the service was stopped: recovering"
  if grep -q 'APP_VERSION = "4.4.0"' "$B/app/config.py" 2>/dev/null && [ ! -e "$B/app.prev-4.4.0" ]; then
    echo "code not swapped, database not migrated: restarting 4.4.0"; sudo systemctl start cahangir-backend
    for i in $(seq 1 60); do health | grep -q '"version":"4.4.0","schema_version":7' && { echo "4.4.0 is running again"; break; }; sleep 1; done
  else
    bash "$H/rollback.sh" "$TS" || rollback_failed
  fi
  exit 1
}
rollback_failed() {
  echo "!!! AUTOMATIC ROLLBACK DID NOT COMPLETE. Nothing was deleted. Pre-deploy backup (database + 4.4.0 code): $PB"
  echo "!!! Check: sudo journalctl -u cahangir-backend -n 50 ; then re-run: bash $H/rollback.sh $TS"
}
say "4/9 stop service"
sudo systemctl stop cahangir-backend
trap recover ERR

say "5/9 backup to $PB (database via SQLite backup API, code, config, token file)"
mkdir -p "$PB" && chmod 700 "$PB"
"$B/venv/bin/python" - "$DB" "$PB/cahangir.db" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True); dst = sqlite3.connect(sys.argv[2]); src.backup(dst)
assert dst.execute("pragma journal_mode=DELETE").fetchone()[0] == "delete"   # self-contained single file, no -wal/-shm
dst.close()
b = sqlite3.connect(f"file:{sys.argv[2]}?mode=ro", uri=True)
assert b.execute("pragma integrity_check").fetchone()[0] == "ok", "backup integrity"
for (t,) in src.execute("select name from sqlite_master where type='table'"):
    x = src.execute(f'select count(*) from "{t}"').fetchone()[0]; y = b.execute(f'select count(*) from "{t}"').fetchone()[0]
    assert x == y, (t, x, y); print(f"  {t}: {x}")
print("  schema_version max:", b.execute("select max(version) from schema_version").fetchone()[0])
print("backup verified")
PY
cp -a "$B/app" "$PB/app-4.4.0"
cp -a "$B/requirements.txt" "$PB/requirements-4.4.0.txt"
[ -f "$B/data/admin_token.txt" ] && cp -a "$B/data/admin_token.txt" "$PB/"
sudo cp -p "$ENVF" "$PB/cahangir.env"            # remains root:root 0600
(cd "$PB" && sha256sum cahangir.db requirements-4.4.0.txt > MANIFEST.sha256 && find app-4.4.0 -name '*.py' -exec sha256sum {} + >> MANIFEST.sha256)
echo "$TS" > "$H/LAST_PREDEPLOY"
echo "backup complete: $PB"

say "6/9 swap code (4.4.0 kept as $B/app.prev-4.4.0 and in $PB/app-4.4.0)"
mv "$B/app" "$B/app.prev-4.4.0"
cp -a "$N/app" "$B/app"
cp -a "$N/requirements.txt" "$B/requirements.txt"

say "7/9 start 4.5.0 (start-up migration 7 -> 8 on $DB; writes $B/backups/pre_migration_v7_to_v8_*.db first)"
sudo systemctl start cahangir-backend
ok=0
for i in $(seq 1 60); do
  if health | grep -q '"version":"4.5.0","schema_version":8'; then ok=1; break; fi
  sleep 1
done
if [ "$ok" != 1 ]; then
  trap - ERR
  echo "4.5.0 DID NOT COME UP within 60 s: automatic rollback"
  sudo journalctl -u cahangir-backend -n 40 --no-pager || true
  bash "$H/rollback.sh" "$TS" || rollback_failed
  exit 1
fi
trap - ERR

say "8/9 verify data preserved (every row, every original column of every 4.4.0 table; integrity) - no values printed"
"$B/venv/bin/python" - "$PB/cahangir.db" "$DB" <<'PY' || echo "DATA CHECK COULD NOT RUN: inspect before use (rollback available)"
import sqlite3, sys
a = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True); b = sqlite3.connect(f"file:{sys.argv[2]}?mode=ro", uri=True)
# live clients may touch these device columns right after the restart; credentials (token_hash, prev_token_hash,
# prev_valid_until, is_revoked) and identity are compared exactly
VOLATILE = {"devices": {"last_seen_at", "last_sync_at", "p2p_hosts", "p2p_port", "app_version"}, "sync_meta": {"value"},
            "ai_provider_state": {"cooldown_until", "status", "detail"}}
bad = 0
for (t,) in a.execute("select name from sqlite_master where type='table' and name not in ('schema_version','sqlite_sequence')"):
    names = [r[1] for r in a.execute(f'pragma table_info("{t}")') if r[1] not in VOLATILE.get(t, set())]
    cols = ", ".join(f'"{c}"' for c in names)
    x = set(map(repr, a.execute(f'select {cols} from "{t}"'))); y = set(map(repr, b.execute(f'select {cols} from "{t}"')))
    missing = len(x - y); bad += missing > 0
    print(f"  {t}: {len(x)} original rows, {missing} missing/changed, {len(y - x)} new/updated since start")
print("  integrity:", b.execute("pragma integrity_check").fetchone()[0])
print("  schema_version:", [r[0] for r in b.execute("select version from schema_version order by version")])
print("DATA PRESERVED" if not bad else "DATA CHANGED: inspect before use (rollback available)")
PY
if [ "$(sudo sha256sum "$ENVF" | cut -d' ' -f1)" = "$ENV_SUM" ]; then echo "  $ENVF unchanged"; else echo "  WARNING: $ENVF CHANGED during deployment"; fi

say "9/9 result"
health; echo
sudo systemctl status cahangir-backend --no-pager | head -6
sudo journalctl -u cahangir-backend --since "-2 min" --no-pager | tail -15
ls -l "$B/backups" | grep pre_migration_v7_to_v8 || true
echo "DEPLOYED 4.5.0. Backup: $PB"
echo "Rollback (restores 4.4.0 code + this backup's database): bash $H/rollback.sh $TS"
