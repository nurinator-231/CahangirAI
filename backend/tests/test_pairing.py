"""Owner account, portal sessions, QR pairing, device registry and revocation (schema v5)."""
import base64
import threading
import time

import pytest
from conftest import ADMIN
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from fastapi.testclient import TestClient

from app import account as acct
from app.database import get_db
from app.main import app
from app.owner_auth import COOKIE_SECURE_NAME
from app.security import totp_now

PASSWORD = "correct horse battery staple"
ORIGIN = "https://portal.example"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Device:
    """A simulated target device (Copilot-like) holding its own key pair."""

    def __init__(self, client, kind="ed25519", device_id=None, name="Copilot PC"):
        self.client = client
        self.key = ed25519.Ed25519PrivateKey.generate() if kind == "ed25519" else ec.generate_private_key(ec.SECP256R1())
        self.kind = kind
        self.device_id = device_id or f"copilot-{time.time_ns()}"
        self.name = name
        self.ts = int(time.time() * 1000)

    @property
    def public_key(self) -> str:
        return b64(self.key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))

    def sign(self, message: bytes) -> str:
        if self.kind == "ed25519":
            return b64(self.key.sign(message))
        return b64(self.key.sign(message, ec.ECDSA(hashes.SHA256())))

    def request(self, scopes=("devices.read",)):
        r = self.client.post("/api/pairing/requests", json={
            "device_id": self.device_id, "device_name": self.name, "device_type": "desktop", "app_id": "cahangir-copilot",
            "app_version": "0.3.0", "platform": "windows", "public_key": self.public_key, "scopes": list(scopes)})
        assert r.status_code == 200, r.text
        self.created = r.json()
        return self.created

    def claim(self, request_id=None, ts=None):
        self.ts = max(self.ts + 1, int(time.time() * 1000)) if ts is None else ts
        rid = request_id or self.created["request_id"]
        sig = self.sign(f"cahangir-pairing-claim:v1\n{rid}\n{self.ts}".encode())
        return self.client.post(f"/api/pairing/requests/{rid}/claim", json={"timestamp": self.ts, "signature": sig})

    def ref(self, **extra):
        return {"request_id": self.created["request_id"], "secret": self.created["secret"], **extra}


@pytest.fixture
def portal(client):
    """A browser: HTTPS (so the Secure cookie is sent) with a fresh owner account."""
    with get_db() as conn:
        for t in ("accounts", "account_sessions", "recovery_codes"):
            conn.execute(f"DELETE FROM {t};")
        acct.create_owner(conn, "owner", PASSWORD)
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def admin_on(c, headers=None):
    """Turns admin mode on for this owner session with a fresh server admin code (4.5.0)."""
    from app.admin_mode import issue_admin_code
    with get_db() as conn:
        code = issue_admin_code(conn)["code"]
    r = c.post("/api/admin/elevate", headers=headers, json={"password": PASSWORD, "code": code})
    assert r.status_code == 200 and r.json()["admin"], r.text


