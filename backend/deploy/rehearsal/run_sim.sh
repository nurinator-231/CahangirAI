#!/bin/bash
# Local rehearsal of the EXACT deploy.sh / rollback.sh (only paths + health URL substituted by sed). sudo, systemctl,
# journalctl, ip, stat are stubs; /proc/<pid> of the "service" is emulated by the sudo stub; uvicorn runs the REAL
# 4.1.0 / 4.2.0 code on a FRESH COPY of the production snapshot. Usage: run_sim.sh <scenario>
set -uo pipefail
SC="$1"
W=/e/CAHANGIR/work
SIM=$W/deploy-sim/$SC
SNAP=$W/prod-snapshot-20261204_155117.db
PY=/e/CAHANGIR/.venvs/cahangirai/Scripts/python.exe
PORT=8896
free_port() { for w in $(netstat -ano | grep -E "127.0.0.1:$PORT .*LISTEN" | awk '{print $NF}' | sort -u); do taskkill //F //T //PID $w >/dev/null 2>&1; done; }
free_port
rm -rf "$SIM"; mkdir -p "$SIM"/{opt/data,opt/backups,opt/venv/bin,etc,stub,state,home/cahangir-deploy-4.2.0}
B=$SIM/opt; D=$SIM/home/cahangir-deploy-4.2.0; ENVF=$SIM/etc/cahangir.env
cp -r /e/CAHANGIR/CahangirAI-410/backend/app "$B/app"; cp /e/CAHANGIR/CahangirAI-410/backend/requirements.txt "$B/"
find "$B/app" -name __pycache__ -prune -exec rm -rf {} +
cp "$SNAP" "$B/data/cahangir.db"
echo "SIMTOKEN-aaaa-not-real" > "$B/data/admin_token.txt"
printf '# sim env\nCAHANGIR_HOST=100.114.91.32\nOPENROUTER_API_KEY=SIMSECRET-bbbb\n' > "$ENVF"
case "$SC" in
  envpath)    echo 'CAHANGIR_DATA_DIR=/srv/other' >> "$ENVF";;
  envquoted)  printf '  CAHANGIR_DATA_DIR = "%s/data/"  \n' "$B" >> "$ENVF";;
  envexport)  printf 'export CAHANGIR_DB_PATH=/srv/x.db\n' >> "$ENVF";;
  appprev)    mkdir "$B/app.prev-4.1.0";;
esac
printf '#!/bin/bash\nexec %s "$@"\n' "$PY" > "$B/venv/bin/python"
printf '#!/bin/bash\nif [ "$1" = install ]; then echo "[sim pip] install (no-op)"; exit 0; fi\nexec %s -m pip "$@"\n' "$PY" > "$B/venv/bin/pip"
# ---- stubs
cat > "$SIM/stub/sudo" <<EOF
#!/bin/bash
[ "\$1" = -v ] && exit 0
case "\$*" in
  "readlink /proc/4242/cwd") echo "$B"; exit 0;;
  "test -r /proc/4242/environ") [ "$SC" = noenviron ] && exit 1; exit 0;;
  "cat /proc/4242/environ")
     printf 'PATH=/usr/bin\0PYTHONUNBUFFERED=1\0CAHANGIR_PORT=8000\0CAHANGIR_HOST=100.114.91.32\0OPENROUTER_API_KEY=SIMSECRET-cccc\0'
     [ "$SC" = procenv ] && printf 'CAHANGIR_DB_PATH=/var/lib/other.db\0'
     [ "$SC" = envquoted ] && printf 'CAHANGIR_DATA_DIR=$B/data/\0'
     exit 0;;
