"""Turn a mail (subject + text) into CANDIDATE items. Code only: nothing is read from Gmail here and
nothing is saved; the caller shows the candidates and saves only what the user accepts.

An exam, a deadline ("son tarix", "until", "due") or a meeting with a day and/or time becomes one
candidate with its kind, its time and how sure the parser is.
"""
import re
from datetime import date, datetime, time
from typing import List
from zoneinfo import ZoneInfo

from app.intelligence.common.normalization import fold
from app.intelligence.interpret import parse_parts

KINDS = (
    ("exam", r"imtahan|exam|kollokvium|midterm|final\b|quiz|test\b"),
    ("deadline", r"son tarix|son gun|deadline|due\b|until|qeder|-dek|tehvil|submit"),
    ("event", r"gorus|meeting|musahibe|interview|iclas|toplanti|seminar|webinar|telefon|zeng|call\b|qebul|appointment"),
)


def parse_mail(subject: str, body: str, received: datetime, tz: ZoneInfo) -> List[dict]:
    text = f"{subject or ''}. {(body or '')[:2000]}"
    f = fold(text)
    kind = next((k for k, pat in KINDS if re.search(pat, f)), None)
    if not kind:
        return []
    p = parse_parts(text, received.astimezone(tz).date())
    if not p.dates and not p.times:
        return []
    d: date = p.dates[0].value if p.dates and p.dates[0].value else received.astimezone(tz).date()
    t = p.times[0].minutes if p.times and p.times[0].minutes is not None else None
    at = datetime.combine(d, time(t // 60 % 24, t % 60) if t is not None else time(9, 0), tz)
    confident = bool(p.dates) and (t is not None or kind == "deadline")
    title = (subject or "").strip()[:200] or kind
    return [{
        "kind": kind, "title": title, "at": int(at.timestamp() * 1000), "has_time": t is not None,
        "confidence": "high" if confident else "low",
        "evidence": [h.evidence for h in (p.dates[:1] + p.times[:1])],
        "suggest": {"exam": "event", "deadline": "task", "event": "event"}[kind],
    }]
