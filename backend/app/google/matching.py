"""Matches commitments extracted from email against existing events and tasks.

Order of evidence:
1. Same iCalUID (an invitation and its Google Calendar event share it) -> definitive.
2. Same source (this Gmail message was already turned into a proposal/event).
3. Weighted similarity: time 0.5 (same start 1.0, <=30 min 0.7, same day 0.3),
   title 0.35 (token overlap, never sufficient alone), location 0.15.

Result kinds: duplicate (existing event already represents it), update (existing event,
different time), cancellation (existing event to cancel), new, uncertain.
"""
import re
from typing import Any, Dict, Optional

MIN = 60_000
DAY = 86_400_000
_STOP = set("a an the to of for and in on at by with your you our is are be will has have this that "
            "və ilə üçün bu o bir sizin sizə bizim da də ki ya is var olacaq".split())


def tokens(s: str):
    s = (s or "").replace("İ", "i").replace("I", "i").lower()
    words = re.findall(r"[a-z0-9əıöüşçğ]+", s)
    return {w[:4] for w in words if len(w) > 1 and w not in _STOP}  # crude stem (Azerbaijani suffixes)


def similarity(a: str, b: str) -> float:
    A, B = tokens(a), tokens(b)
    if not A or not B:
        return 0.0
    return len(A & B) / len(A | B)


def containment(event_title: str, text: str) -> float:
    """Share of the event title's words that occur in the email text."""
    E, C = tokens(event_title), tokens(text)
    return len(E & C) / len(E) if E and C else 0.0


def _time_score(start: Optional[int], ev_start: int) -> float:
    if start is None or not ev_start:
        return 0.0
    d = abs(start - ev_start)
    if d < MIN:
        return 1.0
    if d <= 30 * MIN:
        return 0.7
    if d < DAY:
        return 0.3
    return 0.0


def match_event(conn, cand: Dict[str, Any], source_ref: str = "") -> Dict[str, Any]:
    """-> {kind, entity_id, score, reasons}"""
    cls = cand.get("classification")
    uid = cand.get("uid") or ""
    if uid:
        r = conn.execute("SELECT * FROM events WHERE ical_uid = ? ORDER BY deleted, updated_at DESC LIMIT 1;", (uid,)).fetchone()
        if r:
            r = dict(r)
            same_time = cand.get("start_ms") is not None and abs((cand["start_ms"] or 0) - r["start_at"]) < MIN
            if cls == "cancellation":
                kind = "cancellation" if r["status"] != "cancelled" and not r["deleted"] else "duplicate"
            else:
                kind = "duplicate" if same_time else "update"
            return {"kind": kind, "entity_id": r["id"], "score": 1.0, "reasons": ["same calendar UID"],
                    "verified": (r["status"] == "cancelled" or bool(r["deleted"])) if cls == "cancellation" else same_time}
    if source_ref:
        r = conn.execute("SELECT id FROM events WHERE source_ref = ? AND deleted = 0 LIMIT 1;", (source_ref,)).fetchone()
        if r:
            return {"kind": "duplicate", "entity_id": r["id"], "score": 1.0, "reasons": ["already imported from this message"], "verified": True}
    start = cand.get("start_ms")
    if start is None:
        return {"kind": "new", "entity_id": None, "score": 0.0, "reasons": ["no time to compare"], "verified": False}
    rows = conn.execute("SELECT * FROM events WHERE deleted = 0 AND start_at BETWEEN ? AND ?;", (start - 14 * DAY, start + 14 * DAY)).fetchall()
    best, best_score, best_parts = None, 0.0, {}
    for r in rows:
        r = dict(r)
        ts = _time_score(start, r["start_at"])
        tt = max(similarity(cand.get("title", ""), r["title"]), containment(r["title"], (cand.get("title", "") + " " + cand.get("excerpt", ""))))
        tl = similarity(cand.get("location", ""), r["location"]) if cand.get("location") and r["location"] else 0.0
        if cls in ("update", "cancellation"):
            ts = max(ts, 0.3) if tt >= 0.4 else ts  # the time in an update mail is the NEW time
        score = 0.5 * ts + 0.35 * tt + 0.15 * tl
        if score > best_score:
            best, best_score, best_parts = r, score, {"time": ts, "title": round(tt, 2), "location": round(tl, 2)}
    if not best:
        return {"kind": "new", "entity_id": None, "score": 0.0, "reasons": ["no similar event"], "verified": False}
    reasons = [f"time {best_parts['time']}", f"title {best_parts['title']}", f"location {best_parts['location']}"]
    if cls == "cancellation":
        if best_parts["title"] >= 0.4 and best_score >= 0.45:
            return {"kind": "cancellation", "entity_id": best["id"], "score": round(best_score, 2), "reasons": reasons,
                    "verified": best["status"] == "cancelled"}
        return {"kind": "uncertain", "entity_id": best["id"], "score": round(best_score, 2), "reasons": reasons, "verified": False}
    if cls == "update" and best_parts["title"] >= 0.4:
        same = best_parts["time"] == 1.0
        return {"kind": "duplicate" if same else "update", "entity_id": best["id"], "score": round(best_score, 2), "reasons": reasons, "verified": same}
    # Title similarity alone never makes a duplicate: time must agree as well.
    if (best_score >= 0.8 and best_parts["time"] >= 0.7) or (best_parts["time"] == 1.0 and best_parts["title"] >= 0.5):
        return {"kind": "duplicate", "entity_id": best["id"], "score": round(best_score, 2), "reasons": reasons, "verified": True}
    if best_score >= 0.5:
        return {"kind": "uncertain", "entity_id": best["id"], "score": round(best_score, 2), "reasons": reasons, "verified": False}
    return {"kind": "new", "entity_id": None, "score": round(best_score, 2), "reasons": reasons, "verified": False}


def match_task(conn, cand: Dict[str, Any]) -> Dict[str, Any]:
    dl = cand.get("deadline_ms")
    rows = conn.execute("SELECT * FROM tasks WHERE deleted = 0 AND status != 'cancelled';").fetchall()
    best, bs = None, 0.0
    for r in rows:
        r = dict(r)
        tt = similarity(cand.get("title", ""), r["title"])
        same_day = dl is None or r["deadline"] is None or abs(r["deadline"] - dl) < DAY
        if same_day and tt > bs:
            best, bs = r, tt
    if best and bs >= 0.75:
        return {"kind": "duplicate", "entity_id": best["id"], "score": round(bs, 2), "reasons": ["same title and deadline day"], "verified": True}
    if best and bs >= 0.5:
        return {"kind": "uncertain", "entity_id": best["id"], "score": round(bs, 2), "reasons": ["similar title"], "verified": False}
    return {"kind": "new", "entity_id": None, "score": round(bs, 2), "reasons": [], "verified": False}
