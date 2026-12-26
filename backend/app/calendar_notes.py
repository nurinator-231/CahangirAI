"""Notes on calendar items as text, for the chat that writes the next week's timetable.

Same text as the launcher's core/cahangir/CalendarNotes.kt export (both are tested on the same example): one line per
note, by day and time. Pure: rows in, text out.
"""
from datetime import datetime
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

KINDS = {
    "lesson": "dərs", "event": "görüş", "block": "oxu vaxtı", "deadline": "tapşırıq",
    "reminder": "xatırlatma", "birthday": "ad günü", "holiday": "bayram",
}


def _when(row: Mapping[str, Any], tz: ZoneInfo) -> str:
    start = datetime.fromtimestamp((row["start_at"] or 0) / 1000, tz)
    if row["all_day"]:
        return f"{start:%Y-%m-%d}"
    end = row["end_at"]
    if end and end > row["start_at"]:
        return f"{start:%Y-%m-%d %H:%M}-{datetime.fromtimestamp(end / 1000, tz):%H:%M}"
    return f"{start:%Y-%m-%d %H:%M}"


def _clean(text: Any) -> str:
    return " ".join(str(text or "").replace("|", "/").split())


def export_text(rows: Iterable[Mapping[str, Any]], tz: ZoneInfo) -> str:
    notes = sorted((r for r in rows if _clean(r["note"])), key=lambda r: r["start_at"] or 0)
    if not notes:
        return ""
    lines = [
        " | ".join(p for p in (_when(r, tz), _clean(r["title"]) or "…", KINDS.get(r["kind"], ""), _clean(r["note"])) if p)
        for r in notes
    ]
    return (f"Cahangir təqvimi üçün qeydlər ({len(notes)}). Növbəti həftənin cədvəlini bunlara görə qur.\n\n"
            + "\n".join(lines))
