"""Google Calendar <-> Cahangir events.

Reliability model
* Initial full sync per selected calendar, then incremental sync with the persistent
  `nextSyncToken`. HTTP 410 (token invalidated) clears the token and performs a new full
  sync; rows are keyed by (calendar, Google event id), so a full re-sync never creates
  duplicates.
* Push channels are used only when a public HTTPS webhook (relay) is configured; they
  merely trigger an incremental sync. Periodic incremental sync always runs as the
  fallback, so a lost notification is recovered within one poll interval.
* Google is the source of truth for events that live in Google. A Cahangir edit of such
  an event is written back only when calendar writing is enabled, with the event's ETag
  (If-Match): if Google changed it meanwhile (412) Google's version is kept and the local
  edit is preserved in sync_conflicts — an outdated version never overwrites a newer one.
* Every applied change goes through server_write, so devices receive it through the
  normal revision-based sync. Changes that touch planned work sessions create a
  `proposals` notice (classification calendar_change) for the planner to re-plan.
"""
import hashlib
import json
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from app import config
from app.database import get_db, now_ms
from app.google import client as g
from app.sync_engine import _record_conflict, get_row, server_write

logger = logging.getLogger("cahangir.google.calendar")
API = "https://www.googleapis.com/calendar/v3"
DEVICE = "google"  # origin_device of rows written by the integration
MIN = 60_000


def _q(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="")


# ---------------------------------------------------------------- calendars
def discover_calendars() -> List[Dict[str, Any]]:
    items, page = [], None
    while True:
        r = g.request("GET", f"{API}/users/me/calendarList", params={"maxResults": 250, **({"pageToken": page} if page else {})}, service="calendar")
        b = g.check(r, "calendarList.list")
        items += b.get("items", [])
        page = b.get("nextPageToken")
        if not page:
            break
    with get_db() as conn:
        first = conn.execute("SELECT COUNT(*) FROM google_calendars;").fetchone()[0] == 0
        for c in items:
            primary = 1 if c.get("primary") else 0
            conn.execute(
                """INSERT INTO google_calendars (calendar_id, summary, access_role, time_zone, primary_cal, selected)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(calendar_id) DO UPDATE SET summary = excluded.summary, access_role = excluded.access_role,
                     time_zone = excluded.time_zone, primary_cal = excluded.primary_cal;""",
                (c["id"], c.get("summaryOverride") or c.get("summary", ""), c.get("accessRole", ""), c.get("timeZone", ""), primary,
                 1 if (first and primary) else 0),
            )
        rows = [dict(r) for r in conn.execute("SELECT calendar_id, summary, access_role, time_zone, primary_cal, selected, last_sync, status, status_detail FROM google_calendars ORDER BY primary_cal DESC, summary;")]
    g.log("calendar", "discover", "ok", f"{len(items)} calendars")
    return rows


def set_selected(calendar_id: str, selected: bool) -> bool:
    with get_db() as conn:
        cur = conn.execute("UPDATE google_calendars SET selected = ? WHERE calendar_id = ?;", (1 if selected else 0, calendar_id))
        if not selected:
            conn.execute("UPDATE google_calendars SET sync_token = '' WHERE calendar_id = ?;", (calendar_id,))
        return cur.rowcount > 0


# ---------------------------------------------------------------- mapping
def _tz(name: str):
    try:
        return ZoneInfo(name) if name else timezone.utc
    except Exception:
        return timezone.utc


def _to_ms(t: Optional[Dict[str, Any]], cal_tz: str) -> Optional[int]:
    if not t:
        return None
    if t.get("dateTime"):
        dt = datetime.fromisoformat(t["dateTime"].replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_tz(t.get("timeZone") or cal_tz))
        return int(dt.timestamp() * 1000)
    if t.get("date"):
        d = datetime.fromisoformat(t["date"]).replace(tzinfo=_tz(t.get("timeZone") or cal_tz))
        return int(d.timestamp() * 1000)
    return None


