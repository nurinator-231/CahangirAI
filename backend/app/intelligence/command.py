"""The universal command pipeline behind the home-screen chat box and microphone.

TEXT or TRANSCRIPT → vocabulary correction → interpret (intent + fields with states) → validation →
confirmation policy → execution through the same validated entity service as the REST API
(sync_engine.server_write) → a short Azerbaijani response with a compact preview.

Text and voice share every step; only `channel` differs and it is stored in the provenance record
(sources), never in the entity, so the same sentence typed or spoken creates the same entity.

Multi-turn: a command that needs information is stored in `command_sessions` (survives restarts and
network loss). A reply fills only the field that was asked; a reply that is clearly a new command
closes the pending one instead of being forced into it; "ləğv et" cancels.
"""
import json
import re
import uuid
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from app.database import now_ms
from app.entities import ENTITIES
from app.intelligence import batch
from app.intelligence.classification.intents import Intent, classify
from app.intelligence.common.confidence import Field, State
from app.intelligence.common.normalization import fold, normalize
from app.intelligence.interpret import Draft, fill_from_answer, interpret, looks_like_new_command
from app.intelligence.learning import vocabulary
from app.intelligence.planning.availability import DEFAULT_TZ, day_availability
from app.intelligence.validation.dedup import find_duplicates, similar
from app.sync_engine import get_row, server_write

SESSION_TTL_MS = 30 * 60_000
MONTHS_AZ = ["yanvar", "fevral", "mart", "aprel", "may", "iyun", "iyul", "avqust", "sentyabr", "oktyabr", "noyabr", "dekabr"]
WEEKDAYS_AZ = ["", "bazar ertəsi", "çərşənbə axşamı", "çərşənbə", "cümə axşamı", "cümə", "şənbə", "bazar"]

QUESTIONS = {
    (Intent.CREATE_EVENT, "title"): "Görüşün adı nədir?",
    (Intent.CREATE_EVENT, "date"): "Hansı gün olacaq?",
    (Intent.CREATE_EVENT, "time"): "Saat neçədə olacaq?",
    (Intent.CREATE_SCHEDULE, "title"): "Dərsin (fəaliyyətin) adı nədir?",
    (Intent.CREATE_SCHEDULE, "weekday"): "Həftənin hansı günü təkrarlanır?",
    (Intent.CREATE_SCHEDULE, "time"): "Saat neçədə başlayır?",
    (Intent.CREATE_TASK, "title"): "Hansı tapşırıqdır? Adını yazın.",
    (Intent.CREATE_REMINDER, "text"): "Nəyi xatırladım?",
    (Intent.CREATE_REMINDER, "date"): "Hansı gün xatırladım?",
    (Intent.CREATE_REMINDER, "time"): "Saat neçədə xatırladım?",
    (Intent.CREATE_BIRTHDAY, "person"): "Kimin ad günüdür?",
    (Intent.CREATE_BIRTHDAY, "month_day"): "Ad gününün tarixini qeyd edə bilərsən?",
    (Intent.CREATE_HOLIDAY, "title"): "Bayramın (istirahətin) adı nədir?",
    (Intent.CREATE_HOLIDAY, "date"): "Hansı tarixdədir?",
    (Intent.ADD_NOTE, "text"): "Nəyi qeyd edim?",
    (Intent.MOVE_EVENT, "from_time"): "Hansı saatdakı görüşü keçirim?",
    (Intent.MOVE_EVENT, "to_time"): "Hansı saata keçirim?",
}


def _fmt_hm(minutes: int) -> str:
    return f"{(minutes // 60) % 24:02d}:{minutes % 60:02d}"


def _fmt_date(d: date, today: date) -> str:
    if d == today:
        return "bu gün"
    if d == today + timedelta(days=1):
        return "sabah"
    return f"{d.day} {MONTHS_AZ[d.month - 1]}" + (f" {d.year}" if d.year != today.year else "")


def _fmt_minutes(m: int) -> str:
    h, mm = divmod(int(m), 60)
    if h and mm:
        return f"{h} saat {mm} dəqiqə"
    return f"{h} saat" if h else f"{mm} dəqiqə"


def _question(draft: Draft, name: str) -> Tuple[str, List[Any]]:
    f = draft.fields.get(name)
    if f and f.state == State.UNCERTAIN and f.options:
        if name in ("time", "from_time", "to_time", "deadline_time"):
            opts = [_fmt_hm(o) for o in f.options]
            return f"{opts[0]}, yoxsa {opts[1]}?", opts
        if name in ("date", "deadline_date"):
            return "Bu gün, yoxsa gələn həftə?", f.options
        return "Hansını nəzərdə tutursunuz?", f.options
    if f and f.state == State.REJECTED:
        return "Bu tarix/vaxt mövcud deyil. Yenidən yazın.", []
    return QUESTIONS.get((draft.intent, name), "Bir az daha dəqiq yazın."), []


