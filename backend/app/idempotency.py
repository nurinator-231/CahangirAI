"""Idempotency keys for retryable REST mutations.

A client that may retry a POST/PUT/DELETE (for example after a timeout) sends
`Idempotency-Key: <unique operation id>`. The first request is executed and its 2xx
response is stored together with a fingerprint of the request; a retry with the same key
and the same request returns the stored response without executing anything again. The
same key with a different request is rejected with 409. Keys are kept for 24 hours.
The check and the write happen in one SQLite IMMEDIATE transaction, so two concurrent
retries cannot both execute. Sync pushes (/api/sync) do not need keys: they are idempotent
by design (identical content is a no-op, base_rev detects stale edits).
"""
import hashlib
import json
import re
from typing import Any, Callable, Optional

from fastapi import HTTPException

from app.database import get_connection, now_ms

KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,100}$")
RETENTION_MS = 24 * 3600 * 1000


def fingerprint(method: str, path: str, body: Any) -> str:
    raw = method.upper() + " " + path + " " + json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def run(device_id: str, key: Optional[str], fp: str, action: Callable[[Any], Any]) -> Any:
    """Runs `action(conn)` at most once per (device, key). `action` must not commit."""
    if key is not None and not KEY_RE.match(key):
        raise HTTPException(status_code=422, detail="Idempotency-Key must be 8-100 characters of [A-Za-z0-9_.:-].")
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE;")
        if key is not None:
            row = conn.execute(
                "SELECT fingerprint, response_json FROM idempotency_keys WHERE device_id = ? AND key = ?;", (device_id, key)
            ).fetchone()
            if row is not None:
                conn.rollback()
                if row["fingerprint"] != fp:
                    raise HTTPException(status_code=409, detail={"error": "idempotency_key_reused", "message": "This Idempotency-Key was used for a different request."})
                return json.loads(row["response_json"])
        result = action(conn)
        if key is not None:
            now = now_ms()
            conn.execute("DELETE FROM idempotency_keys WHERE created_at < ?;", (now - RETENTION_MS,))
            conn.execute(
                "INSERT INTO idempotency_keys (device_id, key, fingerprint, status_code, response_json, created_at) VALUES (?, ?, ?, 200, ?, ?);",
                (device_id, key, fp, json.dumps(result, default=str), now),
            )
        conn.commit()
        return result
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()
