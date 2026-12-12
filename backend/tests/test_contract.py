"""API drift detection.

* docs/contract/openapi.json is a snapshot of the full OpenAPI document. Any API change
  fails this test until the snapshot is regenerated deliberately:
      CAHANGIR_UPDATE_OPENAPI=1 python -m pytest tests/test_contract.py
* docs/contract/launcher-contract.json lists what Cahangir Launcher uses; every endpoint,
  request field, response field and entity column in it must exist in the real app, and
  the calls are exercised end to end below.
"""
import json
import os
from pathlib import Path

from conftest import ADMIN

from app.entities import COMMON, ENTITIES
from app.main import app

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT = ROOT / "docs" / "contract" / "openapi.json"
CONTRACT = json.loads((ROOT / "docs" / "contract" / "launcher-contract.json").read_text(encoding="utf-8"))


def _openapi():
    return json.loads(json.dumps(app.openapi(), sort_keys=True))


def _resolve(spec, schema):
    while "$ref" in schema:
        name = schema["$ref"].split("/")[-1]
        schema = spec["components"]["schemas"][name]
    return schema


def test_openapi_snapshot_matches():
    current = json.dumps(_openapi(), indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    if os.environ.get("CAHANGIR_UPDATE_OPENAPI") == "1":
        SNAPSHOT.write_text(current, encoding="utf-8")
    assert SNAPSHOT.exists(), "run with CAHANGIR_UPDATE_OPENAPI=1 to create the snapshot"
    assert SNAPSHOT.read_text(encoding="utf-8") == current, (
        "The API changed. If intended, regenerate docs/contract/openapi.json (CAHANGIR_UPDATE_OPENAPI=1) "
        "and update docs/contract/launcher-contract.json in BOTH repositories when launcher-facing."
    )


def test_contract_endpoints_exist_with_declared_fields():
    spec = _openapi()
    for ep in CONTRACT["endpoints"]:
        op = spec["paths"].get(ep["path"], {}).get(ep["method"].lower())
        assert op is not None, f"{ep['method']} {ep['path']} missing"
        if ep["request"]:
            body = _resolve(spec, op["requestBody"]["content"]["application/json"]["schema"])
            missing = set(ep["request"]) - set(body.get("properties", {}))
            assert not missing, f"{ep['id']}: request fields {missing} not in schema"
        schema = op["responses"]["200"]["content"]["application/json"]["schema"]
        if "$ref" in schema and ep.get("response"):
            props = set(_resolve(spec, schema).get("properties", {}))
            missing = set(ep["response"]) - props
            assert not missing, f"{ep['id']}: response fields {missing} not in schema"


def test_contract_entities_exist():
    for entity, cols in CONTRACT["entities"].items():
        known = set(ENTITIES[entity].fields) | set(COMMON)
        assert set(cols) <= known, f"{entity}: {set(cols) - known}"


def _check(ep_id, data):
    ep = next(e for e in CONTRACT["endpoints"] if e["id"] == ep_id)
    if "response_item" in ep:
        assert isinstance(data, list) and data
        for item in data:
            assert set(ep["response_item"]) <= set(item), f"{ep_id}: {set(ep['response_item']) - set(item)}"
    else:
        assert set(ep["response"]) <= set(data), f"{ep_id}: {set(ep['response']) - set(data)}"


def test_launcher_flow_end_to_end(client):
    """The launcher's real call sequence, checked against the contract's response fields."""
    code = client.post("/api/auth/pairing-codes", headers={"X-Admin-Token": ADMIN}).json()["code"]
    r = client.post("/api/auth/register-device", json={"device_id": "contract_phone", "device_name": "S25", "platform": "android-launcher", "pairing_code": code})
    _check("pair", r.json())
    h = {"Authorization": "Bearer " + r.json()["api_token"]}
    _check("health", client.get("/api/health").json())
    _check("whoami", client.get("/api/whoami", headers=h).json())
    caps = client.get("/api/capabilities", headers=h).json()
    _check("capabilities", caps)
    assert caps["api_contract"] == CONTRACT["version"] and caps["sync_protocol"] == CONTRACT["sync_protocol"]
    assert caps["schema_version"] >= CONTRACT["min_server_schema"]
    task = {"id": "tsk_contract", "title": "Contract task", "priority": "high", "status": "todo", "created_at": 1, "updated_at": 2, "deleted": 0, "base_rev": None}
    rem = {"id": "rem_contract", "text": "Contract reminder", "due": 4102444800000, "done": 0, "kind": "custom",
           "notify_devices": ["contract_phone"], "created_at": 1, "updated_at": 2, "deleted": 0, "base_rev": None}
    s = client.post("/api/sync", headers=h, json={"device_id": "contract_phone", "since_rev": 0, "tasks": [task], "reminders": [rem]}).json()
    _check("sync", s)
    assert s["protocol"] == 2 and set(s["acks"]["tasks"]) == {"tsk_contract"} and set(s["acks"]["reminders"]) == {"rem_contract"}
    for entity, cols in CONTRACT["entities"].items():
        for row in s["delta"][entity]:
            assert set(cols) <= set(row), f"{entity} row lacks {set(cols) - set(row)}"
    _check("devices", client.get("/api/devices", headers=h).json())
    r = client.post("/api/ai/chat", headers=h, json={"messages": [{"role": "user", "content": "hi"}], "task": "chat"})
    assert r.status_code == 503 and r.json()["detail"]["error"] == "ai_unavailable"
    rot = client.post("/api/auth/rotate-token", headers=h).json()
    _check("rotate_token", rot)
    h = {"Authorization": "Bearer " + rot["api_token"]}
    _check("unpair", client.post("/api/auth/unpair", headers=h).json())


def parse_pairing_payload(text):
    """Reference parser for the QR payload rules in the contract (the portal and the launcher implement
    the same rules and test them against the same examples)."""
    import re
    from urllib.parse import parse_qsl, urlsplit

    if not isinstance(text, str) or not text.startswith("cahangir://pair?"):
        return None
    q = dict(parse_qsl(urlsplit(text).query, keep_blank_values=True))
    r, s, f = q.get("r", ""), q.get("s", ""), q.get("f")
    if q.get("v") != "1" or not re.fullmatch(r"pr_[0-9a-f]{16}", r) or not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", s):
        return None
    if f is not None and not re.fullmatch(r"[0-9a-f]{16}", f):
        return None
    return {"request_id": r, "secret": s, "fingerprint": f}


def test_pairing_payload_examples_and_server_output():
    spec = CONTRACT["pairing_payload"]
    for good in spec["valid"]:
        assert parse_pairing_payload(good), good
    for bad in spec["invalid"]:
        assert parse_pairing_payload(bad) is None, bad
    from app.routers.pairing_router import payload_for
    import secrets
    assert parse_pairing_payload(payload_for("pr_" + secrets.token_hex(8), secrets.token_urlsafe(16), secrets.token_hex(32)))


def test_launcher_approval_flow_end_to_end(client, make_device):
    """The launcher approving a QR pairing request, checked against the contract's response fields."""
    import base64
    import time

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    from app import account as acct
    from app.database import get_db

    pw = "contract test passphrase"
    with get_db() as conn:
        for t in ("accounts", "account_sessions", "recovery_codes"):
            conn.execute(f"DELETE FROM {t};")
        acct.create_owner(conn, "owner", pw)
    _, phone = make_device("contract_launcher")
    r = client.post("/api/account/device-login", headers=phone, json={"username": "owner", "password": pw})
    _check("owner_login", r.json())
    h = {**phone, "X-Owner-Session": r.json()["owner_session"]}
    key = ed25519.Ed25519PrivateKey.generate()
    spki = base64.urlsafe_b64encode(key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).rstrip(b"=").decode()
    created = client.post("/api/pairing/requests", json={"device_id": f"contract_pc_{time.time_ns()}", "device_name": "PC", "device_type": "desktop",
                                                         "app_id": "cahangir-copilot", "public_key": spki, "scopes": ["devices.read"]}).json()
    ref = parse_pairing_payload(created["qr_payload"])
    _check("pairing_inspect", client.post("/api/pairing/inspect", headers=h, json=ref).json())
    _check("pairing_approve", client.post("/api/pairing/approve", headers=h, json=ref).json())
    created2 = client.post("/api/pairing/requests", json={"device_id": f"contract_pc2_{time.time_ns()}", "device_name": "PC2", "app_id": "x", "public_key": spki}).json()
    _check("pairing_reject", client.post("/api/pairing/reject", headers=h, json=parse_pairing_payload(created2["qr_payload"])).json())


def test_launcher_self_pairing_with_ecdsa_key(client, make_device):
    """A launcher that is not paired yet joins by QR (Devices popup): ECDSA P-256 key as the Android Keystore makes it,
    claim signed with SHA256withECDSA (DER), approved by another device's owner session."""
    import base64
    import time

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from app import account as acct
    from app.database import get_db

    def b64(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

    pw = "contract test passphrase"
    with get_db() as conn:
        for t in ("accounts", "account_sessions", "recovery_codes"):
            conn.execute(f"DELETE FROM {t};")
        acct.create_owner(conn, "owner", pw)
    _, approver = make_device("contract_approver")
    h = {**approver, "X-Owner-Session": client.post("/api/account/device-login", headers=approver,
                                                    json={"username": "owner", "password": pw}).json()["owner_session"]}
    key = ec.generate_private_key(ec.SECP256R1())
    spki = b64(key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))
    device_id = f"launcher-sm-s931b-{time.time_ns() % 10**8:08d}"
    created = client.post("/api/pairing/requests", json={
        "device_id": device_id, "device_name": "samsung SM-S931B (Launcher)", "device_type": "phone",
        "app_id": "com.cahangir.launcher", "app_version": "0.1.0", "platform": "android-launcher",
        "public_key": spki, "scopes": ["sync", "ai", "devices.read"]}).json()
    _check("pairing_create", created)
    ref = parse_pairing_payload(created["qr_payload"])
    ts = int(time.time() * 1000)

    def claim(t):
        sig = key.sign(f"cahangir-pairing-claim:v1\n{created['request_id']}\n{t}".encode(), ec.ECDSA(hashes.SHA256()))
        return client.post(f"/api/pairing/requests/{created['request_id']}/claim", json={"timestamp": t, "signature": b64(sig)})

    pending = claim(ts)
    assert pending.status_code == 200 and pending.json()["status"] == "pending"
    assert claim(ts).status_code == 409  # the same signed call cannot be replayed
    details = client.post("/api/pairing/inspect", headers=h, json=ref).json()
    assert details["key_alg"] == "ecdsa-p256" and details["app_id"] == "com.cahangir.launcher"
    client.post("/api/pairing/approve", headers=h, json=ref)
    done = claim(ts + 1).json()
    _check("pairing_claim", done)
    assert done["status"] == "approved" and done["api_token"].startswith("cg_") and set(done["scopes"]) == {"sync", "ai", "devices.read"}
    me = client.get("/api/whoami", headers={"Authorization": f"Bearer {done['api_token']}"})
    assert me.status_code == 200 and me.json()["device_id"] == device_id
    assert claim(ts + 2).json()["status"] == "consumed"  # the token is handed out once


def parse_join_payload(text):
    """Reference parser for the join QR (contract join_payload); the launcher's JoinLink must agree on every example."""
    import re
    from urllib.parse import unquote
    prefix = "cahangir://join?"
    if not isinstance(text, str) or not text.startswith(prefix) or len(text) > 600:
        return None
    params = {}
    for part in text[len(prefix):].split("&"):
        if not part:
            continue
        k, _, v = part.partition("=")
        if k in params:
            return None
        params[k] = v
    if params.get("v") != "1" or "u" not in params:
        return None
    url = unquote(params["u"])
    if not re.match(r"^https?://[^\s/?#]+(/[^\s?#]*)?$", url):
        return None
    i, s = params.get("i"), params.get("s")
    if (i is None) != (s is None):
        return None
    if i is not None and (not re.match(r"^pi_[0-9a-f]{16}$", i) or not re.match(r"^[A-Za-z0-9_-]{16,64}$", s)):
        return None
    return {"url": url, "lan": params.get("l") == "1", "invite_id": i, "secret": s}


def test_join_payload_examples():
    spec = CONTRACT["join_payload"]
    for good in spec["valid"]:
        assert parse_join_payload(good), good
    for bad in spec["invalid"]:
        assert parse_join_payload(bad) is None, bad


def test_launcher_invite_flow_against_the_contract(client, make_device):
    """Devices > Add a device > Invite a phone on a connected launcher, redeemed by a new launcher (ECDSA P-256)."""
    import base64
    import time

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from app import account as acct
    from app.database import get_db

    def b64(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

    pw = "contract test passphrase"
    with get_db() as conn:
        for t in ("accounts", "account_sessions", "recovery_codes", "pairing_invites"):
            conn.execute(f"DELETE FROM {t};")
        acct.create_owner(conn, "owner", pw)
    _, phone = make_device("contract_inviter")
    h = {**phone, "X-Owner-Session": client.post("/api/account/device-login", headers=phone,
                                                 json={"username": "owner", "password": pw}).json()["owner_session"]}
    inv = client.post("/api/pairing/invites", headers=h, json={}).json()
    _check("pairing_invite_create", inv)
    _check("pairing_invite_status", client.get(f"/api/pairing/invites/{inv['invite_id']}", headers=h).json())
    key = ec.generate_private_key(ec.SECP256R1())
    did = f"launcher-contract-{time.time_ns()}"
    done = client.post("/api/pairing/invites/redeem", json={
        "invite_id": inv["invite_id"], "secret": inv["secret"], "device_id": did, "device_name": "New phone (Launcher)",
        "device_type": "phone", "app_id": "com.cahangir.launcher", "app_version": "0.1.0", "platform": "android-launcher",
        "public_key": b64(key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)),
        "signature": b64(key.sign(f"cahangir-invite-redeem:v1\n{inv['invite_id']}\n{did}".encode(), ec.ECDSA(hashes.SHA256()))),
    }).json()
    _check("pairing_invite_redeem", done)
    inv2 = client.post("/api/pairing/invites", headers=h, json={}).json()
    _check("pairing_invite_cancel", client.post(f"/api/pairing/invites/{inv2['invite_id']}/cancel", headers=h).json())
