"""Smart schedule API (/api/smart): today's frame with suggestions, questions, teaching, goals progress,
learned durations, work hours, one-day changes, temporary items, mail candidates and upkeep.

Everything is rule-based Python on the user's own data (see app/intelligence/smart). Goals themselves
are a synced entity with the usual CRUD at /api/goals.
"""
from datetime import date, datetime
from typing import List, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.database import get_db
from app.intelligence.command import CommandService, load_settings
from app.intelligence.planning.availability import DEFAULT_TZ
from app.intelligence.smart import goals as goals_mod
from app.intelligence.smart import items, learning, profile, teach
from app.intelligence.smart.mail import parse_mail
from app.intelligence.smart.qa import SmartQA
from app.auth import SCOPE_SYNC, require_scope

_scoped = require_scope(SCOPE_SYNC)
router = APIRouter(prefix="/api/smart", tags=["Smart schedule"])


def _tz(name: Optional[str], conn) -> ZoneInfo:
    try:
        return ZoneInfo(name or load_settings(conn).get("timezone") or DEFAULT_TZ)
    except Exception:  # unknown zone name
        raise HTTPException(400, "unknown timezone")


def _hm_ok(s: str) -> str:
    try:
        h, m = (int(x) for x in s.split(":"))
    except ValueError:
        raise HTTPException(422, "time must be HH:MM")
    if not (0 <= h <= 24 and 0 <= m < 60):
        raise HTTPException(422, "time must be HH:MM")
    return s


class AskRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)
    channel: str = Field("text", pattern="^(text|voice)$")
    session_id: Optional[str] = None
    timezone: Optional[str] = None


class TeachRequest(BaseModel):
    phrase: str = Field(..., min_length=1, max_length=300)
    meaning: str = Field(..., min_length=1, max_length=2000)
    kind: str = Field("alias", pattern="^(alias|answer)$")


class WorkHoursRequest(BaseModel):
    weekdays: List[int] = Field(..., description="ISO weekdays 1 (Monday) .. 7")
    start: str = Field(..., examples=["09:00"])
    end: str = Field(..., examples=["18:00"])
    title: str = Field("İş", max_length=200)
    timezone: Optional[str] = None


class DayOverrideRequest(BaseModel):
    date: date
    mode: str = Field(..., pattern="^(until|leave_at|extend|skip|reset)$")
    at: Optional[str] = Field(None, description="HH:MM for until / leave_at")
    minutes: Optional[int] = Field(None, ge=5, le=600)
    scope: str = Field("work", pattern="^(work|university|all)$")
    timezone: Optional[str] = None


class ItemRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)
    at: int = Field(..., description="epoch ms")
    lead_minutes: int = Field(0, ge=0, le=10080)
    source: str = Field("smart", pattern="^(smart|mail)$")


class MailRequest(BaseModel):
    subject: str = Field("", max_length=1000)
    body: str = Field("", max_length=20000)
    received_at: Optional[int] = None
    timezone: Optional[str] = None


@router.get("/today")
def today(day: Optional[date] = Query(None, alias="date"), timezone: Optional[str] = None, device_id: str = Depends(_scoped)):
    """The day's busy time, planned work and free time, free-time suggestions, goal progress and learned hints."""
    with get_db() as conn:
        tz = _tz(timezone, conn)
        now = datetime.now(tz)
        items.compact(conn, device_id, int(now.timestamp() * 1000), tz)
        qa = SmartQA(conn, device_id, tz, now)
        d = day or now.date()
        av = qa.availability(d)
        return {
            "date": d.isoformat(),
            "availability": av.to_dict(),
            "items": [i.to_dict() for i in qa.items_of(av)],
            "suggestions": qa.suggestions(d),
            "goals": goals_mod.progress(conn, now),
            "learning": learning.stats(conn)[:5],
            "upcoming": items.upcoming(conn, int(now.timestamp() * 1000), 2 * 86_400_000),
        }