class CommandService:
    def __init__(self, conn, device_id: str, tz_name: str = DEFAULT_TZ, now: Optional[datetime] = None):
        self.conn = conn
        self.device_id = device_id
        self.tz = ZoneInfo(tz_name or DEFAULT_TZ)
        self.now = (now or datetime.now(self.tz)).astimezone(self.tz)
        self.now_ms = int(self.now.timestamp() * 1000)

    # ---- entry point -----------------------------------------------------------------------
    def handle(self, text: str, channel: str = "text", session_id: Optional[str] = None,
               items: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        text = (text or "").strip()
        if not text:
            return self._reply("rejected", "Boş mesaj.", intent="unknown")
        session = self._load_session(session_id) if session_id else None
        if items is not None:
            # The user's edited list for a pending "Belə başa düşdüm" confirmation.
            if not session or json.loads(session["state_json"]).get("stage") != "batch":
                return self._reply("rejected", "Təsdiq gözləyən siyahı artıq yoxdur; heç nə dəyişmədi. Yenidən yaz.", intent="create_batch")
            return self._batch_answer(session, text, channel, items)
        corrected, applied = vocabulary.apply(self.conn, text)
        if session_id and session is None:
            res = self._handle_new(corrected, channel)
            res["note"] = "Əvvəlki sual artıq aktiv deyil; mesaj yeni əmr kimi işləndi."
            return self._with_vocab(res, applied)
        if session:
            return self._with_vocab(self._handle_answer(session, corrected, channel), applied)
        return self._with_vocab(self._handle_new(corrected, channel), applied)

    def _with_vocab(self, res, applied):
        if applied:
            res["corrections"] = applied
        return res

    # ---- new command -------------------------------------------------------------------------
    def _handle_new(self, text: str, channel: str, _depth: int = 0) -> Dict[str, Any]:
        smart = self._smart(text, channel, _depth)
        if smart is not None:
            return smart
        items = batch.understand(text, self.now)
        if items:
            return self._batch_propose(items, text, channel)
        draft = interpret(text, self.now)
        if draft.intent == Intent.CANCEL:
            return self._reply("answered", "Ləğv ediləsi gözləyən əmr yoxdur.", intent="cancel")
        if draft.intent == Intent.CONFIRM:
            return self._reply("answered", "Təsdiqlənəcək gözləyən əmr yoxdur.", intent="confirm")
        if draft.intent == Intent.UNKNOWN and _has_when(text, self.now):
            # A time or date with no recognisable kind: ask what it is instead of inventing an event.
            state = {"draft": _draft_state(draft), "channel": channel, "original": text, "stage": "kind"}
            sid = self._save_session(None, state)
            return self._reply("needs_clarification", "Bu nədir: görüş, tapşırıq, yoxsa xatırladıcı?", intent="unknown",
                               question="Bu nədir?", options=list(KIND_CHOICES), session_id=sid, draft=draft)
        if draft.intent == Intent.UNKNOWN:
            return self._reply("rejected", "Başa düşmədim. Məsələn: \"Sabah saat 10-da görüş\", \"Saat 10-da boşam?\", "
                                           "\"Fizika imtahanı nə vaxtdır?\". Mənə öyrədə də bilərsən: \"öyrən: <sənin sözün> = <mənası>\".",
                               intent="unknown", draft=draft, teachable=True)
        return self._advance({"draft": _draft_state(draft), "channel": channel, "original": text, "stage": "collect"}, None)

    def _smart(self, text: str, channel: str, depth: int) -> Optional[Dict[str, Any]]:
        """Taught phrases and natural questions (smart schedule) before the creation pipeline."""
        from app.intelligence.smart import teach
        from app.intelligence.smart.qa import SmartQA
        taught = teach.parse_teach_command(text)
        if taught:
            phrase, meaning = taught
            kind = "answer"
            if fold(meaning).startswith("cavab:"):
                meaning = meaning.split(":", 1)[1].strip()
            elif interpret(meaning, self.now).intent != Intent.UNKNOWN or self._smart_understands(meaning):
                kind = "alias"
            row = teach.teach(self.conn, phrase, meaning, kind)
            how = f"\"{meaning}\" kimi başa düşəcəyəm" if kind == "alias" else f"\"{meaning}\" deyə cavab verəcəyəm"
            return self._reply("executed", f"Öyrəndim: \"{phrase}\" deyəndə {how}.", intent="teach", data={"phrase": row})
        if depth == 0:
            hit = teach.lookup(self.conn, text)
            if hit and hit["kind"] == "answer":
                return self._reply("answered", hit["target"], intent="taught_answer", data={"phrase_id": hit["id"]})
            if hit and hit["kind"] == "alias":
                res = self._handle_new(hit["target"], channel, depth + 1)
                res["note"] = f"Öyrətdiyin ifadə: \"{hit['phrase']}\" → \"{hit['target']}\""
                return res
        return SmartQA(self.conn, self.device_id, self.tz, self.now).answer(text)

    def _smart_understands(self, text: str) -> bool:
        """Whether the smart rules recognise `text`, without keeping anything they would write."""
        from app.intelligence.smart.qa import SmartQA
        self.conn.execute("SAVEPOINT teach_probe;")
        try:
            return SmartQA(self.conn, self.device_id, self.tz, self.now).answer(text) is not None
        finally:
            self.conn.execute("ROLLBACK TO teach_probe;")
            self.conn.execute("RELEASE teach_probe;")

    # ---- reply to a pending question ---------------------------------------------------------
    def _handle_answer(self, session: dict, text: str, channel: str) -> Dict[str, Any]:
        state = json.loads(session["state_json"])
        if state.get("stage") == "batch":
            return self._batch_answer(session, text, channel, None)
        draft = _draft_from_state(state["draft"])
        intent, _, _ = classify(fold(text), False, False, False, False)
        if intent == Intent.CANCEL:
            self._close(session["id"], "cancelled")
            return self._reply("cancelled", "Ləğv edildi. Heç nə dəyişmədi.", intent=draft.intent.value)
        if state.get("stage") == "kind":
            choice = _kind_choice(text)
            if choice is None:
                if looks_like_new_command(text, self.now):
                    self._close(session["id"], "superseded")
                    return self._handle_new(text, channel)
                return self._reply("needs_clarification", "Görüş, tapşırıq, yoxsa xatırladıcı?", intent="unknown",
                                   question="Bu nədir?", options=list(KIND_CHOICES), session_id=session["id"])
            new = interpret(state["original"], self.now, force_intent=choice)
            state.update({"draft": _draft_state(new), "stage": "collect"})
            return self._advance(state, session["id"])
        if state.get("stage") == "confirm":
            if intent == Intent.CONFIRM:
                state["stage"] = "confirmed"
                return self._advance(state, session["id"])
            if looks_like_new_command(text, self.now):
                self._close(session["id"], "superseded")
                res = self._handle_new(text, channel)
                res["note"] = "Əvvəlki təsdiq gözləyən əmr ləğv edildi."
                return res
            self._close(session["id"], "cancelled")
            return self._reply("cancelled", "Təsdiq edilmədi; heç nə dəyişmədi.", intent=draft.intent.value)
        asked = state.get("asked")
        if asked in FREE_TEXT_FIELDS and looks_like_new_command(text, self.now):
            # "Remind me of this" … "I must finish the report by Friday": a new command, not the reminder text.
            self._close(session["id"], "superseded")
            res = self._handle_new(text, channel)
            res["note"] = "Əvvəlki sual yarımçıq qaldı və ləğv edildi."
            return res
        if asked and fill_from_answer(draft, asked, text, self.now):
            # The user's own reply corrected a title: remember the spelling only when it was a correction of
            # words we had parsed (not a first answer).
            state["draft"] = _draft_state(draft)
            return self._advance(state, session["id"])
        if looks_like_new_command(text, self.now):
            self._close(session["id"], "superseded")
            res = self._handle_new(text, channel)
            res["note"] = "Əvvəlki sual yarımçıq qaldı və ləğv edildi."
            return res
        q, options = _question(draft, asked) if asked else ("Bir az daha dəqiq yazın.", [])
        self._save_session(session["id"], state)
        return self._reply("needs_clarification", "Cavabı başa düşmədim. " + q, intent=draft.intent.value,
                           question=q, options=options, session_id=session["id"], draft=draft)

    # ---- several things in one message, confirmed before saving ----------------------------
    def _batch_propose(self, items: List[Dict[str, Any]], text: str, channel: str) -> Dict[str, Any]:
        today = self.now.date()
        items = batch.weigh(items, today, _category, self._estimate)
        warnings = []
        for it in items:
            try:
                entity, row = batch.row_of(it, self._ms, self.device_id, self.now_ms)
            except ValueError as e:
                it["problem"] = str(e)
                warnings.append(str(e).capitalize() + ".")
                continue
            dups = find_duplicates(self.conn, entity, row)
            if dups:
                it["duplicate_of"] = dups[0]["id"]
                warnings.append(f"\"{it['title']}\" artıq var.")
        state = {"stage": "batch", "items": items, "channel": channel, "original": text}
        sid = self._save_session(None, state)
        lines = "\n".join(f"{n}. {batch.describe(it, today)}" for n, it in enumerate(items, 1))
        msg = "Belə başa düşdüm:\n" + lines
        if warnings:
            msg += "\n" + " ".join(warnings)
        msg += "\nDüzdür? Bəli desən əlavə edirəm; dəyişmək istəsən siyahıda düzəlt."
        return self._reply("needs_confirmation", msg, intent="create_batch", session_id=sid, items=items, question="Düzdür?")

    def _batch_answer(self, session: dict, text: str, channel: str, edited) -> Dict[str, Any]:
        state = json.loads(session["state_json"])
        sid = session["id"]
        today = self.now.date()
        if edited is None:
            intent, _, _ = classify(fold(text), False, False, False, False)
            if intent == Intent.CANCEL:
                self._close(sid, "cancelled")
                return self._reply("cancelled", "Ləğv edildi. Heç nə əlavə olunmadı.", intent="create_batch")
            if intent != Intent.CONFIRM:
                if looks_like_new_command(text, self.now):
                    self._close(sid, "superseded")
                    res = self._handle_new(text, channel)
                    res["note"] = "Əvvəlki təsdiq gözləyən siyahı ləğv edildi."
                    return res
                return self._reply("needs_confirmation", "Bəli desən əlavə edirəm, ləğv et desən heç nə dəyişmir.",
                                   intent="create_batch", session_id=sid, items=state["items"], question="Düzdür?")
            edited = state["items"]
        try:
            items = batch.clean(edited, today)
            rows = [batch.row_of(it, self._ms, self.device_id, self.now_ms) for it in items]
        except ValueError as e:
            return self._reply("needs_confirmation", f"Belə saxlaya bilmirəm: {e}. Düzəlt və yenidən göndər.",
                               intent="create_batch", session_id=sid, items=state["items"], question="Düzdür?")
        state["items"] = items
        source_id = self._record_source(state, "tasks")
        created: Dict[str, List[str]] = {}
        out = []
        for it, (entity, row) in zip(items, rows):
            if "source_ref" in ENTITIES[entity].fields:
                row["source_ref"] = source_id
            saved = server_write(self.conn, entity, row, self.device_id)
            created.setdefault(entity, []).append(saved["id"])
            out.append({**it, "id": saved["id"]})
        self.conn.execute("UPDATE sources SET status='imported', imported_json=?, updated_at=? WHERE id=?;",
                          (json.dumps(created), now_ms(), source_id))
        names = {"tasks": "tapşırıq", "events": "görüş", "reminders": "xatırladıcı"}
        what = ", ".join(f"{len(v)} {names[k]}" for k, v in created.items())
        first = out[0]
        return self._finish(sid, self._reply(
            "executed", f"Əlavə etdim: {what}. Günün planını buna görə yeniləyirəm.", intent="create_batch",
            entity=first["entity"], id=first["id"], items=out, saved="server",
            client_action={"type": "replan", "change": None}))

    def _estimate(self, title: str, category: str) -> Optional[int]:
        """Typical minutes for this subject from the user's own finished sessions (2+), else None."""
        from app.intelligence.smart import learning
        from app.intelligence.smart.subjects import subject_key
        subj = subject_key(title)
        if not subj:
            return None
        mins = sorted(h["actual_minutes"] for h in learning.history(self.conn) if h["subject"] == subj)[-20:]
        if len(mins) < 2:
            return None
        return max(10, int(round(mins[(len(mins) - 1) // 2] / 5.0)) * 5)

    # ---- state machine ---------------------------------------------------------------------
    def _advance(self, state: dict, session_id: Optional[str]) -> Dict[str, Any]:
        draft = _draft_from_state(state["draft"])
        if draft.intent in (Intent.COMPLETE_TASK, Intent.DELETE, Intent.POSTPONE):
            return self._resolve_target(state, draft, session_id)
        pending = draft.unresolved()
        if pending:
            name = pending[0]
            q, options = _question(draft, name)
            state["asked"] = name
            state["stage"] = "collect"
            sid = self._save_session(session_id, state)
            return self._reply("needs_clarification", q, intent=draft.intent.value, question=q, options=options,
                               session_id=sid, draft=draft, missing=pending)
        try:
            return self._execute(state, draft, session_id)
        except ValueError as e:
            if session_id:
                self._close(session_id, "done")
            return self._reply("rejected", f"Yadda saxlanılmadı: {e}", intent=draft.intent.value, draft=draft)

    # ---- execution ---------------------------------------------------------------------------
    def _execute(self, state: dict, draft: Draft, session_id: Optional[str]) -> Dict[str, Any]:
        i = draft.intent
        if i == Intent.QUERY_FREE_TIME:
            return self._finish(session_id, self._answer_free_time(draft))
        if i == Intent.QUERY_PLAN:
            return self._finish(session_id, self._answer_plan(draft))
        if i == Intent.REPLAN:
            change = {"type": "move_unfinished", "to": "tomorrow"} if re.search(r"sabah|bitirmediy|qalan", fold(draft.text)) else None
            return self._finish(session_id, self._reply(
                "client_action", "Planı telefonda yeniləyirəm: əvvəlcə dəyişiklikləri göstərəcəyəm, təsdiq etsəniz yadda saxlanılacaq.",
                intent=i.value, client_action={"type": "replan", "change": change}))
        if i == Intent.SEARCH:
            return self._finish(session_id, self._search(draft))
        if i == Intent.MOVE_EVENT:
            return self._move_event(state, draft, session_id)
        if i == Intent.IMPORT_SOURCE:
            return self._finish(session_id, self._reply("client_action", "Mənbə əlavə etmək üçün Sources bölməsini açıram.",
                                                        intent=i.value, client_action={"type": "open", "target": "sources"}))

        entity, row, preview = self._build(draft)
        if entity is None:
            return self._finish(session_id, self._reply("rejected", "Bu əmri hələ yerinə yetirə bilmirəm.", intent=i.value))
        if state.get("stage") != "confirmed":
            dups = find_duplicates(self.conn, entity, row)
            conflicts = self._conflicts(entity, row)
            reasons = []
            if dups:
                reasons.append("Bu artıq var: " + _row_title(entity, dups[0]["row"]) + ".")
            if conflicts:
                reasons.append("Bu vaxtda artıq var: " + ", ".join(c.title or c.kind for c in conflicts[:3]) + ".")
            if reasons:
                state["stage"] = "confirm"
                sid = self._save_session(session_id, state)
                return self._reply("needs_confirmation", " ".join(reasons) + " Yenə də əlavə edim?", intent=i.value,
                                   session_id=sid, preview=preview, draft=draft,
                                   duplicates=[{"id": d["id"], "reason": d["reason"]} for d in dups],
                                   conflicts=[c.to_dict() for c in conflicts])
        source_id = self._record_source(state, entity)
        if "source_ref" in ENTITIES[entity].fields:
            row["source_ref"] = source_id
        saved = server_write(self.conn, entity, row, self.device_id)
        self.conn.execute("UPDATE sources SET status='imported', imported_json=?, updated_at=? WHERE id=?;",
                          (json.dumps({entity: [saved["id"]]}), now_ms(), source_id))
        self._learn_from(state, draft)
        msg = {
            "tasks": "Tapşırıq əlavə edildi.",
            "events": "Təkrarlanan cədvələ əlavə edildi." if draft.intent == Intent.CREATE_SCHEDULE else "Görüş yaradıldı.",
            "reminders": "Xatırladıcı quruldu.",
            "birthdays": "Ad günü ayrıca Ad günləri bölməsinə əlavə edildi.",
            "holidays": "Bayramlar bölməsinə əlavə edildi.",
            "memories": "Qeyd edildi.",
        }[entity]
        if entity == "events" and preview.get("when"):
            msg = f"{preview['when']} üçün {preview['title'].lower() if preview['title'] else 'görüş'} yaradıldı." if draft.intent == Intent.CREATE_EVENT else msg
        return self._finish(session_id, self._reply("executed", msg, intent=i.value, entity=entity, id=saved["id"],
                                                    preview=preview, saved="server", draft=draft))

    def _build(self, d: Draft):
        f = d.fields
        today = self.now.date()
        if d.intent == Intent.CREATE_TASK:
            deadline = None
            if "deadline_date" in f and f["deadline_date"].state.usable:
                dd = date.fromisoformat(f["deadline_date"].value)
                t = f.get("deadline_time")
                mins = t.value if t and t.state.usable else 23 * 60 + 59
                deadline = self._ms(dd, mins)
            est = f["estimate"].value if "estimate" in f and f["estimate"].state.usable else None
            row = {"title": f["title"].value, "priority": f["priority"].value, "deadline": deadline, "estimated_minutes": est,
                   "status": "todo", "source": "assistant",
                   "estimate_source": "explicit" if est else None,
                   "earliest_start": self._ms(date.fromisoformat(f["earliest_start"].value), 0) if "earliest_start" in f else None,
                   "parse_confidence": 0.9 if all(x.state == State.CONFIRMED for x in f.values()) else 0.75,
                   "category": _category(d.text)}
            preview = {"title": row["title"], "category": "Tapşırıq", "status": "gözləyir",
                       "date": _fmt_date(dd, today) if deadline else None,
                       "time": _fmt_hm(f["deadline_time"].value) if deadline and "deadline_time" in f and f["deadline_time"].state.usable else None,
                       "duration": _fmt_minutes(est) if est else None, "deadline": deadline, "priority": row["priority"]}
            return "tasks", row, preview
        if d.intent in (Intent.CREATE_EVENT, Intent.CREATE_SCHEDULE):
            mins = f["time"].value
            dur = f["duration"].value if "duration" in f and f["duration"].state.usable else None
            if d.intent == Intent.CREATE_SCHEDULE:
                wd = f["weekday"].value
                day = today if wd == 0 else today + timedelta(days=(wd - today.isoweekday()) % 7)
                if self._ms(day, mins) <= self.now_ms and wd:
                    day += timedelta(days=7)
                rec = {"type": "daily"} if wd == 0 else {"type": "weekly"}
            else:
                day = date.fromisoformat(f["date"].value)
                rec = None
            start = self._ms(day, mins)
            row = {"title": f["title"].value, "start_at": start, "end_at": start + dur * 60_000 if dur else None, "all_day": 0,
                   "recurrence": rec, "source": "assistant", "confirmed": 1, "time_behavior": "BUSY"}
            when = f"{_fmt_date(day, today).capitalize()} saat {_fmt_hm(mins)}" if not rec else \
                f"Hər {WEEKDAYS_AZ[f['weekday'].value] if f['weekday'].value else 'gün'} saat {_fmt_hm(mins)}"
            preview = {"title": row["title"], "category": "Cədvəl" if rec else "Görüş", "status": "təsdiqlənib",
                       "date": _fmt_date(day, today) if not rec else WEEKDAYS_AZ[f["weekday"].value] or "hər gün",
                       "time": _fmt_hm(mins), "duration": _fmt_minutes(dur) if dur else "bilinmir (1 saat sayılır)",
                       "when": when, "start": start, "recurrence": rec}
            return "events", row, preview
        if d.intent == Intent.CREATE_REMINDER:
            day = date.fromisoformat(f["date"].value)
            due = self._ms(day, f["time"].value)
            if due <= self.now_ms:
                raise ValueError("bu vaxt artıq keçib")
            rep = f["repeat"].value if "repeat" in f else None
            rep = rep if rep and rep.get("type") in ("daily", "weekly") else None
            row = {"text": f["text"].value, "due": due, "done": 0, "kind": "custom", "repeat": rep,
                   "notify_devices": [self.device_id], "source": "assistant", "enabled": 1}
            preview = {"title": row["text"], "category": "Xatırladıcı", "date": _fmt_date(day, today), "time": _fmt_hm(f["time"].value),
                       "status": "aktiv", "notify": "bu cihaz", "due": due}
            return "reminders", row, preview
        if d.intent == Intent.CREATE_BIRTHDAY:
            month, day = f["month_day"].value
            row = {"person": f["person"].value, "month": month, "day": day, "relationship": (f.get("relationship").value if f.get("relationship") else ""),
                   "notify_devices": [self.device_id], "remind_days_before": [0], "remind_time": "09:00", "source": "assistant"}
            preview = {"title": row["person"], "category": "Ad günü", "date": f"{day} {MONTHS_AZ[month - 1]}", "status": "hər il",
                       "notify": "bu cihaz, saat 09:00"}
            return "birthdays", row, preview
        if d.intent == Intent.CREATE_HOLIDAY:
            row = {"title": f["title"].value, "start_date": f["date"].value,
                   "end_date": f["end_date"].value if "end_date" in f else None,
                   "kind": f["kind"].value if "kind" in f else "personal", "time_behavior": "ALL_DAY_INFO", "source": "assistant"}
            preview = {"title": row["title"], "category": "Bayram", "date": _fmt_date(date.fromisoformat(row["start_date"]), today),
                       "status": "məlumat (vaxtı bloklamır)"}
            return "holidays", row, preview
        if d.intent == Intent.ADD_NOTE:
            row = {"fact_text": f["text"].value, "category": "note", "source": "assistant", "confidence": 1.0}
            return "memories", row, {"title": row["fact_text"], "category": "Qeyd"}
        return None, None, None

    def _conflicts(self, entity: str, row: dict):
        # A weekly lesson or event is checked on its first day too: two things are never at the same time.
        if entity != "events":
            return []
        start = int(row["start_at"])
        end = int(row.get("end_at") or start + 3600_000)
        day = datetime.fromtimestamp(start / 1000, self.tz).date()
        av = day_availability(day, self._data(day), self._settings())
        return [b for b in av.busy + av.work if b.start < end and start < b.end]

    # ---- targets (complete, delete, postpone) ------------------------------------------------
    def _resolve_target(self, state: dict, d: Draft, session_id: Optional[str]) -> Dict[str, Any]:
        tf = d.fields.get("target") or Field()
        if d.intent == Intent.POSTPONE and tf.value == "*today_unfinished*":
            return self._finish(session_id, self._reply(
                "client_action", "Bu günün bitməmiş işlərini sabaha keçirmək üçün planı yeniləyirəm; dəyişiklikləri təsdiq etməyiniz lazımdır.",
                intent=d.intent.value, client_action={"type": "replan", "change": {"type": "move_unfinished", "to": "tomorrow"}}))
        tasks = [dict(r) for r in self.conn.execute("SELECT * FROM tasks WHERE deleted = 0 AND status NOT IN ('done','cancelled') ORDER BY updated_at DESC;")]
        if not tf.state.usable:
            if not tasks:
                return self._finish(session_id, self._reply("answered", "Açıq tapşırıq yoxdur.", intent=d.intent.value))
            opts = [t["title"] for t in tasks[:5]]
            d.fields["target"] = Field(None, State.UNCERTAIN, "", "which task", opts)
            state["draft"], state["asked"], state["stage"] = _draft_state(d), "target", "collect"
            sid = self._save_session(session_id, state)
            listing = "; ".join(f"{n}. {t}" for n, t in enumerate(opts, 1))
            return self._reply("needs_clarification", f"Hansı tapşırıq? {listing}", intent=d.intent.value, question="Hansı tapşırıq?",
                               options=opts, session_id=sid, draft=d)
        target = str(tf.value)
        scored = sorted(((max(similar(t["title"], target), 0.95 if fold(target) in fold(t["title"]) or fold(t["title"]) in fold(target) else 0), t) for t in tasks),
                        key=lambda x: x[0], reverse=True)
        matches = [t for s, t in scored if s >= 0.6]
        if not matches:
            return self._finish(session_id, self._reply("answered", f"\"{target}\" adlı açıq tapşırıq tapmadım.", intent=d.intent.value))
        if len(matches) > 1 and scored[0][0] - scored[1][0] < 0.15:
            opts = [t["title"] for t in matches[:5]]
            d.fields["target"] = Field(None, State.UNCERTAIN, target, "several match", opts)
            state["draft"], state["asked"], state["stage"] = _draft_state(d), "target", "collect"
            sid = self._save_session(session_id, state)
            return self._reply("needs_clarification", "Bir neçə uyğun tapşırıq var: " + "; ".join(f"{n}. {t}" for n, t in enumerate(opts, 1)),
                               intent=d.intent.value, question="Hansı?", options=opts, session_id=sid, draft=d)
        task = matches[0]
        if d.intent == Intent.COMPLETE_TASK:
            server_write(self.conn, "tasks", {"id": task["id"], "status": "done", "completed_at": now_ms()}, self.device_id, partial=True)
            return self._finish(session_id, self._reply("executed", f"\"{task['title']}\" tamamlandı kimi qeyd edildi.", intent=d.intent.value,
                                                        entity="tasks", id=task["id"], saved="server",
                                                        client_action={"type": "plan_upkeep", "task_id": task["id"]}))
        if d.intent == Intent.DELETE:
            if state.get("stage") != "confirmed":
                state["stage"] = "confirm"
                state["target_id"] = task["id"]
                sid = self._save_session(session_id, state)
                return self._reply("needs_confirmation", f"\"{task['title']}\" silinsin? (bəli / ləğv et)", intent=d.intent.value,
                                   session_id=sid, preview={"title": task["title"], "category": "Tapşırıq"})
            server_write(self.conn, "tasks", {"id": state.get("target_id") or task["id"], "deleted": 1}, self.device_id, partial=True)
            return self._finish(session_id, self._reply("executed", f"\"{task['title']}\" silindi.", intent=d.intent.value, entity="tasks",
                                                        id=task["id"], saved="server"))
        # POSTPONE one task: it may not start before the new day; the deadline is not changed.
        to = date.fromisoformat(d.fields["to_date"].value)
        server_write(self.conn, "tasks", {"id": task["id"], "earliest_start": self._ms(to, 0)}, self.device_id, partial=True)
        return self._finish(session_id, self._reply(
            "executed", f"\"{task['title']}\" {_fmt_date(to, self.now.date())} gününə keçirildi; son tarix dəyişmədi. Planı yeniləyirəm.",
            intent=d.intent.value, entity="tasks", id=task["id"], saved="server",
            client_action={"type": "replan", "change": {"type": "deadline", "task_id": task["id"], "deadline": task.get("deadline")}}))

    def _move_event(self, state: dict, d: Draft, session_id: Optional[str]) -> Dict[str, Any]:
        day = date.fromisoformat(d.fields["date"].value)
        frm, to = d.fields["from_time"].value, d.fields["to_time"].value
        start = self._ms(day, frm)
        data = self._data(day)
        found = []
        from app.intelligence.planning.availability import expand_event
        for ev in data["events"]:
            for s, e in expand_event(ev, start - 60_000, start + 60_000, self.tz):
                if s == start:
                    found.append((ev, s, e))
        if not found:
            return self._finish(session_id, self._reply("answered", f"{_fmt_date(day, self.now.date()).capitalize()} saat {_fmt_hm(frm)}-da görüş tapmadım.", intent=d.intent.value))
        if len(found) > 1:
            return self._finish(session_id, self._reply("answered", "Bu vaxtda bir neçə qeyd var; Workspace-də açıb seçin.", intent=d.intent.value))
        ev, s, e = found[0]
        new_start = self._ms(day, to)
        new_end = new_start + (e - s)
        av = day_availability(day, data, self._settings())
        clash = [b for b in av.busy + av.work if b.ref != ev["id"] and b.start < new_end and new_start < b.end]
        if clash and state.get("stage") != "confirmed":
            state["stage"] = "confirm"
            sid = self._save_session(session_id, state)
            return self._reply("needs_confirmation", f"Saat {_fmt_hm(to)}-da artıq {clash[0].title or 'məşğul vaxt'} var. Yenə də keçirim?",
                               intent=d.intent.value, session_id=sid, conflicts=[c.to_dict() for c in clash])
        if ev.get("recurrence"):
            exc = json.loads(ev["exceptions"]) if ev.get("exceptions") else {}
            exc.setdefault("moved", []).append({"from": s, "start": new_start, "end": new_end})
            server_write(self.conn, "events", {"id": ev["id"], "exceptions": exc}, self.device_id, partial=True)
            msg = f"Yalnız bu dəfəlik {_fmt_hm(to)}-a keçirildi; təkrarlanan cədvəl dəyişmədi."
        else:
            server_write(self.conn, "events", {"id": ev["id"], "start_at": new_start, "end_at": new_end if ev.get("end_at") else None}, self.device_id, partial=True)
            msg = f"\"{ev['title']}\" saat {_fmt_hm(to)}-a keçirildi."
        return self._finish(session_id, self._reply("executed", msg + " Toqquşan iş sessiyaları yenidən planlanacaq.", intent=d.intent.value,
                                                    entity="events", id=ev["id"], saved="server",
                                                    client_action={"type": "replan", "change": {"type": "unavailable", "start": new_start, "end": new_end, "label": ev["title"]}}))

    # ---- queries -----------------------------------------------------------------------------
    def _answer_free_time(self, d: Draft) -> Dict[str, Any]:
        a, b = (date.fromisoformat(x) for x in d.fields["range"].value)
        days, total = [], 0
        cur = a
        while cur <= b and len(days) < 31:
            av = day_availability(cur, self._data(cur), self._settings())
            if cur == self.now.date():  # only what is still ahead today
                nowms = int(self.now.timestamp() * 1000)
                free = [(max(f.start, nowms), f.end) for f in av.free if f.end > nowms]
                mins = sum((e - s) // 60_000 for s, e in free)
            else:
                mins = av.free_minutes
            total += mins
            days.append({"date": cur.isoformat(), "free_minutes": mins, "info": av.info,
                         "free": [f.to_dict() for f in av.free]})
            cur += timedelta(days=1)
        when = "Bu gün" if a == b == self.now.date() else ("Sabah" if a == b == self.now.date() + timedelta(days=1) else
                                                         (f"{_fmt_date(a, self.now.date()).capitalize()}" if a == b else "Bu müddətdə"))
        msg = f"{when} {_fmt_minutes(total)} boş vaxtın var." if total else f"{when} boş vaxtın qalmayıb."
        info = [i["title"] for dd in days for i in dd["info"]]
        if info:
            msg += " (" + ", ".join(info[:3]) + " vaxtını bloklamır.)"
        return self._reply("answered", msg, intent=d.intent.value, data={"days": days, "free_minutes": total})

    def _answer_plan(self, d: Draft) -> Dict[str, Any]:
        a, b = (date.fromisoformat(x) for x in d.fields["range"].value)
        lines, days = [], []
        cur = a
        tasks = {r["id"]: dict(r) for r in self.conn.execute("SELECT id, title FROM tasks;")}
        while cur <= b and len(days) < 14:
            av = day_availability(cur, self._data(cur), self._settings())
            items = [{"start": i.start, "end": i.end, "title": i.title, "kind": i.kind} for i in av.busy]
            for w in av.work:
                blk = get_row(self.conn, "plan_blocks", w.ref) or {}
                items.append({"start": w.start, "end": w.end, "title": tasks.get(blk.get("task_id"), {}).get("title", "İş"), "kind": "work"})
            items.sort(key=lambda x: x["start"])
            days.append({"date": cur.isoformat(), "items": items, "info": av.info, "free_minutes": av.free_minutes})
            for it in items[:6]:
                s = datetime.fromtimestamp(it["start"] / 1000, self.tz)
                lines.append(f"{s:%H:%M} {it['title']}")
            cur += timedelta(days=1)
        label = "Sabah" if a == self.now.date() + timedelta(days=1) else ("Bu gün" if a == self.now.date() else _fmt_date(a, self.now.date()).capitalize())
        msg = f"{label}: " + ("; ".join(lines) if lines else "plan boşdur.")
        return self._reply("answered", msg, intent=d.intent.value, data={"days": days},
                           client_action={"type": "open", "target": "today" if a == b else "planning", "date": a.isoformat()})

    def _search(self, d: Draft) -> Dict[str, Any]:
        q = fold(str((d.fields.get("target") or Field()).value or ""))
        if not q:
            return self._reply("answered", "Nəyi axtarım?", intent=d.intent.value)
        hits = []
        for entity, col in (("tasks", "title"), ("events", "title"), ("reminders", "text"), ("birthdays", "person"), ("holidays", "title")):
            for r in self.conn.execute(f"SELECT id, {col} AS t FROM {entity} WHERE deleted = 0;"):
                if q in fold(r["t"] or "") or similar(r["t"] or "", q) > 0.7:
                    hits.append({"entity": entity, "id": r["id"], "title": r["t"]})
        msg = f"{len(hits)} nəticə: " + "; ".join(h["title"] for h in hits[:5]) if hits else "Heç nə tapılmadı."
        return self._reply("answered", msg, intent=d.intent.value, data={"results": hits[:50]})

    # ---- helpers -----------------------------------------------------------------------------
    def _ms(self, d: date, minutes: int) -> int:
        return int(datetime.combine(d, time(minutes // 60 % 24, minutes % 60), self.tz).timestamp() * 1000)

    def _data(self, day: date) -> Dict[str, list]:
        lo = self._ms(day, 0) - 86_400_000
        hi = self._ms(day, 0) + 2 * 86_400_000
        q = self.conn.execute
        return {
            "events": [dict(r) for r in q("SELECT * FROM events WHERE deleted = 0 AND (recurrence IS NOT NULL OR (start_at < ? AND COALESCE(end_at, start_at + 3600000) > ?) OR all_day = 1);", (hi, lo))],
            "plan_blocks": [dict(r) for r in q("SELECT * FROM plan_blocks WHERE deleted = 0 AND start_at < ? AND end_at > ?;", (hi, lo))],
            "birthdays": [dict(r) for r in q("SELECT * FROM birthdays WHERE deleted = 0;")],
            "holidays": [dict(r) for r in q("SELECT * FROM holidays WHERE deleted = 0;")],
        }

    def _settings(self) -> dict:
        return load_settings(self.conn)

    def _record_source(self, state: dict, entity: str) -> str:
        sid = "src_" + uuid.uuid4().hex[:16]
        kind = "voice" if state.get("channel") == "voice" else "text"
        now = now_ms()
        self.conn.execute(
            "INSERT INTO sources (id, kind, channel, status, device_id, title, original_text, extracted_json, created_at, updated_at) VALUES (?, ?, ?, 'received', ?, ?, ?, ?, ?, ?);",
            (sid, kind, "chat" if kind == "text" else "voice", self.device_id, state.get("original", "")[:200], state.get("original", "")[:4000],
             json.dumps(state.get("draft"), ensure_ascii=False)[:20000], now, now))
        return sid

    def _learn_from(self, state: dict, draft: Draft):
        """Clarification answers are confirmed by the user, but they are new information, not corrections:
        nothing is learned here. Corrections are learned when the user edits a parsed field (sources confirm)."""
        return None

    def _load_session(self, sid: str) -> Optional[dict]:
        r = self.conn.execute("SELECT * FROM command_sessions WHERE id = ? AND device_id = ? AND status = 'open';", (sid, self.device_id)).fetchone()
        if not r:
            return None
        if r["expires_at"] < now_ms():
            self._close(sid, "expired")
            return None
        return dict(r)

    def _save_session(self, sid: Optional[str], state: dict) -> str:
        now = now_ms()
        if sid:
            self.conn.execute("UPDATE command_sessions SET state_json = ?, updated_at = ?, expires_at = ? WHERE id = ?;",
                              (json.dumps(state, ensure_ascii=False), now, now + SESSION_TTL_MS, sid))
            return sid
        # One open command per device: a new one replaces an older unanswered question.
        self.conn.execute("UPDATE command_sessions SET status = 'superseded', updated_at = ? WHERE device_id = ? AND status = 'open';", (now, self.device_id))
        sid = "cmd_" + uuid.uuid4().hex[:16]
        self.conn.execute("INSERT INTO command_sessions (id, device_id, state_json, status, created_at, updated_at, expires_at) VALUES (?, ?, ?, 'open', ?, ?, ?);",
                          (sid, self.device_id, json.dumps(state, ensure_ascii=False), now, now, now + SESSION_TTL_MS))
        return sid

    def _close(self, sid: Optional[str], status: str):
        if sid:
            self.conn.execute("UPDATE command_sessions SET status = ?, updated_at = ? WHERE id = ?;", (status, now_ms(), sid))

    def cancel(self, sid: str) -> bool:
        return self.conn.execute("UPDATE command_sessions SET status = 'cancelled', updated_at = ? WHERE id = ? AND device_id = ? AND status = 'open';",
                                 (now_ms(), sid, self.device_id)).rowcount > 0

    def _finish(self, sid: Optional[str], res: Dict[str, Any]) -> Dict[str, Any]:
        self._close(sid, "done")
        res.pop("session_id", None)
        return res

    @staticmethod
    def _reply(status: str, message: str, **kw) -> Dict[str, Any]:
        out: Dict[str, Any] = {"status": status, "message": message}
        draft = kw.pop("draft", None)
        if draft is not None:
            out["interpretation"] = draft.to_dict()
        out.update({k: v for k, v in kw.items() if v is not None})
        return out


KIND_CHOICES = {"Görüş": Intent.CREATE_EVENT, "Tapşırıq": Intent.CREATE_TASK, "Xatırladıcı": Intent.CREATE_REMINDER}
FREE_TEXT_FIELDS = ("title", "text", "person", "target")


def _kind_choice(text: str) -> Optional[Intent]:
    f = fold(text).strip(" .!?")
    names = list(KIND_CHOICES)
    if f.isdigit() and 1 <= int(f) <= len(names):
        return KIND_CHOICES[names[int(f) - 1]]
    for pat, intent in ((r"gorus|tedbir|event|meeting", Intent.CREATE_EVENT), (r"tapsiriq|is\b|task", Intent.CREATE_TASK),
                        (r"xatirlat|reminder", Intent.CREATE_REMINDER)):
        if re.search(pat, f):
            return intent
    return None


def _has_when(text: str, now: datetime) -> bool:
    from app.intelligence.interpret import parse_parts
    p = parse_parts(text, now.date())
    return bool(p.times or p.dates)


def _row_title(entity, row):
    return row.get("title") or row.get("person") or row.get("text") or row.get("id")


def _category(text: str) -> str:
    f = fold(text)
    for cat, pat in (("study", r"ders|imtahan|referat|tapsiriq|kurs|muhazire|layihe|oxu|fizika|riyaziyyat|kimya|biologiya|tarix|edebiyyat|ingilis|cografiya|informatika|kiber|physics|math"), ("work", r"\bis\b|iclas|hesabat|toplanti|musteri"),
                     ("health", r"hekim|idman|derman|mesq"), ("finance", r"odenis|kiraye|vergi|bank"), ("home", r"temizlik|yemek|bazarliq|temir")):
        if re.search(pat, f):
            return cat
    return "general"


def _draft_state(d: Draft) -> dict:
    return {"intent": d.intent.value, "margin": d.margin, "text": d.text, "notes": d.notes,
            "fields": {k: v.to_dict() for k, v in d.fields.items()}}


def _draft_from_state(s: dict) -> Draft:
    d = Draft(Intent(s["intent"]), s.get("margin", 0), s.get("text", ""), notes=s.get("notes", []))
    for k, v in s.get("fields", {}).items():
        d.fields[k] = Field(v.get("value"), State(v.get("state")), v.get("evidence", ""), v.get("note", ""), v.get("options") or [])
    return d


DEFAULT_SETTINGS = {"timezone": DEFAULT_TZ, "waking": {"default": ["08:00", "22:00"]}, "auto_apply": "low_risk"}


def load_settings(conn) -> dict:
    r = conn.execute("SELECT value_json FROM planning_settings WHERE key = 'planning';").fetchone()
    out = json.loads(json.dumps(DEFAULT_SETTINGS))
    if r:
        try:
            out.update(json.loads(r[0]))
        except ValueError:
            pass
    return out
