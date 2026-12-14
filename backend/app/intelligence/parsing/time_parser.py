"""Clock times and time ranges.

Rules (documented, tested): "18:00", "18-də", "saat 18" → confirmed. Without a part-of-day word,
hours 8-11 read as morning and 1-5 as afternoon (HIGH); 6 and 7 are genuinely ambiguous (06:00 or
18:00?) → UNCERTAIN with both options. "səhər/morning", "günorta", "axşam/evening", "gecə/night" make
any hour CONFIRMED.
"""
import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from app.intelligence.common.confidence import State
from app.intelligence.common.normalization import NUMBER_ALT, to_number
from app.intelligence.parsing.spans import Spans

PART = r"(seher|sehar|gunorta|gunortadan sonra|axsam|gece|morning|afternoon|evening|night)"
_SUF = r"(?:-?(?:da|de|ta|te|dan|den|ya|ye|a|e|deki|daki|dek|dak|ci|cu))?"


@dataclass
class TimeHit:
    minutes: Optional[int]            # minutes after midnight
    end_minutes: Optional[int] = None
    state: State = State.HIGH
    evidence: str = ""
    start: int = 0
    stop: int = 0
    options: List[int] = field(default_factory=list)
    note: str = ""


def _resolve(h: int, mi: int, part: Optional[str], explicit_24h: bool) -> Tuple[Optional[int], State, List[int], str]:
    if h > 24 or mi > 59:
        return None, State.REJECTED, [], "invalid clock time"
    if h == 24:
        h = 0
    if part:
        if part.startswith(("axsam", "evening", "gunortadan")) and h < 12:
            h += 12
        elif part.startswith(("gunorta", "afternoon")) and h < 12:
            h = h + 12 if h <= 6 else h
        elif part.startswith(("gece", "night")):
            h = h + 12 if 8 <= h < 12 else (0 if h == 12 else h)
        elif part.startswith(("seher", "sehar", "morning")) and h == 12:
            h = 0
        return h * 60 + mi, State.CONFIRMED, [], "part of day stated"
    if explicit_24h or h >= 13 or h == 0:
        return h * 60 + mi, State.CONFIRMED, [], "24-hour time"
    if 8 <= h <= 12:
        return h * 60 + mi, State.HIGH, [], "8-12 read as daytime"
    if 1 <= h <= 5:
        return (h + 12) * 60 + mi, State.HIGH, [], "1-5 read as afternoon"
    return None, State.UNCERTAIN, [h * 60 + mi, (h + 12) * 60 + mi], "6 and 7 can be morning or evening"


def find_times(folded: str, original: str, spans: Spans) -> List[TimeHit]:
    hits: List[TimeHit] = []

    def add(s, e, hit: TimeHit):
        if not spans.free(s, e):
            return
        hit.start, hit.stop, hit.evidence = s, e, original[s:e]
        spans.take(s, e, "time")
        hits.append(hit)

    num = rf"(\d{{1,2}}|{NUMBER_ALT})"
    # Ranges: "10:00-11:30", "saat 10-12 arası", "10-dan 12-ye"
    rng = re.compile(rf"(?:{PART}\s+)?(?:saat\s+)?(\d{{1,2}})(?:[:.](\d{{2}}))?\s*(?:-|–|dan|den|-dan|-den)\s*(\d{{1,2}})(?:[:.](\d{{2}}))?{_SUF}(?:\s+(?:arasi|arasinda|qeder|ya|ye|-ya|-ye))?")
    for m in rng.finditer(folded):
        a_colon = m.group(3) is not None or m.group(5) is not None
        if not (a_colon or "saat" in m.group(0) or re.search(r"arasi|dan|den", m.group(0))):
            continue
        part = m.group(1)
        s_min, s_state, _, _ = _resolve(int(m.group(2)), int(m.group(3) or 0), part, m.group(3) is not None and int(m.group(2)) >= 13)
        e_min, e_state, _, _ = _resolve(int(m.group(4)), int(m.group(5) or 0), part, m.group(5) is not None and int(m.group(4)) >= 13)
        if s_min is not None and e_min is not None and e_min <= s_min and e_min + 720 > s_min:
            e_min += 720  # "2-4" in the afternoon
        if s_min is None or e_min is None:
            continue
        state = State.CONFIRMED if s_state == e_state == State.CONFIRMED else State.HIGH
        add(m.start(), m.end(), TimeHit(s_min, e_min, state=state, note="time range"))
    # "saat 10", "saat 10:30", "saat ondа", "axşam saat 7-də", "18:00-da", "18-də"
    single = re.compile(rf"(?:{PART}\s+)?(?:saat\s+{num}(?:[:.](\d{{2}}))?|(?<![\d.:/])(\d{{1,2}})[:](\d{{2}})|(?<![\d.:/-])(\d{{1,2}})-?(?:da|de|ta|te|dek|deki|daki)\b|(?:at)\s+(\d{{1,2}})(?::(\d{{2}}))?\s*(am|pm)?){_SUF}(?:\s+{PART})?")
    for m in single.finditer(folded):
        part = m.group(1) or m.group(10)
        if m.group(2) is not None:
            h, mi, explicit = to_number(m.group(2)), int(m.group(3) or 0), m.group(3) is not None
        elif m.group(4) is not None:
            h, mi, explicit = int(m.group(4)), int(m.group(5)), True
        elif m.group(6) is not None:
            h, mi, explicit = int(m.group(6)), 0, False
            # "15-dəki görüş" is a time; "iyunun 15-də" was already taken by the date parser.
        else:
            h, mi, explicit = int(m.group(7)), int(m.group(8) or 0), m.group(8) is not None
            if m.group(9) == "pm" and h < 12:
                h += 12
                part = part or "evening"
            elif m.group(9) == "am":
                part = part or "morning"
        if h is None:
            continue
        explicit_24 = explicit and h >= 10 or (explicit and h == 0)
        v, state, options, note = _resolve(int(h), mi, part, explicit_24 if not part else False)
        if m.group(4) is not None and int(m.group(4)) < 10 and not part:
            v, state, options, note = _resolve(int(h), mi, None, False)
        add(m.start(), m.end(), TimeHit(v, state=state, options=options, note=note))
    # Part of day alone ("sabah axşam", "this evening"): a window, not a time — reported as a note only.
    hits.sort(key=lambda h: h.start)
    return hits


def fmt(minutes: Optional[int]) -> str:
    if minutes is None:
        return "?"
    return f"{(minutes // 60) % 24:02d}:{minutes % 60:02d}"
