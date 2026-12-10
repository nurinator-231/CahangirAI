"""Availability: waking time, busy time, allocated work time and free time, as intervals (never by
subtracting hour totals).

Same rules as shared/planner/planner.js (`blocksTime`, `expandEvents`, `dayAgenda`), checked against the
shared fixtures in shared/planner/fixtures/availability.json by both test suites:

* waking window per ISO weekday (settings), the planning boundary; not an event;
* an event blocks time by its time behaviour: BUSY yes; ALL_DAY_INFO / FREE never; OPTIONAL_BUSY only
  when participation == "going"; no behaviour (legacy rows) → timed events block, all-day ones do not;
  an all-day BUSY entry (a full-day conference) blocks the whole waking window of its days;
* recurring events repeat daily/weekly in local wall time, inside valid_from/valid_until, minus
  cancelled occurrences and with moved occurrences at their new time;
* holidays and birthdays are information unless the holiday itself is BUSY (or OPTIONAL_BUSY + going);
* plan_blocks (except skipped) are allocated work.
All times are epoch milliseconds; the user's zone defaults to Asia/Baku.
"""
import json
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

DEFAULT_TZ = "Asia/Baku"
DEFAULT_WINDOW = ("08:00", "22:00")  # planner.js DEFAULT_PREFS dayStart/dayEnd
MIN = 60_000


