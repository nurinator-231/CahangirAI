"""Recurrence in planner.js form: {"type":"daily"} | {"type":"weekly","wday":ISO 1-7} | yearly/monthly markers.
planner.js repeats events daily or weekly (from start_at); yearly entries (birthdays, holidays) are their own
entities and never need event recurrence."""
import re
from dataclasses import dataclass
from typing import Optional

from app.intelligence.parsing.date_parser import WEEKDAYS, _WD_SUFFIX
from app.intelligence.parsing.spans import Spans


@dataclass
class RecurrenceHit:
    rule: dict
    evidence: str
    start: int
    stop: int


def find_recurrence(folded: str, original: str, spans: Spans) -> Optional[RecurrenceHit]:
    for name, wd in WEEKDAYS:
        m = re.search(rf"\b(?:her|every)\s+{name}{_WD_SUFFIX}(?![a-z])|\b{name}\s*(?:gunleri|leri|lari|s)\b", folded)
        if m and spans.free(m.start(), m.end()):
            spans.take(m.start(), m.end(), "recurrence")
            return RecurrenceHit({"type": "weekly", "wday": wd}, original[m.start():m.end()], m.start(), m.end())
    simple = [
        (r"\b(?:her gun|hergun|gundelik|every day|daily)\b", {"type": "daily"}),
        (r"\b(?:her hefte|heftelik|every week|weekly)\b", {"type": "weekly"}),
        (r"\b(?:her ay|ayliq|every month|monthly)\b", {"type": "monthly"}),
        (r"\b(?:her il|illik|every year|yearly|annually)\b", {"type": "yearly"}),
    ]
    for pat, rule in simple:
        m = re.search(pat, folded)
        if m and spans.free(m.start(), m.end()):
            spans.take(m.start(), m.end(), "recurrence")
            return RecurrenceHit(dict(rule), original[m.start():m.end()], m.start(), m.end())
    return None
