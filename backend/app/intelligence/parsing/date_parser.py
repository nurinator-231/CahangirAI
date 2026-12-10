"""Dates: relative words, weekdays, explicit dates, week ranges, deadline markers (Azerbaijani + English).

Returns `DateHit`s with a confidence state. Rules that resolve one reading are HIGH; a reading that
could mean two different days (e.g. "cümə" said on a Friday) is UNCERTAIN with both options.
Patterns are written against folded text (see common.normalization).
"""
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import List, Optional

from app.intelligence.common.confidence import State
from app.intelligence.parsing.spans import Spans

MONTHS = [
    ("yanvar", "january", "jan"), ("fevral", "february", "feb"), ("mart", "march", "mar"), ("aprel", "april", "apr"),
    ("may",), ("iyun", "june", "jun"), ("iyul", "july", "jul"), ("avqust", "august", "aug"),
    ("sentyabr", "september", "sep"), ("oktyabr", "october", "oct"), ("noyabr", "november", "nov"),
    ("dekabr", "december", "dec"),
]
MONTH_ALT = "|".join(sorted((m for ms in MONTHS for m in ms), key=len, reverse=True))


def month_of(word: str) -> Optional[int]:
    for i, names in enumerate(MONTHS):
        for n in names:
            if word.startswith(n):
                return i + 1
    return None


# ISO weekday numbers: Monday = 1 … Sunday = 7. Longer names first ("bazar ertesi" before "bazar").
WEEKDAYS = [
    ("bazar ertesi", 1), ("cersenbe axsami", 2), ("cume axsami", 4), ("cersenbe", 3), ("cume", 5),
    ("senbe", 6), ("bazar", 7),
    ("monday", 1), ("tuesday", 2), ("wednesday", 3), ("thursday", 4), ("friday", 5), ("saturday", 6), ("sunday", 7),
]
_WD_SUFFIX = r"(?:-?(?:si|ye|ya|e|a|de|da|den|dan|nin|in|ni|i|ler|lar|leri|lari))*(?:\s+gun(?:u|une|unu|unden|unde|e)?)?"
DEADLINE_AFTER = re.compile(r"^\s*(?:-?(?:e|a|ye|ya))?\s*(?:qeder|dek|kimi|-dek|-deyin|deyin)\b")
DEADLINE_BEFORE = re.compile(r"(?:\b(?:until|by|before|due)\s+)$")


@dataclass
class DateHit:
    value: Optional[date]            # the day (start of a range)
    end: Optional[date] = None       # inclusive end for ranges (weeks)
    kind: str = "on"                 # on | until | range
    state: State = State.HIGH
    evidence: str = ""
    start: int = 0
    stop: int = 0
    options: List[date] = field(default_factory=list)
    year_given: bool = True


def _next_weekday(today: date, iso_wd: int, strictly_after: bool) -> date:
    delta = (iso_wd - today.isoweekday()) % 7
    if delta == 0 and strictly_after:
        delta = 7
    return today + timedelta(days=delta)


def _yearless(today: date, month: int, day: int) -> Optional[date]:
    for y in (today.year, today.year + 1):
        try:
            d = date(y, month, day)
        except ValueError:
            continue
        if d >= today:
            return d
    return None


