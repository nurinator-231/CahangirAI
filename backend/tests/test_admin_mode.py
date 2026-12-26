"""Admin mode (4.5.0, schema 8): a fresh second proof before devices can be revoked or removed."""
import sqlite3
import subprocess
import sys
import time

import pytest
from fastapi.testclient import TestClient

from app import account as acct
from app import database
from app.admin_mode import issue_admin_code, looks_like_admin_code
from app.database import get_db, init_db
from app.main import app
from app.security import totp_now
from test_sync import sync

PASSWORD = "correct horse battery staple"


@pytest.fixture
def owner(client):
    with get_db() as conn:
        for t in ("accounts", "account_sessions", "recovery_codes", "admin_codes"):
            conn.execute(f"DELETE FROM {t};")
        acct.create_owner(conn, "owner", PASSWORD)
    yield


def owner_headers(client, dev_headers):
    r = client.post("/api/account/device-login", headers=dev_headers, json={"username": "owner", "password": PASSWORD})
    assert r.status_code == 200, r.text
    return {**dev_headers, "X-Owner-Session": r.json()["owner_session"]}


def new_code() -> str:
    with get_db() as conn:
        return issue_admin_code(conn)["code"]


def elevate(client, h, code=None, password=PASSWORD):
    return client.post("/api/admin/elevate", headers=h, json={"password": password, "code": code or new_code()})


def remove(client, h, device_id, confirm=None):
    return client.post(f"/api/admin/devices/{device_id}/remove", headers=h, json={"confirm_device_id": confirm or device_id})


def test_admin_code_format(client):
    with get_db() as conn:
        c = issue_admin_code(conn)["code"]
    assert len(c) == 11 and c[5] == "-" and looks_like_admin_code(c) and looks_like_admin_code(c.lower().replace("-", " "))
    assert not looks_like_admin_code("123456") and not looks_like_admin_code("abcd-efgh-jkmn")


def test_status_and_elevate_with_server_code(owner, client, make_device):
    _, phone = make_device("s25")
    h = owner_headers(client, phone)
    s = client.get("/api/admin/status", headers=h).json()
    assert s["admin"] is False and s["mfa_enabled"] is False and s["accepted_proofs"] == ["admin_code"]
    code = new_code()
    r = elevate(client, h, code)
    assert r.status_code == 200 and r.json()["admin"] is True and r.json()["admin_until"] > time.time() * 1000
    # Single use: the same code cannot turn admin mode on again (for this or any session).
    h2 = owner_headers(client, phone)
    r = elevate(client, h2, code)
    assert r.status_code == 403 and r.json()["detail"]["error"] == "admin_proof_failed"
    assert client.get("/api/admin/status", headers=h2).json()["admin"] is False


def test_wrong_password_or_code_fails_and_is_audited(owner, client, make_device):
    _, phone = make_device("s25")
    h = owner_headers(client, phone)
    assert elevate(client, h, password="wrong password!!").status_code == 403
    assert elevate(client, h, code="ABCDE-FGHJK").status_code == 403          # never issued
    # Without 2FA an authenticator-looking code is not enough: only the server's admin code counts.
    assert elevate(client, h, code="123456").status_code == 403
    with get_db() as conn:
        kinds = [r[0] for r in conn.execute("SELECT kind FROM security_events ORDER BY id DESC LIMIT 3;")]
        details = " ".join(r[0] for r in conn.execute("SELECT detail FROM security_events;"))
    assert kinds == ["admin_mode_failed"] * 3
    assert "ABCDE" not in details  # codes are never written to the log


def test_a_new_code_cancels_the_previous_one_and_codes_expire(owner, client, make_device):
    _, phone = make_device("s25")
    h = owner_headers(client, phone)
    first = new_code()
    second = new_code()
    assert elevate(client, h, first).status_code == 403
    with get_db() as conn:
        conn.execute("UPDATE admin_codes SET expires_at = 1;")
    assert elevate(client, h, second).status_code == 403
    assert elevate(client, h).status_code == 200


def test_failures_are_rate_limited(owner, client, make_device):
    _, phone = make_device("s25")
    h = owner_headers(client, phone)
    for _ in range(5):
        assert elevate(client, h, password="wrong password!!").status_code == 403
    r = elevate(client, h)
    assert r.status_code == 429 and "retry-after" in r.headers


