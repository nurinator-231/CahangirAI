"""Google Calendar → Cahangir events (read-only, scope calendar.readonly).

Network access is NOT implemented in this phase: no OAuth client exists yet and no credentials are stored
in the repository. This module holds the tested part that does not need credentials: turning Calendar API
event resources into Cahangir event rows (all-day, recurrence, cancelled, time zones, updates), so the
sync can be finished once the user creates an OAuth client.
"""
from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]
INFO_WORDS = ("birthday", "ad günü", "holiday", "bayram")


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _when(obj: Dict[str, Any], tz_default: str):
    if "date" in obj:
        d = date.fromisoformat(obj["date"])
        tz = ZoneInfo(obj.get("timeZone") or tz_default)
        return _ms(datetime(d.year, d.month, d.day, tzinfo=tz)), True
    dt = datetime.fromisoformat(obj["dateTime"].replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(obj.get("timeZone") or tz_default))
    return _ms(dt), False


def _recurrence(rules) -> Optional[dict]:
    for r in rules or []:
        if not r.startswith("RRULE:"):
            continue
        parts = dict(p.split("=", 1) for p in r[6:].split(";") if "=" in p)
        freq = parts.get("FREQ")
        interval = int(parts.get("INTERVAL", "1"))
        out: Dict[str, Any]
        if freq == "DAILY":
            out = {"type": "daily"} if interval == 1 else {"type": "interval", "days": interval}
        elif freq == "WEEKLY" and interval == 1:
            out = {"type": "weekly"}
        elif freq == "YEARLY":
            out = {"type": "yearly"}
        else:
            return {"type": "unsupported", "rule": r}
        if "UNTIL" in parts:
            out["until"] = parts["UNTIL"]
        return out
    return None


def to_event(item: Dict[str, Any], tz_default: str = "Asia/Baku") -> Dict[str, Any]:
    """A Calendar API event → a Cahangir event row (or a tombstone when cancelled)."""
    ext = "gcal:" + item["id"]
    if item.get("status") == "cancelled":
        return {"external_id": ext, "deleted": 1}
    start, all_day = _when(item["start"], tz_default)
    end, _ = _when(item.get("end") or item["start"], tz_default)
    title = item.get("summary") or "(adsız)"
    low = title.lower()
    if all_day:
        behavior = "ALL_DAY_INFO" if item.get("transparency") == "transparent" or any(w in low for w in INFO_WORDS) \
            or item.get("eventType") == "birthday" else "OPTIONAL_BUSY"
    else:
        behavior = "FREE" if item.get("transparency") == "transparent" else "BUSY"
    me = next((a for a in item.get("attendees", []) if a.get("self")), None)
    participation = {"accepted": "going", "declined": "not_going"}.get((me or {}).get("responseStatus"), None)
    if all_day and behavior == "OPTIONAL_BUSY" and participation == "going":
        behavior = "BUSY"
    return {
        "title": title, "start_at": start, "end_at": end if end > start else None, "all_day": 1 if all_day else 0,
        "location": item.get("location"), "notes": (item.get("description") or "")[:4000] or None,
        "recurrence": _recurrence(item.get("recurrence")), "source": "google_calendar",
        "external_id": ext, "external_etag": item.get("etag"), "time_behavior": behavior,
        "participation": participation, "participants": [a.get("email") for a in item.get("attendees", []) if a.get("email")][:50] or None,
        "confirmed": 1 if item.get("status") == "confirmed" else 0,
    }
