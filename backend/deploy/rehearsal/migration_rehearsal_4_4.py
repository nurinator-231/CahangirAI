"""Migration rehearsal 4.2.0 (schema 5, = production) -> 4.4.0 (schema 7) on a THROW-AWAY data dir.

Data is created by the real 4.2.0 code through its own API (device pairing + sync v2), then 4.4.0 starts on the same
files and the new schema-6/7 paths are exercised with the OLD device token. Never touches production. Prints no tokens.
Paths come from the environment: REHEARSAL_PY (python with the backend requirements), REHEARSAL_OLD and
REHEARSAL_NEW (the two backend/ directories).
"""
import glob, json, os, secrets, shutil, sqlite3, subprocess, sys, tempfile, time, urllib.error, urllib.request

PY = os.environ.get("REHEARSAL_PY", sys.executable)
OLD = os.environ["REHEARSAL_OLD"]
NEW = os.environ["REHEARSAL_NEW"]
PORT = 8898
B = f"http://127.0.0.1:{PORT}"
results = []

def check(name, ok, detail=""):
    results.append(bool(ok)); print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""), flush=True)

def call(method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(B + path, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try: return e.code, json.loads(raw)
        except ValueError: return e.code, raw[:200]

def start(cwd, env):
    p = subprocess.Popen([PY, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "warning"],
                         cwd=cwd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(360):
        try:
            if call("GET", "/api/health")[0] == 200: return p
        except Exception: pass
        time.sleep(0.5)
    p.kill(); raise SystemExit("server did not start")

def stop(p):
    p.terminate()
    try: p.wait(15)
    except Exception: p.kill()

tmp = tempfile.mkdtemp(prefix="cg-mig-")
data, bk = os.path.join(tmp, "data"), os.path.join(tmp, "bk"); os.makedirs(data); os.makedirs(bk)
admin = "it_admin_" + secrets.token_hex(8)
env = dict(os.environ, CAHANGIR_DATA_DIR=data, CAHANGIR_BACKUP_DIR=bk, CAHANGIR_ADMIN_TOKEN=admin, CAHANGIR_BACKUP_INTERVAL_HOURS="0",
           CAHANGIR_PORTAL_COOKIE_SECURE="0")
try:
    p = start(OLD, env)
    _, h = call("GET", "/api/health"); check("4.2.0 up (production version)", h.get("version") == "4.2.0" and h.get("schema_version") == 5, f"{h.get('version')} schema {h.get('schema_version')}")
    code, reg = call("POST", "/api/auth/register-device", {"device_id": "launcher-sm-s931b-rehearsal", "device_name": "S25 (rehearsal)", "platform": "android-launcher"}, {"X-Admin-Token": admin})
    tok = reg.get("api_token") or reg.get("token") if isinstance(reg, dict) else None
    check("device paired on 4.2.0", code == 200 and bool(tok), f"HTTP {code}")
    auth = {"Authorization": f"Bearer {tok}"}
    now = int(time.time() * 1000)
    push = {"since_rev": 0, "client_timestamp": now,
            "tasks": [{"id": "task_rehearsal_1", "title": "Rehearsal task", "priority": "high", "status": "todo", "created_at": now, "updated_at": now, "base_rev": 0}],
            "reminders": [{"id": "rem_rehearsal_1", "text": "Rehearsal birthday", "due": now + 86400000, "repeat": json.dumps({"type": "yearly"}),
                           "notify_devices": json.dumps(["launcher-sm-s931b-rehearsal"]), "created_at": now, "updated_at": now, "base_rev": 0}]}
    code, res = call("POST", "/api/sync", push, auth)
    check("sync v2 push accepted by 4.2.0", code == 200 and not res.get("rejected"), f"HTTP {code} rejected={res.get('rejected') if isinstance(res, dict) else res}")
    _, before_tasks = call("GET", "/api/tasks", headers=auth); _, before_rem = call("GET", "/api/reminders", headers=auth)
    stop(p)
    db = glob.glob(os.path.join(data, "*.db"))
    check("schema-5 database written", bool(db), ",".join(os.path.basename(x) for x in db))
    p = start(NEW, env)
    _, h = call("GET", "/api/health"); check("4.4.0 starts on the same data (5 -> 7)", h.get("version") == "4.4.0" and h.get("schema_version") == 7, f"{h.get('version')} schema {h.get('schema_version')}")
    backups = [os.path.basename(x) for x in glob.glob(os.path.join(data, "*pre_migration*")) + glob.glob(os.path.join(bk, "*pre_migration*"))]
    check("pre-migration backup written before migrating", bool(backups), ",".join(backups))
    code, who = call("GET", "/api/whoami", headers=auth)
    check("old device token still valid after upgrade (no re-pairing)", code == 200, f"HTTP {code}")
    code, after_tasks = call("GET", "/api/tasks", headers=auth); code2, after_rem = call("GET", "/api/reminders", headers=auth)
    def strip(rows): return sorted((r["id"], r.get("title") or r.get("text"), r.get("server_rev")) for r in rows) if isinstance(rows, list) else rows
    check("tasks preserved", code == 200 and strip(after_tasks) == strip(before_tasks) and len(after_tasks) == 1, strip(after_tasks))
    check("reminders preserved (incl. ownership)", code2 == 200 and strip(after_rem) == strip(before_rem)
          and json.loads(after_rem[0].get("notify_devices") or "[]") == ["launcher-sm-s931b-rehearsal"], strip(after_rem))
    code, res = call("POST", "/api/sync", {"since_rev": 0, "client_timestamp": int(time.time() * 1000)}, auth)
    check("legacy device can still sync on 4.4.0 (NULL scopes = full access)", code == 200, f"HTTP {code}")
    code, caps = call("GET", "/api/capabilities", headers=auth)
    feats = caps.get("features", {}) if isinstance(caps, dict) else {}
    check("4.4.0 still advertises qr_pairing", code == 200 and feats.get("qr_pairing") is True, f"HTTP {code} features={sorted(feats)}")
    # Schema 6 with the old token: a birthday through sync, a command through the new pipeline, availability.
    now = int(time.time() * 1000)
    code, res = call("POST", "/api/sync", {"since_rev": 0, "client_timestamp": now, "birthdays": [
        {"id": "bday_rehearsal_1", "person": "Rehearsal", "month": 6, "day": 12, "created_at": now, "updated_at": now, "base_rev": 0}]}, auth)
    check("schema-6 entity (birthday) syncs", code == 200 and not res.get("rejected") and "bday_rehearsal_1" in res.get("acks", {}).get("birthdays", {}),
          f"HTTP {code} applied={res.get('applied', {}).get('birthdays') if isinstance(res, dict) else res}")
    code, rep = call("POST", "/api/assistant/command", {"text": "Sabah saat 10-da müəllimlə görüşüm var", "channel": "text", "timezone": "Asia/Baku"}, auth)
    check("assistant command answers", code == 200 and rep.get("status") in ("executed", "needs_confirmation", "needs_clarification"), f"HTTP {code} {rep.get('status') if isinstance(rep, dict) else rep}")
    code, av = call("GET", "/api/planning/availability?days=2", headers=auth)
    check("availability answers", code == 200 and len(av.get("days", [])) == 2, f"HTTP {code}")
    # 4.4.0 additions with the old (code-paired, NULL scopes) token: Flight Mode mesh key, device list, direct address.
    code, cred = call("GET", "/api/p2p/credentials", headers=auth)
    check("p2p credentials for the old phone token", code == 200 and len((cred or {}).get("mesh_key", "")) == 64, f"HTTP {code}")
    code, rep = call("PUT", "/api/p2p/address", {"hosts": ["100.100.44.111"], "port": 8765}, auth)
    check("direct address report accepted", code == 200, f"HTTP {code}")
    code, devs = call("GET", "/api/devices", headers=auth)
    items = devs if isinstance(devs, list) else (devs or {}).get("devices", [])
    me = [d for d in items if d.get("device_id") == "launcher-sm-s931b-rehearsal"]
    check("device list keeps the phone, with app_id and address", code == 200 and len(me) == 1 and "app_id" in me[0]
          and me[0].get("p2p_hosts") == ["100.100.44.111"], f"HTTP {code}")
    con = sqlite3.connect(db[0]); ic = con.execute("PRAGMA integrity_check").fetchone()[0]; con.close()
    check("SQLite integrity_check after migration", ic == "ok", ic)
    stop(p)
finally:
    shutil.rmtree(tmp, ignore_errors=True)
print(f"SUMMARY {sum(results)}/{len(results)} passed", flush=True)
sys.exit(0 if all(results) else 1)