def test_totp_and_recovery_codes_work_when_2fa_is_on(owner, client, make_device):
    with TestClient(app, base_url="https://testserver") as portal:
        r = portal.post("/api/account/login", json={"username": "owner", "password": PASSWORD}, headers={"Origin": "https://portal.example"})
        portal.headers.update({"X-CSRF-Token": r.json()["csrf_token"], "Origin": "https://portal.example"})
        secret = portal.post("/api/account/mfa/totp/setup", json={"password": PASSWORD}).json()["secret"]
        codes = portal.post("/api/account/mfa/totp/confirm", json={"code": totp_now(secret)}).json()["recovery_codes"]
        # The browser portal can use admin mode too (CSRF still required).
        assert elevate(portal, None, code=codes[0]).status_code == 200
        assert portal.get("/api/admin/status").json()["admin"] is True
    _, phone = make_device("s25")
    r = client.post("/api/account/device-login", headers=phone,
                    json={"username": "owner", "password": PASSWORD, "otp": totp_now(secret, at=time.time() + 30)})
    h = {**phone, "X-Owner-Session": r.json()["owner_session"]}
    assert client.get("/api/admin/status", headers=h).json()["accepted_proofs"] == ["admin_code", "totp", "recovery_code"]
    assert elevate(client, h, code=codes[0]).status_code == 403          # recovery codes are single use
    assert elevate(client, h, code=codes[1]).status_code == 200
    h2 = {**phone, "X-Owner-Session": client.post(
        "/api/account/device-login", headers=phone, json={"username": "owner", "password": PASSWORD, "recovery_code": codes[2]}).json()["owner_session"]}
    assert elevate(client, h2, code=new_code()).status_code == 200  # the server code works with 2FA too
    assert client.get("/api/admin/status", headers=h2).json()["admin"] is True


def test_remove_needs_admin_mode_and_protects_own_device(owner, client, make_device):
    phone_id, phone = make_device("s25")
    lost_id, lost = make_device("lost")
    h = owner_headers(client, phone)
    r = remove(client, h, lost_id)
    assert r.status_code == 403 and r.json()["detail"]["error"] == "admin_required"
    r = client.post(f"/api/portal/devices/{lost_id}/revoke", headers=h, json={"confirm_device_id": lost_id})
    assert r.status_code == 403 and r.json()["detail"]["error"] == "admin_required"
    # A device token alone (no owner session) gets nowhere.
    assert remove(client, phone, lost_id).status_code == 401
    assert elevate(client, h).status_code == 200
    assert remove(client, h, lost_id, confirm="x").status_code == 422
    r = remove(client, h, phone_id)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "own_device"
    r = client.post(f"/api/portal/devices/{phone_id}/revoke", headers=h, json={"confirm_device_id": phone_id})
    assert r.status_code == 409
    assert remove(client, h, "no-such-device").status_code == 404
    assert client.get("/api/whoami", headers=lost).status_code == 200  # untouched so far


def test_remove_revokes_and_deletes_the_device(owner, client, make_device):
    phone_id, phone = make_device("s25")
    lost_id, lost = make_device("lost")
    sync(client, phone, phone_id, reminders=[{"id": "adm_r1", "text": "x", "created_at": 1, "updated_at": 2, "notify_devices": [lost_id]}])
    lost_owner = owner_headers(client, lost)
    h = owner_headers(client, phone)
    assert elevate(client, h).status_code == 200
    r = remove(client, h, lost_id)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["removed"] and body["revoked_now"] and body["reminders_released"] == 1 and body["device_name"] == "lost"
    assert client.get("/api/whoami", headers=lost).status_code in (401, 403)            # its token stopped working
    assert client.get("/api/admin/status", headers=lost_owner).status_code == 401       # its owner session ended
    assert all(d["device_id"] != lost_id for d in client.get("/api/devices", headers=phone).json())
    assert all(d["device_id"] != lost_id for d in client.get("/api/portal/devices", headers=h).json())
    assert client.get("/api/reminders/adm_r1", headers=phone).json()["notify_devices"] is None
    with get_db() as conn:
        ev = conn.execute("SELECT kind, device_id, detail FROM security_events WHERE kind = 'device_removed';").fetchall()
    assert len(ev) == 1 and ev[0]["device_id"] == lost_id and "lost" in ev[0]["detail"]