@router.post("/ask")
def ask(req: AskRequest, device_id: str = Depends(_scoped)):
    """Same pipeline as /api/assistant/command (questions, teaching, commands); kept here for the Calendar hub."""
    with get_db() as conn:
        tz = _tz(req.timezone, conn)
        return CommandService(conn, device_id, str(tz)).handle(req.text, req.channel, req.session_id)


@router.get("/phrases")
def phrases(device_id: str = Depends(_scoped)):
    with get_db() as conn:
        return {"phrases": teach.all_phrases(conn)}


@router.post("/teach")
def teach_phrase(req: TeachRequest, device_id: str = Depends(_scoped)):
    with get_db() as conn:
        try:
            return teach.teach(conn, req.phrase, req.meaning, req.kind)
        except ValueError as e:
            raise HTTPException(422, str(e))


@router.delete("/phrases/{phrase_id}")
def forget_phrase(phrase_id: str, device_id: str = Depends(_scoped)):
    with get_db() as conn:
        if not teach.forget(conn, phrase_id):
            raise HTTPException(404, "not found")
        return {"deleted": phrase_id}


@router.get("/goals/progress")
def goals_progress(timezone: Optional[str] = None, device_id: str = Depends(_scoped)):
    with get_db() as conn:
        return {"goals": goals_mod.progress(conn, datetime.now(_tz(timezone, conn)))}


@router.get("/learning")
def learning_stats(device_id: str = Depends(_scoped)):
    with get_db() as conn:
        return {"subjects": learning.stats(conn)}


@router.get("/work-hours")
def get_work_hours(timezone: Optional[str] = None, device_id: str = Depends(_scoped)):
    with get_db() as conn:
        return {"work_hours": profile.work_hours(conn, _tz(timezone, conn))}


@router.put("/work-hours")
def put_work_hours(req: WorkHoursRequest, device_id: str = Depends(_scoped)):
    with get_db() as conn:
        tz = _tz(req.timezone, conn)
        try:
            rows = profile.set_work_hours(conn, device_id, tz, datetime.now(tz).date(), req.weekdays, _hm_ok(req.start), _hm_ok(req.end), req.title)
        except ValueError as e:
            raise HTTPException(422, str(e))
        return {"events": rows, "work_hours": profile.work_hours(conn, tz)}


@router.post("/day-override")
def day_override(req: DayOverrideRequest, device_id: str = Depends(_scoped)):
    if req.mode in ("until", "leave_at") and not req.at:
        raise HTTPException(422, "at (HH:MM) is required for until / leave_at")
    at = None
    if req.at:
        h, m = (int(x) for x in _hm_ok(req.at).split(":"))
        at = h * 60 + m
    with get_db() as conn:
        return profile.override_day(conn, device_id, _tz(req.timezone, conn), req.date, req.mode, at, req.minutes, req.scope)


@router.post("/items")
def add_item(req: ItemRequest, device_id: str = Depends(_scoped)):
    with get_db() as conn:
        return items.remember(conn, device_id, req.text, req.at, req.lead_minutes, req.source)


@router.post("/maintenance")
def maintenance(timezone: Optional[str] = None, device_id: str = Depends(_scoped)):
    """Archive temporary reminders that are over and forget old archive lines."""
    with get_db() as conn:
        tz = _tz(timezone, conn)
        return items.compact(conn, device_id, int(datetime.now(tz).timestamp() * 1000), tz)


@router.get("/archive")
def get_archive(q: Optional[str] = Query(None, max_length=100), limit: int = Query(100, ge=1, le=500), device_id: str = Depends(_scoped)):
    with get_db() as conn:
        return {"lines": items.archive(conn, limit, q)}


@router.post("/mail/parse")
def mail_parse(req: MailRequest, device_id: str = Depends(_scoped)):
    """Candidates only: nothing is read from Gmail and nothing is saved."""
    with get_db() as conn:
        tz = _tz(req.timezone, conn)
    received = datetime.fromtimestamp(req.received_at / 1000, tz) if req.received_at else datetime.now(tz)
    return {"candidates": parse_mail(req.subject, req.body, received, tz)}