def _ics_time_to_ms(value: str, tzid: Optional[str], cal_tz: str) -> Optional[int]:
    value = value.strip()
    try:
        if len(value) == 8:
            dt = datetime.strptime(value, "%Y%m%d").replace(tzinfo=_tz(tzid or cal_tz))
        elif value.endswith("Z"):
            dt = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        else:
            dt = datetime.strptime(value, "%Y%m%dT%H%M%S").replace(tzinfo=_tz(tzid or cal_tz))
    except ValueError:
        return None
    return int(dt.timestamp() * 1000)


def recurrence_to_json(lines: Optional[List[str]], cal_tz: str) -> Optional[Dict[str, Any]]:
    """Google `recurrence` lines -> {"type":"rrule","rrule":..,"exdates":[ms]} (RDATE is not
    supported and is reported in `unsupported`)."""
    if not lines:
        return None
    out: Dict[str, Any] = {"type": "rrule", "rrule": "", "exdates": []}
    for line in lines:
        head, _, val = line.partition(":")
        name = head.split(";")[0].upper()
        params = dict(p.split("=", 1) for p in head.split(";")[1:] if "=" in p)
        if name == "RRULE" and not out["rrule"]:
            out["rrule"] = val
        elif name == "EXDATE":
            for v in val.split(","):
                ms = _ics_time_to_ms(v, params.get("TZID"), cal_tz)
                if ms is not None:
                    out["exdates"].append(ms)
        elif name in ("RDATE", "RRULE"):
            out.setdefault("unsupported", []).append(name)
    return out if out["rrule"] else None


def cahangir_id(calendar_id: str, google_id: str) -> str:
    return "evt_g_" + hashlib.sha1(f"{calendar_id}|{google_id}".encode()).hexdigest()[:16]


def map_event(ge: Dict[str, Any], cal: Dict[str, Any]) -> Dict[str, Any]:
    cal_tz = cal.get("time_zone") or ""
    start = _to_ms(ge.get("start"), cal_tz)
    end = _to_ms(ge.get("end"), cal_tz)
    status = ge.get("status", "confirmed")
    self_att = next((a for a in ge.get("attendees", []) or [] if a.get("self")), None)
    if self_att and self_att.get("responseStatus") == "declined":
        status = "cancelled"  # the user is not attending: not a commitment
    elif self_att and self_att.get("responseStatus") in ("needsAction", "tentative") and status == "confirmed":
        status = "tentative"
    rec = recurrence_to_json(ge.get("recurrence"), cal_tz)
    d = {
        "title": (ge.get("summary") or "(busy)")[:500],
        "start_at": start or 0, "end_at": end, "all_day": 1 if (ge.get("start") or {}).get("date") else 0,
        "location": (ge.get("location") or "")[:500], "notes": (ge.get("description") or "")[:10000],
        "recurrence": json.dumps(rec, separators=(",", ":")) if rec else None,
        "source": "google", "confirmed": 1, "status": status if status in ("confirmed", "tentative", "cancelled") else "confirmed",
        "external_source": "google", "external_id": ge["id"], "calendar_id": cal["calendar_id"],
        "ical_uid": (ge.get("iCalUID") or "")[:500], "etag": (ge.get("etag") or "")[:200],
        "source_ref": f"gcal:{cal['calendar_id']}:{ge['id']}"[:500],
    }
    if ge.get("recurringEventId"):
        d["recurring_event_id"] = cahangir_id(cal["calendar_id"], ge["recurringEventId"])
        d["original_start"] = _to_ms(ge.get("originalStartTime"), cal_tz)
    return d


# ---------------------------------------------------------------- applying changes
def _find_row(conn, cal_id: str, google_id: str) -> Optional[Dict[str, Any]]:
    r = conn.execute("SELECT * FROM events WHERE external_source = 'google' AND external_id = ? AND calendar_id = ? ORDER BY deleted, updated_at DESC LIMIT 1;",
                     (google_id, cal_id)).fetchone()
    return dict(r) if r else None