def test_remove_an_already_revoked_device(owner, client, make_device):
    _, phone = make_device("s25")
    old_id, old = make_device("old")
    h = owner_headers(client, phone)
    assert elevate(client, h).status_code == 200
    assert client.post(f"/api/portal/devices/{old_id}/revoke", headers=h, json={"confirm_device_id": old_id}).status_code == 200
    assert any(d["device_id"] == old_id and d["status"] == "revoked" for d in client.get("/api/portal/devices", headers=h).json())
    r = remove(client, h, old_id)
    assert r.status_code == 200 and r.json()["revoked_now"] is False
    assert remove(client, h, old_id).status_code == 404


def test_admin_mode_is_bound_to_one_session_and_ends(owner, client, make_device):
    _, phone = make_device("s25")
    other_id, other = make_device("pc")
    victim_id, _ = make_device("victim")
    h = owner_headers(client, phone)
    assert elevate(client, h).status_code == 200
    # Another paired device that knows the password gets its own session, which is not admin.
    ho = owner_headers(client, other)
    assert client.get("/api/admin/status", headers=ho).json()["admin"] is False
    assert remove(client, ho, victim_id).status_code == 403
    # It cannot borrow the phone's admin session either (sessions are bound to their device token).
    assert remove(client, {**other, "X-Owner-Session": h["X-Owner-Session"]}, victim_id).status_code == 401
    # Leaving admin mode, or letting it run out, ends it.
    assert client.post("/api/admin/exit", headers=h).json()["admin"] is False
    assert remove(client, h, victim_id).status_code == 403
    assert elevate(client, h).status_code == 200
    with get_db() as conn:
        conn.execute("UPDATE account_sessions SET admin_until = ? WHERE admin_until > 0;", (int(time.time() * 1000) - 1,))
    assert client.get("/api/admin/status", headers=h).json()["admin"] is False
    assert remove(client, h, victim_id).status_code == 403


def test_admin_mode_never_outlives_its_session(owner, client, make_device):
    _, phone = make_device("s25")
    h = owner_headers(client, phone)
    with get_db() as conn:
        conn.execute("UPDATE account_sessions SET expires_at = ?;", (int(time.time() * 1000) + 60_000,))
    until = elevate(client, h).json()["admin_until"]
    assert until <= time.time() * 1000 + 61_000


def test_capabilities_announce_admin_mode(client, make_device):
    _, h = make_device("cap")
    assert client.get("/api/capabilities", headers=h).json()["features"]["admin_mode"] is True


def test_cli_prints_a_working_code(owner, client, make_device):
    out = subprocess.run([sys.executable, "-m", "app.admin_code", "create"], capture_output=True, text=True,
                         cwd=str(database.Path(__file__).resolve().parent.parent), check=True).stdout
    code = out.split("Admin code: ")[1].split()[0]
    assert looks_like_admin_code(code)
    _, phone = make_device("s25")
    assert elevate(client, owner_headers(client, phone), code).status_code == 200


def test_v7_to_v8_migration_is_additive(tmp_path, monkeypatch):
    path = str(tmp_path / "v7.db")
    monkeypatch.setattr(database, "DB_PATH", path)
    init_db()
    with get_db() as conn:  # simulate a v7 database: drop what v8 added
        conn.execute("DROP TABLE admin_codes;")
        conn.execute("ALTER TABLE account_sessions DROP COLUMN admin_until;")
        conn.execute("DELETE FROM schema_version WHERE version >= 8;")
        conn.execute("INSERT INTO account_sessions (session_id, token_hash, account_id, kind, created_at, last_used_at, expires_at, "
                     "idle_timeout_ms, ip, user_agent, mfa) VALUES ('s1', 'h', 'owner', 'device', 1, 1, 2, 1, '', '', 0);")
    init_db()
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    assert c.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == database.CURRENT_SCHEMA_VERSION
    assert c.execute("SELECT admin_until FROM account_sessions WHERE session_id = 's1'").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM admin_codes").fetchone()[0] == 0
    c.close()
