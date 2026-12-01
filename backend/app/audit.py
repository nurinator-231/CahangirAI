"""Security events: an append-only audit trail the owner can read in the portal.

Never write secrets here (passwords, tokens, codes, cookies). `detail` is short, human-readable text.
"""
from __future__ import annotations

from typing import Optional

from app.database import now_ms

KEEP_DAYS = 180
KEEP_ROWS = 5000


def record(conn, kind: str, *, actor: str = "", device_id: Optional[str] = None, ip: str = "", detail: str = "") -> None:
    conn.execute(
        "INSERT INTO security_events (at, kind, actor, device_id, ip, detail) VALUES (?, ?, ?, ?, ?, ?);",
        (now_ms(), kind[:40], actor[:80], device_id, ip[:64], detail[:300]),
    )


def prune(conn) -> None:
    conn.execute("DELETE FROM security_events WHERE at < ?;", (now_ms() - KEEP_DAYS * 86400_000,))
    conn.execute(
        "DELETE FROM security_events WHERE id <= (SELECT id FROM security_events ORDER BY id DESC LIMIT 1 OFFSET ?);",
        (KEEP_ROWS,),
    )
