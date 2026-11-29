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
