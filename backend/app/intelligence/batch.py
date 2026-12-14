"""Things to do, understood from one chat message and shown before anything is saved.

"Bu gün fizika eləməliyəm, vaxt qalsa Cahangiri inkişaf etdirməliyəm" becomes two items:

    1. Fizika                         task, due today, high priority (study work due today)
    2. Cahangiri inkişaf etdirmək     task, optional: low priority, no deadline, not before today

The reply says "Belə başa düşdüm … Düzdür?" and carries the items. The user confirms them as they are,
edits them in the launcher (title, day, time, minutes, priority, optional) and sends the edited list
back, or cancels. Only then are they written, through the same validated entity service as the REST
API. Pure helpers here; CommandService owns the session and the database writes.

Weighing (the planner then places the work): an optional item is planned after the others; study work
due today is raised to high priority; an estimate learned from the user's own finished sessions is shown
as a hint but stored only when the user states or edits the minutes, because estimates are computed on
each device (planner.js) and are not user data.
"""
import re
from datetime import date, datetime, time
from typing import Any, Dict, List, Optional

from app.intelligence import compound
from app.intelligence.classification.intents import Intent
from app.intelligence.common.confidence import State
from app.intelligence.interpret import interpret

TASK, EVENT, REMINDER = "tasks", "events", "reminders"
CREATING = {Intent.CREATE_TASK: TASK, Intent.CREATE_EVENT: EVENT, Intent.CREATE_REMINDER: REMINDER}
PRIORITIES = ("low", "medium", "high", "urgent")
MAX_ITEMS = 10
MIN = 60_000
HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
OPTIONAL_NOTE = "Vaxt qalsa: əsas işlərdən sonra, boş vaxt qalarsa planlanır."


def _hm(minutes: Optional[int]) -> Optional[str]:
    return None if minutes is None else f"{(minutes // 60) % 24:02d}:{minutes % 60:02d}"


def understand(text: str, now: datetime) -> Optional[List[Dict[str, Any]]]:
    """Items to confirm, or None when the message is not (only) a list of tasks, meetings and reminders.

    One clause becomes a batch only when it is a task (meetings and reminders with a stated time keep the
    direct path); two or more clauses become a batch when each one is a complete task, meeting or reminder.
    """
    clauses = compound.split(text)
    if len(clauses) > MAX_ITEMS:
        return None
    items: List[Dict[str, Any]] = []
    day: Optional[str] = None  # "bu gün" said once covers the clauses after it
    for c in clauses:
        d = interpret(c.text, now)
        if d.intent not in CREATING:
            if len(clauses) > 1 and c.optional and d.intent == Intent.UNKNOWN:
                d = interpret(c.text, now, force_intent=Intent.CREATE_TASK)
            else:
                return None
        f = d.fields
        if d.intent == Intent.CREATE_TASK:
            if not f.get("title") or not f["title"].state.usable:
                return None
            own = f["deadline_date"].value if "deadline_date" in f and f["deadline_date"].state.usable else None
            day = own or day
            stated = f["estimate"].value if "estimate" in f and f["estimate"].state.usable else None
            pr = f["priority"]
            items.append({
                "entity": TASK, "title": f["title"].value, "date": own or day,
                "time": _hm(f["deadline_time"].value) if "deadline_time" in f and f["deadline_time"].state.usable else None,
                "minutes": stated, "priority": pr.value, "priority_stated": pr.state == State.CONFIRMED,
                "optional": c.optional, "earliest": f["earliest_start"].value if "earliest_start" in f else None,
                "text": c.text,
            })
        else:
            if d.unresolved():
                return None
            if d.intent == Intent.CREATE_EVENT:
                day = f["date"].value
                dur = f["duration"].value if "duration" in f and f["duration"].state.usable else None
                items.append({"entity": EVENT, "title": f["title"].value, "date": f["date"].value, "time": _hm(f["time"].value),
                              "minutes": dur, "optional": False, "text": c.text})
            else:
                day = f["date"].value
                rep = f["repeat"].value if "repeat" in f else None
                items.append({"entity": REMINDER, "title": f["text"].value, "date": f["date"].value, "time": _hm(f["time"].value),
                              "repeat": rep if rep and rep.get("type") in ("daily", "weekly") else None, "optional": False, "text": c.text})
    if not items or (len(items) == 1 and items[0]["entity"] != TASK):
        return None
    return items


def weigh(items: List[Dict[str, Any]], today: date, category_of, estimate_of) -> List[Dict[str, Any]]:
    """Priority and a short reason per item; an estimate hint for tasks without stated minutes."""
    for it in items:
        if it["entity"] != TASK:
            it["note"] = "Vaxtı sənin dediyin kimi; ona görə başqa işlər yerdəyişir." if it["entity"] == EVENT else "Vaxtında xatırladacağam."
            continue
        it["category"] = category_of(it.get("text") or it["title"])
        explicit = it.pop("priority_stated", False)
        if it["optional"]:
            if it["priority"] != "urgent":
                it["priority"] = "low"
            it["note"] = OPTIONAL_NOTE
        else:
            if not explicit and it["priority"] == "medium" and it["category"] == "study" and it.get("date") == today.isoformat():
                it["priority"] = "high"
            it["note"] = "Əsas iş: birinci planlanır." if any(o["optional"] for o in items) else "Planda boş vaxtına qoyulacaq."
        if not it.get("minutes"):
            hint = estimate_of(it["title"], it["category"])
            if hint:
                it["estimate"] = hint
    for it in items:
        it.pop("text", None)
        it.pop("priority_stated", None)
    return items


