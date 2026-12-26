"""Declarative description of every synchronized entity.

All three platforms (Debian, Android, Windows) store the same columns; this module is
the single place the server validates them. Common columns on every table:
id, created_at, updated_at, deleted (tombstone), server_rev, origin_device.
"""
import json
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple


@dataclass(frozen=True)
class F:
    kind: str  # text | int | real | flag | json | id_list
    default: Any = None
    nullable: bool = False
    max_len: int = 20000
    choices: Optional[Tuple[str, ...]] = None


@dataclass(frozen=True)
class EntitySpec:
    fields: Dict[str, F]
    legacy: bool = False  # existed in schema v1
    # Protected flag: when a concurrent edit would flip this flag from 1 -> 0, the
    # server copy is kept (AI/automatic edits never overwrite confirmed commitments).
    protect_flag: Optional[str] = None
    id_prefix: str = "itm"
    extra: Dict[str, str] = field(default_factory=dict)


PRIORITIES = ("low", "medium", "high", "urgent")
TASK_STATUS = ("todo", "in_progress", "done", "cancelled")
BLOCK_STATUS = ("proposed", "confirmed", "done", "skipped")
REMINDER_KINDS = ("custom", "deadline", "task", "event", "timer", "birthday", "holiday", "lesson")
ENERGY = ("low", "medium", "high")
GOAL_CATEGORIES = ("study", "cyber", "sport", "growth", "work", "health", "general")
# How a calendar entry affects the user's available time (schema v6). NULL on events = legacy rule:
# all-day entries are information, timed entries are busy (exactly what planner.js always did).
TIME_BEHAVIOR = ("BUSY", "ALL_DAY_INFO", "OPTIONAL_BUSY", "FREE")
PARTICIPATION = ("going", "not_going", "undecided")
CONFIRMATION = ("confirmed", "unconfirmed")
HOLIDAY_KINDS = ("official", "personal", "religious", "university", "other")
FEB29_RULES = ("feb28", "mar1")  # where a 29 February birthday falls in common years
REMINDER_TARGETS = ("task", "event", "birthday", "holiday", "schedule", "plan_block")

