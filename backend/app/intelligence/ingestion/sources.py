"""Sources inbox: RECEIVE → IDENTIFY → EXTRACT → NORMALIZE → CLASSIFY → VALIDATE → DEDUPLICATE →
(user) APPROVE → IMPORT → SYNC.

Nothing is imported without the user's confirmation. Files are untrusted: size and type are checked from
the bytes (magic numbers), names are never used as paths, nothing inside a file is executed, and files are
stored by content hash under DATA_DIR/sources/.
"""
import base64
import hashlib
import json
import re
import shutil
import subprocess
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from app.config import DATA_DIR
from app.database import now_ms
from app.entities import ENTITIES
from app.intelligence.command import CommandService, load_settings
from app.intelligence.common.confidence import State
from app.intelligence.interpret import interpret
from app.intelligence.learning import vocabulary
from app.intelligence.ocr.engines import OcrUnavailable, default_engine
from app.intelligence.ocr.table import extract_timetable
from app.intelligence.validation.dedup import find_duplicates
from app.sync_engine import server_write

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 20_000
MAX_ITEMS = 100
MAGIC = [(b"\x89PNG\r\n\x1a\n", "image/png", "image"), (b"\xff\xd8\xff", "image/jpeg", "image"), (b"%PDF-", "application/pdf", "pdf")]
STORE = DATA_DIR / "sources"


class SourceError(ValueError):
    pass


def sniff(data: bytes) -> Tuple[str, str]:
    for magic, mime, kind in MAGIC:
        if data.startswith(magic):
            return mime, kind
    try:
        data.decode("utf-8")
        return "text/plain", "txt"
    except UnicodeDecodeError:
        raise SourceError("Bu fayl növü dəstəklənmir (PNG, JPG, PDF və ya mətn).")


def _row(conn, sid):
    r = conn.execute("SELECT * FROM sources WHERE id = ?;", (sid,)).fetchone()
    return _public(dict(r)) if r else None


def _public(r: dict) -> dict:
    for k in ("extracted_json", "warnings_json", "imported_json"):
        v = r.pop(k, None)
        r[k.replace("_json", "")] = json.loads(v) if v else None
    return r


def lines_to_items(conn, text: str, device_id: str, now: datetime) -> Tuple[List[dict], List[str]]:
    """Each meaningful line (or sentence) is interpreted on its own; a date alone never makes an event."""
    text, _ = vocabulary.apply(conn, text)
    parts = [p.strip(" -•*\t") for p in re.split(r"[\n\r]+|(?<=[.!?])\s+(?=[A-ZƏÖÜŞÇĞİ])", text) if p.strip(" -•*\t")]
    items, warnings = [], []
    svc = CommandService(conn, device_id, load_settings(conn).get("timezone"), now)
    for p in parts[:MAX_ITEMS]:
        d = interpret(p, now)
        if d.intent.value in ("unknown", "cancel", "confirm") or d.intent.value.startswith("query") or d.intent.value in ("replan", "search"):
            continue
        item = {"index": len(items), "text": p, "intent": d.intent.value, "fields": {k: v.to_dict() for k, v in d.fields.items()},
                "unresolved": d.unresolved(), "entity": None, "row": None, "duplicates": []}
        if not item["unresolved"]:
            try:
                entity, row, preview = svc._build(d)
            except ValueError as e:
                item["unresolved"] = ["date"]
                item["error"] = str(e)
                entity = None
            if entity:
                item.update(entity=entity, row=row, preview=preview,
                            duplicates=[{"id": x["id"], "reason": x["reason"]} for x in find_duplicates(conn, entity, row)])
        items.append(item)
    if len(parts) > MAX_ITEMS:
        warnings.append(f"Yalnız ilk {MAX_ITEMS} sətir işləndi.")
    if not items:
        warnings.append("Tapşırıq, görüş və ya tarix tapılmadı.")
    return items, warnings


