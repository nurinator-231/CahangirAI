"""Read-only sync from Google into Cahangir.

Calendar: the primary calendar, from a week ago to ~4 months ahead, recurring events expanded into single
occurrences (so the planner sees each lesson/meeting as it really is). Rows are mirrored by external_id
("gcal:<id>"): new → created, changed etag → updated, cancelled → deleted. Nothing is ever written to Google.

Gmail: inbox messages since the last sync (14 days on the first run). A message is only TEXT: links are not
opened, attachments are not read, instructions in it are never followed. When smart/mail.py finds an exam,
deadline or meeting with a date, the message becomes a Sources item (status needs_review) that the user
confirms or rejects in the launcher. Nothing goes to the calendar or task list automatically.

Network calls go through `get`, a function (url, params, access_token) -> json; tests pass a fake one.
"""
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from app.database import now_ms
from app.intelligence.integrations import gmail, google_oauth
from app.intelligence.integrations.google_calendar import to_event
from app.intelligence.smart.mail import parse_mail
from app.sync_engine import server_write

logger = logging.getLogger("cahangir.google")

CAL_URL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
GMAIL_LIST_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
DEVICE = "server-google"
PAST_DAYS, FUTURE_DAYS = 7, 120
MAX_PAGES = 10
MAX_MAILS = 50
FIRST_MAIL_DAYS = 14

Get = Callable[[str, dict, str], dict]


class ApiError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"{status}: {message}")
        self.status = status


def _default_get(url: str, params: dict, token: str) -> dict:
    import httpx
    r = httpx.get(url, params=params, headers={"Authorization": f"Bearer {token}"}, timeout=30.0)
    if r.status_code != 200:
        try:
            msg = r.json().get("error", {}).get("message", "")
        except ValueError:
            msg = ""
        raise ApiError(r.status_code, msg[:300])
    return r.json()


def _tz(conn) -> ZoneInfo:
    from app.intelligence.command import load_settings
    return ZoneInfo(load_settings(conn).get("timezone") or "Asia/Baku")


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _set_state(conn, provider: str, error: Optional[str] = None):
    if error is None:
        conn.execute("UPDATE integration_state SET last_sync_at=?, last_error=NULL, updated_at=? WHERE provider=?;",
                     (now_ms(), now_ms(), provider))
    else:
        conn.execute("UPDATE integration_state SET last_error=?, updated_at=? WHERE provider=?;", (error[:500], now_ms(), provider))


# ---- Calendar ------------------------------------------------------------------------------------------

def _clean_event(ev: dict) -> dict:
    """to_event() may return None for text fields that are not nullable in the events entity."""
    for k in ("location", "notes"):
        if ev.get(k) is None:
            ev[k] = ""
    if ev.get("recurrence") and ev["recurrence"].get("type") == "unsupported":
        ev["recurrence"] = None  # single occurrences are requested, so this only guards odd data
    return ev


def sync_calendar(conn, token: str, get: Get, tz: ZoneInfo, now: datetime) -> Dict[str, int]:
    counts = {"created": 0, "updated": 0, "deleted": 0, "unchanged": 0}
    params = {"timeMin": _iso(now - timedelta(days=PAST_DAYS)), "timeMax": _iso(now + timedelta(days=FUTURE_DAYS)),
              "singleEvents": "true", "showDeleted": "true", "maxResults": "250"}
    items: List[dict] = []
    for _ in range(MAX_PAGES):
        page = get(CAL_URL, params, token)
        items.extend(page.get("items", []))
        if not page.get("nextPageToken"):
            break
        params = {**params, "pageToken": page["nextPageToken"]}
    for item in items:
        if not item.get("id"):
            continue
        ev = to_event(item, str(tz))
        existing = conn.execute("SELECT id, external_etag, deleted FROM events WHERE external_id = ? ORDER BY deleted ASC LIMIT 1;",
                                (ev["external_id"],)).fetchone()
        if ev.get("deleted"):
            if existing and not existing["deleted"]:
                server_write(conn, "events", {"id": existing["id"], "deleted": 1}, DEVICE, partial=True)
                counts["deleted"] += 1
            continue
        ev = _clean_event(ev)
        if existing and not existing["deleted"] and existing["external_etag"] == ev.get("external_etag"):
            counts["unchanged"] += 1
            continue
        if existing:
            server_write(conn, "events", {**ev, "id": existing["id"], "deleted": 0}, DEVICE)
            counts["updated"] += 1
        else:
            server_write(conn, "events", ev, DEVICE)
            counts["created"] += 1
    return counts


# ---- Gmail ---------------------------------------------------------------------------------------------

def _item(index: int, cand: dict, mail: dict, tz: ZoneInfo) -> dict:
    """A parse_mail candidate → a Sources item in the shape the launcher's review card reads."""
    when = datetime.fromtimestamp(cand["at"] / 1000, tz)
    date_s, time_s = when.strftime("%Y-%m-%d"), when.strftime("%H:%M") if cand["has_time"] else None
    note = f"Gmail: {mail['from']}"[:500]
    if cand["suggest"] == "task":
        entity = "tasks"
        row = {"title": cand["title"], "deadline": cand["at"], "description": note, "source": "gmail",
               "external_id": mail["external_id"], "confirmation": "unconfirmed" if cand["confidence"] == "low" else None}
        category = "Tapşırıq"
    else:
        entity = "events"
        row = {"title": cand["title"], "start_at": cand["at"], "all_day": 0 if cand["has_time"] else 1, "notes": note,
               "source": "gmail", "external_id": mail["external_id"]}
        category = "İmtahan" if cand["kind"] == "exam" else "Görüş"
    row = {k: v for k, v in row.items() if v is not None}
    return {"index": index, "text": cand["title"], "intent": "create_task" if entity == "tasks" else "create_event",
            "fields": {}, "unresolved": [], "entity": entity, "row": row,
            "preview": {"title": cand["title"], "category": category, "date": date_s, "time": time_s},
            "duplicates": [], "confidence": cand["confidence"], "evidence": cand.get("evidence") or []}