ENTITIES: Dict[str, EntitySpec] = {
    "reminders": EntitySpec(
        legacy=True,
        id_prefix="rem",
        fields={
            "user_id": F("text", "default"),
            "text": F("text", "", max_len=2000),
            "due": F("int", None, nullable=True),
            "snooze": F("int", None, nullable=True),
            "done": F("flag", 0),
            "timer": F("flag", 0),
            "repeat": F("json", None, nullable=True, max_len=500),
            "task_id": F("text", None, nullable=True, max_len=100),
            "event_id": F("text", None, nullable=True, max_len=100),
            "kind": F("text", "custom", choices=REMINDER_KINDS),
            # Reminder notification ownership (schema v3): JSON array of device ids that may
            # notify for this reminder. NULL = not assigned (legacy behaviour: clients that
            # predate ownership notify; ownership-aware clients such as the launcher do not).
            "notify_devices": F("id_list", None, nullable=True, max_len=2000),
            # Schema v6: a reminder is a notification rule attached to another entity (never a copy of it).
            "target_type": F("text", None, nullable=True, choices=REMINDER_TARGETS),
            "target_id": F("text", None, nullable=True, max_len=100),
            "offsets": F("json", None, nullable=True, max_len=500),  # extra triggers: minutes before `due`, e.g. [1440, 60]
            "sound": F("text", None, nullable=True, max_len=300),  # alarm sound id/uri chosen on the device; NULL = default
            "enabled": F("flag", 1),
            "source": F("text", None, nullable=True, max_len=50),
        },
    ),
    "memories": EntitySpec(
        legacy=True,
        id_prefix="mem",
        fields={
            "user_id": F("text", "default"),
            "category": F("text", "general", max_len=100),
            "fact_text": F("text", "", max_len=5000),
            "confidence": F("real", 1.0),
            "source": F("text", "user", max_len=100),
        },
    ),
    "projects": EntitySpec(
        legacy=True,
        id_prefix="prj",
        fields={
            "user_id": F("text", "default"),
            "title": F("text", "", max_len=500),
            "status": F("text", "active", max_len=50),
            "notes": F("text", "", max_len=10000),
        },
    ),
    "tasks": EntitySpec(
        id_prefix="tsk",
        fields={
            "user_id": F("text", "default"),
            "title": F("text", "", max_len=500),
            "description": F("text", "", max_len=10000),
            "category": F("text", "general", max_len=100),
            "priority": F("text", "medium", choices=PRIORITIES),
            "deadline": F("int", None, nullable=True),
            "estimated_minutes": F("int", None, nullable=True),
            "status": F("text", "todo", choices=TASK_STATUS),
            "project_id": F("text", None, nullable=True, max_len=100),
            "completed_at": F("int", None, nullable=True),
            "source": F("text", "user", max_len=50),
            # Task intelligence (schema v4). Only values the USER set are stored; planner estimates
            # are computed on each device (planner.js analyzeTask) and never saved as user data.
            "difficulty": F("int", None, nullable=True),  # 1 (very easy) .. 5 (very difficult)
            "energy": F("text", None, nullable=True, choices=ENERGY),
            "parent_id": F("text", None, nullable=True, max_len=100),  # subtask of this task
            "depends_on": F("json", None, nullable=True, max_len=4000),  # JSON array of task ids
            "sort_order": F("int", None, nullable=True),  # order among sibling subtasks
            "actual_minutes": F("int", None, nullable=True),  # time really spent (learning)
            "estimate_source": F("text", None, nullable=True, max_len=20),  # explicit | estimated | learned
            "parse_confidence": F("real", None, nullable=True),  # 0..1 when created from text, voice or an image
            # Schema v6
            "earliest_start": F("int", None, nullable=True),  # do not plan before this moment
            "preferred_time": F("text", None, nullable=True, max_len=20),  # morning | afternoon | evening | HH:MM
            "confirmation": F("text", None, nullable=True, choices=CONFIRMATION),  # NULL = made by the user directly
            "external_id": F("text", None, nullable=True, max_len=300),  # e.g. gmail:<message id>
            "source_ref": F("text", None, nullable=True, max_len=100),  # ingestion source id (provenance)
            # Schema v7: the weekly goal this work counts for (smart schedule).
            "goal_id": F("text", None, nullable=True, max_len=100),
        },
    ),
    "events": EntitySpec(
        id_prefix="evt",
        protect_flag="confirmed",
        fields={
            "user_id": F("text", "default"),
            "title": F("text", "", max_len=500),
            "start_at": F("int", 0),
            "end_at": F("int", None, nullable=True),
            "all_day": F("flag", 0),
            "location": F("text", "", max_len=500),
            "recurrence": F("json", None, nullable=True, max_len=500),
            "notes": F("text", "", max_len=10000),
            "source": F("text", "user", max_len=50),
            "confirmed": F("flag", 1),
            # Schema v6: availability, provenance and timetable series.
            "time_behavior": F("text", None, nullable=True, choices=TIME_BEHAVIOR),
            "participation": F("text", None, nullable=True, choices=PARTICIPATION),
            "participants": F("json", None, nullable=True, max_len=4000),
            "external_id": F("text", None, nullable=True, max_len=300),  # e.g. gcal:<calendar>/<event id>
            "external_etag": F("text", None, nullable=True, max_len=200),
            "source_ref": F("text", None, nullable=True, max_len=100),
            "schedule_id": F("text", None, nullable=True, max_len=100),  # member of a recurring schedule (timetable)
            "valid_from": F("int", None, nullable=True),  # recurrence bounds (semester), epoch ms
            "valid_until": F("int", None, nullable=True),
            "exceptions": F("json", None, nullable=True, max_len=8000),  # {"cancelled":[ms...],"moved":[{"from":ms,"start":ms,"end":ms}]}
            "room": F("text", None, nullable=True, max_len=200),
            "teacher": F("text", None, nullable=True, max_len=200),
        },
    ),
    "plan_blocks": EntitySpec(
        id_prefix="blk",
        protect_flag="locked",
        fields={
            "user_id": F("text", "default"),
            "task_id": F("text", "", max_len=100),
            "start_at": F("int", 0),
            "end_at": F("int", 0),
            "status": F("text", "proposed", choices=BLOCK_STATUS),
            "locked": F("flag", 0),
            "reason": F("text", "", max_len=2000),
            # When the session really ran (schema v4): the planner learns real durations from these.
            "actual_start": F("int", None, nullable=True),
            "actual_end": F("int", None, nullable=True),
        },
    ),
    # ---- Schema v6: separate categories of the Reminders area ------------------------------------
    "birthdays": EntitySpec(
        id_prefix="bday",
        fields={
            "user_id": F("text", "default"),
            "person": F("text", "", max_len=300),
            "month": F("int", 1),
            "day": F("int", 1),
            "year": F("int", None, nullable=True),  # birth year when known (age), never required
            "relationship": F("text", "", max_len=100),
            "notes": F("text", "", max_len=4000),
            "feb29_rule": F("text", "feb28", choices=FEB29_RULES),
            "remind_days_before": F("json", None, nullable=True, max_len=200),  # e.g. [0, 1]
            "remind_time": F("text", "09:00", max_len=5),
            "notify_devices": F("id_list", None, nullable=True, max_len=2000),
            "source": F("text", "user", max_len=50),
            "source_ref": F("text", None, nullable=True, max_len=100),
        },
    ),
    "holidays": EntitySpec(
        id_prefix="hol",
        fields={
            "user_id": F("text", "default"),
            "title": F("text", "", max_len=300),
            "start_date": F("text", "", max_len=10),  # YYYY-MM-DD (a date, not a moment)
            "end_date": F("text", None, nullable=True, max_len=10),  # inclusive; NULL = one day
            "kind": F("text", "personal", choices=HOLIDAY_KINDS),
            "time_behavior": F("text", "ALL_DAY_INFO", choices=TIME_BEHAVIOR),
            "participation": F("text", None, nullable=True, choices=PARTICIPATION),
            "yearly": F("flag", 0),
            "verified": F("flag", 0),
            "notes": F("text", "", max_len=4000),
            "source": F("text", "user", max_len=50),
            "source_ref": F("text", None, nullable=True, max_len=100),
        },
    ),
    "schedules": EntitySpec(
        # Header of a recurring structured schedule (a university timetable version). Its lessons are
        # weekly events with schedule_id = this id: the series is stored once, never as hundreds of rows.
        id_prefix="sch",
        fields={
            "user_id": F("text", "default"),
            "title": F("text", "", max_len=300),
            "kind": F("text", "university", max_len=50),
            "semester_start": F("int", None, nullable=True),
            "semester_end": F("int", None, nullable=True),
            "version": F("int", 1),
            "active": F("flag", 1),
            "replaces": F("text", None, nullable=True, max_len=100),  # previous version's id
            "source": F("text", "user", max_len=50),
            "source_ref": F("text", None, nullable=True, max_len=100),
            "notes": F("text", "", max_len=4000),
        },
    ),
    "goals": EntitySpec(
        # Schema v7 (smart schedule): a weekly goal such as cyber security study or physics exam prep.
        # Free time is offered to the goals with the most minutes still missing this week.
        id_prefix="gol",
        fields={
            "user_id": F("text", "default"),
            "title": F("text", "", max_len=300),
            "category": F("text", "study", choices=GOAL_CATEGORIES),
            "weekly_minutes": F("int", 0),
            "deadline": F("int", None, nullable=True),  # exam or target day (epoch ms); raises urgency in the last 14 days
            "priority": F("text", "medium", choices=PRIORITIES),
            "active": F("flag", 1),
            "subject": F("text", None, nullable=True, max_len=100),  # subject key override; NULL = from the title
            "color": F("text", None, nullable=True, max_len=20),
            "notes": F("text", "", max_len=4000),
        },
    ),
    "calendar_notes": EntitySpec(
        # Schema v9: what the user thinks of one item in the calendar ("səhv vaxtdadır", "uyğun deyil"), written in the
        # launcher and read when the next week is planned (GET /api/calendar/notes/export). The item's name and time are
        # copied, so the note still makes sense after the item moved or was deleted.
        id_prefix="cnt",
        fields={
            "user_id": F("text", "default"),
            "item_entity": F("text", "", max_len=50),
            "item_id": F("text", "", max_len=100),
            "title": F("text", "", max_len=500),
            "start_at": F("int", 0),
            "end_at": F("int", None, nullable=True),
            "all_day": F("flag", 0),
            "kind": F("text", "", max_len=30),
            "note": F("text", "", max_len=1000),
        },
    ),
    "clipboard_items": EntitySpec(
        id_prefix="clp",
        fields={
            "user_id": F("text", "default"),
            "text": F("text", "", max_len=100000),
            "hash": F("text", "", max_len=128),
            "origin_name": F("text", "", max_len=200),
        },
    ),
}