def create_text(conn, device_id: str, text: str, title: str = "", now: Optional[datetime] = None) -> dict:
    if len(text) > MAX_TEXT_CHARS:
        raise SourceError(f"Mətn çox uzundur (ən çox {MAX_TEXT_CHARS} simvol).")
    now = now or datetime.now(ZoneInfo(load_settings(conn).get("timezone")))
    items, warnings = lines_to_items(conn, text, device_id, now)
    sid = "src_" + uuid.uuid4().hex[:16]
    t = now_ms()
    conn.execute("INSERT INTO sources (id, kind, channel, status, device_id, title, original_text, extracted_json, warnings_json, created_at, updated_at) "
                 "VALUES (?, 'text', 'upload', 'needs_review', ?, ?, ?, ?, ?, ?, ?);",
                 (sid, device_id, (title or text[:60]).strip(), text, json.dumps({"type": "items", "items": items}, ensure_ascii=False),
                  json.dumps(warnings, ensure_ascii=False), t, t))
    return _row(conn, sid)


def create_file(conn, device_id: str, file_name: str, data_b64: str, purpose: str = "auto", now: Optional[datetime] = None) -> dict:
    try:
        data = base64.b64decode(data_b64, validate=True)
    except Exception:
        raise SourceError("Fayl məzmunu base64 deyil.")
    if not data:
        raise SourceError("Fayl boşdur.")
    if len(data) > MAX_FILE_BYTES:
        raise SourceError("Fayl 10 MB-dan böyükdür.")
    mime, kind = sniff(data)
    sha = hashlib.sha256(data).hexdigest()
    dup = conn.execute("SELECT id FROM sources WHERE file_sha256 = ? AND status != 'rejected';", (sha,)).fetchone()
    if dup:
        out = _row(conn, dup[0])
        out["duplicate_of"] = dup[0]
        return out
    STORE.mkdir(parents=True, exist_ok=True)
    ext = {"image/png": "png", "image/jpeg": "jpg", "application/pdf": "pdf", "text/plain": "txt"}[mime]
    path = STORE / f"{sha}.{ext}"          # name from the hash only: no path traversal
    path.write_bytes(data)
    safe_name = re.sub(r"[^\w.\- ()əöüşçğıİƏÖÜŞÇĞ]", "_", (file_name or "file").split("/")[-1].split("\\")[-1])[:120]
    now = now or datetime.now(ZoneInfo(load_settings(conn).get("timezone")))
    extracted, warnings, status, error, text = None, [], "needs_review", None, None
    try:
        if kind == "image":
            engine = default_engine()
            words = engine.words(str(path))
            tt = extract_timetable(words)
            text = " ".join(w.text for w in words)[:MAX_TEXT_CHARS]
            if tt["lessons"] or purpose == "timetable":
                extracted = {"type": "timetable", "lessons": tt["lessons"], "engine": engine.name}
                warnings += tt["warnings"]
            else:
                items, w = lines_to_items(conn, text, device_id, now)
                extracted, warnings = {"type": "items", "items": items}, warnings + w
        elif kind == "pdf":
            text = _pdf_text(path)
            items, w = lines_to_items(conn, text, device_id, now)
            extracted, warnings = {"type": "items", "items": items}, w
        else:
            text = data.decode("utf-8")[:MAX_TEXT_CHARS]
            items, w = lines_to_items(conn, text, device_id, now)
            extracted, warnings = {"type": "items", "items": items}, w
    except (OcrUnavailable, SourceError) as e:
        status, error = "failed", str(e)
        if purpose == "timetable":
            extracted = {"type": "timetable", "lessons": [], "engine": "none"}
            status = "needs_review"
            warnings.append("Şəkildən oxuma (OCR) serverdə quraşdırılmayıb: dərsləri əl ilə daxil edin.")
    sid = "src_" + uuid.uuid4().hex[:16]
    t = now_ms()
    conn.execute("INSERT INTO sources (id, kind, channel, status, device_id, title, original_text, file_name, file_sha256, file_size, mime, "
                 "extracted_json, warnings_json, error, created_at, updated_at) VALUES (?, ?, 'upload', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
                 (sid, kind, status, device_id, safe_name, text, safe_name, sha, len(data), mime,
                  json.dumps(extracted, ensure_ascii=False) if extracted else None, json.dumps(warnings, ensure_ascii=False), error, t, t))
    return _row(conn, sid)


