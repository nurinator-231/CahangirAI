"""Rehearse 4.1.0 -> 4.2.0 (43e93c5) on a COPY of the real production snapshot. Never touches the server.

Checks: start-up migration to schema 5, pre-migration backup written, every pre-existing row of every pre-existing table
unchanged (old columns), legacy devices keep NULL scopes (full access), integrity ok, QR endpoints present. Prints no secrets.
"""
import json, os, secrets, shutil, sqlite3, subprocess, sys, tempfile, time, urllib.error, urllib.request

PY = r"E:\CAHANGIR\.venvs\cahangirai\Scripts\python.exe"
NEW = r"E:\CAHANGIR\CahangirAI-pr7\backend"
SNAP = sys.argv[1]
PORT = 8898
B = f"http://127.0.0.1:{PORT}"
res = []

def check(n, ok, d=""):
    res.append(bool(ok)); print(("PASS " if ok else "FAIL ") + n + (f"  ({d})" if d else ""), flush=True)

def get(path):
    try:
        with urllib.request.urlopen(B + path, timeout=10) as r: return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e: return e.code, None

def dump(db, tables=None):
    c = sqlite3.connect(db); out = {}
    for (t,) in c.execute("select name from sqlite_master where type='table' and name not like 'sqlite_%'"):
        if tables is not None and t not in tables: continue
        cols = [r[1] for r in c.execute(f"pragma table_info('{t}')")]
        out[t] = (cols, sorted(map(repr, c.execute(f"select * from '{t}'"))))
    c.close(); return out

root = tempfile.mkdtemp(prefix="rehearsal-", dir=r"E:\CAHANGIR\work")
data, bk = os.path.join(root, "data"), os.path.join(root, "backups"); os.makedirs(data); os.makedirs(bk)
db = os.path.join(data, "cahangir.db"); shutil.copy2(SNAP, db)
before = dump(db)
env = dict(os.environ, CAHANGIR_DATA_DIR=data, CAHANGIR_BACKUP_DIR=bk, CAHANGIR_ADMIN_TOKEN="it_" + secrets.token_hex(12),
           CAHANGIR_BACKUP_INTERVAL_HOURS="0")
p = subprocess.Popen([PY, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "warning"],
                     cwd=NEW, env=env, stdout=subprocess.DEVNULL, stderr=open(os.path.join(root, "server.log"), "w"))
try:
    for _ in range(360):
        try:
            if get("/api/health")[0] == 200: break
        except Exception: pass
        time.sleep(0.5)
    code, h = get("/api/health")
    check("4.2.0 starts on the production copy", code == 200 and h.get("version") == "4.2.0" and h.get("schema_version") == 5, h)
    backups = [f for f in os.listdir(bk) + os.listdir(data) if "pre_migration" in f]
    check("pre-migration backup written", bool(backups), backups)
    code, spec = get("/openapi.json")
    paths = set(spec["paths"]) if spec else set()
    need = {"/api/pairing/inspect", "/api/pairing/approve", "/api/account/device-login"}
    check("QR pairing endpoints present", need <= paths, sorted(p for p in paths if "pair" in p or "account" in p))
finally:
    p.terminate()
    try: p.wait(15)
    except Exception: p.kill()
after = dump(db, set(before))
for t, (cols, rows) in before.items():
    acols, _ = after[t]
    c = sqlite3.connect(db)
    arows = sorted(map(repr, c.execute(f"select {', '.join(chr(34)+x+chr(34) for x in cols)} from '{t}'"))); c.close()
    if t == "schema_version":
        check(f"table {t}: old rows kept", set(rows) <= set(arows), f"{len(rows)} -> {len(arows)}"); continue
    check(f"table {t}: {len(rows)} rows unchanged", rows == arows, f"{len(rows)} -> {len(arows)}")
c = sqlite3.connect(db)
cols = [r[1] for r in c.execute("pragma table_info('devices')")]
if "scopes" in cols:
    n = c.execute("select count(*) from devices where scopes is not null").fetchone()[0]
    check("legacy devices keep NULL scopes (full access)", n == 0, f"{n} with scopes")
check("integrity_check", c.execute("pragma integrity_check").fetchone()[0] == "ok")
new_tables = sorted(r[0] for r in c.execute("select name from sqlite_master where type='table'") if r[0] not in before)
print("new tables:", new_tables); c.close()
print(f"SUMMARY {sum(res)}/{len(res)} passed  (work dir {root})")
sys.exit(0 if all(res) else 1)