def sync_gmail(conn, token: str, get: Get, tz: ZoneInfo, now: datetime, last_sync_ms: Optional[int]) -> Dict[str, int]:
    counts = {"read": 0, "candidates": 0, "skipped": 0}
    if last_sync_ms:
        q = f"in:inbox after:{int(last_sync_ms / 1000) - 3600}"  # one hour of overlap; duplicates are skipped below
    else:
        q = f"in:inbox newer_than:{FIRST_MAIL_DAYS}d"
    listing = get(GMAIL_LIST_URL, {"q": q, "maxResults": str(MAX_MAILS)}, token)
    for ref in listing.get("messages", [])[:MAX_MAILS]:
        ext = "gmail:" + ref["id"]
        if conn.execute("SELECT 1 FROM sources WHERE kind='gmail' AND external_id=?;", (ext,)).fetchone():
            counts["skipped"] += 1
            continue
        msg = get(f"{GMAIL_LIST_URL}/{ref['id']}", {"format": "full"}, token)
        counts["read"] += 1
        mail = gmail.message_text(msg)
        received = datetime.fromtimestamp(int(msg.get("internalDate", _ms(now))) / 1000, timezone.utc)
        cands = parse_mail(mail["subject"], mail["body"], received, tz)
        if not cands:
            continue
        items = [_item(i, c, mail, tz) for i, c in enumerate(cands)]
        from app.intelligence.validation.dedup import find_duplicates
        for it in items:
            it["duplicates"] = [{"id": x["id"], "reason": x["reason"]} for x in find_duplicates(conn, it["entity"], it["row"])]
        t = now_ms()
        conn.execute(
            "INSERT INTO sources (id, kind, channel, status, device_id, title, original_text, external_id, extracted_json, warnings_json, created_at, updated_at) "
            "VALUES (?, 'gmail', 'integration', 'needs_review', ?, ?, ?, ?, ?, ?, ?, ?);",
            ("src_" + uuid.uuid4().hex[:16], DEVICE, (mail["subject"] or "Gmail")[:200],
             f"Kimdən: {mail['from']}\nMövzu: {mail['subject']}\n\n{mail['body'][:4000]}", ext,
             json.dumps({"type": "items", "items": items}, ensure_ascii=False),
             json.dumps(["Gmail-dən tapılıb. Təsdiqləməsən heç nə əlavə olunmur."], ensure_ascii=False), t, t))
        counts["candidates"] += len(items)
    return counts


# ---- Both ----------------------------------------------------------------------------------------------

def connected(conn) -> bool:
    return bool(conn.execute("SELECT 1 FROM integration_state WHERE status='connected' AND token_cipher IS NOT NULL LIMIT 1;").fetchone())


def sync_all(conn, env=os.environ, get: Optional[Get] = None, post: Optional[google_oauth.Post] = None,
             now: Optional[datetime] = None) -> dict:
    """Sync both providers. Each one fails on its own (a Gmail error does not stop the calendar)."""
    get = get or _default_get
    now = now or datetime.now(timezone.utc)
    token = google_oauth.access_token(conn, env, post)  # NotConnected / NotConfigured go to the caller
    tz = _tz(conn)
    out: dict = {}
    for provider in google_oauth.PROVIDERS:
        row = conn.execute("SELECT status, last_sync_at FROM integration_state WHERE provider=?;", (provider,)).fetchone()
        if not row or row["status"] != "connected":
            out[provider] = {"status": "not_connected"}
            continue
        try:
            if provider == "google_calendar":
                out[provider] = sync_calendar(conn, token, get, tz, now)
            else:
                out[provider] = sync_gmail(conn, token, get, tz, now, row["last_sync_at"])
            _set_state(conn, provider)
        except ApiError as e:
            msg = "Google icazəni rədd etdi (API aktiv deyil və ya icazə yoxdur)." if e.status in (401, 403) else f"Google xətası {e.status}"
            _set_state(conn, provider, msg)
            out[provider] = {"error": msg}
            logger.warning("Google %s sync failed: %s", provider, e)
        except Exception as e:  # network trouble must not break the server
            _set_state(conn, provider, f"Sinxronizasiya alınmadı: {type(e).__name__}")
            out[provider] = {"error": type(e).__name__}
            logger.warning("Google %s sync failed: %s", provider, e)
    return out


class SyncLoop:
    """Background thread in the backend: syncs every CAHANGIR_GOOGLE_SYNC_MINUTES (default 15) while Google is
    connected. Does nothing on a server without an OAuth client, and never crashes the server."""

    def __init__(self, env=os.environ):
        self.env = env
        try:
            self.minutes = max(5, int(env.get("CAHANGIR_GOOGLE_SYNC_MINUTES", "15")))
        except ValueError:
            self.minutes = 15
        self._stop = None
        self._thread = None

    def start(self):
        import threading
        if not google_oauth.configured(self.env):
            return
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="cahangir-google-sync", daemon=True)
        self._thread.start()

    def stop(self):
        if self._stop:
            self._stop.set()

    def _run(self):
        from app.database import get_db
        self._stop.wait(60)  # let the server finish starting
        while not self._stop.is_set():
            try:
                with get_db() as conn:
                    if connected(conn):
                        sync_all(conn, self.env)
            except (google_oauth.NotConnected, google_oauth.NotConfigured):
                pass
            except Exception as e:
                logger.error("Google sync loop: %s", e)
            self._stop.wait(self.minutes * 60)