COMMON = ("id", "created_at", "updated_at", "deleted", "server_rev", "origin_device")


def sql_type(f: F) -> str:
    base = {"text": "TEXT", "int": "INTEGER", "real": "REAL", "flag": "INTEGER", "json": "TEXT", "id_list": "TEXT"}[f.kind]
    if f.nullable:
        return base
    if f.kind in ("text", "json"):
        default = "''" if f.default is None else "'" + str(f.default).replace("'", "''") + "'"
    else:
        default = str(f.default if f.default is not None else 0)
    return f"{base} NOT NULL DEFAULT {default}"


def create_table_sql(name: str, spec: EntitySpec) -> str:
    cols = [f"{fname} {sql_type(f)}" for fname, f in spec.fields.items()]
    return (
        f"CREATE TABLE IF NOT EXISTS {name} (id TEXT PRIMARY KEY, "
        + ", ".join(cols)
        + ", created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, deleted INTEGER NOT NULL DEFAULT 0);"
    )


def data_columns(spec: EntitySpec):
    return list(spec.fields)


class ValidationError(ValueError):
    pass


MAX_NOTIFY_DEVICES = 20


def _id_list(name: str, value: Any, f: F):
    """A JSON array of distinct, non-empty device ids (stored as compact JSON text).
    An empty list is stored as NULL ("not assigned") so a reminder can never end up
    silently owned by nobody."""
    if isinstance(value, str):
        if not value.strip():
            return None
        try:
            value = json.loads(value)
        except ValueError:
            raise ValidationError(f"{name}: must be a JSON array of device ids")
    if not isinstance(value, list):
        raise ValidationError(f"{name}: must be a JSON array of device ids")
    out = []
    for v in value:
        if not isinstance(v, str) or not v.strip() or len(v) > 100:
            raise ValidationError(f"{name}: invalid device id")
        if v not in out:
            out.append(v)
    if len(out) > MAX_NOTIFY_DEVICES:
        raise ValidationError(f"{name}: at most {MAX_NOTIFY_DEVICES} devices")
    if not out:
        return None
    text = json.dumps(out, separators=(",", ":"), ensure_ascii=False)
    if len(text) > f.max_len:
        raise ValidationError(f"{name}: too long")
    return text


