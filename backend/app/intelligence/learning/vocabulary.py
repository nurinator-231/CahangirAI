"""Personal vocabulary: names, subjects, project names and terms the user uses, with the variants a
keyboard or a speech engine produces ("fizka", "fizikа" → "Fizika").

Applied to text BEFORE parsing (so voice and text get the same correction) and recorded only from
confirmed corrections. Bounded (MAX_TERMS), auditable (learning_events), reversible (revert/reset).
"""
import json
import re
from typing import Dict, List, Optional, Tuple

from app.database import now_ms
from app.intelligence.common.normalization import fold

MAX_TERMS = 2000
MAX_VARIANTS = 20
MAX_EVENTS = 5000
KINDS = ("name", "subject", "project", "term", "phrase")


def list_terms(conn) -> List[dict]:
    out = []
    for r in conn.execute("SELECT * FROM vocabulary ORDER BY uses DESC, term ASC;"):
        d = dict(r)
        d["variants"] = json.loads(d.pop("variants_json") or "[]")
        out.append(d)
    return out


def add_term(conn, term: str, kind: str = "term", variants: Optional[List[str]] = None, origin: str = "user") -> dict:
    term = term.strip()[:200]
    if not term:
        raise ValueError("term: required")
    if kind not in KINDS:
        raise ValueError("kind: one of " + ", ".join(KINDS))
    variants = [v.strip()[:200] for v in (variants or []) if v and v.strip() and fold(v.strip()) != fold(term)]
    now = now_ms()
    row = conn.execute("SELECT * FROM vocabulary WHERE term = ? AND kind = ?;", (term, kind)).fetchone()
    if row:
        merged = json.loads(row["variants_json"] or "[]")
        for v in variants:
            if fold(v) not in {fold(x) for x in merged}:
                merged.append(v)
        conn.execute("UPDATE vocabulary SET variants_json = ?, updated_at = ? WHERE id = ?;",
                     (json.dumps(merged[-MAX_VARIANTS:], ensure_ascii=False), now, row["id"]))
        term_id = row["id"]
    else:
        count = conn.execute("SELECT COUNT(*) FROM vocabulary;").fetchone()[0]
        if count >= MAX_TERMS:
            # Bounded storage: drop the least used *learned* term, never a term the user typed in.
            victim = conn.execute("SELECT id FROM vocabulary WHERE origin = 'learned' ORDER BY uses ASC, updated_at ASC LIMIT 1;").fetchone()
            if not victim:
                raise ValueError("vocabulary is full")
            conn.execute("DELETE FROM vocabulary WHERE id = ?;", (victim[0],))
        cur = conn.execute("INSERT INTO vocabulary (term, kind, variants_json, uses, origin, created_at, updated_at) VALUES (?, ?, ?, 0, ?, ?, ?);",
                           (term, kind, json.dumps(variants[:MAX_VARIANTS], ensure_ascii=False), origin, now, now))
        term_id = cur.lastrowid
    return dict(conn.execute("SELECT * FROM vocabulary WHERE id = ?;", (term_id,)).fetchone())


def delete_term(conn, term_id: int) -> bool:
    return conn.execute("DELETE FROM vocabulary WHERE id = ?;", (term_id,)).rowcount > 0


def apply(conn, text: str) -> Tuple[str, List[dict]]:
    """Replaces known variants with their canonical term (whole words, accent-insensitive).
    Returns the corrected text and what was replaced (shown to the user, never silent)."""
    rows = conn.execute("SELECT id, term, variants_json FROM vocabulary;").fetchall()
    pairs = []
    for r in rows:
        for v in json.loads(r["variants_json"] or "[]"):
            pairs.append((fold(v), r["term"], r["id"]))
    pairs.sort(key=lambda p: len(p[0]), reverse=True)
    applied = []
    for folded_variant, term, term_id in pairs:
        f = fold(text)
        for m in reversed(list(re.finditer(rf"(?<![a-z0-9]){re.escape(folded_variant)}(?![a-z0-9])", f))):
            original = text[m.start():m.end()]
            text = text[:m.start()] + term + text[m.end():]
            applied.append({"from": original, "to": term, "term_id": term_id})
            conn.execute("UPDATE vocabulary SET uses = uses + 1 WHERE id = ?;", (term_id,))
    return text, applied