def _impact(conn, before: Optional[Dict[str, Any]], after: Dict[str, Any], change: str):
    """Records a planner notice when a calendar change affects planned work sessions, and
    keeps the event's reminder consistent (moved -> due moved; cancelled -> tombstoned)."""
    now = now_ms()
    ev_id = after["id"]
    if change in ("cancelled", "deleted"):
        for r in conn.execute("SELECT id FROM reminders WHERE event_id = ? AND deleted = 0 AND done = 0;", (ev_id,)).fetchall():
            server_write(conn, "reminders", {"id": r["id"], "deleted": 1}, DEVICE, partial=True)
    elif change == "moved" and before and before.get("start_at"):
        for r in conn.execute("SELECT id, due FROM reminders WHERE event_id = ? AND deleted = 0 AND done = 0 AND repeat IS NULL;", (ev_id,)).fetchall():
            if r["due"] is not None:
                server_write(conn, "reminders", {"id": r["id"], "due": r["due"] + (after["start_at"] - before["start_at"]), "snooze": None}, DEVICE, partial=True)
    affected: List[str] = []
    if change in ("new", "moved") and not after.get("all_day") and after.get("status") != "cancelled":
        end = after.get("end_at") or (after["start_at"] + 60 * MIN)
        rows = conn.execute(
            "SELECT id FROM plan_blocks WHERE deleted = 0 AND status NOT IN ('done','skipped') AND end_at > ? AND start_at < ? AND end_at > ?;",
            (after["start_at"] - 10 * MIN, end + 10 * MIN, now),
        ).fetchall()
        affected = [r["id"] for r in rows]
    soon = after.get("start_at", 0) - now < 7 * 86_400_000 and after.get("start_at", 0) > now - 86_400_000
    if not affected and not (change in ("cancelled", "deleted") and soon):
        return None
    pid = "prp_cc_" + hashlib.sha1(f"{ev_id}|{after.get('etag', '')}|{change}".encode()).hexdigest()[:16]
    if get_row(conn, "proposals", pid):
        return pid
    payload = {"event_id": ev_id, "change": change, "title": after.get("title"), "start_at": after.get("start_at"), "end_at": after.get("end_at"),
               "before": {"start_at": before.get("start_at"), "end_at": before.get("end_at")} if before else None, "affected_block_ids": affected}
    server_write(conn, "proposals", {
        "id": pid, "kind": "event_update", "status": "pending", "payload": payload, "source_type": "gcal",
        "source_ref": after.get("source_ref", ""), "excerpt": f"{change}: {after.get('title', '')}", "confidence": 1.0,
        "classification": "calendar_change", "match_kind": "update", "match_entity_id": ev_id,
        "reasons": {"affected_sessions": len(affected)}, "fingerprint": pid,
    }, DEVICE)
    return pid


