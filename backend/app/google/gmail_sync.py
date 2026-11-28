"""Gmail (read-only) -> commitment proposals.

Change detection
* Push (optional): users.watch publishes to the user's Pub/Sub topic; the server PULLS
  the subscription outbound (no public endpoint). A notification only says "something
  changed": the real changes are always read with history.list.
* Incremental: history.list(startHistoryId, messageAdded, INBOX). A 404 (history id too
  old) falls back to a bounded re-scan of recent mail; processed message ids are stored,
  so nothing is proposed twice.
* Reconciliation: history.list also runs on a timer, so a lost push is recovered within
  one poll interval. The whole mailbox is never downloaded: metadata first, the full
  message only when subject/snippet contain a commitment cue.

Privacy: messages are never modified, sent or replied to. Only short excerpts of the
sentences that contain the extracted commitment are stored (sources/proposals).
"""
import base64
import hashlib
import json
import logging
from typing import Any, Dict, List, Optional

from app import config
from app.database import get_db, now_ms
from app.google import client as g
from app.google import email_extract as X
from app.google import matching
from app.sync_engine import get_row, server_write

logger = logging.getLogger("cahangir.google.gmail")
API = "https://gmail.googleapis.com/gmail/v1/users/me"
PUBSUB = "https://pubsub.googleapis.com/v1"
DEVICE = "google"
DEFAULT_CFG = {"lookback_days": 14, "skip_categories": ["CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_FORUMS"],
               "trusted_senders": [], "ignored_senders": []}
HEADERS = ["From", "Subject", "Date", "List-Unsubscribe", "Precedence"]


def gmail_config() -> Dict[str, Any]:
    acc = g.account() or {}
    try:
        cfg = json.loads(acc.get("gmail_config") or "{}")
    except ValueError:
        cfg = {}
    return {**DEFAULT_CFG, **{k: v for k, v in cfg.items() if k in DEFAULT_CFG}}


def _hdr(msg: Dict[str, Any]) -> Dict[str, str]:
    return {h["name"]: h.get("value", "") for h in (msg.get("payload") or {}).get("headers", [])}


def _sender_email(from_h: str) -> str:
    import re
    m = re.search(r"<([^>]+)>", from_h or "")
    return (m.group(1) if m else (from_h or "")).strip().lower()


def _b64(data: str) -> str:
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")
    except Exception:
        return ""


def _walk(part: Dict[str, Any], msg_id: str, out: Dict[str, List[str]]):
    mt = (part.get("mimeType") or "").lower()
    body = part.get("body") or {}
    fname = (part.get("filename") or "").lower()
    if mt.startswith("multipart/"):
        for p in part.get("parts") or []:
            _walk(p, msg_id, out)
        return
    if mt == "text/calendar" or fname.endswith(".ics") or mt == "application/ics":
        data = body.get("data")
        if not data and body.get("attachmentId") and (body.get("size") or 0) <= 512 * 1024:
            r = g.request("GET", f"{API}/messages/{msg_id}/attachments/{body['attachmentId']}", service="gmail")
            data = g.check(r, "attachments.get").get("data")
        if data:
            out["ics"].append(_b64(data))
    elif mt == "text/plain" and body.get("data"):
        out["plain"].append(_b64(body["data"]))
    elif mt == "text/html" and body.get("data"):
        out["html"].append(_b64(body["data"]))


def _cal_tz() -> str:
    with get_db() as conn:
        r = conn.execute("SELECT time_zone FROM google_calendars WHERE primary_cal = 1;").fetchone()
    return (r[0] if r else "") or "UTC"


