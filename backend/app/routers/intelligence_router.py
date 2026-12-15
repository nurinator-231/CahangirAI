"""Deterministic intelligence API: universal command input, availability, impact, vocabulary, learning.

Every endpoint works without any AI provider. All writes go through the same validated entity service
as the REST API (sync_engine.server_write), so the command input creates exactly what the forms create.
"""
import json
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field as PField

from app.auth import SCOPE_SYNC, require_scope
from app.database import get_db, now_ms
from app.entities import ENTITIES, ValidationError
from app.intelligence.command import CommandService, DEFAULT_SETTINGS, load_settings
from app.intelligence.interpret import interpret
from app.intelligence.learning import vocabulary
from app.intelligence.planning.availability import DEFAULT_TZ, range_availability
from app.intelligence.planning.impact import analyze
from app.sync_engine import get_row

_scoped = require_scope(SCOPE_SYNC)

assistant = APIRouter(prefix="/api/assistant", tags=["Assistant: universal command input"])
planning = APIRouter(prefix="/api/planning", tags=["Planner: availability and impact"])
learning = APIRouter(tags=["Learning: vocabulary and corrections"])


class CommandRequest(BaseModel):
    text: str = PField(..., min_length=1, max_length=2000, description="Typed text or a speech transcript")
    channel: Literal["text", "voice"] = "text"
    session_id: Optional[str] = PField(None, max_length=64, description="Answer to a pending clarification/confirmation")
    timezone: Optional[str] = PField(None, max_length=64)
    client_time: Optional[int] = PField(None, description="Device clock (ms); only for interpreting 'today' near midnight")
    items: Optional[List[Dict[str, Any]]] = PField(None, max_length=10, description="The user's edited list for a pending \"Belə başa düşdüm\" confirmation (with session_id)")


def _tz(name: Optional[str], conn) -> str:
    name = name or load_settings(conn).get("timezone") or DEFAULT_TZ
    try:
        ZoneInfo(name)
        return name
    except Exception:
        return DEFAULT_TZ


@assistant.post("/command")
def command(req: CommandRequest, device_id: str = Depends(_scoped)) -> Dict[str, Any]:
    """One pipeline for text and voice: interpret → validate → confirm when needed → execute → answer.

    status: executed | needs_clarification | needs_confirmation | answered | client_action | cancelled | rejected.
    A pending question returns session_id; send the user's reply with it. Nothing is written until the
    command is complete and, where required (delete, duplicate, time conflict), confirmed.
    """
    with get_db() as conn:
        tz = _tz(req.timezone, conn)
        now = None
        if req.client_time and abs(req.client_time - now_ms()) < 6 * 3600_000:
            now = datetime.fromtimestamp(req.client_time / 1000, ZoneInfo(tz))
        try:
            return CommandService(conn, device_id, tz, now).handle(req.text, req.channel, req.session_id, req.items)
        except ValidationError as e:
            return {"status": "rejected", "message": f"Yadda saxlanılmadı: {e}"}


@assistant.post("/sessions/{session_id}/cancel")
def cancel_session(session_id: str, device_id: str = Depends(_scoped)):
    with get_db() as conn:
        ok = CommandService(conn, device_id).cancel(session_id)
    return {"cancelled": ok}


@assistant.post("/interpret")
def interpret_only(req: CommandRequest, device_id: str = Depends(_scoped)):
    """Read-only: what the engine understood, field by field with confidence states. Writes nothing."""
    with get_db() as conn:
        tz = _tz(req.timezone, conn)
        text, applied = vocabulary.apply(conn, req.text)
    d = interpret(text, datetime.now(ZoneInfo(tz)))
    return {"interpretation": d.to_dict(), "unresolved": d.unresolved(), "corrections": applied}


# ---- planning --------------------------------------------------------------------------------