def _coerce(name: str, f: F, value: Any):
    if value is None:
        if f.nullable:
            return None
        return f.default
    try:
        if f.kind == "text":
            if not isinstance(value, str):
                value = str(value)
            if len(value) > f.max_len:
                raise ValidationError(f"{name}: longer than {f.max_len} characters")
            if f.choices and value not in f.choices:
                raise ValidationError(f"{name}: must be one of {', '.join(f.choices)}")
            return value
        if f.kind == "int":
            if isinstance(value, bool):
                return int(value)
            return int(value)
        if f.kind == "real":
            return float(value)
        if f.kind == "flag":
            if isinstance(value, str):
                return 1 if value.lower() in ("1", "true", "yes") else 0
            return 1 if value else 0
        if f.kind == "id_list":
            return _id_list(name, value, f)
        if f.kind == "json":
            if isinstance(value, (dict, list)):
                value = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
            value = str(value)
            if len(value) > f.max_len:
                raise ValidationError(f"{name}: too long")
            if value:
                json.loads(value)  # must be valid JSON
            return value or None
    except ValidationError:
        raise
    except (TypeError, ValueError):
        raise ValidationError(f"{name}: invalid value")
    raise ValidationError(f"{name}: unknown field kind")


def _check_date(name: str, value: Optional[str]):
    import re
    from datetime import date
    if value is None:
        return
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value or ""):
        raise ValidationError(f"{name}: must be YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise ValidationError(f"{name}: not a calendar date")


def _check_hhmm(name: str, value: Optional[str]):
    import re
    if value is None:
        return
    m = re.fullmatch(r"(\d{2}):(\d{2})", value)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValidationError(f"{name}: must be HH:MM")


def _check_birthday(d: Dict[str, Any]):
    from calendar import monthrange
    if "month" in d and not 1 <= int(d["month"]) <= 12:
        raise ValidationError("month: must be 1-12")
    if "day" in d and "month" in d:
        # 29 February is valid (leap-year rule in feb29_rule); other days must exist in a leap year.
        if not 1 <= int(d["day"]) <= monthrange(2024, int(d["month"]))[1]:
            raise ValidationError("day: not a day of that month")
    if d.get("year") is not None and not 1900 <= int(d["year"]) <= 2100:
        raise ValidationError("year: out of range")
    if "person" in d and not str(d["person"]).strip():
        raise ValidationError("person: required")
    if "remind_time" in d:
        _check_hhmm("remind_time", d["remind_time"])


def _check_holiday(d: Dict[str, Any]):
    if "start_date" in d:
        _check_date("start_date", d["start_date"])
    if d.get("end_date") is not None:
        _check_date("end_date", d["end_date"])
        if "start_date" in d and d["end_date"] < d["start_date"]:
            raise ValidationError("end_date: before start_date")
    if "title" in d and not str(d["title"]).strip():
        raise ValidationError("title: required")


def _check_event(d: Dict[str, Any]):
    if d.get("valid_from") is not None and d.get("valid_until") is not None and d["valid_until"] < d["valid_from"]:
        raise ValidationError("valid_until: before valid_from")
    if d.get("end_at") is not None and d.get("start_at") is not None and d["end_at"] < d["start_at"]:
        raise ValidationError("end_at: before start_at")


def _check_task(d: Dict[str, Any]):
    pt = d.get("preferred_time")
    if pt is not None and pt not in ("morning", "afternoon", "evening"):
        _check_hhmm("preferred_time", pt)


CHECKS = {"birthdays": _check_birthday, "holidays": _check_holiday, "events": _check_event, "tasks": _check_task}


def normalize(entity: str, raw: Dict[str, Any], partial: bool = False) -> Dict[str, Any]:
    """Validate and coerce an incoming item. Unknown keys are ignored."""
    spec = ENTITIES[entity]
    out: Dict[str, Any] = {}
    item_id = raw.get("id")
    if item_id is not None:
        item_id = str(item_id).strip()
        if not item_id or len(item_id) > 100:
            raise ValidationError("id: invalid")
        out["id"] = item_id
    for fname, f in spec.fields.items():
        if partial and fname not in raw:
            continue
        out[fname] = _coerce(fname, f, raw.get(fname, f.default))
    for ts in ("created_at", "updated_at"):
        if ts in raw and raw[ts] is not None:
            try:
                out[ts] = int(raw[ts])
            except (TypeError, ValueError):
                raise ValidationError(f"{ts}: invalid")
    if "deleted" in raw:
        out["deleted"] = 1 if raw.get("deleted") else 0
    if entity in CHECKS and not out.get("deleted"):
        CHECKS[entity](out)
    if "base_rev" in raw and raw["base_rev"] is not None:
        try:
            out["base_rev"] = int(raw["base_rev"])
        except (TypeError, ValueError):
            raise ValidationError("base_rev: invalid")
    return out


def row_to_dict(entity: str, row) -> Dict[str, Any]:
    return dict(row)