def clean(raw: Any, today: date) -> List[Dict[str, Any]]:
    """The edited list the launcher sends back. Raises ValueError with an Azerbaijani reason."""
    if not isinstance(raw, list) or not raw:
        raise ValueError("siyahı boşdur")
    if len(raw) > MAX_ITEMS:
        raise ValueError(f"ən çox {MAX_ITEMS} element")
    out = []
    for n, it in enumerate(raw, 1):
        if not isinstance(it, dict):
            raise ValueError(f"{n}-ci element oxunmadı")
        entity = it.get("entity")
        if entity not in (TASK, EVENT, REMINDER):
            raise ValueError(f"{n}-ci elementin növü bilinmir")
        title = re.sub(r"\s+", " ", str(it.get("title") or "")).strip()
        if not title or len(title) > 300:
            raise ValueError(f"{n}-ci elementin adı boşdur və ya çox uzundur")
        day = it.get("date")
        if day is not None:
            try:
                date.fromisoformat(str(day))
            except ValueError:
                raise ValueError(f"{n}-ci elementin tarixi düzgün deyil") from None
        hm = it.get("time")
        if hm is not None and not HHMM.match(str(hm)):
            raise ValueError(f"{n}-ci elementin saatı düzgün deyil (SS:DD)")
        minutes = it.get("minutes")
        if minutes is not None:
            if not isinstance(minutes, int) or isinstance(minutes, bool) or not 5 <= minutes <= 720:
                raise ValueError(f"{n}-ci elementin müddəti 5 ilə 720 dəqiqə arasında olmalıdır")
        pr = it.get("priority") or "medium"
        if pr not in PRIORITIES:
            raise ValueError(f"{n}-ci elementin prioriteti bilinmir")
        if entity in (EVENT, REMINDER) and (day is None or hm is None):
            raise ValueError(f"{n}-ci element üçün gün və saat lazımdır")
        rep = it.get("repeat")
        rep = rep if entity == REMINDER and isinstance(rep, dict) and rep.get("type") in ("daily", "weekly") else None
        earliest = it.get("earliest")
        if earliest is not None:
            try:
                date.fromisoformat(str(earliest))
            except ValueError:
                earliest = None
        out.append({"entity": entity, "title": title, "date": day, "time": hm, "minutes": minutes, "priority": pr,
                    "optional": bool(it.get("optional")) and entity == TASK, "category": str(it.get("category") or "general")[:100],
                    "repeat": rep, "earliest": earliest})
    return out


def row_of(it: Dict[str, Any], ms, device_id: str, now_ms: int) -> tuple:
    """(entity, row) for one confirmed item. `ms(date, minutes)` gives epoch ms in the user's time zone."""
    day = date.fromisoformat(it["date"]) if it.get("date") else None
    mins = None
    if it.get("time"):
        h, m = it["time"].split(":")
        mins = int(h) * 60 + int(m)
    if it["entity"] == TASK:
        deadline = ms(day, mins if mins is not None else 23 * 60 + 59) if day and not it["optional"] else None
        earliest = ms(date.fromisoformat(it["earliest"]), 0) if it.get("earliest") else (ms(day, 0) if day and it["optional"] else None)
        row = {"title": it["title"], "priority": it["priority"], "deadline": deadline, "estimated_minutes": it.get("minutes"),
               "estimate_source": "explicit" if it.get("minutes") else None, "earliest_start": earliest, "status": "todo",
               "source": "assistant", "category": it.get("category") or "general", "parse_confidence": 0.9,
               "description": "Vaxt qalsa." if it["optional"] else ""}
        return TASK, row
    if it["entity"] == EVENT:
        start = ms(day, mins)
        row = {"title": it["title"], "start_at": start, "end_at": start + it["minutes"] * MIN if it.get("minutes") else None,
               "all_day": 0, "recurrence": None, "source": "assistant", "confirmed": 1, "time_behavior": "BUSY"}
        return EVENT, row
    due = ms(day, mins)
    if due <= now_ms:
        raise ValueError(f"\"{it['title']}\" üçün vaxt artıq keçib")
    row = {"text": it["title"], "due": due, "done": 0, "kind": "custom", "repeat": it.get("repeat"),
           "notify_devices": [device_id], "source": "assistant", "enabled": 1}
    return REMINDER, row


def describe(it: Dict[str, Any], today: date) -> str:
    """One line of the "Belə başa düşdüm" message."""
    kind = {TASK: "tapşırıq", EVENT: "görüş", REMINDER: "xatırladıcı"}[it["entity"]]
    parts = [kind]
    if it.get("date"):
        d = date.fromisoformat(it["date"])
        parts.append("bu gün" if d == today else "sabah" if (d - today).days == 1 else f"{d.day}.{d.month:02d}")
    if it.get("time"):
        parts.append(f"saat {it['time']}")
    if it.get("minutes"):
        parts.append(f"{it['minutes']} dəq")
    elif it.get("estimate"):
        parts.append(f"təxminən {it['estimate']} dəq")
    if it["entity"] == TASK:
        parts.append("vaxt qalsa" if it.get("optional") else {"urgent": "təcili", "high": "vacib", "medium": "adi", "low": "aşağı"}[it["priority"]])
    return f"{it['title']} ({', '.join(parts)})"