def apply_google_event(conn, ge: Dict[str, Any], cal: Dict[str, Any]) -> str:
    """Applies one Google event (or deletion). Returns the change kind."""
    existing = _find_row(conn, cal["calendar_id"], ge["id"])
    if ge.get("status") == "cancelled" and not ge.get("recurringEventId"):
        if existing and not existing["deleted"]:
            row = server_write(conn, "events", {"id": existing["id"], "deleted": 1, "status": "cancelled"}, DEVICE, partial=True)
            _impact(conn, existing, row, "deleted")
            return "deleted"
        return "noop"
    data = map_event(ge, cal)
    if existing is None:
        if data["status"] == "cancelled" and not ge.get("recurringEventId"):
            return "noop"
        end = data["end_at"] or data["start_at"]
        if not data["recurrence"] and not ge.get("recurringEventId") and end < now_ms() - config.GOOGLE_PAST_DAYS * 86_400_000:
            return "skipped_old"
        data["id"] = cahangir_id(cal["calendar_id"], ge["id"])
        row = server_write(conn, "events", data, DEVICE)
        _impact(conn, None, row, "new")
        return "new"
    if existing["etag"] == data["etag"] and not existing["deleted"]:
        return "noop"
    # Local edit of a Google event that was not (yet) written back: Google is newer here.
    if existing["origin_device"] not in (DEVICE, "") and existing["etag"] != data["etag"]:
        local_view = {k: existing.get(k) for k in ("title", "start_at", "end_at", "location", "notes", "status")}
        google_view = {k: data.get(k) for k in local_view}
        if local_view != google_view:
            _record_conflict(conn, "events", existing["id"], existing["origin_device"], "server", data, existing, "google_newer")
    data["id"] = existing["id"]
    data["deleted"] = 0
    row = server_write(conn, "events", data, DEVICE, partial=True)
    moved = existing["start_at"] != row["start_at"] or existing["end_at"] != row["end_at"]
    if row["status"] == "cancelled" and existing["status"] != "cancelled":
        change = "cancelled"
    elif moved or existing["deleted"]:
        change = "moved" if not existing["deleted"] else "new"
    else:
        change = "updated"
    _impact(conn, existing, row, change)
    return change


# ---------------------------------------------------------------- sync
def _list_events(cal_id: str, params: Dict[str, Any]):
    page = None
    while True:
        p = dict(params, maxResults=250, **({"pageToken": page} if page else {}))
        r = g.request("GET", f"{API}/calendars/{_q(cal_id)}/events", params=p, service="calendar")
        if r.status_code == 410:
            raise g.GoogleError("sync token invalidated", status=410, reason="fullSyncRequired")
        b = g.check(r, "events.list")
        yield b.get("items", []), b.get("nextSyncToken")
        page = b.get("nextPageToken")
        if not page:
            return