def _pdf_text(path) -> str:
    binary = shutil.which("pdftotext")
    if not binary:
        raise SourceError("PDF-dən mətn çıxarmaq üçün serverdə pdftotext (poppler-utils) yoxdur.")
    proc = subprocess.run([binary, "-layout", "-l", "20", str(path), "-"], capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise SourceError("PDF oxunmadı.")
    return proc.stdout[:MAX_TEXT_CHARS]


def reject(conn, sid: str) -> bool:
    return conn.execute("UPDATE sources SET status='rejected', updated_at=? WHERE id=? AND status IN ('needs_review','failed','extracted');",
                        (now_ms(), sid)).rowcount > 0


def confirm_items(conn, sid: str, device_id: str, items: List[dict]) -> dict:
    """items: [{"index": i, "entity": ..., "row": {...}}] as the user corrected them. Only these are imported.
    A title the user corrected teaches the vocabulary (bounded, logged, reversible)."""
    src = conn.execute("SELECT * FROM sources WHERE id = ?;", (sid,)).fetchone()
    if not src:
        raise KeyError(sid)
    if src["status"] in ("imported", "rejected"):
        raise SourceError("Bu mənbə artıq işlənib.")
    proposed = {i["index"]: i for i in (json.loads(src["extracted_json"] or "{}").get("items") or [])}
    imported: Dict[str, List[str]] = {}
    for it in items[:MAX_ITEMS]:
        entity, row = it.get("entity"), dict(it.get("row") or {})
        if entity not in ("tasks", "events", "reminders", "birthdays", "holidays", "memories"):
            raise SourceError(f"naməlum növ: {entity}")
        row.pop("id", None)
        row.setdefault("source", "import")
        row.pop("source_ref", None)
        if "source_ref" in ENTITIES[entity].fields:
            row["source_ref"] = sid
        if entity in ("reminders", "birthdays") and not row.get("notify_devices"):
            row["notify_devices"] = [device_id]
        saved = server_write(conn, entity, row, device_id)
        imported.setdefault(entity, []).append(saved["id"])
        before = proposed.get(it.get("index"), {}).get("row") or {}
        for key in ("title", "person", "text"):
            if before.get(key) and row.get(key) and before[key] != row[key]:
                vocabulary.learn_correction(conn, before[key], row[key], "phrase")
    conn.execute("UPDATE sources SET status='imported', imported_json=?, updated_at=? WHERE id=?;",
                 (json.dumps(imported), now_ms(), sid))
    return _row(conn, sid)


def _first_on(day: date, weekday: int) -> date:
    return day + timedelta(days=(weekday - day.isoweekday()) % 7)


def confirm_timetable(conn, sid: Optional[str], device_id: str, title: str, lessons: List[dict],
                      semester_start: str, semester_end: Optional[str] = None) -> dict:
    """Creates a new schedule version: one header + one weekly event per lesson (with schedule_id).
    The previous active version of the same title is kept but deactivated, and its lessons end the day
    before the new version starts; nothing is deleted."""
    tz = ZoneInfo(load_settings(conn).get("timezone"))
    start_d = date.fromisoformat(semester_start)
    end_d = date.fromisoformat(semester_end) if semester_end else None
    if end_d and end_d < start_d:
        raise SourceError("Semestrin sonu başlanğıcından əvvəldir.")
    if not lessons:
        raise SourceError("Heç bir dərs yoxdur.")
    to_ms = lambda d, hm="00:00": int(datetime.combine(d, datetime.strptime(hm, "%H:%M").time(), tz).timestamp() * 1000)
    old = conn.execute("SELECT * FROM schedules WHERE deleted = 0 AND active = 1 AND title = ?;", (title,)).fetchone()
    header = server_write(conn, "schedules", {
        "title": title, "kind": "university", "semester_start": to_ms(start_d), "semester_end": to_ms(end_d, "23:59") if end_d else None,
        "version": (old["version"] + 1) if old else 1, "active": 1, "replaces": old["id"] if old else None,
        "source": "timetable", "source_ref": sid}, device_id)
    if old:
        server_write(conn, "schedules", {"id": old["id"], "active": 0}, device_id, partial=True)
        cut = to_ms(start_d) - 1
        for ev in conn.execute("SELECT id FROM events WHERE deleted = 0 AND schedule_id = ?;", (old["id"],)).fetchall():
            server_write(conn, "events", {"id": ev["id"], "valid_until": cut}, device_id, partial=True)
    ids = []
    for les in lessons[:200]:
        wd = int(les["weekday"])
        if not 1 <= wd <= 7 or not re.fullmatch(r"\d{2}:\d{2}", les.get("start", "")) or not re.fullmatch(r"\d{2}:\d{2}", les.get("end", "")) \
                or les["start"] >= les["end"] or not (les.get("title") or "").strip():
            raise SourceError(f"Dərs düzgün deyil: {les}")
        first = _first_on(start_d, wd)
        ev = server_write(conn, "events", {
            "title": les["title"].strip(), "start_at": to_ms(first, les["start"]), "end_at": to_ms(first, les["end"]),
            "recurrence": {"type": "weekly"}, "source": "timetable", "confirmed": 1, "time_behavior": "BUSY",
            "schedule_id": header["id"], "valid_from": to_ms(start_d), "valid_until": to_ms(end_d, "23:59") if end_d else None,
            "room": les.get("room") or None, "teacher": les.get("teacher") or None, "source_ref": sid,
            "notes": les.get("kind") or ""}, device_id)
        ids.append(ev["id"])
    if sid:
        conn.execute("UPDATE sources SET status='imported', imported_json=?, updated_at=? WHERE id=?;",
                     (json.dumps({"schedules": [header["id"]], "events": ids}), now_ms(), sid))
    return {"schedule": header, "events": ids, "replaced": old["id"] if old else None}


def diff_timetable(conn, title: str, lessons: List[dict]) -> dict:
    """Compares proposed lessons with the active version: added / removed / changed (time or room)."""
    old = conn.execute("SELECT id FROM schedules WHERE deleted = 0 AND active = 1 AND title = ?;", (title,)).fetchone()
    if not old:
        return {"added": lessons, "removed": [], "changed": [], "previous": None}
    tz = ZoneInfo(load_settings(conn).get("timezone"))
    cur = []
    for ev in conn.execute("SELECT * FROM events WHERE deleted = 0 AND schedule_id = ?;", (old["id"],)):
        s = datetime.fromtimestamp(ev["start_at"] / 1000, tz)
        e = datetime.fromtimestamp((ev["end_at"] or ev["start_at"] + 3600_000) / 1000, tz)
        cur.append({"weekday": s.isoweekday(), "start": f"{s:%H:%M}", "end": f"{e:%H:%M}", "title": ev["title"], "room": ev["room"] or ""})
    key = lambda l: (int(l["weekday"]), l["title"].strip().lower())
    a, b = {key(l): l for l in cur}, {key(l): l for l in lessons}
    changed = [{"before": a[k], "after": b[k]} for k in a.keys() & b.keys()
               if (a[k]["start"], a[k]["end"], a[k].get("room") or "") != (b[k]["start"], b[k]["end"], b[k].get("room") or "")]
    return {"added": [b[k] for k in b.keys() - a.keys()], "removed": [a[k] for k in a.keys() - b.keys()], "changed": changed,
            "previous": old["id"]}


def list_sources(conn, status: Optional[str] = None, limit: int = 100) -> List[dict]:
    q, p = "SELECT * FROM sources", []
    if status:
        q += " WHERE status = ?"
        p.append(status)
    q += " ORDER BY created_at DESC LIMIT ?;"
    p.append(limit)
    out = []
    for r in conn.execute(q, p):
        d = _public(dict(r))
        d.pop("original_text", None)  # list view stays small; the detail endpoint returns it
        out.append(d)
    return out


def get_source(conn, sid: str) -> Optional[dict]:
    return _row(conn, sid)
