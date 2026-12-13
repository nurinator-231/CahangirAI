"""Temporary things: "the meeting starts in 15 minutes", a deadline found in a mail.

They are ordinary reminders (source = "smart" or "mail", notify_devices = the asking device), so the
phone alerts on time even offline. Once they are over (due more than a day ago, or done) they shrink
to one line in smart_archive and the reminder is removed from the active lists. Archive lines older
than ARCHIVE_DAYS are dropped: the assistant forgets what no longer matters.
"""
import uuid
from datetime import datetime
from typing import List, Optional
from zoneinfo import ZoneInfo

from app.database import now_ms
from app.sync_engine import server_write

MIN = 60_000
DAY = 86_400_000
TEMP_SOURCES = ("smart", "mail")
ARCHIVE_DAYS = 120


def remember(conn, device_id: str, text: str, due: int, lead_minutes: int = 0, source: str = "smart",
             kind: str = "custom") -> dict:
    offsets = [lead_minutes] if lead_minutes else None
    return server_write(conn, "reminders", {"text": text[:2000], "due": due, "kind": kind, "source": source, "enabled": 1,
                                            "notify_devices": [device_id], "offsets": offsets}, device_id)


def upcoming(conn, now: int, horizon_ms: int = 7 * DAY) -> List[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT id, text, due, kind, source FROM reminders WHERE deleted = 0 AND done = 0 AND due IS NOT NULL AND due >= ? AND due < ? ORDER BY due LIMIT 50;",
        (now, now + horizon_ms))]


def compact(conn, device_id: str, now: int, tz: ZoneInfo) -> dict:
    """Archive temporary reminders that are over; drop archive lines past ARCHIVE_DAYS."""
    qs = ",".join("?" * len(TEMP_SOURCES))
    rows = conn.execute(
        f"SELECT id, text, due, done FROM reminders WHERE deleted = 0 AND source IN ({qs}) AND repeat IS NULL "
        f"AND (done = 1 OR (due IS NOT NULL AND due < ?));", (*TEMP_SOURCES, now - DAY)).fetchall()
    archived = 0
    for r in rows:
        when = datetime.fromtimestamp((r["due"] or now) / 1000, tz)
        conn.execute("INSERT INTO smart_archive (id, entity, ref, day, line, created_at) VALUES (?, 'reminders', ?, ?, ?, ?);",
                     ("arc_" + uuid.uuid4().hex[:16], r["id"], when.date().isoformat(), f"{when:%H:%M} {r['text'][:140]}", now_ms()))
        server_write(conn, "reminders", {"id": r["id"], "deleted": 1}, device_id, partial=True)
        archived += 1
    cutoff = datetime.fromtimestamp((now - ARCHIVE_DAYS * DAY) / 1000, tz).date().isoformat()
    dropped = conn.execute("DELETE FROM smart_archive WHERE day < ?;", (cutoff,)).rowcount
    return {"archived": archived, "forgotten": dropped}


def archive(conn, limit: int = 100, query: Optional[str] = None) -> List[dict]:
    if query:
        return [dict(r) for r in conn.execute("SELECT day, line FROM smart_archive WHERE line LIKE ? ORDER BY day DESC LIMIT ?;", (f"%{query}%", limit))]
    return [dict(r) for r in conn.execute("SELECT day, line FROM smart_archive ORDER BY day DESC, created_at DESC LIMIT ?;", (limit,))]