def login(c, **extra):
    r = c.post("/api/account/login", json={"username": "owner", "password": PASSWORD, **extra}, headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    c.headers.update({"X-CSRF-Token": r.json()["csrf_token"], "Origin": ORIGIN})
    return r.json()


# ------------------------------------------------------------------ account and sessions
def test_status_and_no_public_signup(portal):
    assert portal.get("/api/account/status").json()["configured"] is True
    assert portal.post("/api/account/register", json={}).status_code in (404, 405)


def test_login_sets_hardened_cookie_and_session_works(portal):
    r = portal.post("/api/account/login", json={"username": "owner", "password": PASSWORD})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(COOKIE_SECURE_NAME + "=")
    for attr in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"):
        assert attr.lower() in cookie.lower()
    assert "token" not in r.text.lower().replace("csrf_token", "")  # the session token is only in the cookie
    assert r.headers["cache-control"] == "no-store"
    s = portal.get("/api/account/session").json()
    assert s["account"]["username"] == "owner" and s["csrf_token"] == r.json()["csrf_token"]


def test_wrong_password_and_unknown_user_look_the_same(portal):
    a = portal.post("/api/account/login", json={"username": "owner", "password": "wrong password here"})
    b = portal.post("/api/account/login", json={"username": "nobody", "password": "wrong password here"})
    assert a.status_code == b.status_code == 401
    assert a.json() == b.json()


def test_login_rate_limit(portal):
    for _ in range(8):
        assert portal.post("/api/account/login", json={"username": "owner", "password": "nope nope nope"}).status_code == 401
    r = portal.post("/api/account/login", json={"username": "owner", "password": PASSWORD})
    assert r.status_code == 429 and "retry-after" in r.headers


def test_protected_routes_need_session(portal):
    for path in ("/api/portal/overview", "/api/portal/devices", "/api/account/sessions", "/api/account/events"):
        r = portal.get(path)
        assert r.status_code == 401 and r.json()["detail"]["error"] == "session_required"


def test_csrf_and_origin_required_for_changes(portal):
    login(portal)
    portal.headers.pop("X-CSRF-Token")
    r = portal.post("/api/account/logout")
    assert r.status_code == 403 and r.json()["detail"]["error"] == "csrf_failed"
    s = portal.get("/api/account/session").json()
    r = portal.post("/api/account/logout", headers={"X-CSRF-Token": s["csrf_token"], "Origin": "https://evil.example"})
    assert r.status_code == 403 and r.json()["detail"]["error"] == "bad_origin"
    r = portal.post("/api/account/logout", headers={"X-CSRF-Token": s["csrf_token"]})
    assert r.status_code == 200
    assert portal.get("/api/account/session").status_code == 401


def test_new_session_on_every_login_no_fixation(portal):
    first = login(portal)
    old_cookie = portal.cookies.get(COOKIE_SECURE_NAME)
    second = login(portal)
    assert first["session_id"] != second["session_id"]
    assert portal.cookies.get(COOKIE_SECURE_NAME) != old_cookie


def test_idle_timeout_ends_session(portal):
    login(portal)
    with get_db() as conn:
        conn.execute("UPDATE account_sessions SET last_used_at = last_used_at - idle_timeout_ms - 1000;")
    assert portal.get("/api/account/session").status_code == 401


def test_session_list_and_revoke_other(portal):
    login(portal)
    with TestClient(app, base_url="https://testserver") as other:
        login(other)
        sessions = portal.get("/api/account/sessions").json()
        assert len(sessions) == 2 and sum(s["current"] for s in sessions) == 1
        victim = next(s for s in sessions if not s["current"])
        assert portal.post(f"/api/account/sessions/{victim['session_id']}/revoke").json()["current"] is False
        assert other.get("/api/account/session").status_code == 401
    assert portal.get("/api/account/session").status_code == 200


def test_password_change_signs_out_others(portal):
    login(portal)
    with TestClient(app, base_url="https://testserver") as other:
        login(other)
        assert portal.post("/api/account/password", json={"current_password": "wrong one wrong", "new_password": "another long passphrase"}).status_code == 403
        assert portal.post("/api/account/password", json={"current_password": PASSWORD, "new_password": "short"}).status_code == 400
        r = portal.post("/api/account/password", json={"current_password": PASSWORD, "new_password": "another long passphrase"})
        assert r.status_code == 200 and r.json()["sessions_signed_out"] == 1
        assert other.get("/api/account/session").status_code == 401
    assert portal.get("/api/account/session").status_code == 200


def test_totp_enrolment_login_replay_and_recovery_codes(portal):
    login(portal)
    setup = portal.post("/api/account/mfa/totp/setup", json={"password": PASSWORD}).json()
    assert setup["otpauth_uri"].startswith("otpauth://totp/")
    assert portal.post("/api/account/mfa/totp/confirm", json={"code": "000000"}).status_code == 400
    codes = portal.post("/api/account/mfa/totp/confirm", json={"code": totp_now(setup["secret"])}).json()["recovery_codes"]
    assert len(codes) == 10 and len(set(codes)) == 10
    assert portal.get("/api/account/security").json()["mfa_enabled"] is True

    with TestClient(app, base_url="https://testserver") as c:
        r = c.post("/api/account/login", json={"username": "owner", "password": PASSWORD})
        assert r.status_code == 401 and r.json()["detail"]["error"] == "mfa_required"
        # The code used to confirm enrolment cannot be replayed.
        r = c.post("/api/account/login", json={"username": "owner", "password": PASSWORD, "otp": totp_now(setup["secret"])})
        assert r.status_code == 401 and r.json()["detail"]["error"] == "mfa_invalid"
        future = totp_now(setup["secret"], at=time.time() + 30)
        assert c.post("/api/account/login", json={"username": "owner", "password": PASSWORD, "otp": future}).status_code == 200
        assert c.post("/api/account/login", json={"username": "owner", "password": PASSWORD, "otp": future}).status_code == 401
        # A recovery code works once.
        r = c.post("/api/account/login", json={"username": "owner", "password": PASSWORD, "recovery_code": codes[0].upper()})
        assert r.status_code == 200 and r.json()["recovery_code_used"] and r.json()["recovery_codes_remaining"] == 9
        assert c.post("/api/account/login", json={"username": "owner", "password": PASSWORD, "recovery_code": codes[0]}).status_code == 401
    # Regenerating needs password + a code; the old codes stop working.
    assert portal.post("/api/account/recovery-codes", json={"password": PASSWORD}).status_code == 403
    new = portal.post("/api/account/recovery-codes", json={"password": PASSWORD, "code": codes[1]}).json()["recovery_codes"]
    assert set(new).isdisjoint(codes)
    assert portal.post("/api/account/mfa/totp/disable", json={"password": PASSWORD, "code": new[0]}).status_code == 200
    assert portal.get("/api/account/security").json()["mfa_enabled"] is False
    kinds = [e["kind"] for e in portal.get("/api/account/events").json()["events"]]
    for k in ("mfa_enabled", "recovery_code_used", "recovery_codes_regenerated", "mfa_disabled"):
        assert k in kinds
    assert not any(c in str(portal.get("/api/account/events").json()) for c in codes + new)


def test_cors_only_for_configured_portal_origin(portal):
    ok = portal.options("/api/account/login", headers={"Origin": ORIGIN, "Access-Control-Request-Method": "POST"})
    assert ok.status_code == 204 and ok.headers["access-control-allow-origin"] == ORIGIN
    assert ok.headers["access-control-allow-credentials"] == "true"
    bad = portal.options("/api/account/login", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
    assert bad.status_code == 403 and "access-control-allow-origin" not in bad.headers
    r = portal.get("/api/account/status", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers


# ------------------------------------------------------------------ pairing
def test_full_qr_pairing_lifecycle(portal, client):
    login(portal)
    dev = Device(client)
    created = dev.request(scopes=("devices.read", "sync"))
    assert created["qr_payload"].startswith("cahangir://pair?v=1&r=" + created["request_id"])
    assert created["secret"] in created["qr_payload"] and "cg_" not in created["qr_payload"]
    assert dev.claim().json()["status"] == "pending"

    details = portal.post("/api/pairing/inspect", json=dev.ref(fingerprint=created["fingerprint"][:16])).json()
    assert details["device_name"] == "Copilot PC" and details["app_id"] == "cahangir-copilot"
    assert {s["scope"] for s in details["requested_scopes"]} == {"devices.read", "sync"}
    assert details["existing_device"] is None and details["fingerprint"] == created["fingerprint"]
    # Inspecting authorizes nothing.
    assert dev.claim().json()["status"] == "pending"

    r = portal.post("/api/pairing/approve", json=dev.ref(scopes=["devices.read"], device_name="Desk PC"))
    assert r.status_code == 200 and r.json()["status"] == "approved"
    got = dev.claim().json()
    assert got["status"] == "approved" and got["api_token"].startswith("cg_") and got["scopes"] == ["devices.read"]
    # The credential is handed out exactly once.
    again = dev.claim().json()
    assert again["status"] == "consumed" and again.get("api_token") is None

    h = {"Authorization": "Bearer " + got["api_token"]}
    assert client.get("/api/whoami", headers=h).json()["device_name"] == "Desk PC"
    assert client.get("/api/devices", headers=h).status_code == 200
    # Scope enforcement: sync and AI were not granted.
    r = client.post("/api/sync", headers=h, json={"device_id": dev.device_id, "since_rev": 0})
    assert r.status_code == 403 and r.json()["detail"]["error"] == "scope_missing"
    assert client.get("/api/tasks", headers=h).status_code == 403

    reg = {d["device_id"]: d for d in portal.get("/api/portal/devices").json()}
    d = reg[dev.device_id]
    assert d["status"] == "restricted" and d["paired_via"] == "qr" and d["connectivity"] == "online"
    assert d["key"]["fingerprint"] == created["fingerprint"]

    # Revocation needs admin mode and an explicit confirmation, then the token stops working at once.
    r = portal.post(f"/api/portal/devices/{dev.device_id}/revoke", json={"confirm_device_id": dev.device_id})
    assert r.status_code == 403 and r.json()["detail"]["error"] == "admin_required"
    admin_on(portal)
    assert portal.post(f"/api/portal/devices/{dev.device_id}/revoke", json={"confirm_device_id": "x"}).status_code == 422
    r = portal.post(f"/api/portal/devices/{dev.device_id}/revoke", json={"confirm_device_id": dev.device_id})
    assert r.status_code == 200 and r.json()["status"] == "revoked" and r.json()["revoked_at"]
    assert client.get("/api/whoami", headers=h).status_code == 403
    # ...and the device key can no longer obtain a new token.
    nonce = client.post("/api/auth/key-challenge", json={"device_id": dev.device_id}).json()["nonce"]
    sig = dev.sign(f"cahangir-key-token:v1\n{dev.device_id}\n{nonce}".encode())
    assert client.post("/api/auth/key-token", json={"device_id": dev.device_id, "nonce": nonce, "signature": sig}).status_code == 401
    kinds = [e["kind"] for e in portal.get("/api/account/events").json()["events"]]
    for k in ("pairing_requested", "pairing_approved", "device_paired", "device_revoked"):
        assert k in kinds


def test_p256_device_key_is_accepted(portal, client):
    login(portal)
    dev = Device(client, kind="p256")
    dev.request()
    assert portal.post("/api/pairing/approve", json=dev.ref()).status_code == 200
    assert dev.claim().json()["status"] == "approved"


def test_rejection(portal, client):
    login(portal)
    dev = Device(client)
    dev.request()
    assert portal.post("/api/pairing/reject", json=dev.ref()).json()["status"] == "rejected"
    assert dev.claim().json()["status"] == "rejected"
    r = portal.post("/api/pairing/approve", json=dev.ref())
    assert r.status_code == 409 and r.json()["detail"]["error"] == "already_decided"


def test_expired_request_fails_safely(portal, client):
    login(portal)
    dev = Device(client)
    dev.request()
    with get_db() as conn:
        conn.execute("UPDATE pairing_requests SET expires_at = 1 WHERE request_id = ?;", (dev.created["request_id"],))
    r = portal.post("/api/pairing/inspect", json=dev.ref())
    assert r.status_code == 410 and r.json()["detail"]["error"] == "expired"
    assert portal.post("/api/pairing/approve", json=dev.ref()).status_code == 410
    assert dev.claim().json()["status"] == "expired"


def test_unclaimed_approval_expires(portal, client):
    login(portal)
    dev = Device(client)
    dev.request()
    portal.post("/api/pairing/approve", json=dev.ref())
    with get_db() as conn:
        conn.execute("UPDATE pairing_requests SET claim_expires_at = 1 WHERE request_id = ?;", (dev.created["request_id"],))
    assert dev.claim().json()["status"] == "expired"


def test_invalid_and_guessed_challenges(portal, client):
    login(portal)
    dev = Device(client)
    dev.request()
    unknown = portal.post("/api/pairing/inspect", json={"request_id": "pr_0000000000000000", "secret": "x" * 22})
    wrong = portal.post("/api/pairing/inspect", json={"request_id": dev.created["request_id"], "secret": "y" * 22})
    assert unknown.status_code == wrong.status_code == 404 and unknown.json() == wrong.json()
    for _ in range(4):
        portal.post("/api/pairing/inspect", json={"request_id": dev.created["request_id"], "secret": "y" * 22})
    # Five wrong secrets close the request, even for the right secret afterwards.
    r = portal.post("/api/pairing/inspect", json=dev.ref())
    assert r.status_code == 409
    assert dev.claim().json()["status"] == "rejected"


def test_fingerprint_mismatch_is_refused(portal, client):
    login(portal)
    dev = Device(client)
    dev.request()
    r = portal.post("/api/pairing/inspect", json=dev.ref(fingerprint="0000000000000000"))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "fingerprint_mismatch"


def test_claims_need_the_device_key_and_cannot_be_replayed(portal, client):
    login(portal)
    dev = Device(client)
    dev.request()
    intruder = Device(client)
    intruder.created = dev.created
    r = intruder.claim()
    assert r.status_code == 401 and r.json()["detail"]["error"] == "bad_signature"
    first = dev.claim()
    assert first.status_code == 200
    portal.post("/api/pairing/approve", json=dev.ref())
    # Replaying the captured (older) signed poll after approval does not release the token.
    r = dev.claim(ts=dev.ts)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "replayed"
    assert dev.claim().json()["status"] == "approved"


def test_concurrent_approvals_only_one_wins(portal, client):
    login(portal)
    dev = Device(client)
    dev.request()
    results = []

    def go(path):
        results.append(portal.post(path, json=dev.ref()).status_code)

    threads = [threading.Thread(target=go, args=("/api/pairing/approve" if i % 2 == 0 else "/api/pairing/reject",)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(200) == 1 and all(code == 409 for code in results if code != 200)
    with get_db() as conn:
        assert conn.execute("SELECT status FROM pairing_requests WHERE request_id = ?;", (dev.created["request_id"],)).fetchone()[0] in ("approved", "rejected")


def test_same_qr_scanned_twice_pairs_one_device(portal, client):
    login(portal)
    dev = Device(client)
    dev.request()
    assert portal.post("/api/pairing/approve", json=dev.ref()).status_code == 200
    assert portal.post("/api/pairing/approve", json=dev.ref()).status_code == 409
    dev.claim()
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM devices WHERE device_id = ?;", (dev.device_id,)).fetchone()[0] == 1


def test_scanning_alone_never_authorizes(client):
    dev = Device(client)
    dev.request()
    # No owner session: inspect/approve are refused.
    for path in ("/api/pairing/inspect", "/api/pairing/approve"):
        assert client.post(path, json=dev.ref()).status_code == 401
    assert dev.claim().json()["status"] == "pending"


def test_existing_device_is_flagged_and_repairing_replaces_its_key(portal, client):
    login(portal)
    dev = Device(client)
    dev.request()
    portal.post("/api/pairing/approve", json=dev.ref())
    old_token = dev.claim().json()["api_token"]
    second = Device(client, device_id=dev.device_id)
    second.request()
    details = portal.post("/api/pairing/inspect", json=second.ref()).json()
    assert details["existing_device"] == {"device_id": dev.device_id, "device_name": "Copilot PC", "revoked": False, "same_key": False}
    portal.post("/api/pairing/approve", json=second.ref())
    new_token = second.claim().json()["api_token"]
    assert client.get("/api/whoami", headers={"Authorization": "Bearer " + old_token}).status_code == 401
    assert client.get("/api/whoami", headers={"Authorization": "Bearer " + new_token}).status_code == 200


def test_bad_requests_are_validated(client):
    base = {"device_id": "ok", "device_name": "x", "app_id": "a", "public_key": "A" * 60}
    r = client.post("/api/pairing/requests", json=base)
    assert r.status_code == 422 and r.json()["detail"]["error"] == "bad_public_key"
    rsa_like = b64(ec.generate_private_key(ec.SECP384R1()).public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))
    assert client.post("/api/pairing/requests", json={**base, "public_key": rsa_like}).json()["detail"]["error"] == "bad_public_key"
    dev = Device(client)
    assert client.post("/api/pairing/requests", json={**base, "public_key": dev.public_key, "device_id": "bad id!"}).status_code == 422
    assert client.post("/api/pairing/requests", json={**base, "public_key": dev.public_key, "scopes": ["admin"]}).json()["detail"]["error"] == "bad_scope"


def test_request_creation_is_rate_limited(client):
    for _ in range(10):
        Device(client).request()
    dev = Device(client)
    r = client.post("/api/pairing/requests", json={"device_id": dev.device_id, "device_name": "x", "app_id": "a", "public_key": dev.public_key})
    assert r.status_code == 429


def test_key_token_reissues_a_lost_credential(portal, client):
    login(portal)
    dev = Device(client)
    dev.request()
    portal.post("/api/pairing/approve", json=dev.ref())
    old = dev.claim().json()["api_token"]
    nonce = client.post("/api/auth/key-challenge", json={"device_id": dev.device_id}).json()["nonce"]
    bad = client.post("/api/auth/key-token", json={"device_id": dev.device_id, "nonce": nonce, "signature": Device(client).sign(b"x")})
    assert bad.status_code == 401
    nonce = client.post("/api/auth/key-challenge", json={"device_id": dev.device_id}).json()["nonce"]
    body = {"device_id": dev.device_id, "nonce": nonce, "signature": dev.sign(f"cahangir-key-token:v1\n{dev.device_id}\n{nonce}".encode())}
    r = client.post("/api/auth/key-token", json=body)
    assert r.status_code == 200
    assert client.post("/api/auth/key-token", json=body).status_code == 401  # nonce is single use
    assert client.get("/api/whoami", headers={"Authorization": "Bearer " + old}).status_code == 401
    assert client.get("/api/whoami", headers={"Authorization": "Bearer " + r.json()["api_token"]}).status_code == 200


# ------------------------------------------------------------------ launcher as approver
def test_launcher_approves_with_device_bound_owner_session(portal, client, make_device):
    phone_id, phone = make_device("s25")  # an already paired launcher (legacy pairing, all scopes)
    r = client.post("/api/account/device-login", headers=phone, json={"username": "owner", "password": "bad password!!"})
    assert r.status_code == 401
    ow = client.post("/api/account/device-login", headers=phone, json={"username": "owner", "password": PASSWORD}).json()
    hdr = {**phone, "X-Owner-Session": ow["owner_session"]}
    dev = Device(client)
    dev.request()
    assert client.post("/api/pairing/inspect", headers=hdr, json=dev.ref()).status_code == 200
    # The owner session is bound to the phone: another device's token cannot use it.
    _, other = make_device("other")
    r = client.post("/api/pairing/inspect", headers={**other, "X-Owner-Session": ow["owner_session"]}, json=dev.ref())
    # The code is also in a header, so clients that cannot read a 401 body never confuse it with a lost device token.
    assert r.status_code == 401 and r.headers["x-cahangir-error"] == "session_required"
    # No cookie, no CSRF needed for the native client; approval works and the device gets its token.
    assert client.post("/api/pairing/approve", headers=hdr, json=dev.ref()).status_code == 200
    assert dev.claim().json()["status"] == "approved"
    assert any(d["device_id"] == dev.device_id for d in client.get("/api/portal/devices", headers=hdr).json())
    # Revoking the phone ends its owner session too.
    login(portal)
    admin_on(portal)
    assert portal.post(f"/api/portal/devices/{phone_id}/revoke", json={"confirm_device_id": phone_id}).status_code == 200
    assert client.get("/api/portal/devices", headers=hdr).status_code == 401


def test_device_login_requires_a_device_token(portal, client):
    r = client.post("/api/account/device-login", json={"username": "owner", "password": PASSWORD})
    assert r.status_code == 401


# ------------------------------------------------------------------ registry
def test_overview_counts_are_real(portal, client, make_device):
    login(portal)
    make_device("legacy")
    o = portal.get("/api/portal/overview").json()
    with get_db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
        revoked = conn.execute("SELECT COUNT(*) FROM devices WHERE is_revoked = 1").fetchone()[0]
    assert o["devices_total"] == total and o["devices_revoked"] == revoked
    assert o["devices_trusted"] + o["devices_restricted"] + o["devices_revoked"] == total
    assert o["mfa_enabled"] is False


def test_rename_and_scope_change(portal, client):
    login(portal)
    dev = Device(client)
    dev.request(scopes=("devices.read", "sync"))
    portal.post("/api/pairing/approve", json=dev.ref())
    tok = dev.claim().json()["api_token"]
    h = {"Authorization": "Bearer " + tok}
    assert client.post("/api/sync", headers=h, json={"device_id": dev.device_id, "since_rev": 0}).status_code == 200
    r = portal.patch(f"/api/portal/devices/{dev.device_id}", json={"device_name": "  Office   PC "})
    assert r.json()["device_name"] == "Office PC"
    assert portal.post(f"/api/portal/devices/{dev.device_id}/scopes", json={"scopes": ["devices.read"]}).json()["status"] == "restricted"
    assert client.post("/api/sync", headers=h, json={"device_id": dev.device_id, "since_rev": 0}).status_code == 403
    assert portal.post(f"/api/portal/devices/{dev.device_id}/scopes", json={"scopes": ["root"]}).status_code == 422
    assert portal.get("/api/portal/devices/nope").status_code == 404


def test_legacy_devices_keep_full_access(client, make_device):
    _, h = make_device("legacy_full")
    assert client.post("/api/sync", headers=h, json={"device_id": "x", "since_rev": 0}).status_code == 200
    assert client.get("/api/p2p/credentials", headers=h).status_code == 200


def test_admin_token_is_not_an_owner_session(client):
    assert client.get("/api/portal/devices", headers={"X-Admin-Token": ADMIN}).status_code == 401


# ------------------------------------------------------------------ primitives and provisioning
def test_totp_matches_rfc6238_vector():
    secret = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
    assert totp_now(secret, at=59) == "287082"            # RFC 6238 appendix B (SHA-1), last 6 digits
    assert totp_now(secret, at=1111111109) == "081804"


def test_password_hashing_and_policy():
    from app.security import hash_password, password_problem, verify_password

    h = hash_password(PASSWORD)
    assert h.startswith("scrypt$") and PASSWORD not in h
    assert verify_password(PASSWORD, h) and not verify_password(PASSWORD + "x", h)
    assert verify_password(PASSWORD, None) is False
    assert password_problem("short") and password_problem("aaaaaaaaaaaaaaaa") and password_problem("owner_owner_1", "owner_owner_1")
    assert password_problem(PASSWORD) is None


def test_owner_provisioning_rules(client):
    with get_db() as conn:
        for t in ("accounts", "account_sessions", "recovery_codes"):
            conn.execute(f"DELETE FROM {t};")
        with pytest.raises(acct.AccountError):
            acct.create_owner(conn, "owner", "weak")
        with pytest.raises(acct.AccountError):
            acct.create_owner(conn, "bad name!", PASSWORD)
        acct.create_owner(conn, "owner", PASSWORD)
        with pytest.raises(acct.AccountError):
            acct.create_owner(conn, "second", PASSWORD)
    assert acct._main(["account", "status"]) == 0
    assert acct._main(["account", "bogus"]) == 2


def test_claim_polling_is_limited_per_address_too(client):
    codes = {client.post(f"/api/pairing/requests/pr_{i:016x}/claim", json={"timestamp": 1, "signature": "A" * 86}).status_code
             for i in range(305)}
    assert 429 in codes and codes <= {404, 429}
