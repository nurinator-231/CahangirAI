"""Text → structured draft with per-field confidence. Pure: no database, no clock (`now` is passed in).

The same function serves typed text and speech transcripts, so both produce the same draft.
"""
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from app.intelligence.classification.intents import EVENT_WORDS, HOLIDAY_NAMES, LESSON_WORDS, Intent, classify
from app.intelligence.common.confidence import Field, State, missing
from app.intelligence.common.normalization import Normalized, az_capitalize, fold, normalize
from app.intelligence.extraction.titles import birthday_person, clean_title
from app.intelligence.parsing.date_parser import DateHit, find_dates, month_day
from app.intelligence.parsing.duration_parser import DurationHit, find_duration
from app.intelligence.parsing.recurrence_parser import RecurrenceHit, find_recurrence
from app.intelligence.parsing.spans import Spans
from app.intelligence.parsing.time_parser import TimeHit, find_times

# Which entity each creating intent produces.
ENTITY_OF = {
    Intent.CREATE_TASK: "tasks", Intent.CREATE_EVENT: "events", Intent.CREATE_SCHEDULE: "events",
    Intent.CREATE_REMINDER: "reminders", Intent.CREATE_BIRTHDAY: "birthdays", Intent.CREATE_HOLIDAY: "holidays",
    Intent.ADD_NOTE: "memories",
}

# Required fields per intent, in the order they are asked.
REQUIRED = {
    Intent.CREATE_TASK: ["title"],
    Intent.CREATE_EVENT: ["title", "date", "time"],
    Intent.CREATE_SCHEDULE: ["title", "weekday", "time"],
    Intent.CREATE_REMINDER: ["text", "date", "time"],
    Intent.CREATE_BIRTHDAY: ["person", "month_day"],
    Intent.CREATE_HOLIDAY: ["title", "date"],
    Intent.ADD_NOTE: ["text"],
    Intent.MOVE_EVENT: ["from_time", "to_time"],
}

URGENT = re.compile(r"\b(tecili|tecilidir|cox vacib|urgent|asap|derhal)\b")
IMPORTANT = re.compile(r"\b(vacib|muhum|important)\b")


@dataclass
class Draft:
    intent: Intent
    margin: float
    text: str
    fields: Dict[str, Field] = field(default_factory=dict)
    scores: Dict[str, float] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)

    @property
    def entity(self) -> Optional[str]:
        return ENTITY_OF.get(self.intent)

    def unresolved(self) -> List[str]:
        """Required fields that are missing or uncertain, in asking order."""
        out = []
        for name in REQUIRED.get(self.intent, []):
            f = self.fields.get(name)
            if f is None or not f.state.usable:
                out.append(name)
        return out

    def to_dict(self):
        return {"intent": self.intent.value, "margin": self.margin, "text": self.text,
                "fields": {k: v.to_dict() for k, v in self.fields.items()}, "notes": self.notes,
                "unresolved": self.unresolved()}


@dataclass
class Parsed:
    norm: Normalized
    spans: Spans
    recurrence: Optional[RecurrenceHit]
    dates: List[DateHit]
    times: List[TimeHit]
    duration: Optional[DurationHit]


def parse_parts(text: str, today: date) -> Parsed:
    n = normalize(text)
    sp = Spans()
    rec = find_recurrence(n.folded, n.text, sp)
    dates = find_dates(n.folded, n.text, today, sp)
    times = find_times(n.folded, n.text, sp)
    dur = find_duration(n.folded, n.text, sp)
    return Parsed(n, sp, rec, dates, times, dur)


def _date_field(hit: Optional[DateHit]) -> Field:
    if hit is None:
        return missing()
    if hit.state == State.UNCERTAIN:
        return Field(None, State.UNCERTAIN, hit.evidence, "same weekday as today", [d.isoformat() for d in hit.options])
    if hit.state == State.REJECTED or hit.value is None:
        return Field(None, State.REJECTED, hit.evidence, "not a calendar date")
    return Field(hit.value.isoformat(), hit.state, hit.evidence, hit.kind)


def _time_field(hit: Optional[TimeHit]) -> Field:
    if hit is None:
        return missing()
    if hit.state == State.UNCERTAIN:
        return Field(None, State.UNCERTAIN, hit.evidence, hit.note, hit.options)
    if hit.minutes is None:
        return Field(None, State.REJECTED, hit.evidence, hit.note)
    return Field(hit.minutes, hit.state, hit.evidence, hit.note)


def _title(p: Parsed, extra_spans=()) -> str:
    return clean_title(p.norm.text, p.norm.folded, list(p.spans.taken) + list(extra_spans))