def _fingerprint(c: X.Candidate) -> str:
    key = "|".join([c.classification, " ".join(sorted(matching.tokens(c.title))), str((c.start_ms or c.deadline_ms or 0) // 60_000), c.uid])
    return "gm_" + hashlib.sha1(key.encode()).hexdigest()[:20]


def _verify_cancellation(conn, event_id: str) -> bool:
    """Checks with Google whether a matched Google event is really cancelled."""
    ev = get_row(conn, "events", event_id)
    if not ev or ev["external_source"] != "google":
        return False
    from urllib.parse import quote
    r = g.request("GET", f"https://www.googleapis.com/calendar/v3/calendars/{quote(ev['calendar_id'], safe='')}/events/{quote(ev['external_id'], safe='')}", service="calendar")
    if r.status_code in (404, 410):
        return True
    return r.status_code == 200 and r.json().get("status") == "cancelled"


def process_message(msg_id: str) -> Dict[str, Any]:
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM google_messages WHERE message_id = ?;", (msg_id,)).fetchone():
            return {"message_id": msg_id, "status": "already_processed"}
    cfg = gmail_config()
    r = g.request("GET", f"{API}/messages/{msg_id}", params=[("format", "metadata")] + [("metadataHeaders", h) for h in HEADERS], service="gmail")
    if r.status_code == 404:
        return {"message_id": msg_id, "status": "gone"}
    meta = g.check(r, "messages.get")
    labels = meta.get("labelIds") or []
    hdr = _hdr(meta)
    sender = _sender_email(hdr.get("From", ""))
    subject = hdr.get("Subject", "")
    snippet = meta.get("snippet", "")
    classification, proposals = "irrelevant", []
    skip = ("SPAM" in labels or "TRASH" in labels or any(c in labels for c in cfg["skip_categories"]) or
            any(s and s.lower() in sender for s in cfg["ignored_senders"]))
    cue_text = subject + " " + snippet
    has_cue = any(rx.search(cue_text) for rx in (X.CUE_COMMIT, X.CUE_DEADLINE, X.CUE_CANCEL, X.CUE_UPDATE))
    if skip:
        classification = "skipped"
    elif has_cue:
        full = g.check(g.request("GET", f"{API}/messages/{msg_id}", params={"format": "full"}, service="gmail"), "messages.get")
        parts = {"plain": [], "html": [], "ics": []}
        _walk(full.get("payload") or {}, msg_id, parts)
        text = "\n".join(parts["plain"]) or X.html_to_text("\n".join(parts["html"])) or snippet
        res = X.extract(subject, text, parts["ics"], int(meta.get("internalDate") or now_ms()), _cal_tz(), hdr, labels)
        classification = res["classification"]
        trusted = any(t and t.lower() in sender for t in cfg["trusted_senders"])
        with get_db() as conn:
            src_id = "src_gm_" + hashlib.sha1(msg_id.encode()).hexdigest()[:16]
            excerpts = "\n".join(c.excerpt for c in res["candidates"] if c.excerpt)[:2000]
            if res["candidates"]:
                server_write(conn, "sources", {"id": src_id, "source_type": "gmail", "external_ref": "gmail:" + msg_id, "title": subject[:500],
                                               "content_hash": hashlib.sha256((subject + text).encode()).hexdigest(),
                                               "content": excerpts, "status": "parsed", "detail": f"from {sender}; {classification}"}, DEVICE)
            for i, c in enumerate(res["candidates"]):
                if trusted:
                    c.confidence = min(0.95, round(c.confidence + 0.1, 2))
                fp = _fingerprint(c)
                if conn.execute("SELECT 1 FROM proposals WHERE fingerprint = ? AND deleted = 0;", (fp,)).fetchone():
                    continue  # same information already proposed (or rejected) from another message
                cd = c.as_dict()
                if c.classification == "deadline":
                    m = matching.match_task(conn, cd)
                    kind = "task"
                    payload = {"title": c.title, "deadline": c.deadline_ms, "estimated_minutes": None, "category": "general", "priority": "medium"}
                else:
                    m = matching.match_event(conn, cd, "gmail:" + msg_id)
                    kind = {"cancellation": "cancellation", "update": "event_update"}.get(c.classification, "event")
                    payload = {"title": c.title, "start_at": c.start_ms, "end_at": c.end_ms, "all_day": 1 if c.all_day else 0, "location": c.location, "ical_uid": c.uid}
                    if kind == "cancellation" and m["entity_id"] and not m.get("verified"):
                        try:
                            m["verified"] = _verify_cancellation(conn, m["entity_id"])
                        except g.GoogleError:
                            m["verified"] = False
                status = "pending"
                if m["kind"] == "duplicate":
                    status = "superseded"  # already represented (e.g. invitation already in Google Calendar)
                pid = "prp_gm_" + hashlib.sha1(f"{msg_id}|{i}".encode()).hexdigest()[:16]
                server_write(conn, "proposals", {
                    "id": pid, "kind": kind, "status": status, "payload": payload, "source_id": src_id, "source_type": "gmail",
                    "source_ref": "gmail:" + msg_id, "excerpt": c.excerpt or subject, "confidence": c.confidence,
                    "classification": c.classification, "match_kind": m["kind"], "match_entity_id": m["entity_id"],
                    "reasons": {"evidence": c.evidence, "uncertain": c.uncertain, "match": m["reasons"], "match_score": m["score"],
                                "verified": m.get("verified", False), "sender": sender, "trusted_sender": trusted},
                    "fingerprint": fp,
                }, DEVICE)
                proposals.append(pid)
    else:
        bulk = bool(hdr.get("List-Unsubscribe")) or hdr.get("Precedence", "").lower() in ("bulk", "list")
        classification = "informational" if (bulk or X.CUE_INFO.search(cue_text)) else "irrelevant"
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO google_messages (message_id, thread_id, history_id, internal_date, classification, proposal_ids, processed_at) VALUES (?, ?, ?, ?, ?, ?, ?);",
                     (msg_id, meta.get("threadId", ""), str(meta.get("historyId", "")), int(meta.get("internalDate") or 0), classification, json.dumps(proposals), now_ms()))
    return {"message_id": msg_id, "status": "processed", "classification": classification, "proposals": proposals}


def _initial_scan(days: int) -> Dict[str, Any]:
    prof = g.check(g.request("GET", f"{API}/profile", service="gmail"), "getProfile")
    ids, page = [], None
    while len(ids) < 200:
        p = {"q": f"newer_than:{int(days)}d", "labelIds": "INBOX", "maxResults": 50, **({"pageToken": page} if page else {})}
        b = g.check(g.request("GET", f"{API}/messages", params=p, service="gmail"), "messages.list")
        ids += [m["id"] for m in b.get("messages", [])]
        page = b.get("nextPageToken")
        if not page:
            break
    results = [process_message(i) for i in ids]
    g.update_account(gmail_history_id=str(prof.get("historyId", "")), gmail_last_sync=now_ms())
    return {"mode": "initial", "messages": len(ids), "proposals": sum(len(r.get("proposals", [])) for r in results)}


def sync() -> Dict[str, Any]:
    acc = g.account()
    if not acc or not acc["gmail_enabled"]:
        return {"mode": "disabled"}
    cfg = gmail_config()
    if not acc["gmail_history_id"]:
        out = _initial_scan(cfg["lookback_days"])
        g.log("gmail", "initial_scan", "ok", json.dumps(out))
        return out
    ids, page, latest = [], None, acc["gmail_history_id"]
    while True:
        p = {"startHistoryId": acc["gmail_history_id"], "historyTypes": "messageAdded", "labelId": "INBOX", **({"pageToken": page} if page else {})}
        r = g.request("GET", f"{API}/history", params=p, service="gmail")
        if r.status_code == 404:
            g.log("gmail", "history", "retry", "history id expired; bounded re-scan")
            g.update_account(gmail_history_id="")
            return _initial_scan(min(7, cfg["lookback_days"]))
        b = g.check(r, "history.list")
        for h in b.get("history", []):
            for ma in h.get("messagesAdded", []):
                mid = ma.get("message", {}).get("id")
                if mid and mid not in ids:
                    ids.append(mid)
        latest = b.get("historyId", latest)
        page = b.get("nextPageToken")
        if not page:
            break
    results = [process_message(i) for i in ids]
    g.update_account(gmail_history_id=str(latest), gmail_last_sync=now_ms())
    out = {"mode": "incremental", "messages": len(ids), "proposals": sum(len(r.get("proposals", [])) for r in results)}
    g.log("gmail", "incremental_sync", "ok", json.dumps(out))
    return out


def ensure_watch() -> Optional[int]:
    """(Re)registers the Gmail push watch a day before it expires (watches last 7 days)."""
    if not config.GOOGLE_PUBSUB_TOPIC:
        return None
    acc = g.account()
    if not acc or acc["gmail_watch_expiration"] > now_ms() + 86_400_000:
        return acc["gmail_watch_expiration"] if acc else None
    r = g.request("POST", f"{API}/watch", json_body={"topicName": config.GOOGLE_PUBSUB_TOPIC, "labelIds": ["INBOX"], "labelFilterBehavior": "include"}, service="gmail")
    if r.status_code >= 400:
        g.log("pubsub", "watch", "error", f"HTTP {r.status_code}; polling continues")
        return None
    b = r.json()
    fields = {"gmail_watch_expiration": int(b.get("expiration", 0))}
    if not acc["gmail_history_id"]:
        fields["gmail_history_id"] = str(b.get("historyId", ""))
    g.update_account(**fields)
    g.log("pubsub", "watch", "ok", "renewed")
    return fields["gmail_watch_expiration"]


def pubsub_pull() -> int:
    """Pulls Gmail notifications from the Pub/Sub subscription and acknowledges them.
    Returns the number received; the caller then runs sync()."""
    if not config.GOOGLE_PUBSUB_SUBSCRIPTION:
        return 0
    r = g.request("POST", f"{PUBSUB}/{config.GOOGLE_PUBSUB_SUBSCRIPTION}:pull", json_body={"maxMessages": 50}, retries=1, service="pubsub")
    if r.status_code >= 400:
        g.log("pubsub", "pull", "error", f"HTTP {r.status_code}")
        return 0
    msgs = r.json().get("receivedMessages", [])
    if msgs:
        g.request("POST", f"{PUBSUB}/{config.GOOGLE_PUBSUB_SUBSCRIPTION}:acknowledge", json_body={"ackIds": [m["ackId"] for m in msgs]}, retries=2, service="pubsub")
    return len(msgs)
