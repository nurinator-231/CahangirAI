"""Durations: "3 saat", "təxminən 3 saat", "yarım saat", "1.5 saat", "bir saat yarım", "2 saat 30 dəqiqə",
"45 dəq", "bir neçə gün" (uncertain: no number). Approximate words keep HIGH (the user gave an estimate)."""
import re
from dataclasses import dataclass
from typing import Optional

from app.intelligence.common.confidence import State
from app.intelligence.common.normalization import NUMBER_ALT, to_number
from app.intelligence.parsing.spans import Spans

APPROX = r"(?:texminen|teqriben|texm\.|~|about|around|approximately|roughly|tqriben)\s*"
UNIT_H = r"(?:saat|saatliq|hours?|hrs?|h)\b"
UNIT_M = r"(?:deqiqe|deqiqelik|deq|minutes?|mins?|min)\b"
UNIT_D = r"(?:gun|gunluk|days?)\b"
FOR = r"(?:\s*(?:erzinde|muddetinde|boyunca|ucun|for|cekecek|ceker|lazimdir|vaxt))?"


@dataclass
class DurationHit:
    minutes: Optional[int]
    state: State
    approximate: bool
    evidence: str
    start: int
    stop: int
    unit: str = "minutes"


def find_duration(folded: str, original: str, spans: Spans) -> Optional[DurationHit]:
    n = rf"(\d+(?:[.,]\d+)?|{NUMBER_ALT})"
    patterns = [
        (rf"({APPROX})?{n}\s*{UNIT_H}\s*(?:ve\s+)?{n}\s*{UNIT_M}{FOR}", lambda g: to_number(g[1]) * 60 + to_number(g[2])),
        (rf"({APPROX})?{n}\s*{UNIT_H}\s*yarim{FOR}", lambda g: to_number(g[1]) * 60 + 30),
        (rf"({APPROX})?(?:yarim)\s*{UNIT_H}{FOR}", lambda g: 30),
        (rf"({APPROX})?{n}\s*{UNIT_H}{FOR}", lambda g: round(float(to_number(g[1])) * 60)),
        (rf"({APPROX})?{n}\s*{UNIT_M}{FOR}", lambda g: round(float(to_number(g[1])))),
        (rf"({APPROX})?{n}\s*{UNIT_D}{FOR}", lambda g: round(float(to_number(g[1])) * 24 * 60)),
    ]
    for pat, conv in patterns:
        for m in re.finditer(pat, folded):
            if not spans.free(m.start(), m.end()):
                continue
            # "saat 10" is a clock time (the time parser runs first and takes it).
            groups = m.groups()
            vals = [g for g in groups[1:] if g is not None]
            try:
                minutes = conv([groups[0]] + vals)
            except (TypeError, ValueError):
                continue
            if minutes is None or minutes <= 0:
                continue
            unit = "days" if re.search(UNIT_D, m.group(0)) else "minutes"
            spans.take(m.start(), m.end(), "duration")
            return DurationHit(int(minutes), State.HIGH if groups[0] else State.CONFIRMED, bool(groups[0]),
                               original[m.start():m.end()], m.start(), m.end(), unit)
    m = re.search(r"\b(?:bir nece|bir-iki|neçe|bir qeder)\s+(gun|saat|hefte)\w*", folded)
    if m and spans.free(m.start(), m.end()):
        spans.take(m.start(), m.end(), "duration")
        return DurationHit(None, State.UNCERTAIN, True, original[m.start():m.end()], m.start(), m.end())
    return None