@dataclass
class Interval:
    start: int
    end: int
    kind: str = ""
    title: str = ""
    ref: str = ""

    @property
    def minutes(self) -> int:
        return max(0, (self.end - self.start) // MIN)

    def to_dict(self):
        return {"start": self.start, "end": self.end, "minutes": self.minutes, "kind": self.kind, "title": self.title, "ref": self.ref}


@dataclass
class DayAvailability:
    day: date
    waking: Optional[Interval]
    busy: List[Interval] = field(default_factory=list)
    work: List[Interval] = field(default_factory=list)
    free: List[Interval] = field(default_factory=list)
    info: List[dict] = field(default_factory=list)  # all-day information: birthdays, holidays, info events

    @property
    def free_minutes(self) -> int:
        return sum(i.minutes for i in self.free)

    def to_dict(self):
        return {
            "date": self.day.isoformat(),
            "waking": self.waking.to_dict() if self.waking else None,
            "busy": [i.to_dict() for i in self.busy], "work": [i.to_dict() for i in self.work],
            "free": [i.to_dict() for i in self.free], "info": self.info,
            "free_minutes": self.free_minutes,
            "busy_minutes": sum(i.minutes for i in merge(self.busy)),
            "work_minutes": sum(i.minutes for i in merge(self.work)),
        }


def _hm(s: str) -> Tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def window_for(day: date, settings: dict) -> Optional[Tuple[str, str]]:
    waking = (settings or {}).get("waking") or {}
    w = waking.get(str(day.isoweekday()), waking.get("default", list(DEFAULT_WINDOW)))
    if not w:  # an explicit null/[] = no planning on that weekday
        return None
    return w[0], w[1]


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _local(ms: int, tz: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz)


def blocks_time(behavior: Optional[str], all_day: bool, participation: Optional[str]) -> bool:
    if behavior == "BUSY":
        return True
    if behavior == "OPTIONAL_BUSY":
        return participation == "going"
    if behavior in ("ALL_DAY_INFO", "FREE"):
        return False
    return not all_day  # legacy rows (no behaviour): exactly planner.js's old rule


def _json(v):
    if v is None or isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return None


def expand_event(ev: dict, frm: int, to: int, tz: ZoneInfo, default_minutes: int = 60) -> List[Tuple[int, int]]:
    """Occurrences (start, end) of one event overlapping [frm, to)."""
    if ev.get("deleted"):
        return []
    start = int(ev.get("start_at") or 0)
    end = ev.get("end_at")
    length = (int(end) - start) if end and int(end) > start else default_minutes * MIN
    rec = _json(ev.get("recurrence"))
    exc = _json(ev.get("exceptions")) or {}
    cancelled = set(int(x) for x in exc.get("cancelled", []) if isinstance(x, (int, float)))
    moved = {int(m["from"]): m for m in exc.get("moved", []) if isinstance(m, dict) and "from" in m}
    lo, hi = ev.get("valid_from"), ev.get("valid_until")
    out = []

    def emit(s):
        if s in cancelled:
            return
        if s in moved:
            m = moved[s]
            s2, e2 = int(m.get("start", s)), int(m.get("end", int(m.get("start", s)) + length))
        else:
            s2, e2 = s, s + length
        if s2 < to and e2 > frm:
            out.append((s2, e2))

    if not rec or rec.get("type") not in ("daily", "weekly"):
        emit(start)
        return out
    step = timedelta(days=1 if rec["type"] == "daily" else 7)
    local = _local(start, tz)
    # Jump close to the range without walking years of occurrences.
    if start < frm - length:
        k = max(0, int((frm - length - start) // (step.days * 86_400_000)) - 1)
        local = local + step * k
    guard = 0
    while guard < 2000:
        guard += 1
        s = _ms(local)
        if s >= to:
            break
        if (lo is None or s >= int(lo)) and (hi is None or s <= int(hi)):
            emit(s)
        local = (local.replace(tzinfo=None) + step).replace(tzinfo=tz)  # local wall time, DST-safe
    # Moved occurrences can land inside the range from outside it.
    for f, m in moved.items():
        s2 = int(m.get("start", f))
        e2 = int(m.get("end", s2 + length))
        if (s2, e2) not in out and s2 < to and e2 > frm and not (frm <= f < to):
            out.append((s2, e2))
    return sorted(out)


def merge(intervals: Iterable[Interval]) -> List[Interval]:
    out: List[Interval] = []
    for i in sorted((x for x in intervals if x.end > x.start), key=lambda x: x.start):
        if out and i.start <= out[-1].end:
            out[-1] = Interval(out[-1].start, max(out[-1].end, i.end))
        else:
            out.append(Interval(i.start, i.end))
    return out


def subtract(window: Interval, taken: Iterable[Interval]) -> List[Interval]:
    free, cur = [], window.start
    for b in merge(taken):
        if b.end <= cur or b.start >= window.end:
            continue
        if b.start > cur:
            free.append(Interval(cur, min(b.start, window.end), "free"))
        cur = max(cur, b.end)
    if cur < window.end:
        free.append(Interval(cur, window.end, "free"))
    return [f for f in free if f.end - f.start >= MIN]


def birthday_on(b: dict, day: date) -> bool:
    if b.get("deleted"):
        return False
    m, d = int(b.get("month") or 0), int(b.get("day") or 0)
    if (m, d) == (day.month, day.day):
        return True
    if (m, d) == (2, 29) and not _leap(day.year):
        rule = b.get("feb29_rule") or "feb28"
        return (day.month, day.day) == ((2, 28) if rule == "feb28" else (3, 1))
    return False


def _leap(y: int) -> bool:
    return y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)


def holiday_on(h: dict, day: date) -> bool:
    if h.get("deleted") or not h.get("start_date"):
        return False
    s = date.fromisoformat(h["start_date"])
    e = date.fromisoformat(h["end_date"]) if h.get("end_date") else s
    if h.get("yearly"):
        try:
            s2 = s.replace(year=day.year)
            e2 = e.replace(year=day.year + (e.year - s.year))
        except ValueError:
            return False
        return s2 <= day <= e2
    return s <= day <= e


def day_availability(day: date, data: Dict[str, list], settings: Optional[dict] = None) -> DayAvailability:
    settings = settings or {}
    tz = ZoneInfo(settings.get("timezone") or DEFAULT_TZ)
    d0 = datetime.combine(day, time(0, 0), tz)
    d1 = datetime.combine(day + timedelta(days=1), time(0, 0), tz)
    frm, to = _ms(d0), _ms(d1)
    win = window_for(day, settings)
    waking = None
    if win:
        (sh, sm), (eh, em) = _hm(win[0]), _hm(win[1])
        ws = _ms(datetime.combine(day, time(sh, sm), tz))
        we = _ms(datetime.combine(day, time(min(eh, 23), em if eh < 24 else 59), tz)) if (eh, em) != (24, 0) else to
        waking = Interval(ws, we, "waking")
    res = DayAvailability(day, waking)
    for ev in data.get("events", []):
        if ev.get("deleted"):
            continue
        all_day = bool(ev.get("all_day"))
        behavior = ev.get("time_behavior")
        blocking = blocks_time(behavior, all_day, ev.get("participation"))
        for s, e in expand_event(ev, frm, to, tz):
            if all_day:
                if blocking and waking:
                    res.busy.append(Interval(waking.start, waking.end, "event", ev.get("title", ""), ev.get("id", "")))
                elif not blocking:
                    res.info.append({"kind": "event", "title": ev.get("title", ""), "ref": ev.get("id", ""), "behavior": behavior or "ALL_DAY_INFO"})
            elif blocking:
                res.busy.append(Interval(s, e, "lesson" if ev.get("schedule_id") or ev.get("source") == "timetable" else "event", ev.get("title", ""), ev.get("id", "")))
            else:
                res.info.append({"kind": "event", "title": ev.get("title", ""), "ref": ev.get("id", ""), "start": s, "end": e, "behavior": behavior})
    for h in data.get("holidays", []):
        if holiday_on(h, day):
            if blocks_time(h.get("time_behavior") or "ALL_DAY_INFO", True, h.get("participation")) and waking:
                res.busy.append(Interval(waking.start, waking.end, "holiday", h.get("title", ""), h.get("id", "")))
            else:
                res.info.append({"kind": "holiday", "title": h.get("title", ""), "ref": h.get("id", ""), "behavior": h.get("time_behavior") or "ALL_DAY_INFO"})
    for b in data.get("birthdays", []):
        if birthday_on(b, day):
            res.info.append({"kind": "birthday", "title": b.get("person", ""), "ref": b.get("id", ""), "behavior": "ALL_DAY_INFO"})
    for blk in data.get("plan_blocks", []):
        if blk.get("deleted") or blk.get("status") == "skipped":
            continue
        s, e = int(blk.get("start_at") or 0), int(blk.get("end_at") or 0)
        if s < to and e > frm:
            res.work.append(Interval(max(s, frm), min(e, to), "work", blk.get("reason", ""), blk.get("id", "")))
    res.busy.sort(key=lambda i: i.start)
    res.work.sort(key=lambda i: i.start)
    if waking:
        res.free = subtract(waking, list(res.busy) + list(res.work))
    return res


def range_availability(first: date, days: int, data: Dict[str, list], settings: Optional[dict] = None) -> List[DayAvailability]:
    return [day_availability(first + timedelta(days=i), data, settings) for i in range(max(1, min(days, 62)))]


def overlaps_busy(start: int, end: int, day: DayAvailability, ignore_ref: str = "") -> List[Interval]:
    return [b for b in res_all(day) if b.ref != ignore_ref and b.start < end and start < b.end]


def res_all(day: DayAvailability) -> List[Interval]:
    return list(day.busy) + list(day.work)
