"""Migration rehearsal 4.4.0 (schema 7, = production) -> 4.5.0 (schema 8) on a THROW-AWAY data dir.

Data is created by the real 4.4.0 code (owner account, two paired devices, sync v2), then 4.5.0 starts on the same
files: old tokens, data and the owner account must survive, and admin mode + device removal must work end to end
(server admin code made by the CLI, exactly as on the server). Never touches production. Prints no tokens or codes.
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

tmp = tempfile.mkdtemp(prefix="cg-mig45-")
data, bk = os.path.join(tmp, "data"), os.path.join(tmp, "bk"); os.makedirs(data); os.makedirs(bk)
admin = "it_admin_" + secrets.token_hex(8)
pw = "rehearsal " + secrets.token_hex(6)
env = dict(os.environ, CAHANGIR_DATA_DIR=data, CAHANGIR_BACKUP_DIR=bk, CAHANGIR_ADMIN_TOKEN=admin, CAHANGIR_BACKUP_INTERVAL_HOURS="0",
           CAHANGIR_PORTAL_COOKIE_SECURE="0")

def pair(device_id, name):
    code, reg = call("POST", "/api/auth/register-device", {"device_id": device_id, "device_name": name, "platform": "android-launcher"}, {"X-Admin-Token": admin})
    tok = (reg.get("api_token") or reg.get("token")) if isinstance(reg, dict) else None
    return code, {"Authorization": f"Bearer {tok}"} if tok else {}

try:
    p = start(OLD, env)
    _, h = call("GET", "/api/health"); check("4.4.0 up (production version)", h.get("version") == "4.4.0" and h.get("schema_version") == 7, f"{h.get('version')} schema {h.get('schema_version')}")
    r = subprocess.run([PY, "-c", "import sys\nfrom app.database import get_db\nfrom app import account\nwith get_db() as c: account.create_owner(c, 'owner', sys.argv[1])", pw],
                       cwd=OLD, env=env, capture_output=True, text=True)
    check("owner account created on 4.4.0", r.returncode == 0, r.stderr[-200:])
    code, phone = pair("launcher-sm-s931b-rehearsal", "S25 (rehearsal)"); check("phone paired on 4.4.0", code == 200 and phone, f"HTTP {code}")
    code, pc = pair("copilot-pc-rehearsal", "PC (rehearsal)"); check("PC paired on 4.4.0", code == 200 and pc, f"HTTP {code}")
    now = int(time.time() * 1000)
    code, res = call("POST", "/api/sync", {"since_rev": 0, "client_timestamp": now,
        "tasks": [{"id": "task_rehearsal_1", "title": "Rehearsal task", "priority": "high", "status": "todo", "created_at": now, "updated_at": now, "base_rev": 0}],
        "reminders": [{"id": "rem_rehearsal_1", "text": "PC reminder", "due": now + 86400000, "notify_devices": json.dumps(["copilot-pc-rehearsal"]),
                       "created_at": now, "updated_at": now, "base_rev": 0}]}, phone)
    check("sync push accepted by 4.4.0", code == 200 and not res.get("rejected"), f"HTTP {code}")
    _, before_tasks = call("GET", "/api/tasks", headers=phone)
    stop(p)
    db = glob.glob(os.path.join(data, "*.db"))
    p = start(NEW, env)
    _, h = call("GET", "/api/health"); check("4.5.0 starts on the same data (7 -> 8)", h.get("version") == "4.5.0" and h.get("schema_version") == 8, f"{h.get('version')} schema {h.get('schema_version')}")
    backups = [os.path.basename(x) for x in glob.glob(os.path.join(data, "*pre_migration*")) + glob.glob(os.path.join(bk, "*pre_migration*"))]
    check("pre-migration backup written before migrating", any("v7_to_v8" in b for b in backups), ",".join(backups))
    check("old phone token still valid", call("GET", "/api/whoami", headers=phone)[0] == 200)
    check("old PC token still valid", call("GET", "/api/whoami", headers=pc)[0] == 200)
    code, after_tasks = call("GET", "/api/tasks", headers=phone)
    check("tasks preserved", code == 200 and [t["id"] for t in after_tasks] == [t["id"] for t in before_tasks])
    _, caps = call("GET", "/api/capabilities", headers=phone)
    check("4.5.0 advertises admin_mode", (caps or {}).get("features", {}).get("admin_mode") is True)
    code, li = call("POST", "/api/account/device-login", {"username": "owner", "password": pw}, phone)
    check("owner account (made on 4.4.0) signs in on 4.5.0", code == 200, f"HTTP {code}")
    oh = dict(phone, **{"X-Owner-Session": li.get("owner_session", "")}) if isinstance(li, dict) else phone
    code, err = call("POST", "/api/admin/devices/copilot-pc-rehearsal/remove", {"confirm_device_id": "copilot-pc-rehearsal"}, oh)
    check("removal refused without admin mode", code == 403 and err["detail"]["error"] == "admin_required", f"HTTP {code}")
    code, err = call("POST", "/api/portal/devices/copilot-pc-rehearsal/revoke", {}, oh)
    check("revoke refused without admin mode", code == 403, f"HTTP {code}")
    r = subprocess.run([PY, "-m", "app.admin_code", "create"], cwd=NEW, env=env, capture_output=True, text=True)
    import re as _re
    m = _re.search(r"[A-Z2-9]{5}-[A-Z2-9]{5}", r.stdout)
    check("admin code CLI works (as on the server)", r.returncode == 0 and m)
    code, st = call("POST", "/api/admin/elevate", {"password": pw, "code": m.group(0) if m else ""}, oh)
    check("admin mode turns on with password + admin code", code == 200 and st.get("admin") is True, f"HTTP {code}")
    code, err = call("POST", "/api/admin/devices/launcher-sm-s931b-rehearsal/remove", {"confirm_device_id": "launcher-sm-s931b-rehearsal"}, oh)
    check("phone cannot remove itself", code == 409, f"HTTP {code}")
    code, rm = call("POST", "/api/admin/devices/copilot-pc-rehearsal/remove", {"confirm_device_id": "copilot-pc-rehearsal"}, oh)
    check("PC removed in admin mode", code == 200 and rm.get("removed") is True, f"HTTP {code}")
    check("removed PC token no longer works", call("GET", "/api/whoami", headers=pc)[0] in (401, 403))
    check("phone still works after removing PC", call("GET", "/api/whoami", headers=phone)[0] == 200)
    con = sqlite3.connect(db[0]); ic = con.execute("PRAGMA integrity_check").fetchone()[0]
    left = con.execute("select count(*) from devices where device_id='copilot-pc-rehearsal'").fetchone()[0]; con.close()
    check("SQLite integrity ok, PC row deleted", ic == "ok" and left == 0, f"{ic}, rows={left}")
    stop(p)
finally:
    shutil.rmtree(tmp, ignore_errors=True)
print(f"SUMMARY {sum(results)}/{len(results)} passed", flush=True)
sys.exit(0 if all(results) else 1)
