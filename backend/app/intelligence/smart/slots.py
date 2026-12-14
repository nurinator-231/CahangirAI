"""Fill free time by its length (same rules as planner.js suggestFreeTime, checked by the fixture).

Goals are ranked by "debt": weekly minutes still missing x exam urgency x priority. Then each free
interval, from now on, gets the kind of work that fits its length:

    < 15 min   nothing (a breather)
    15-29 min  short review of the top study goal (up to 25 min)
    30-49 min  sport when a sport goal still needs time, otherwise a 25 min review
    50-99 min  a 50 min focus session on the top goal
    >= 100 min 90 min deep work on the top goal
A goal that already got a block today ranks lower (score / (1 + blocks today)), so the day mixes
subjects, and no goal gets more than three blocks a day. After a block, 10 minutes stay free and the rest of the interval is filled the same way. Every
suggestion carries its reason; nothing is saved until the user accepts it.
"""
from typing import Dict, List, Optional

MIN = 60_000
DAY = 86_400_000
PRIORITY_WEIGHT = {"urgent": 1.6, "high": 1.3, "medium": 1.0, "low": 0.7}
DEFAULT_GOALS = [
    {"id": "default_sport", "title": "İdman", "category": "sport", "weekly_minutes": 150, "done_minutes": 0},
    {"id": "default_growth", "title": "Özünüinkişaf (oxu)", "category": "growth", "weekly_minutes": 120, "done_minutes": 0},
]
MAX_SUGGESTIONS = 8
MAX_PER_GOAL = 3  # blocks per goal per day


def _urgency(g: dict, now: int) -> float:
    dl = g.get("deadline")
    if not dl or dl < now:
        return 1.0
    days = (dl - now) / DAY
    return 1.0 + (14 - days) / 7.0 if days <= 14 else 1.0


def score(g: dict, now: int) -> float:
    remaining = max(0, (g.get("weekly_minutes") or 0) - (g.get("done_minutes") or 0))
    return remaining * _urgency(g, now) * PRIORITY_WEIGHT.get(g.get("priority") or "medium", 1.0)


def rank(goals: List[dict], now: int) -> List[dict]:
    return sorted(goals, key=lambda g: (-score(g, now), str(g.get("id"))))


def _reason(g: dict, now: int) -> str:
    left = max(0, (g.get("weekly_minutes") or 0) - (g.get("done_minutes") or 0))
    h, m = divmod(left, 60)
    left_txt = (f"{h} saat" if h else "") + (" " if h and m else "") + (f"{m} dəq" if m else "")
    out = f"Bu həftə {g['title']} üçün {left_txt or '0 dəq'} qalıb"
    dl = g.get("deadline")
    if dl and dl >= now and (dl - now) / DAY <= 14:
        out += f"; son tarixə {max(0, int((dl - now) // DAY))} gün var"
    return out + "."


def _floor5(m: int) -> int:
    return m - m % 5


def suggest_free_time(free: List[dict], goals: List[dict], now: int) -> List[dict]:
    pool = [dict(g) for g in (goals or DEFAULT_GOALS) if g.get("active", 1)]
    out: List[dict] = []
    used: Dict[str, int] = {}

    def top(sport: Optional[bool]) -> Optional[dict]:
        # A goal that already got a block today counts less, so the day is not one subject only.
        ranked = sorted(pool, key=lambda g: (-score(g, now) / (1 + used.get(str(g.get("id")), 0)), str(g.get("id"))))
        for g in ranked:
            if score(g, now) <= 0 or used.get(str(g.get("id")), 0) >= MAX_PER_GOAL:
                continue
            if sport is None or (g.get("category") == "sport") == sport:
                return g
        return None

    def place(start: int, minutes: int):
        if minutes < 15 or len(out) >= MAX_SUGGESTIONS:
            return
        g, kind, d = None, "", 0
        if minutes >= 100:
            g, kind, d = top(False) or top(None), "deep", 90
        elif minutes >= 50:
            g, kind, d = top(False) or top(None), "focus", 50
        elif minutes >= 30:
            g = top(True)
            if g:
                kind, d = "sport", min(45, _floor5(minutes))
            else:
                g, kind, d = top(False), "review", 25
        else:
            g, kind, d = top(False), "review", min(25, _floor5(minutes))
        if not g or d <= 0:
            return
        if kind in ("deep", "focus") and g.get("category") == "sport":
            kind, d = "sport", min(d, 60)
        title = ("Təkrar: " + g["title"]) if kind == "review" else g["title"]
        out.append({"start": start, "end": start + d * MIN, "minutes": d, "kind": kind, "goal_id": g.get("id"),
                    "title": title, "reason": _reason(g, now)})
        g["done_minutes"] = (g.get("done_minutes") or 0) + d
        used[str(g.get("id"))] = used.get(str(g.get("id")), 0) + 1
        rest = minutes - d - 10
        if rest >= 15:
            place(start + (d + 10) * MIN, rest)

    for iv in sorted(free, key=lambda x: x["start"]):
        s = max(iv["start"], now)
        s = s + (-s) % (5 * MIN)  # next 5-minute mark
        if iv["end"] - s >= 15 * MIN:
            place(s, (iv["end"] - s) // MIN)
    return out