def interpret(text: str, now: datetime, force_intent: Optional[Intent] = None) -> Draft:
    """force_intent: the user chose the kind ("Görüş / Tapşırıq / Xatırladıcı") after an unclear command."""
    today = now.date()
    p = parse_parts(text, today)
    f = p.norm.folded
    on_dates = [d for d in p.dates if d.kind in ("on", "until", "range")]
    intent, margin, scores = classify(f, bool(p.times), bool(p.dates), bool(p.recurrence), bool(p.duration))
    if force_intent is not None:
        intent, margin = force_intent, 9
    d = Draft(intent, margin, p.norm.text, scores=scores)
    first_date = on_dates[0] if on_dates else None
    first_time = p.times[0] if p.times else None

    if intent == Intent.CREATE_TASK:
        title = _title(p)
        d.fields["title"] = Field.of(title, State.CONFIRMED, title) if title else missing("no title words")
        if first_date and first_date.kind == "range":
            # "next week I must prepare": may start that week, due at its end.
            d.fields["earliest_start"] = Field.of(first_date.value.isoformat(), State.HIGH, first_date.evidence, "range start")
            d.fields["deadline_date"] = Field.of(first_date.end.isoformat(), State.HIGH, first_date.evidence, "end of that week")
        elif first_date:
            d.fields["deadline_date"] = _date_field(first_date)
        if first_time:
            d.fields["deadline_time"] = _time_field(first_time)
        if p.duration:
            d.fields["estimate"] = Field(p.duration.minutes, p.duration.state, p.duration.evidence,
                                         "approximate" if p.duration.approximate else "stated")
        d.fields["priority"] = Field.of("urgent" if URGENT.search(f) else "high" if IMPORTANT.search(f) else "medium",
                                        State.CONFIRMED if (URGENT.search(f) or IMPORTANT.search(f)) else State.HIGH)
    elif intent in (Intent.CREATE_EVENT, Intent.CREATE_SCHEDULE):
        title = _title(p)
        d.fields["title"] = Field.of(title, State.CONFIRMED, title) if title else missing("no title words")
        if intent == Intent.CREATE_SCHEDULE:
            wd = None
            if p.recurrence and p.recurrence.rule.get("wday"):
                wd = Field.of(p.recurrence.rule["wday"], State.CONFIRMED, p.recurrence.evidence)
            elif p.recurrence and p.recurrence.rule.get("type") == "daily":
                wd = Field.of(0, State.CONFIRMED, p.recurrence.evidence, "daily")
            elif first_date and first_date.value:
                wd = Field.of(first_date.value.isoweekday(), State.HIGH, first_date.evidence, "weekday of the date")
            d.fields["weekday"] = wd or missing()
        else:
            df = _date_field(first_date)
            if df.state == State.MISSING and first_time and first_time.minutes is not None:
                # No day stated: today if that time is still ahead, otherwise ask (today or tomorrow is a guess).
                if first_time.minutes > now.hour * 60 + now.minute:
                    df = Field.of(today.isoformat(), State.HIGH, "", "no day stated; the time is still ahead today")
            d.fields["date"] = df
        d.fields["time"] = _time_field(first_time)
        if first_time and first_time.end_minutes is not None:
            d.fields["duration"] = Field.of(first_time.end_minutes - first_time.minutes, first_time.state, first_time.evidence, "time range")
        elif p.duration:
            d.fields["duration"] = Field(p.duration.minutes, p.duration.state, p.duration.evidence)
        if re.search(LESSON_WORDS, f):
            d.notes.append("lesson")
    elif intent == Intent.CREATE_REMINDER:
        body = _title(p)
        if fold(body) in ("", "bunu", "onu", "bunu mene", "this", "it"):
            d.fields["text"] = missing("what to remind about was not said")
        else:
            d.fields["text"] = Field.of(body, State.CONFIRMED, body)
        df = _date_field(first_date)
        if df.state == State.MISSING and first_time and first_time.minutes is not None and first_time.minutes > now.hour * 60 + now.minute:
            df = Field.of(today.isoformat(), State.HIGH, "", "no day stated; the time is still ahead today")
        d.fields["date"] = df
        d.fields["time"] = _time_field(first_time)
        if p.recurrence:
            d.fields["repeat"] = Field.of(p.recurrence.rule, State.CONFIRMED, p.recurrence.evidence)
    elif intent == Intent.CREATE_BIRTHDAY:
        person = birthday_person(p.norm.text)
        d.fields["person"] = Field.of(person, State.CONFIRMED, person) if person else missing()
        md = month_day(f)
        d.fields["month_day"] = Field.of(list(md), State.CONFIRMED, "") if md and md[0] else missing()
        rel = re.search(r"\b(anam|atam|qardasim|bacim|dostum|nenem|babam|xalam|bibim|dayim|emim|hoyat|heyat yoldasim|oglum|qizim)", f)
        if rel:
            d.fields["relationship"] = Field.of(rel.group(1), State.HIGH, rel.group(1))
    elif intent == Intent.CREATE_HOLIDAY:
        title = _title(p)
        d.fields["title"] = Field.of(title, State.CONFIRMED, title) if title else missing()
        d.fields["date"] = _date_field(first_date)
        if len(on_dates) > 1 and on_dates[1].value:
            d.fields["end_date"] = Field.of(on_dates[1].value.isoformat(), State.HIGH, on_dates[1].evidence)
        if re.search(r"\b(resmi|dovlet|official|public)\b", f) or re.search(HOLIDAY_NAMES, f):
            d.fields["kind"] = Field.of("official", State.CONFIRMED)
    elif intent in (Intent.QUERY_FREE_TIME, Intent.QUERY_PLAN):
        if first_date and first_date.kind == "range":
            d.fields["range"] = Field.of([first_date.value.isoformat(), first_date.end.isoformat()], State.HIGH, first_date.evidence)
        elif first_date and first_date.value:
            d.fields["range"] = Field.of([first_date.value.isoformat(), first_date.value.isoformat()], first_date.state, first_date.evidence)
        else:
            d.fields["range"] = Field.of([today.isoformat(), today.isoformat()], State.HIGH, "", "today (nothing else stated)")
    elif intent in (Intent.COMPLETE_TASK, Intent.DELETE, Intent.POSTPONE, Intent.SEARCH):
        target = _title(p)
        target = re.sub(r"(?i)\b(tamamlad[ıi]m|bitirdim|etdim|tamamlanm[ıi]ş kimi|qeyd et|sil|silin|poz|keçir|tap|axtar|ed[əe] bilm[əe]dim|ed[əe]m[əe]dim)\b", " ", target)
        target = re.sub(r"\s+", " ", target).strip(" ,.")
        generic = fold(target) in ("", "bu", "bunu", "bu tapsirigi", "tapsirigi", "isi", "tapsiriq", "it", "this")
        d.fields["target"] = missing("which item was not said") if generic else Field.of(az_capitalize(target), State.HIGH, target)
        if first_date and first_date.value:
            d.fields["date"] = Field.of(first_date.value.isoformat(), first_date.state, first_date.evidence)
        if intent == Intent.POSTPONE:
            later = [x for x in on_dates if x.value and x.value > today]
            d.fields["to_date"] = Field.of(later[0].value.isoformat(), State.HIGH, later[0].evidence) if later else Field.of((today + timedelta(days=1)).isoformat(), State.HIGH, "", "tomorrow (default)")
            if re.search(r"ede bilmedim|edemedim|catdira bilmedim", f) and generic:
                d.fields["target"] = Field.of("*today_unfinished*", State.HIGH, "", "today's unfinished work")
    elif intent == Intent.MOVE_EVENT:
        m = re.search(r"(\d{1,2})(?::(\d{2}))?-?(?:deki|daki|da|de)\b.*?\b(\d{1,2})(?::(\d{2}))?-?(?:ya|ye|a|e)\s+(?:kecir|saxla|deyis)", f)
        if m:
            fh, fm, th, tm = int(m.group(1)), int(m.group(2) or 0), int(m.group(3)), int(m.group(4) or 0)
            from app.intelligence.parsing.time_parser import _resolve
            a = _resolve(fh, fm, None, fh >= 13)
            b = _resolve(th, tm, None, th >= 13)
            d.fields["from_time"] = Field(a[0], a[1], m.group(0), a[3], a[2])
            d.fields["to_time"] = Field(b[0], b[1], m.group(0), b[3], b[2])
        else:
            d.fields["from_time"] = _time_field(first_time)
            d.fields["to_time"] = _time_field(p.times[1] if len(p.times) > 1 else None)
        d.fields["date"] = Field.of((first_date.value if first_date and first_date.value else today).isoformat(), State.HIGH)
    elif intent == Intent.ADD_NOTE:
        body = _title(p)
        d.fields["text"] = Field.of(body, State.CONFIRMED, body) if body else missing()
    return d


