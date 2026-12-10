"""Duplicate detection. Same external id → same item. Otherwise a content fingerprint plus time:
a similar title alone is never enough (two "Meeting"s on different days are different events)."""
import hashlib
import re
from difflib import SequenceMatcher
from typing import List, Optional

from app.intelligence.common.normalization import fold

TIME_TOLERANCE_MS = 10 * 60_000


def norm_title(t: str) -> str:
    t = fold(t or "")
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def fingerprint(entity: str, item: dict) -> str:
    if entity == "events":
        key = f"{norm_title(item.get('title'))}|{int(item.get('start_at') or 0) // 60000}"
    elif entity == "tasks":
        key = f"{norm_title(item.get('title'))}|{item.get('deadline') or ''}"
    elif entity == "birthdays":
        key = f"{norm_title(item.get('person'))}|{item.get('month')}-{item.get('day')}"
    elif entity == "holidays":
        key = f"{norm_title(item.get('title'))}|{item.get('start_date')}"
    elif entity == "reminders":
        key = f"{norm_title(item.get('text'))}|{item.get('due')}"
    else:
        key = norm_title(str(item))
    return hashlib.sha256(f"{entity}|{key}".encode()).hexdigest()[:32]


def similar(a: str, b: str) -> float:
    return SequenceMatcher(None, norm_title(a), norm_title(b)).ratio()


def find_duplicates(conn, entity: str, item: dict) -> List[dict]:
    """Existing live rows that are the same thing as `item` (with the reason)."""
    out = []
    ext = item.get("external_id")
    if ext and entity in ("events", "tasks"):
        for r in conn.execute(f"SELECT * FROM {entity} WHERE external_id = ? AND deleted = 0;", (ext,)):
            out.append({"id": r["id"], "reason": "same_external_id", "row": dict(r)})
        if out:
            return out
    if entity == "events":
        s = int(item.get("start_at") or 0)
        for r in conn.execute("SELECT * FROM events WHERE deleted = 0 AND start_at BETWEEN ? AND ?;", (s - TIME_TOLERANCE_MS, s + TIME_TOLERANCE_MS)):
            if similar(r["title"], item.get("title", "")) >= 0.8:
                out.append({"id": r["id"], "reason": "same_time_similar_title", "row": dict(r)})
    elif entity == "tasks":
        for r in conn.execute("SELECT * FROM tasks WHERE deleted = 0 AND status NOT IN ('done','cancelled');"):
            same_deadline = (r["deadline"] or 0) // 3600_000 == (item.get("deadline") or 0) // 3600_000
            if similar(r["title"], item.get("title", "")) >= 0.9 and same_deadline:
                out.append({"id": r["id"], "reason": "same_title_and_deadline", "row": dict(r)})
    elif entity == "birthdays":
        for r in conn.execute("SELECT * FROM birthdays WHERE deleted = 0 AND month = ? AND day = ?;", (item.get("month"), item.get("day"))):
            if similar(r["person"], item.get("person", "")) >= 0.8:
                out.append({"id": r["id"], "reason": "same_person_and_date", "row": dict(r)})
    elif entity == "holidays":
        for r in conn.execute("SELECT * FROM holidays WHERE deleted = 0 AND start_date = ?;", (item.get("start_date"),)):
            if similar(r["title"], item.get("title", "")) >= 0.8:
                out.append({"id": r["id"], "reason": "same_title_and_date", "row": dict(r)})
    elif entity == "reminders":
        for r in conn.execute("SELECT * FROM reminders WHERE deleted = 0 AND done = 0 AND due = ?;", (item.get("due"),)):
            if similar(r["text"], item.get("text", "")) >= 0.9:
                out.append({"id": r["id"], "reason": "same_text_and_time", "row": dict(r)})
    return out
