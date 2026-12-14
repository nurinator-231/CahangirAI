"""Join invites: a connected device's owner makes a single-use invite, the new device scans it and joins with its own key.

The reverse of the QR request flow (test_pairing.py): no typing of the server address on the new device, one scan.
"""
import base64
import time

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

from app import account as acct
from app.database import get_db

PW = "invite test passphrase"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


@pytest.fixture
def owner(client, make_device):
    with get_db() as conn:
        for t in ("accounts", "account_sessions", "recovery_codes", "pairing_invites"):
            conn.execute(f"DELETE FROM {t};")
        acct.create_owner(conn, "owner", PW)
    dev, h = make_device("inviter")
    s = client.post("/api/account/device-login", headers=h, json={"username": "owner", "password": PW}).json()["owner_session"]
    return dev, {**h, "X-Owner-Session": s}


class Joiner:
    """A new device: ECDSA P-256 like the Android Keystore key (or Ed25519 like Copilot)."""

    def __init__(self, ed=False):
        self.key = ed25519.Ed25519PrivateKey.generate() if ed else ec.generate_private_key(ec.SECP256R1())
        self.ed = ed
        self.device_id = f"launcher-it-{time.time_ns()}"
        self.spki = _b64(self.key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))

    def sign(self, text: str) -> str:
        data = text.encode()
        return _b64(self.key.sign(data) if self.ed else self.key.sign(data, ec.ECDSA(hashes.SHA256())))

    def body(self, inv, secret=None, device_id=None):
        did = device_id or self.device_id
        return {"invite_id": inv["invite_id"], "secret": secret or inv["secret"], "device_id": did, "device_name": "New phone (Launcher)",
                "device_type": "phone", "app_id": "com.cahangir.launcher", "app_version": "0.1.0", "platform": "android-launcher",
                "public_key": self.spki, "signature": self.sign(f"cahangir-invite-redeem:v1\n{inv['invite_id']}\n{did}")}


def test_owner_only(client, make_device):
    _, h = make_device("plain")
    assert client.post("/api/pairing/invites", headers=h, json={}).status_code == 401
    assert client.post("/api/pairing/invites", json={}).status_code == 401


def test_one_scan_join(client, owner):
    _, h = owner
    inv = client.post("/api/pairing/invites", headers=h, json={}).json()
    assert inv["invite_id"].startswith("pi_") and inv["scopes"] == ["ai", "devices.read", "sync"]
    assert client.get(f"/api/pairing/invites/{inv['invite_id']}", headers=h).json()["status"] == "pending"
    j = Joiner()
    r = client.post("/api/pairing/invites/redeem", json=j.body(inv))
    assert r.status_code == 200, r.text
    done = r.json()
    assert done["device_id"] == j.device_id and set(done["scopes"]) == {"sync", "ai", "devices.read"}
    me = client.get("/api/whoami", headers={"Authorization": f"Bearer {done['api_token']}"})
    assert me.status_code == 200 and me.json()["device_id"] == j.device_id
    # The inviting device sees who joined; the invite cannot be used twice.
    st = client.get(f"/api/pairing/invites/{inv['invite_id']}", headers=h).json()
    assert st["status"] == "used" and st["device_id"] == j.device_id and st["device_name"] == "New phone (Launcher)"
    assert client.post("/api/pairing/invites/redeem", json=Joiner().body(inv)).status_code == 409
    with get_db() as conn:
        row = conn.execute("SELECT paired_via, key_alg, scopes FROM devices WHERE device_id = ?;", (j.device_id,)).fetchone()
        stored = conn.execute("SELECT secret_hash FROM pairing_invites WHERE invite_id = ?;", (inv["invite_id"],)).fetchone()[0]
    assert row["paired_via"] == "invite" and row["key_alg"] == "ecdsa-p256"
    assert inv["secret"] not in stored  # only a hash is kept


def test_ed25519_and_key_recovery(client, owner):
    """The joined device's key is registered, so the usual key-token recovery works later."""
    _, h = owner
    inv = client.post("/api/pairing/invites", headers=h, json={"scopes": ["devices.read"]}).json()
    j = Joiner(ed=True)
    assert client.post("/api/pairing/invites/redeem", json=j.body(inv)).json()["scopes"] == ["devices.read"]
    nonce = client.post("/api/auth/key-challenge", json={"device_id": j.device_id}).json()["nonce"]
    r = client.post("/api/auth/key-token", json={"device_id": j.device_id, "nonce": nonce,
                                                 "signature": j.sign(f"cahangir-key-token:v1\n{j.device_id}\n{nonce}")})
    assert r.status_code == 200 and r.json()["api_token"].startswith("cg_")


def test_wrong_secret_is_counted_and_closes_the_invite(client, owner):
    _, h = owner
    inv = client.post("/api/pairing/invites", headers=h, json={}).json()
    j = Joiner()
    for _ in range(5):
        assert client.post("/api/pairing/invites/redeem", json=j.body(inv, secret="x" * 22)).status_code == 404
    assert client.get(f"/api/pairing/invites/{inv['invite_id']}", headers=h).json()["status"] == "cancelled"
    assert client.post("/api/pairing/invites/redeem", json=j.body(inv)).status_code == 409


def test_signature_must_match_the_key_and_the_device(client, owner):
    _, h = owner
    inv = client.post("/api/pairing/invites", headers=h, json={}).json()
    j = Joiner()
    body = j.body(inv)
    body["device_id"] = j.device_id + "-other"  # signed for another id
    assert client.post("/api/pairing/invites/redeem", json=body).status_code == 401
    body = j.body(inv)
    body["public_key"] = Joiner().spki  # someone else's key
    assert client.post("/api/pairing/invites/redeem", json=body).status_code == 401
    assert client.get(f"/api/pairing/invites/{inv['invite_id']}", headers=h).json()["status"] == "pending"


def test_expired_and_cancelled(client, owner):
    _, h = owner
    inv = client.post("/api/pairing/invites", headers=h, json={}).json()
    with get_db() as conn:
        conn.execute("UPDATE pairing_invites SET expires_at = 1 WHERE invite_id = ?;", (inv["invite_id"],))
    assert client.post("/api/pairing/invites/redeem", json=Joiner().body(inv)).status_code == 410
    inv2 = client.post("/api/pairing/invites", headers=h, json={}).json()
    assert client.post(f"/api/pairing/invites/{inv2['invite_id']}/cancel", headers=h).json()["status"] == "cancelled"
    assert client.post("/api/pairing/invites/redeem", json=Joiner().body(inv2)).status_code == 409


def test_never_takes_over_an_active_device(client, owner, make_device):
    _, h = owner
    victim, _ = make_device("victim")
    with get_db() as conn:  # an active device that holds a key
        conn.execute("UPDATE devices SET key_fingerprint = 'aa' WHERE device_id = ?;", (victim,))
    inv = client.post("/api/pairing/invites", headers=h, json={}).json()
    r = client.post("/api/pairing/invites/redeem", json=Joiner().body(inv, device_id=victim))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "device_exists"


def test_open_invites_are_limited(client, owner):
    _, h = owner
    for _ in range(5):
        assert client.post("/api/pairing/invites", headers=h, json={}).status_code == 200
    assert client.post("/api/pairing/invites", headers=h, json={}).status_code == 429


def test_bad_scope(client, owner):
    _, h = owner
    assert client.post("/api/pairing/invites", headers=h, json={"scopes": ["root"]}).status_code == 422