# ---------------------------------------------------------------------------------------------
# Answers to a pending question: fill one field from a short reply ("Layihə görüşü", "axşam", "2").

def fill_from_answer(draft: Draft, field_name: str, answer: str, now: datetime) -> bool:
    """Tries to fill `field_name` from `answer`. Returns True when the field became usable."""
    today = now.date()
    p = parse_parts(answer, today)
    f = p.norm.folded.strip(" .!?")
    cur = draft.fields.get(field_name)
    # A numbered choice among offered options.
    if cur and cur.state == State.UNCERTAIN and cur.options:
        m = re.fullmatch(r"(\d)(?:\.|-ci|-cu|-ci variant)?", f)
        if m and 1 <= int(m.group(1)) <= len(cur.options):
            draft.fields[field_name] = Field.of(cur.options[int(m.group(1)) - 1], State.CONFIRMED, answer, "chosen")
            return True
    if field_name in ("time", "from_time", "to_time", "deadline_time"):
        if cur and cur.state == State.UNCERTAIN and cur.options and re.search(r"seher|sehar|morning|sabah tezden", f):
            draft.fields[field_name] = Field.of(min(cur.options), State.CONFIRMED, answer, "morning chosen")
            return True
        if cur and cur.state == State.UNCERTAIN and cur.options and re.search(r"axsam|gece|evening|night|gunorta", f):
            draft.fields[field_name] = Field.of(max(cur.options), State.CONFIRMED, answer, "evening chosen")
            return True
        if p.times:
            draft.fields[field_name] = _time_field(p.times[0])
            if p.times[0].end_minutes is not None and "duration" not in draft.fields:
                draft.fields["duration"] = Field.of(p.times[0].end_minutes - p.times[0].minutes, State.CONFIRMED, answer)
        else:
            m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?(?:-?(?:da|de|a|e|ya|ye))?", f)
            if m:
                from app.intelligence.parsing.time_parser import _resolve
                v, st, opts, note = _resolve(int(m.group(1)), int(m.group(2) or 0), None, m.group(2) is not None and int(m.group(1)) >= 13)
                draft.fields[field_name] = Field(v, st, answer, note, opts)
        if p.dates and "date" in draft.fields and not draft.fields["date"].state.usable:
            draft.fields["date"] = _date_field(p.dates[0])
        return draft.fields[field_name].state.usable
    if field_name in ("date", "deadline_date"):
        if cur and cur.state == State.UNCERTAIN and cur.options:
            if re.search(r"bu gun|bugun|today", f):
                draft.fields[field_name] = Field.of(cur.options[0], State.CONFIRMED, answer)
                return True
            if re.search(r"gelen|novbeti|next", f):
                draft.fields[field_name] = Field.of(cur.options[-1], State.CONFIRMED, answer)
                return True
        if p.dates:
            draft.fields[field_name] = _date_field(p.dates[0])
            if p.times and "time" in draft.fields and not draft.fields["time"].state.usable:
                draft.fields["time"] = _time_field(p.times[0])
            return draft.fields[field_name].state.usable
        return False
    if field_name == "weekday":
        rec = find_recurrence("her " + f, "her " + answer, Spans())
        if rec and rec.rule.get("wday"):
            draft.fields["weekday"] = Field.of(rec.rule["wday"], State.CONFIRMED, answer)
            return True
        return False
    if field_name == "month_day":
        md = month_day(f)
        if md and md[0]:
            draft.fields["month_day"] = Field.of(list(md), State.CONFIRMED, answer)
            return True
        return False
    if field_name == "person":
        name = birthday_person(answer + " ad günü") or az_capitalize(answer.strip(" .!?"))
        draft.fields["person"] = Field.of(name, State.CONFIRMED, answer)
        return bool(name)
    if field_name in ("title", "text"):
        t = answer.strip(" .!?")
        if not t:
            return False
        draft.fields[field_name] = Field.of(az_capitalize(t), State.CONFIRMED, answer)
        return True
    if field_name == "target":
        m = re.fullmatch(r"(\d)", f)
        if m and cur and cur.options and 1 <= int(m.group(1)) <= len(cur.options):
            draft.fields["target"] = Field.of(cur.options[int(m.group(1)) - 1], State.CONFIRMED, answer, "chosen")
            return True
        draft.fields["target"] = Field.of(az_capitalize(answer.strip(" .!?")), State.CONFIRMED, answer)
        return True
    return False


def looks_like_new_command(answer: str, now: datetime) -> bool:
    """A reply that is clearly a different, complete command (so it is not forced into the pending one)."""
    p = parse_parts(answer, now.date())
    intent, margin, scores = classify(p.norm.folded, bool(p.times), bool(p.dates), bool(p.recurrence), bool(p.duration))
    strong = intent not in (Intent.UNKNOWN, Intent.CANCEL, Intent.CONFIRM) and max(scores.values() or [0]) >= 4
    return strong and len(p.norm.text.split()) >= 3
