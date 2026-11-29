"""Launcher integration contract (schema v3): credential separation, token lifecycle,
pairing codes, reminder ownership, idempotent REST retries, pagination, AI limits."""
import json
import time

from conftest import ADMIN

import app.routers.auth_router as auth_router
from app.database import CURRENT_SCHEMA_VERSION, get_db
from test_sync import sync


def test_admin_token_is_not_a_device_token(client):
    r = client.get("/api/tasks", headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 401
    assert client.post("/api/sync", headers={"Authorization": f"Bearer {ADMIN}"}, json={"since_rev": 0}).status_code == 401


def test_rotate_token_grace_period_and_retry(client, make_device):
    dev, h_old = make_device("rot")
    r = client.post("/api/auth/rotate-token", headers=h_old)
    assert r.status_code == 200, r.text
    new1 = r.json()["api_token"]
    assert new1.startswith("cg_") and r.json()["device_id"] == dev
    # Lost response: the old token still works and may retry the rotation.
    r = client.post("/api/auth/rotate-token", headers=h_old)
    assert r.status_code == 200
    new2 = r.json()["api_token"]
    h_new1, h_new2 = {"Authorization": f"Bearer {new1}"}, {"Authorization": f"Bearer {new2}"}
    assert client.get("/api/whoami", headers=h_new1).status_code == 401  # superseded by the retry
    assert client.get("/api/whoami", headers=h_old).status_code == 200  # still in grace
    # First use of the newest token ends the grace period of the old one.
    assert client.get("/api/whoami", headers=h_new2).json()["device_id"] == dev
    assert client.get("/api/whoami", headers=h_old).status_code == 401


def test_rotation_grace_expires(client, make_device):
    dev, h_old = make_device("rot2")
    client.post("/api/auth/rotate-token", headers=h_old)
    with get_db() as conn:
        conn.execute("UPDATE devices SET prev_valid_until = 1 WHERE device_id = ?;", (dev,))
    assert client.get("/api/whoami", headers=h_old).status_code == 401


def test_pairing_code_single_use_and_admin_only(client):
    assert client.post("/api/auth/pairing-codes").status_code == 403
    code = client.post("/api/auth/pairing-codes", headers={"X-Admin-Token": ADMIN}).json()["code"]
    assert len(code) == 9 and code[4] == "-"
    r = client.post("/api/auth/register-device", json={"pairing_code": code.lower(), "device_id": "pc_phone", "device_name": "Phone", "platform": "android"})
    assert r.status_code == 200, r.text
    tok = r.json()["api_token"]
    assert client.get("/api/whoami", headers={"Authorization": f"Bearer {tok}"}).json() == {"device_id": "pc_phone", "device_name": "Phone", "platform": "android"}
    again = client.post("/api/auth/register-device", json={"pairing_code": code, "device_id": "other", "device_name": "X"})
    assert again.status_code == 403
    assert client.post("/api/auth/register-device", json={"pairing_code": "AAAA-BBBB", "device_id": "x", "device_name": "X"}).status_code == 403


def test_pairing_code_expires(client):
    code = client.post("/api/auth/pairing-codes", headers={"X-Admin-Token": ADMIN}).json()["code"]
    with get_db() as conn:
        conn.execute("UPDATE pairing_codes SET expires_at = 1;")
    assert client.post("/api/auth/register-device", json={"pairing_code": code, "device_id": "late", "device_name": "X"}).status_code == 403


def test_unpair_revokes_and_releases_reminders(client, make_device):
    a, ha = make_device("launcher")
    b, hb = make_device("windows")
    sync(client, ha, a, reminders=[
        {"id": "own1", "text": "Only A", "due": 1, "created_at": 1, "updated_at": 2, "notify_devices": [a]},
        {"id": "own2", "text": "A and B", "due": 1, "created_at": 1, "updated_at": 2, "notify_devices": [a, b]},
    ])
    r = client.post("/api/auth/unpair", headers=ha)
    assert r.status_code == 200 and r.json()["reminders_released"] == 2
    assert client.get("/api/whoami", headers=ha).status_code == 403
    assert client.get("/api/reminders/own1", headers=hb).json()["notify_devices"] is None  # back to "not assigned"
    assert json.loads(client.get("/api/reminders/own2", headers=hb).json()["notify_devices"]) == [b]


def test_admin_revoke_releases_reminders(client, make_device):
    a, ha = make_device("lost")
    b, hb = make_device("kept")
    sync(client, hb, b, reminders=[{"id": "rv1", "text": "x", "created_at": 1, "updated_at": 2, "notify_devices": [a]}])
    before = client.get("/api/reminders/rv1", headers=hb).json()["server_rev"]
    r = client.post("/api/auth/revoke-device", headers={"X-Admin-Token": ADMIN}, json={"device_id": a})
    assert r.json()["reminders_released"] == 1
    after = client.get("/api/reminders/rv1", headers=hb).json()
    assert after["notify_devices"] is None and after["server_rev"] > before  # other devices receive the change


def test_notify_devices_validation_and_normalization(client, make_device):
    dev, h = make_device("val")
    res = sync(client, h, dev, reminders=[
        {"id": "nd_ok", "text": "x", "created_at": 1, "updated_at": 2, "notify_devices": ["a", "a", "b"]},
        {"id": "nd_empty", "text": "x", "created_at": 1, "updated_at": 2, "notify_devices": []},
        {"id": "nd_bad", "text": "x", "created_at": 1, "updated_at": 2, "notify_devices": "not json"},
        {"id": "nd_bad2", "text": "x", "created_at": 1, "updated_at": 2, "notify_devices": [1, 2]},
    ])
    assert {r["id"] for r in res["rejected"]} == {"nd_bad", "nd_bad2"}
    assert client.get("/api/reminders/nd_ok", headers=h).json()["notify_devices"] == '["a","b"]'
    assert client.get("/api/reminders/nd_empty", headers=h).json()["notify_devices"] is None
    assert client.post("/api/reminders", headers=h, json={"text": "x", "notify_devices": [""]}).status_code == 422


def test_push_without_field_keeps_server_value(client, make_device):
    """An older client (no notify_devices column) marking a reminder done must not erase ownership."""
    a, ha = make_device("new_client")
    b, hb = make_device("old_client")
    res = sync(client, ha, a, reminders=[{"id": "keep1", "text": "Pill", "due": 5, "created_at": 1, "updated_at": 10, "notify_devices": [a]}])
    rev = res["acks"]["reminders"]["keep1"]
    sync(client, hb, b, reminders=[{"id": "keep1", "text": "Pill", "due": 5, "done": 1, "created_at": 1, "updated_at": 20, "deleted": 0, "base_rev": rev}])
    row = client.get("/api/reminders/keep1", headers=ha).json()
    assert row["done"] == 1 and row["notify_devices"] == json.dumps([a], separators=(",", ":"))


def test_rest_create_is_idempotent_with_key(client, make_device):
    _, h = make_device("idem")
    hk = dict(h, **{"Idempotency-Key": "op-create-0001"})
    r1 = client.post("/api/tasks", headers=hk, json={"title": "Retry me"})
    r2 = client.post("/api/tasks", headers=hk, json={"title": "Retry me"})
    assert r1.status_code == r2.status_code == 200 and r1.json()["id"] == r2.json()["id"]
    assert len([t for t in client.get("/api/tasks?q=Retry+me", headers=h).json()]) == 1
    assert client.post("/api/tasks", headers=hk, json={"title": "Different"}).status_code == 409
    assert client.post("/api/tasks", headers=dict(h, **{"Idempotency-Key": "short"}), json={"title": "x"}).status_code == 422
    # Keys are per device: another device may use the same key.
    _, h2 = make_device("idem2")
    r3 = client.post("/api/tasks", headers=dict(h2, **{"Idempotency-Key": "op-create-0001"}), json={"title": "Retry me"})
    assert r3.json()["id"] != r1.json()["id"]


def test_failed_mutation_is_not_stored_under_key(client, make_device):
    _, h = make_device("idem3")
    hk = dict(h, **{"Idempotency-Key": "op-update-missing"})
    assert client.put("/api/tasks/missing_x", headers=hk, json={"title": "x"}).status_code == 404
    client.post("/api/tasks", headers=h, json={"id": "missing_x", "title": "now exists"})
    assert client.put("/api/tasks/missing_x", headers=hk, json={"title": "x"}).status_code == 200


def test_list_pagination_offset(client, make_device):
    _, h = make_device("page")
    for i in range(5):
        client.post("/api/projects", headers=h, json={"id": f"pg_{i}", "title": f"Paged project {i}"})
    seen = []
    offset = 0
    while True:
        page = client.get(f"/api/projects?q=Paged+project&limit=2&offset={offset}", headers=h).json()
        seen += [p["id"] for p in page]
        if len(page) < 2:
            break
        offset += 2
    assert sorted(seen) == [f"pg_{i}" for i in range(5)] and len(seen) == len(set(seen))


def test_ai_per_device_rate_limit(client, make_device):
    _, h = make_device("ai_limit")
    codes = [client.post("/api/ai/chat", headers=h, json={"messages": [{"role": "user", "content": "hi"}]}).status_code for _ in range(21)]
    assert codes[:20] == [503] * 20  # no provider configured in tests: honest 503
    assert codes[20] == 429


def test_capabilities_are_honest(client, make_device):
    _, h = make_device("caps")
    c = client.get("/api/capabilities", headers=h).json()
    assert c["api_contract"] == auth_router.API_CONTRACT_VERSION and c["sync_protocol"] == 2 and c["schema_version"] == CURRENT_SCHEMA_VERSION
    f = c["features"]
    assert f["sync"] and f["reminder_ownership"] and f["token_rotation"]
    assert not any(f[k] for k in ("google_oauth", "gmail", "google_calendar", "audio_upload", "speech_to_text", "ai_chat"))
    assert client.get("/api/capabilities").status_code == 401


def test_delete_vs_edit_conflict_keeps_both_versions(client, make_device):
    a, ha = make_device("del_a")
    b, hb = make_device("del_b")
    res = sync(client, ha, a, tasks=[{"id": "dve", "title": "T", "created_at": 1, "updated_at": 10}])
    rev = res["acks"]["tasks"]["dve"]
    sync(client, ha, a, tasks=[{"id": "dve", "title": "T", "created_at": 1, "updated_at": 20, "deleted": 1, "base_rev": rev}])
    res = sync(client, hb, b, tasks=[{"id": "dve", "title": "Edited offline", "created_at": 1, "updated_at": 30, "base_rev": rev}])
    assert res["conflicts"] and res["conflicts"][0]["winner"] == "client"  # newer edit wins: the task comes back
    conflicts = client.get("/api/sync/conflicts", headers=ha).json()
    c = next(c for c in conflicts if c["entity_id"] == "dve")
    assert c["discarded"]["deleted"] == 1 and c["kept"]["title"] == "Edited offline"


def test_large_batch_acks_and_paging(client, make_device, monkeypatch):
    import app.routers.sync_router as sr
    import app.sync_engine as se
    a, ha = make_device("bulk_a")
    b, hb = make_device("bulk_b")
    head = sync(client, hb, b)["server_rev"]
    items = [{"id": f"bulk_{i}", "title": f"t{i}", "created_at": 1, "updated_at": 2} for i in range(1200)]
    res = sync(client, ha, a, tasks=items)
    assert len(res["acks"]["tasks"]) == 1200 and not res["rejected"]
    assert not any(t["id"].startswith("bulk_") for t in res["delta"]["tasks"])  # pushed items are acked, not echoed
    orig = se.delta_since_rev
    monkeypatch.setattr(sr, "delta_since_rev", lambda conn, since, ents: orig(conn, since, ents, limit=500))
    got, since, pages = set(), head, 0
    while True:
        r = client.post("/api/sync", headers=hb, json={"device_id": b, "since_rev": since}).json()
        pages += 1
        got |= {t["id"] for t in r["delta"]["tasks"] if t["id"].startswith("bulk_")}
        since = r["server_rev"]
        if not r["has_more"]:
            break
    assert len(got) == 1200 and pages >= 3


def test_unexpected_error_returns_json_without_internals(monkeypatch):
    from fastapi.testclient import TestClient
    import app.routers.health_router as hr
    from app.main import app as fastapi_app

    def boom(conn):
        raise RuntimeError("secret internal detail /etc/cahangir/cahangir.env")
    monkeypatch.setattr(hr, "schema_version", boom)
    with TestClient(fastapi_app, raise_server_exceptions=False) as c:
        r = c.get("/api/health")
    assert r.status_code == 500
    assert r.json() == {"detail": {"error": "internal_error", "message": "Internal server error."}}
    assert "secret" not in r.text and "Traceback" not in r.text
