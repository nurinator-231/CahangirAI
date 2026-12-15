"""What an item is in real life (activity kind) and when it can happen.

Mirrors ACTIVITY_KINDS / activityKind in shared/planner/planner.js; both run the "activities"
cases in shared/planner/fixtures/smart.json. A barber, a doctor or a bank only works in its usual
opening hours, a call is not made at night, and an errand given only a day is done on that day.
"""
import re
from typing import Any, Dict, Optional

from app.intelligence.common.normalization import fold

# (kind, pattern on folded text, usual minutes, from, to, weekdays (Python weekday(), None = every day), done outside)
ACTIVITY_KINDS = (
    ("call", r"\bzeng\w* (?:et|ed|vur|ele)|\bcall\b", 15, "09:00", "21:00", None, False),
    ("barber", r"berber|serti?ras|\bsac\w* (?:kesdir|qirxdir|duzeltdir|vurdur)|haircut|barber", 45, "10:00", "19:00", None, True),
    ("doctor", r"hekim|stomatoloq|poliklinika|xestexana|klinika|\bdoctor|dentist|clinic", 60, "09:00", "17:00", (0, 1, 2, 3, 4, 5), True),
    ("office", r"\bbank|\bpoct|asan xidmet|notarius|post office|notary", 45, "09:30", "17:30", (0, 1, 2, 3, 4, 5), True),
    ("shopping", r"\bmarket(?!inq|ing)|magaza|bazarliq|alis-?veris|aptek|\bshop(?:ping)?\b|grocer|pharmacy", 40, "09:00", "21:00", None, True),
    ("sport", r"idman|\bzal(?:a|da)?\b|qacis|uzguculuk|\bgym\b|workout|\brunning\b|\bswim", 60, "07:00", "21:00", None, True),
)
_COMPILED = tuple((k, re.compile(p), *rest) for k, p, *rest in ACTIVITY_KINDS)


def activity_kind(title: str) -> Optional[Dict[str, Any]]:
    """{kind, minutes, from, to, weekdays, outside} for a title, or None."""
    s = fold(title or "")
    for kind, rx, minutes, start, end, days, outside in _COMPILED:
        if rx.search(s):
            return {"kind": kind, "minutes": minutes, "from": start, "to": end, "weekdays": days, "outside": outside}
    return None