def _data(conn) -> Dict[str, list]:
    q = conn.execute
    return {
        "events": [dict(r) for r in q("SELECT * FROM events WHERE deleted = 0;")],
        "plan_blocks": [dict(r) for r in q("SELECT * FROM plan_blocks WHERE deleted = 0;")],
        "birthdays": [dict(r) for r in q("SELECT * FROM birthdays WHERE deleted = 0;")],
        "holidays": [dict(r) for r in q("SELECT * FROM holidays WHERE deleted = 0;")],
    }


@planning.get("/availability")
def availability(start: Optional[date] = None, days: int = Query(1, ge=1, le=62), device_id: str = Depends(_scoped)):
    """Waking window, busy, work (plan blocks), free intervals and all-day information per day.
    Birthdays and holidays are information: they never reduce free time."""
    with get_db() as conn:
        settings = load_settings(conn)
        tz = ZoneInfo(_tz(None, conn))
        data = _data(conn)
    first = start or datetime.now(tz).date()
    out = [d.to_dict() for d in range_availability(first, days, data, settings)]
    return {"timezone": str(tz), "days": out, "free_minutes": sum(d["free_minutes"] for d in out)}


class PlanningSettings(BaseModel):
    timezone: Optional[str] = PField(None, max_length=64)
    waking: Optional[Dict[str, Optional[List[str]]]] = PField(None, description='{"default": ["08:00","22:00"], "6": ["10:00","23:00"], "7": null}')
    auto_apply: Optional[Literal["never", "low_risk", "always"]] = None


@planning.get("/settings")
def get_settings(device_id: str = Depends(_scoped)):
    with get_db() as conn:
        return load_settings(conn)