def find_dates(folded: str, original: str, today: date, spans: Spans) -> List[DateHit]:
    hits: List[DateHit] = []

    def add(m, hit: DateHit, label="date"):
        if not spans.free(m.start(), m.end()):
            return
        hit.start, hit.stop, hit.evidence = m.start(), m.end(), original[m.start():m.end()]
        after = folded[m.end():]
        dl = DEADLINE_AFTER.match(after)
        if dl:
            hit.kind = "until" if hit.kind == "on" else hit.kind
            hit.stop = m.end() + dl.end()
            hit.evidence = original[m.start():hit.stop]
        elif DEADLINE_BEFORE.search(folded[:m.start()]):
            hit.kind = "until"
        spans.take(hit.start, hit.stop, label)
        hits.append(hit)

    # Explicit numeric dates: 2027-06-15, 15.06.2027, 15/06, 15.06
    for m in re.finditer(r"(?<![\d:])(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)", folded):
        try:
            add(m, DateHit(date(int(m.group(1)), int(m.group(2)), int(m.group(3))), state=State.CONFIRMED))
        except ValueError:
            add(m, DateHit(None, state=State.REJECTED))
    for m in re.finditer(r"(?<![\d:.])(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?(?![\d:])", folded):
        d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
        # "saat 10.30" is a time, not a date: skip when the word before is "saat"/"at".
        if re.search(r"(?:saat|at)\s*$", folded[:m.start()]):
            continue
        if not y and (mo > 12 or d > 31):
            continue
        try:
            if y:
                yy = int(y) + (2000 if len(y) == 2 else 0)
                add(m, DateHit(date(yy, mo, d), state=State.CONFIRMED))
            else:
                v = _yearless(today, mo, d)
                add(m, DateHit(v, state=State.HIGH if v else State.REJECTED, year_given=False))
        except ValueError:
            add(m, DateHit(None, state=State.REJECTED))
    # "15 iyun", "15 iyun 2027", "iyunun 15-i", "june 15"
    for m in re.finditer(rf"(?<![\d])(\d{{1,2}})(?:-?(?:i|u|si|su|ci|cu))?\s+({MONTH_ALT})[a-z]*(?:\s+(\d{{4}}))?", folded):
        _month_day(add, m, today, int(m.group(1)), month_of(m.group(2)), m.group(3))
    for m in re.finditer(rf"\b({MONTH_ALT})[a-z]*\s+(\d{{1,2}})(?:-?(?:i|u|si|su|ci|cu|da|de|th|st|nd|rd))?(?![\d:])(?:,?\s+(\d{{4}}))?", folded):
        _month_day(add, m, today, int(m.group(2)), month_of(m.group(1)), m.group(3))

    # Relative day words.
    rel = [
        (r"\bo biri gun\w*|\bbirigun\w*|\bday after tomorrow\b", 2),
        (r"\bbu gun\w*|\bbugun\w*|\btoday\b|\btonight\b|\bbu axsam\b", 0),
        (r"\bsabah(?:ki|a|dan|ya)?\b|\btomorrow\b", 1),
        (r"\bdunen\w*|\byesterday\b", -1),
    ]
    for pat, off in rel:
        for m in re.finditer(pat, folded):
            add(m, DateHit(today + timedelta(days=off), state=State.HIGH))

    # Week ranges: "bu hefte", "gelen hefte", "this/next week"
    for m in re.finditer(r"\b(bu|gelen|novbeti|this|next)\s+(?:hefte|week)\w*", folded):
        monday = today - timedelta(days=today.isoweekday() - 1)
        if m.group(1) in ("gelen", "novbeti", "next"):
            monday += timedelta(days=7)
        start = max(monday, today)
        add(m, DateHit(start, end=monday + timedelta(days=6), kind="range", state=State.HIGH), "week")

    # Weekdays: "cume", "cume gunune qeder", "gelen cume", "bu cume"
    for name, wd in WEEKDAYS:
        for m in re.finditer(rf"(?:\b(gelen|novbeti|bu|next|this)\s+)?(?<![a-z]){name}{_WD_SUFFIX}(?![a-z])", folded):
            if not spans.free(m.start(), m.end()):
                continue
            # "her bazar ertesi" is recurrence (parsed elsewhere) - keep the weekday but mark it.
            qualifier = m.group(1)
            if qualifier in ("gelen", "novbeti", "next"):
                v = _next_weekday(today, wd, strictly_after=True)
                if today.isoweekday() < wd and qualifier in ("gelen", "novbeti", "next"):
                    v = v + timedelta(days=7)  # "next Friday" on a Monday = the Friday of next week
                add(m, DateHit(v, state=State.HIGH))
            elif today.isoweekday() == wd and qualifier not in ("bu", "this"):
                add(m, DateHit(None, state=State.UNCERTAIN, options=[today, today + timedelta(days=7)]))
            else:
                add(m, DateHit(_next_weekday(today, wd, strictly_after=False), state=State.HIGH))
    hits.sort(key=lambda h: h.start)
    return hits


def _month_day(add, m, today, day, month, year):
    if not month:
        return
    try:
        if year:
            add(m, DateHit(date(int(year), month, day), state=State.CONFIRMED))
        else:
            v = _yearless(today, month, day)
            # Month-day without a year: valid calendar day even in the past (birthdays) → keep the next one.
            add(m, DateHit(v, state=State.HIGH if v else State.REJECTED, year_given=False))
    except ValueError:
        add(m, DateHit(None, state=State.REJECTED))


def month_day(folded: str):
    """(month, day) for a yearless date such as '15 iyun' / 'iyunun 15-i' / '15.06' (birthdays), else None."""
    m = re.search(rf"(?<![\d])(\d{{1,2}})(?:-?(?:i|u|si|su|ci|cu|de|da|dir|dur))?\s+({MONTH_ALT})", folded) or None
    if m:
        return month_of(m.group(2)), int(m.group(1))
    m = re.search(rf"\b({MONTH_ALT})[a-z]*\s+(\d{{1,2}})(?![\d])", folded)
    if m:
        return month_of(m.group(1)), int(m.group(2))
    m = re.search(r"(?<![\d:.])(\d{1,2})[./](\d{1,2})(?![\d:])", folded)
    if m and int(m.group(2)) <= 12:
        return int(m.group(2)), int(m.group(1))
    return None
