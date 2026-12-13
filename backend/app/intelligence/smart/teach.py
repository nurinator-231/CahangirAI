"""Phrases the user taught: when the assistant does not understand, the user can tell it what they meant.

Two kinds:
* alias  - "dərsim nə vaxtdır" means "növbəti dərs nə vaxtdır": the target sentence is run as the command.
* answer - a fixed reply ("wifi parolu" -> "kitabın arxasındadır").
In chat: `öyrən: <söz> = <mənası>` (also "learn: X = Y"). Matching is on folded text, exact first,
then very close spellings. The table is server-only and never synced.
"""
import re
import uuid
from difflib import SequenceMatcher
from typing import List, Optional

from app.database import now_ms
from app.intelligence.common.normalization import fold

TEACH_RE = re.compile(r"^\s*(?:oyren|yadda saxla ki|learn|teach)\s*:?\s*(.+?)\s*(?:=|->|demekdir|demek|means)\s*(.+?)\s*$")


def key(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", fold(text or ""))).strip()


def parse_teach_command(text: str) -> Optional[tuple]:
    """("phrase", "meaning") when the message is a teaching command, else None."""
    m = TEACH_RE.match(fold(text))
    if not m:
        return None
    # Cut the same spans from the original text so the user's letters are kept.
    a, b = m.span(1), m.span(2)
    phrase, meaning = text[a[0]:a[1]].strip(" \"'«»"), text[b[0]:b[1]].strip(" \"'«»")
    return (phrase, meaning) if phrase and meaning else None


def teach(conn, phrase: str, meaning: str, kind: str) -> dict:
    k = key(phrase)
    if not k or not meaning.strip():
        raise ValueError("phrase and meaning are required")
    now = now_ms()
    row = conn.execute("SELECT id FROM smart_phrases WHERE phrase_folded = ?;", (k,)).fetchone()
    if row:
        conn.execute("UPDATE smart_phrases SET phrase = ?, kind = ?, target = ?, updated_at = ? WHERE id = ?;",
                     (phrase.strip()[:300], kind, meaning.strip()[:2000], now, row["id"]))
        pid = row["id"]
    else:
        pid = "phr_" + uuid.uuid4().hex[:16]
        conn.execute("INSERT INTO smart_phrases (id, phrase, phrase_folded, kind, target, uses, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?);",
                     (pid, phrase.strip()[:300], k, kind, meaning.strip()[:2000], now, now))
    return dict(conn.execute("SELECT * FROM smart_phrases WHERE id = ?;", (pid,)).fetchone())


def lookup(conn, text: str) -> Optional[dict]:
    k = key(text)
    if not k:
        return None
    row = conn.execute("SELECT * FROM smart_phrases WHERE phrase_folded = ?;", (k,)).fetchone()
    if not row:
        best, score = None, 0.0
        for r in conn.execute("SELECT * FROM smart_phrases;"):
            s = SequenceMatcher(None, k, r["phrase_folded"]).ratio()
            if s > score:
                best, score = r, s
        row = best if score >= 0.9 else None
    if row:
        conn.execute("UPDATE smart_phrases SET uses = uses + 1 WHERE id = ?;", (row["id"],))
        return dict(row)
    return None


def all_phrases(conn) -> List[dict]:
    return [dict(r) for r in conn.execute("SELECT id, phrase, kind, target, uses, updated_at FROM smart_phrases ORDER BY updated_at DESC;")]


def forget(conn, pid: str) -> bool:
    return conn.execute("DELETE FROM smart_phrases WHERE id = ?;", (pid,)).rowcount > 0