@planning.put("/settings")
def put_settings(body: PlanningSettings, device_id: str = Depends(_scoped)):
    import re
    with get_db() as conn:
        cur = load_settings(conn)
        if body.timezone:
            try:
                ZoneInfo(body.timezone)
            except Exception:
                raise HTTPException(422, "unknown time zone")
            cur["timezone"] = body.timezone
        if body.waking is not None:
            waking = {}
            for k, v in body.waking.items():
                if k != "default" and k not in [str(i) for i in range(1, 8)]:
                    raise HTTPException(422, f"waking key {k!r}: use 'default' or ISO weekday 1-7")
                if v is not None:
                    if len(v) != 2 or not all(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", x) for x in v) or v[0] >= v[1]:
                        raise HTTPException(422, f"waking {k}: two HH:MM times, start before end")
                waking[k] = v
            waking.setdefault("default", DEFAULT_SETTINGS["waking"]["default"])
            cur["waking"] = waking
        if body.auto_apply:
            cur["auto_apply"] = body.auto_apply
        conn.execute("INSERT INTO planning_settings (key, value_json, updated_at) VALUES ('planning', ?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at;",
                     (json.dumps(cur), now_ms()))
        return cur


class ImpactRequest(BaseModel):
    entity: Literal["events", "tasks", "plan_blocks", "settings", "schedules"]
    id: Optional[str] = None
    before: Optional[Dict[str, Any]] = None
    after: Optional[Dict[str, Any]] = None


@planning.post("/impact")
def impact(req: ImpactRequest, device_id: str = Depends(_scoped)):
    """What a change affects: scope (none/local/daily/weekly), affected plan blocks, protected conflicts,
    and the replan change to hand to planner.js. Read-only."""
    with get_db() as conn:
        before = req.before
        if before is None and req.id and req.entity in ENTITIES:
            before = get_row(conn, req.entity, req.id)
        settings = load_settings(conn)
        blocks = [dict(r) for r in conn.execute("SELECT * FROM plan_blocks WHERE deleted = 0 AND end_at > ?;", (now_ms(),))]
    return analyze(req.entity, before, req.after, blocks, now_ms(), settings).to_dict()


# ---- vocabulary and learning ---------------------------------------------------------------

class TermRequest(BaseModel):
    term: str = PField(..., min_length=1, max_length=80)
    kind: Literal["name", "subject", "project", "term", "phrase"] = "term"
    variants: List[str] = PField(default_factory=list, max_length=20)


@learning.get("/api/vocabulary")
def list_vocabulary(device_id: str = Depends(_scoped)):
    with get_db() as conn:
        return vocabulary.list_terms(conn)


@learning.post("/api/vocabulary")
def add_vocabulary(body: TermRequest, device_id: str = Depends(_scoped)):
    with get_db() as conn:
        return vocabulary.add_term(conn, body.term, body.kind, body.variants, origin="user")


@learning.delete("/api/vocabulary/{term_id}")
def delete_vocabulary(term_id: int, device_id: str = Depends(_scoped)):
    with get_db() as conn:
        if not vocabulary.delete_term(conn, term_id):
            raise HTTPException(404, "term not found")
    return {"deleted": True}


@learning.get("/api/learning")
def learning_events(limit: int = Query(200, ge=1, le=1000), device_id: str = Depends(_scoped)):
    """Everything the engine learned, with before/after values, so it can be reviewed and reverted."""
    with get_db() as conn:
        return vocabulary.events(conn, limit)


@learning.post("/api/learning/{event_id}/revert")
def revert_learning(event_id: int, device_id: str = Depends(_scoped)):
    with get_db() as conn:
        if not vocabulary.revert(conn, event_id):
            raise HTTPException(404, "learning event not found or already reverted")
    return {"reverted": True}


@learning.post("/api/learning/reset")
def reset_learning(device_id: str = Depends(_scoped)):
    """Forgets every learned variant; terms the user added stay."""
    with get_db() as conn:
        return {"removed": vocabulary.reset_learned(conn)}


# ---- sources inbox -----------------------------------------------------------------------------

from app.intelligence.ingestion import sources as src_mod  # noqa: E402

sources = APIRouter(prefix="/api/sources", tags=["Sources: one inbox for text, files, timetables"])


def _src_guard(fn):
    try:
        return fn()
    except src_mod.SourceError as e:
        raise HTTPException(422, str(e))
    except ValidationError as e:
        raise HTTPException(422, str(e))
    except KeyError:
        raise HTTPException(404, "source not found")


class TextSource(BaseModel):
    text: str = PField(..., min_length=1, max_length=src_mod.MAX_TEXT_CHARS)
    title: str = PField("", max_length=120)


class FileSource(BaseModel):
    file_name: str = PField("file", max_length=200)
    data_base64: str = PField(..., max_length=int(src_mod.MAX_FILE_BYTES * 1.4))
    purpose: Literal["auto", "timetable"] = "auto"


class ConfirmItems(BaseModel):
    source_id: str = PField(..., max_length=64)
    items: List[Dict[str, Any]] = PField(..., max_length=src_mod.MAX_ITEMS)


class SourceRef(BaseModel):
    source_id: str = PField(..., max_length=64)


class Lesson(BaseModel):
    weekday: int = PField(..., ge=1, le=7)
    start: str = PField(..., pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    end: str = PField(..., pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    title: str = PField(..., min_length=1, max_length=200)
    room: str = PField("", max_length=50)
    teacher: str = PField("", max_length=120)
    kind: str = PField("", max_length=30)


class TimetableConfirm(BaseModel):
    title: str = PField("Universitet cədvəli", min_length=1, max_length=120)
    lessons: List[Lesson] = PField(..., min_length=1, max_length=200)
    semester_start: date
    semester_end: Optional[date] = None


@sources.get("")
def list_sources(status: Optional[str] = Query(None, max_length=20), limit: int = Query(100, ge=1, le=500), device_id: str = Depends(_scoped)):
    with get_db() as conn:
        return src_mod.list_sources(conn, status, limit)


@sources.get("/{source_id}")
def get_source(source_id: str, device_id: str = Depends(_scoped)):
    with get_db() as conn:
        r = src_mod.get_source(conn, source_id)
    if not r:
        raise HTTPException(404, "source not found")
    return r


@sources.post("/text")
def add_text(body: TextSource, device_id: str = Depends(_scoped)):
    """Pasted text → proposed items to review. Nothing is imported yet."""
    with get_db() as conn:
        return _src_guard(lambda: src_mod.create_text(conn, device_id, body.text, body.title))


@sources.post("/file")
def add_file(body: FileSource, device_id: str = Depends(_scoped)):
    """PNG/JPG/PDF/text, ≤ 10 MB, base64. The type is checked from the bytes. Same file twice → the first source."""
    with get_db() as conn:
        return _src_guard(lambda: src_mod.create_file(conn, device_id, body.file_name, body.data_base64, body.purpose))


@sources.post("/confirm")
def confirm_source(body: ConfirmItems, device_id: str = Depends(_scoped)):
    """Imports exactly the items the user kept (as corrected). Corrected titles teach the vocabulary."""
    with get_db() as conn:
        return _src_guard(lambda: src_mod.confirm_items(conn, body.source_id, device_id, body.items))


@sources.post("/reject")
def reject_source(body: SourceRef, device_id: str = Depends(_scoped)):
    with get_db() as conn:
        return {"rejected": src_mod.reject(conn, body.source_id)}


@sources.post("/timetable-diff")
def timetable_diff(body: TimetableConfirm, device_id: str = Depends(_scoped)):
    """What changes against the active version of the same timetable. Read-only."""
    with get_db() as conn:
        return src_mod.diff_timetable(conn, body.title, [l.model_dump() for l in body.lessons])


@sources.post("/timetable-confirm")
def timetable_confirm(body: TimetableConfirm, source_id: Optional[str] = Query(None, max_length=64), device_id: str = Depends(_scoped)):
    """Saves a new timetable version (header + weekly lessons). The previous version is kept, inactive."""
    with get_db() as conn:
        return _src_guard(lambda: src_mod.confirm_timetable(conn, source_id, device_id, body.title,
                                                            [l.model_dump() for l in body.lessons],
                                                            body.semester_start.isoformat(),
                                                            body.semester_end.isoformat() if body.semester_end else None))


# ---- engines and integrations (status only) -------------------------------------------------------

engines = APIRouter(prefix="/api/intelligence", tags=["Assistant: engines and integrations"])


@engines.get("/status")
def engines_status(device_id: str = Depends(_scoped)):
    """What actually runs on this server. No credentials or keys are returned."""
    from app.ai.registry import TASKS, registry, route
    from app.intelligence.integrations import token_store
    from app.intelligence.ocr.engines import default_engine
    from app.intelligence.speech.engines import SpeechRegistry
    with get_db() as conn:
        integrations = token_store.status(conn)
    return {
        "parser": {"engine": "deterministic", "languages": ["az", "en"]},
        "ocr": {"engine": default_engine().name, "available": default_engine().available()},
        "speech": {"server_engines": SpeechRegistry().describe(), "phone": "Android speech recognition (az-AZ)"},
        "ai": {"models": registry(), "routes": [route(t) for t in TASKS]},
        "integrations": integrations,
    }


@engines.post("/integrations/google/sync")
def google_sync_now(device_id: str = Depends(_scoped)):
    """Sync Google Calendar and Gmail now (read-only). Connecting and disconnecting are done on the server
    shell (python -m app.google_connect), never from a device."""
    from app.intelligence.integrations import google_oauth, google_sync
    try:
        with get_db() as conn:
            return {"result": google_sync.sync_all(conn)}
    except google_oauth.NotConfigured:
        raise HTTPException(status_code=409, detail="Google bu serverdə qurulmayıb.")
    except google_oauth.NotConnected:
        raise HTTPException(status_code=409, detail="Google qoşulu deyil.")