esac
[ "$SC" = failafterstop ] && [ "\$1" = cp ] && { echo "[sim] sudo cp of the env file fails"; exit 1; }
exec "\$@"
EOF
cat > "$SIM/stub/systemctl" <<EOF
#!/bin/bash
case "\$1" in
  show)
    case "\$3" in
      WorkingDirectory) echo "$B";;
      ExecStart) echo "{ path=$B/venv/bin/uvicorn ; argv[]=$B/venv/bin/uvicorn app.main:app ... }";;
      EnvironmentFiles) [ "$SC" = extraenvfile ] && echo "$ENVF (ignore_errors=yes) /etc/other.env (ignore_errors=no)" || echo "$ENVF (ignore_errors=yes)";;
      DropInPaths) echo "/etc/systemd/system/cahangir-backend.service.d/network.conf";;
      Environment) e="PYTHONUNBUFFERED=1 CAHANGIR_HOST=0.0.0.0 CAHANGIR_PORT=8000 CAHANGIR_HOST=100.114.91.32"
                   [ "$SC" = unitenv ] && e="\$e \"CAHANGIR_DATA_DIR=/srv/unit dir\""; echo "\$e";;
      MainPID) echo 4242;;
    esac;;
  start)
    if [ -f "$SIM/state/refuse_start" ] && grep -q 'APP_VERSION = "4.1.0"' "$B/app/config.py"; then echo "[sim] start of 4.1.0 refused"; exit 1; fi
    (cd "$B" && CAHANGIR_BACKUP_INTERVAL_HOURS=0 nohup "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port $PORT >> "$SIM/journal.log" 2>&1 &);;
  stop) for w in \$(netstat -ano | grep -E "127.0.0.1:$PORT .*LISTEN" | awk '{print \$NF}' | sort -u); do taskkill //F //T //PID \$w >/dev/null 2>&1; done; sleep 2;;
  status) netstat -ano | grep -qE "127.0.0.1:$PORT .*LISTEN" && echo "active (running) [sim]" || echo "inactive [sim]";;
esac
EOF
printf '#!/bin/bash\ntail -n 12 "%s/journal.log"\n' "$SIM" > "$SIM/stub/journalctl"
if [ "$SC" = tsdown ]; then printf '#!/bin/bash\necho "1: lo    inet 127.0.0.1/8 scope host lo"\n' > "$SIM/stub/ip"
else printf '#!/bin/bash\necho "1: lo    inet 127.0.0.1/8 scope host lo"\necho "3: tailscale0    inet 100.114.91.32/32 scope global tailscale0"\n' > "$SIM/stub/ip"; fi
printf '#!/bin/bash\n[ "$1" = -c ] && [ "$2" = %%U ] && { echo user; exit 0; }\nexec /usr/bin/stat "$@"\n' > "$SIM/stub/stat"
# cp stub: fault injection for the code copy (deploy) and an interrupted rollback (first run only)
cat > "$SIM/stub/cp" <<EOF
#!/bin/bash
if [ "$SC" = failcodecopy ] && [ "\${@: -1}" = "$B/app" ] && [[ "\$*" == *"/new-"* ]]; then echo "[sim] code copy fails"; exit 1; fi
if [ "$SC" = rbinterrupt ] && [[ "\$*" == *requirements-4.1.0.txt*"$B/requirements.txt"* ]] && [ ! -f "$SIM/state/interrupted" ]; then
  touch "$SIM/state/interrupted"; echo "[sim] rollback interrupted (cp fails once)"; exit 1; fi