def learn_correction(conn, wrong: str, right: str, kind: str = "term", confirmed: bool = True) -> Optional[int]:
    """A CONFIRMED correction (the user edited a field and saved it). Unconfirmed input is never learned."""
    if not confirmed:
        return None
    wrong, right = wrong.strip(), right.strip()
    if not wrong or not right or fold(wrong) == fold(right) or len(wrong) > 200 or len(right) > 200:
        return None
    # Learn word-level differences only (a full sentence rewrite is not a vocabulary fact).
    if len(wrong.split()) > 3 or len(right.split()) > 3:
        return None
    before = None
    existing = conn.execute("SELECT * FROM vocabulary WHERE term = ? AND kind = ?;", (right, kind)).fetchone()
    if existing:
        before = {"variants": json.loads(existing["variants_json"] or "[]")}
    add_term(conn, right, kind, [wrong], origin="learned" if not existing else existing["origin"])
    cur = conn.execute(
        "INSERT INTO learning_events (kind, key, before_json, after_json, confirmed, created_at) VALUES ('correction', ?, ?, ?, 1, ?);",
        (fold(wrong), json.dumps(before, ensure_ascii=False) if before else None,
         json.dumps({"term": right, "kind": kind, "variant": wrong}, ensure_ascii=False), now_ms()))
    _trim_events(conn)
    return cur.lastrowid


def revert(conn, event_id: int) -> bool:
    ev = conn.execute("SELECT * FROM learning_events WHERE id = ? AND reverted = 0;", (event_id,)).fetchone()
    if not ev or ev["kind"] != "correction":
        return False
    after = json.loads(ev["after_json"])
    row = conn.execute("SELECT * FROM vocabulary WHERE term = ? AND kind = ?;", (after["term"], after["kind"])).fetchone()
    if row:
        variants = [v for v in json.loads(row["variants_json"] or "[]") if fold(v) != fold(after["variant"])]
        if not variants and row["origin"] == "learned":
            conn.execute("DELETE FROM vocabulary WHERE id = ?;", (row["id"],))
        else:
            conn.execute("UPDATE vocabulary SET variants_json = ?, updated_at = ? WHERE id = ?;",
                         (json.dumps(variants, ensure_ascii=False), now_ms(), row["id"]))
    conn.execute("UPDATE learning_events SET reverted = 1 WHERE id = ?;", (event_id,))
    return True


def reset_learned(conn) -> int:
    """Forgets everything learned automatically; terms the user added by hand stay."""
    n = conn.execute("DELETE FROM vocabulary WHERE origin = 'learned';").rowcount
    conn.execute("UPDATE learning_events SET reverted = 1 WHERE reverted = 0;")
    return n


def events(conn, limit: int = 200) -> List[dict]:
    out = []
    for r in conn.execute("SELECT * FROM learning_events ORDER BY id DESC LIMIT ?;", (limit,)):
        d = dict(r)
        d["before"] = json.loads(d.pop("before_json")) if d.get("before_json") else None
        d["after"] = json.loads(d.pop("after_json")) if d.get("after_json") else None
        out.append(d)
    return out


def _trim_events(conn):
    n = conn.execute("SELECT COUNT(*) FROM learning_events;").fetchone()[0]
    if n > MAX_EVENTS:
        conn.execute("DELETE FROM learning_events WHERE id IN (SELECT id FROM learning_events WHERE reverted = 1 ORDER BY id ASC LIMIT ?);", (n - MAX_EVENTS,))
