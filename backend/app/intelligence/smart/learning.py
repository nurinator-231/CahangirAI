"""How long the user's work really takes, learned from finished plan blocks.

The source is the same data the phone learns from (PlanBridge.history): plan_blocks with
status = done and actual_start / actual_end, joined to their task for the title, category and the
difficulty the user gave. Nothing extra is stored, so every device and the server agree.

ratio = actual / planned. Per subject (2+ samples) it beats the category (3+), which beats everything
(3+). The median of the last 20 is used and trusted gradually, then clamped to 0.5..2.5: finishing
early shortens the next session, running over (or a task marked hard) lengthens it.
"""
from typing import Dict, List, Optional

from app.intelligence.smart.subjects import subject_key

MIN = 60_000


def history(conn, limit: int = 200) -> List[dict]:
    rows = conn.execute(
        "SELECT b.start_at, b.end_at, b.actual_start, b.actual_end, t.title, t.category, t.difficulty "
        "FROM plan_blocks b LEFT JOIN tasks t ON t.id = b.task_id "
        "WHERE b.deleted = 0 AND b.status = 'done' AND b.actual_start IS NOT NULL AND b.actual_end IS NOT NULL "
        "ORDER BY b.actual_end DESC LIMIT ?;", (limit,)).fetchall()
    out = []
    for r in reversed(rows):
        planned = (r["end_at"] - r["start_at"]) // MIN
        actual = (r["actual_end"] - r["actual_start"]) // MIN
        if planned > 0 and actual > 0:
            out.append({"title": r["title"] or "", "subject": subject_key(r["title"] or ""), "category": r["category"] or "general",
                        "difficulty": r["difficulty"], "estimated_minutes": planned, "actual_minutes": actual, "ended_at": r["actual_end"]})
    return out


def _median(xs: List[float]) -> float:
    xs = sorted(xs)
    n = len(xs)
    return xs[(n - 1) // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def learned_ratio(hist: List[dict], category: Optional[str] = None, subject: Optional[str] = None) -> Optional[dict]:
    """Same rule as planner.js learnedRatio (with the subject tier)."""
    def pick(match, need, full):
        r = [h["actual_minutes"] / h["estimated_minutes"] for h in hist
             if h.get("estimated_minutes", 0) > 0 and h.get("actual_minutes", 0) > 0 and match(h)][-20:]
        if len(r) < need:
            return None
        w = min(1.0, len(r) / full)
        return {"ratio": round(min(2.5, max(0.5, 1 + (_median(r) - 1) * w)), 2), "samples": len(r)}

    if subject:
        got = pick(lambda h: h.get("subject") == subject, 2, 6)
        if got:
            got["level"] = "subject"
            return got
    if category:
        got = pick(lambda h: h.get("category") == category, 3, 10)
        if got:
            got["level"] = "category"
            return got
    got = pick(lambda h: True, 3, 10)
    if got:
        got["level"] = "all"
    return got


def suggest_minutes(hist: List[dict], title: str, category: str, planned: int) -> dict:
    """What to plan next time for this kind of work, with the reason in plain words."""
    subj = subject_key(title)
    lr = learned_ratio(hist, category, subj)
    if not lr or abs(lr["ratio"] - 1) < 0.1:
        return {"minutes": planned, "ratio": lr["ratio"] if lr else 1.0, "changed": False, "learned": lr}
    m = max(10, int(round(planned * lr["ratio"] / 5.0)) * 5)
    return {"minutes": m, "ratio": lr["ratio"], "changed": m != planned, "learned": lr}


def stats(conn) -> List[dict]:
    """Per subject: samples, typical plan vs. reality and a sentence the user can read."""
    hist = history(conn)
    by: Dict[str, List[dict]] = {}
    for h in hist:
        if h["subject"]:
            by.setdefault(h["subject"], []).append(h)
    out = []
    for subj, hs in sorted(by.items(), key=lambda kv: -len(kv[1])):
        lr = learned_ratio(hist, hs[-1]["category"], subj)
        planned = sum(h["estimated_minutes"] for h in hs) // len(hs)
        actual = sum(h["actual_minutes"] for h in hs) // len(hs)
        ratio = lr["ratio"] if lr else 1.0
        pct = int(round(abs(ratio - 1) * 100))
        name = hs[-1]["title"] or subj
        if ratio >= 1.1:
            text = f"{name}: adətən planladığından {pct}% çox çəkir, növbəti dəfə daha çox vaxt ayıracağam."
        elif ratio <= 0.9:
            text = f"{name}: adətən {pct}% tez bitirirsən, növbəti dəfə daha az vaxt ayıracağam."
        else:
            text = f"{name}: planladığın vaxta yaxın bitirirsən."
        out.append({"subject": subj, "title": name, "samples": len(hs), "avg_planned": planned, "avg_actual": actual,
                    "ratio": ratio, "level": lr["level"] if lr else None, "text": text})
    return out