exec /usr/bin/cp "\$@"
EOF
chmod +x "$SIM"/stub/* "$B"/venv/bin/*
export PATH="$SIM/stub:$PATH"
# ---- package (fault variants are rebuilt from the real tar)
cp "$W/deploy-4.2.0/cahangir-backend-4.2.0-43e93c5.tar" "$D/"
if [ "$SC" = failstart ] || [ "$SC" = failmigration ] || [ "$SC" = failedrollback ]; then
  mkdir -p "$SIM/t" && tar -xf "$D/cahangir-backend-4.2.0-43e93c5.tar" -C "$SIM/t"
  if [ "$SC" = failmigration ]; then
    "$PY" -I -c "import sys;p=sys.argv[1];s=open(p).read();s=s.replace('        if version < 5:\n','        if version < 5:\n            raise RuntimeError(\"sim: migration v5 failure\")\n',1);open(p,'w').write(s)" "$(cygpath -w "$SIM/t/app/database.py")"
    grep -q 'sim: migration v5 failure' "$SIM/t/app/database.py" || { echo "injection failed"; exit 2; }
  else echo 'raise RuntimeError("sim: 4.2.0 start failure")' >> "$SIM/t/app/main.py"; fi
  (cd "$SIM/t" && tar -cf "$D/cahangir-backend-4.2.0-43e93c5.tar" app requirements.txt)
fi
(cd "$D" && sha256sum cahangir-backend-4.2.0-43e93c5.tar > SHA256SUMS)
for s in deploy.sh rollback.sh; do
  sed -e "s#/opt/cahangir-backend#$B#g" -e "s#/etc/cahangir/cahangir.env#$ENVF#g" \
      -e "s#http://100.114.91.32:8000#http://127.0.0.1:$PORT#g" "$W/deploy-4.2.0/$s" > "$D/$s"
done
H41=$(curl -s -m 2 http://127.0.0.1:$PORT/api/health)
systemctl start; for i in $(seq 1 120); do curl -s -m 2 http://127.0.0.1:$PORT/api/health | grep -q 4.1.0 && break; sleep 0.5; done
[ "$SC" = failedrollback ] && touch "$SIM/state/refuse_start"
hc() { curl -s -m 3 http://127.0.0.1:$PORT/api/health; }
echo "===== [$SC] deploy.sh"; bash "$D/deploy.sh"; echo "===== deploy exit: $?"; echo "===== health: $(hc)"
TS=$(cat "$D/LAST_PREDEPLOY" 2>/dev/null)
case "$SC" in
  success|envquoted)
    echo "===== manual rollback"; bash "$D/rollback.sh" "$TS"; echo "===== rollback exit: $?"; echo "===== health: $(hc)";;
  manifest)
    printf 'X' | dd of="$D/predeploy-$TS/cahangir.db" bs=1 seek=200 conv=notrunc 2>/dev/null
    echo "===== rollback with tampered backup"; bash "$D/rollback.sh" "$TS"; echo "===== rollback exit: $?"; echo "===== health: $(hc)";;
  rbinterrupt)
    echo "===== rollback (will be interrupted)"; bash "$D/rollback.sh" "$TS"; echo "===== rollback exit: $?"; echo "===== health: $(hc)"
    echo "===== rollback re-run"; bash "$D/rollback.sh" "$TS"; echo "===== rollback exit: $?"; echo "===== health: $(hc)";;
  failedrollback)
    rm -f "$SIM/state/refuse_start"
    echo "===== rollback re-run after fixing the cause"; bash "$D/rollback.sh" "$TS"; echo "===== rollback exit: $?"; echo "===== health: $(hc)";;
esac
systemctl stop
"$PY" -I - "$(cygpath -w "$SNAP")" "$(cygpath -w "$B/data/cahangir.db")" <<'PYEOF'
import sqlite3, sys
a = sqlite3.connect(sys.argv[1]); b = sqlite3.connect(sys.argv[2])
same = all(sorted(a.execute(f'select * from "{t}"')) == sorted(b.execute(f'select * from "{t}"'))
           for (t,) in a.execute("select name from sqlite_master where type='table'"))
print("===== final live DB: schema", b.execute("select max(version) from schema_version").fetchone()[0],
      "| identical to original:", same, "| integrity", b.execute("pragma integrity_check").fetchone()[0])
PYEOF
echo "===== final code: $(grep -o 'APP_VERSION = "[0-9.]*"' "$B/app/config.py") | opt: $(ls "$B" | tr '\n' ' ')"
[ -n "$TS" ] && echo "===== backup kept: $(ls "$D/predeploy-$TS" | tr '\n' ' ')"
echo "===== secrets in journal/output: $(grep -lE 'SIMTOKEN|SIMSECRET' "$SIM/journal.log" "$W/deploy-sim/$SC.out" 2>/dev/null | tr '\n' ' ')none-other"
free_port
