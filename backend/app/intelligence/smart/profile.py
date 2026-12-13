"""The day's fixed frame: university lessons (timetable events), work hours and one-day changes.

Work hours are weekly events with source = "work" (BUSY), exactly like timetable lessons, so the phone
plans around them offline. "Today I stay until 19:00", "I leave at 15:00" or "no university today"
become occurrence exceptions on those series (exceptions.moved / exceptions.cancelled), which both
planner.js and availability.py already understand. Nothing is copied and one sentence undoes it.
"""
import json
from datetime import date, datetime, time, timedelta
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from app.intelligence.planning.availability import expand_event
from app.sync_engine import server_write

MIN = 60_000


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _hm(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def _json(v):
    if isinstance(v, (dict, list)) or v is None:
        return v
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return None


def is_lesson(ev: dict) -> bool:
    return bool(ev.get("schedule_id")) or ev.get("source") == "timetable"


def is_work(ev: dict) -> bool:
    return ev.get("source") == "work"


def work_hours(conn, tz: ZoneInfo) -> List[dict]:
    out = []
    for r in conn.execute("SELECT * FROM events WHERE deleted = 0 AND source = 'work' ORDER BY start_at;"):
        s = datetime.fromtimestamp(r["start_at"] / 1000, tz)
        e = datetime.fromtimestamp((r["end_at"] or r["start_at"]) / 1000, tz)
        out.append({"id": r["id"], "weekday": s.isoweekday(), "start": f"{s:%H:%M}", "end": f"{e:%H:%M}", "title": r["title"]})
    return out


def set_work_hours(conn, device_id: str, tz: ZoneInfo, today: date, weekdays: List[int], start: str, end: str,
                   title: str = "İş") -> List[dict]:
    """One weekly BUSY event per working weekday. Weekdays left out lose their work event."""
    if _hm(end) <= _hm(start):
        raise ValueError("end must be after start")
    wanted = sorted({int(w) for w in weekdays if 1 <= int(w) <= 7})
    current = {w["weekday"]: w for w in work_hours(conn, tz)}
    monday = today - timedelta(days=today.weekday())
    out = []
    for wd in wanted:
        d = monday + timedelta(days=wd - 1)
        s = datetime.combine(d, time(_hm(start) // 60, _hm(start) % 60), tz)
        e = datetime.combine(d, time(_hm(end) // 60 % 24, _hm(end) % 60), tz)
        row = {"title": title, "start_at": _ms(s), "end_at": _ms(e), "all_day": 0, "recurrence": {"type": "weekly"},
               "time_behavior": "BUSY", "source": "work", "confirmed": 1, "valid_from": _ms(s)}
        if wd in current:
            row["id"] = current[wd]["id"]
            out.append(server_write(conn, "events", row, device_id, partial=True))
        else:
            out.append(server_write(conn, "events", row, device_id))
    for wd, w in current.items():
        if wd not in wanted:
            server_write(conn, "events", {"id": w["id"], "deleted": 1}, device_id, partial=True)
    return out


def occurrences(conn, day: date, tz: ZoneInfo, scope: str) -> List[dict]:
    """This day's original (unmoved) occurrences of work (scope work), lessons (university) or both (all)."""
    frm = _ms(datetime.combine(day, time(0, 0), tz))
    to = frm + 86_400_000
    out = []
    for r in conn.execute("SELECT * FROM events WHERE deleted = 0 AND all_day = 0 AND (recurrence IS NOT NULL OR (start_at < ? AND COALESCE(end_at, start_at + 3600000) > ?));", (to, frm)):
        ev = dict(r)
        if not ((scope in ("work", "all") and is_work(ev)) or (scope in ("university", "all") and is_lesson(ev))):
            continue
        plain = dict(ev, exceptions=None)
        for s, e in expand_event(plain, frm, to, tz):
            out.append({"event": ev, "from": s, "start": s, "end": e})
    return sorted(out, key=lambda o: o["start"])


def _set_exception(conn, device_id: str, ev: dict, frm: int, start: Optional[int], end: Optional[int]):
    """start/end None = cancel this occurrence; otherwise move it."""
    if not ev.get("recurrence"):
        if start is None:
            return server_write(conn, "events", {"id": ev["id"], "deleted": 1}, device_id, partial=True)
        return server_write(conn, "events", {"id": ev["id"], "start_at": start, "end_at": end}, device_id, partial=True)
    exc = _json(ev.get("exceptions")) or {}
    moved = [m for m in exc.get("moved", []) if not (isinstance(m, dict) and int(m.get("from", -1)) == frm)]
    cancelled = [c for c in exc.get("cancelled", []) if int(c) != frm]
    if start is None:
        cancelled.append(frm)
    else:
        moved.append({"from": frm, "start": start, "end": end})
    return server_write(conn, "events", {"id": ev["id"], "exceptions": {"cancelled": cancelled, "moved": moved}}, device_id, partial=True)


def override_day(conn, device_id: str, tz: ZoneInfo, day: date, mode: str, at_minutes: Optional[int] = None,
                 minutes: Optional[int] = None, scope: str = "work") -> Dict[str, object]:
    """mode: until (stay until at_minutes) | leave_at (leave at at_minutes) | extend (+minutes) | skip | reset."""
    occ = occurrences(conn, day, tz, scope)
    if not occ:
        return {"changed": [], "reason": "no_" + scope}
    at = _ms(datetime.combine(day, time(0, 0), tz)) + at_minutes * MIN if at_minutes is not None else None
    changed = []
    if mode == "skip":
        for o in occ:
            _set_exception(conn, device_id, o["event"], o["from"], None, None)
            changed.append({"id": o["event"]["id"], "title": o["event"]["title"], "cancelled": True})
    elif mode == "reset":
        for o in occ:
            ev = conn.execute("SELECT * FROM events WHERE id = ?;", (o["event"]["id"],)).fetchone()
            exc = _json(ev["exceptions"]) or {}
            exc = {"cancelled": [c for c in exc.get("cancelled", []) if int(c) != o["from"]],
                   "moved": [m for m in exc.get("moved", []) if int(m.get("from", -1)) != o["from"]]}
            server_write(conn, "events", {"id": ev["id"], "exceptions": exc}, device_id, partial=True)
            changed.append({"id": ev["id"], "title": ev["title"], "reset": True})
    elif mode in ("until", "extend"):
        last = occ[-1]
        end = at if mode == "until" else last["end"] + (minutes or 60) * MIN
        if end <= last["start"]:
            return {"changed": [], "reason": "before_start"}
        _set_exception(conn, device_id, last["event"], last["from"], last["start"], end)
        changed.append({"id": last["event"]["id"], "title": last["event"]["title"], "start": last["start"], "end": end})
    elif mode == "leave_at":
        for o in occ:
            if o["start"] >= at:
                _set_exception(conn, device_id, o["event"], o["from"], None, None)
                changed.append({"id": o["event"]["id"], "title": o["event"]["title"], "cancelled": True})
            elif o["end"] > at:
                _set_exception(conn, device_id, o["event"], o["from"], o["start"], at)
                changed.append({"id": o["event"]["id"], "title": o["event"]["title"], "start": o["start"], "end": at})
    return {"changed": changed}