def sync_calendar(cal: Dict[str, Any]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    token = cal.get("sync_token") or ""
    full = not token
    try:
        params = {"syncToken": token} if token else {"showDeleted": "false"}
        next_token = None
        for items, nst in _list_events(cal["calendar_id"], params):
            # Masters before their exceptions so exceptions can refer to them.
            items.sort(key=lambda e: 1 if e.get("recurringEventId") else 0)
            with get_db() as conn:
                for ge in items:
                    k = apply_google_event(conn, ge, cal)
                    counts[k] = counts.get(k, 0) + 1
            next_token = nst or next_token
    except g.GoogleError as e:
        if e.status == 410:
            g.log("calendar", "sync", "retry", f"{cal['calendar_id'][:40]}: sync token invalid, full re-sync")
            with get_db() as conn:
                conn.execute("UPDATE google_calendars SET sync_token = '' WHERE calendar_id = ?;", (cal["calendar_id"],))
            c2 = dict(cal, sync_token="")
            res = sync_calendar(c2)
            res["full_resync"] = 1
            return res
        with get_db() as conn:
            conn.execute("UPDATE google_calendars SET status = 'error', status_detail = ? WHERE calendar_id = ?;", (str(e)[:300], cal["calendar_id"]))
        raise
    t = now_ms()
    with get_db() as conn:
        conn.execute("UPDATE google_calendars SET sync_token = ?, last_sync = ?, status = 'ok', status_detail = ''" + (", last_full_sync = ?" if full else "") + " WHERE calendar_id = ?;",
                     ((next_token or "", t, t, cal["calendar_id"]) if full else (next_token or token, t, cal["calendar_id"])))
    g.log("calendar", "full_sync" if full else "incremental_sync", "ok", f"{cal['calendar_id'][:40]}: " + json.dumps(counts))
    return counts


def sync_all() -> Dict[str, Any]:
    with get_db() as conn:
        cals = [dict(r) for r in conn.execute("SELECT * FROM google_calendars WHERE selected = 1;")]
    out = {}
    for cal in cals:
        out[cal["calendar_id"]] = sync_calendar(cal)
    return out


def purge_unselected() -> int:
    """Tombstones events of calendars the user deselected (Cahangir copies only)."""
    n = 0
    with get_db() as conn:
        sel = {r[0] for r in conn.execute("SELECT calendar_id FROM google_calendars WHERE selected = 1;")}
        for r in conn.execute("SELECT id, calendar_id FROM events WHERE external_source = 'google' AND deleted = 0;").fetchall():
            if r["calendar_id"] not in sel:
                server_write(conn, "events", {"id": r["id"], "deleted": 1}, DEVICE, partial=True)
                n += 1
    return n


# ---------------------------------------------------------------- write-back (opt-in)
def _to_google_body(ev: Dict[str, Any], tz_name: str) -> Dict[str, Any]:
    tz = _tz(tz_name)
    def t(ms):
        return {"dateTime": datetime.fromtimestamp(ms / 1000, tz).isoformat(), "timeZone": tz_name or "UTC"}
    end = ev.get("end_at") or (ev["start_at"] + 60 * MIN)
    body = {"summary": ev.get("title", ""), "location": ev.get("location", ""), "description": ev.get("notes", ""),
            "start": t(ev["start_at"]), "end": t(end), "extendedProperties": {"private": {"cahangir_id": ev["id"]}}}
    if ev.get("all_day"):
        d0 = datetime.fromtimestamp(ev["start_at"] / 1000, tz).date()
        d1 = datetime.fromtimestamp(end / 1000, tz).date()
        body["start"], body["end"] = {"date": d0.isoformat()}, {"date": (d1 if d1 > d0 else d0 + timedelta(days=1)).isoformat()}
    return body


def push_event(event_id: str, target_calendar: Optional[str] = None) -> Dict[str, Any]:
    """Writes a Cahangir event to Google. Explicit user action (or the configured
    autonomy policy) only; requires the calendar.events scope."""
    acc = g.account()
    if not acc or not acc["calendar_write"] or g.SCOPE_CAL_WRITE not in (acc["scopes"] or ""):
        raise g.GoogleError("Calendar writing is not enabled. Reconnect with calendar management to allow it.", reason="write_disabled")
    with get_db() as conn:
        ev = get_row(conn, "events", event_id)
        if not ev or ev["deleted"]:
            raise g.GoogleError("Event not found.", status=404, reason="not_found")
        cal_id = ev["calendar_id"] or target_calendar
        if not cal_id:
            r = conn.execute("SELECT calendar_id FROM google_calendars WHERE primary_cal = 1;").fetchone()
            cal_id = r[0] if r else "primary"
        tzr = conn.execute("SELECT time_zone FROM google_calendars WHERE calendar_id = ?;", (cal_id,)).fetchone()
    tz_name = (tzr[0] if tzr else "") or "UTC"
    body = _to_google_body(ev, tz_name)
    if ev["external_source"] == "google" and ev["external_id"]:
        r = g.request("PATCH", f"{API}/calendars/{_q(cal_id)}/events/{_q(ev['external_id'])}", json_body=body,
                      headers={"If-Match": ev["etag"]} if ev["etag"] else None, retries=2, service="calendar")
        if r.status_code == 412:
            cur = g.check(g.request("GET", f"{API}/calendars/{_q(cal_id)}/events/{_q(ev['external_id'])}", service="calendar"), "events.get")
            with get_db() as conn:
                cal = dict(conn.execute("SELECT * FROM google_calendars WHERE calendar_id = ?;", (cal_id,)).fetchone() or {"calendar_id": cal_id, "time_zone": tz_name})
                _record_conflict(conn, "events", ev["id"], ev["origin_device"], "server", map_event(cur, cal), ev, "google_newer_etag")
                apply_google_event(conn, cur, cal)
            g.log("calendar", "push", "error", "412: Google copy is newer; kept Google version")
            return {"status": "conflict", "kept": "google"}
        ge = g.check(r, "events.patch")
    else:
        ge = g.check(g.request("POST", f"{API}/calendars/{_q(cal_id)}/events", json_body=body, retries=2, service="calendar"), "events.insert")
    with get_db() as conn:
        server_write(conn, "events", {"id": ev["id"], "external_source": "google", "external_id": ge["id"], "calendar_id": cal_id,
                                      "etag": ge.get("etag", ""), "ical_uid": ge.get("iCalUID", "")}, DEVICE, partial=True)
    g.log("calendar", "push", "ok", "event written to Google")
    return {"status": "ok", "google_id": ge["id"]}


def delete_in_google(event_id: str) -> Dict[str, Any]:
    acc = g.account()
    if not acc or not acc["calendar_write"]:
        raise g.GoogleError("Calendar writing is not enabled.", reason="write_disabled")
    with get_db() as conn:
        ev = get_row(conn, "events", event_id)
    if not ev or ev["external_source"] != "google":
        raise g.GoogleError("Not a Google event.", status=404, reason="not_found")
    r = g.request("DELETE", f"{API}/calendars/{_q(ev['calendar_id'])}/events/{_q(ev['external_id'])}",
                  headers={"If-Match": ev["etag"]} if ev["etag"] else None, retries=2, service="calendar")
    if r.status_code == 412:
        return {"status": "conflict", "kept": "google"}
    if r.status_code not in (200, 204, 410):
        g.check(r, "events.delete")
    with get_db() as conn:
        row = server_write(conn, "events", {"id": ev["id"], "deleted": 1, "status": "cancelled"}, DEVICE, partial=True)
        _impact(conn, ev, row, "deleted")
    return {"status": "ok"}


# ---------------------------------------------------------------- push channels (optional)
def ensure_channels() -> int:
    if not config.GOOGLE_WEBHOOK_URL:
        return 0
    n = 0
    with get_db() as conn:
        cals = [dict(r) for r in conn.execute("SELECT * FROM google_calendars WHERE selected = 1;")]
    for cal in cals:
        if cal["channel_id"] and cal["channel_expiration"] > now_ms() + 86_400_000:
            continue
        if cal["channel_id"]:
            g.request("POST", f"{API}/channels/stop", json_body={"id": cal["channel_id"], "resourceId": cal["channel_resource_id"]}, retries=1, service="calendar")
        cid, tok = str(uuid.uuid4()), secrets.token_urlsafe(32)
        r = g.request("POST", f"{API}/calendars/{_q(cal['calendar_id'])}/events/watch", service="calendar",
                      json_body={"id": cid, "type": "web_hook", "address": config.GOOGLE_WEBHOOK_URL, "token": tok, "params": {"ttl": str(7 * 86400)}})
        if r.status_code >= 400:
            g.log("webhook", "watch", "error", f"HTTP {r.status_code}; polling continues")
            continue
        b = r.json()
        with get_db() as conn:
            conn.execute("UPDATE google_calendars SET channel_id = ?, channel_resource_id = ?, channel_token = ?, channel_expiration = ? WHERE calendar_id = ?;",
                         (cid, b.get("resourceId", ""), tok, int(b.get("expiration", now_ms() + 7 * 86_400_000)), cal["calendar_id"]))
        n += 1
    return n


def channel_calendar(channel_id: str, token: str) -> Optional[str]:
    """Validates a push notification's channel id + token; returns the calendar id."""
    if not channel_id or not token:
        return None
    with get_db() as conn:
        r = conn.execute("SELECT calendar_id, channel_token FROM google_calendars WHERE channel_id = ?;", (channel_id,)).fetchone()
    if not r or not r["channel_token"] or not secrets.compare_digest(r["channel_token"], token):
        return None
    return r["calendar_id"]
