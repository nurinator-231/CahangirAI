"""Google account, calendars, Gmail analysis and proposal review.

Every endpoint that changes data outside Cahangir (writing to Google Calendar) or
removes imported data needs an explicit `confirm: true`. Nothing here sends, replies to
or modifies email, and invitations are never answered.
"""
import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app import config
from app.auth import verify_device_token
from app.database import get_db, now_ms
from app.entities import ENTITIES, ValidationError, normalize
from app.google import calendar_sync, client as g, gmail_sync
from app.google.worker import worker
from app.sync_engine import get_row, server_write

router = APIRouter(prefix="/api/google", tags=["Google Workspace"])
proposals_router = APIRouter(prefix="/api/proposals", tags=["Proposals (extracted commitments)"])


def _gerr(e: g.GoogleError):
    code = 409 if e.reason in ("write_disabled", "not_connected", "revoked") else 400 if e.reason in ("state_mismatch", "expired", "no_code", "access_denied", "not_configured", "no_refresh_token") else 502
    if e.status == 404:
        code = 404
    raise HTTPException(status_code=code, detail={"error": e.reason or "google_error", "message": str(e)})


class ConnectStart(BaseModel):
    calendar_write: bool = False


class ConnectFinish(BaseModel):
    redirect_url: str = Field(min_length=4, max_length=4000, description="The full URL the browser was redirected to (or just the code)")
    state: Optional[str] = Field(None, max_length=200)


class Disconnect(BaseModel):
    revoke: bool = True
    delete_imported: bool = False
    confirm: bool = False


class Settings(BaseModel):
    gmail_enabled: Optional[bool] = None
    lookback_days: Optional[int] = Field(None, ge=1, le=60)
    skip_categories: Optional[List[str]] = Field(None, max_length=10)
    trusted_senders: Optional[List[str]] = Field(None, max_length=100)
    ignored_senders: Optional[List[str]] = Field(None, max_length=200)


class Confirm(BaseModel):
    confirm: bool = False
    calendar_id: Optional[str] = Field(None, max_length=500)


@router.get("/status")
def status(device_id: str = Depends(verify_device_token)):
    acc = g.account()
    with get_db() as conn:
        cals = [dict(r) for r in conn.execute("SELECT calendar_id, summary, access_role, primary_cal, selected, last_sync, last_full_sync, status, status_detail, channel_expiration FROM google_calendars ORDER BY primary_cal DESC, summary;")]
        pending = conn.execute("SELECT COUNT(*) FROM proposals WHERE status = 'pending' AND deleted = 0;").fetchone()[0]
    return {
        "configured": g.configured(),
        "connected": bool(acc and acc["status"] == "connected"),
        "status": acc["status"] if acc else "disconnected",
        "status_detail": acc["status_detail"] if acc else "",
        "email": acc["email"] if acc else "",
        "calendar_write": bool(acc and acc["calendar_write"]),
        "gmail_enabled": bool(acc and acc["gmail_enabled"]),
        "gmail_last_sync": acc["gmail_last_sync"] if acc else 0,
        "gmail_push": bool(config.GOOGLE_PUBSUB_SUBSCRIPTION and acc and acc["gmail_watch_expiration"] > now_ms()),
        "gmail_watch_expiration": acc["gmail_watch_expiration"] if acc else 0,
        "calendar_push": bool(config.GOOGLE_WEBHOOK_URL),
        "mode": {"calendar": ("push+poll" if config.GOOGLE_WEBHOOK_URL else "poll") + f" every {config.GOOGLE_CALENDAR_POLL_MINUTES:g} min",
                 "gmail": ("pubsub pull+history" if config.GOOGLE_PUBSUB_SUBSCRIPTION else "history poll") + f" every {config.GOOGLE_GMAIL_POLL_MINUTES:g} min"},
        "gmail_config": gmail_sync.gmail_config() if acc else gmail_sync.DEFAULT_CFG,
        "calendars": cals,
        "pending_proposals": pending,
        "worker": worker.state,
    }


@router.post("/connect/start")
def connect_start(req: ConnectStart, device_id: str = Depends(verify_device_token)):
    try:
        return g.start_auth(req.calendar_write)
    except g.GoogleError as e:
        _gerr(e)


@router.post("/connect/finish")
def connect_finish(req: ConnectFinish, device_id: str = Depends(verify_device_token)):
    try:
        info = g.finish_auth(req.redirect_url, req.state)
        cals = calendar_sync.discover_calendars()
    except g.GoogleError as e:
        _gerr(e)
    worker.start()
    for s in ("calendar", "gmail", "maintenance"):
        worker.trigger(s)
    return {**info, "calendars": cals}


@router.post("/disconnect")
def disconnect(req: Disconnect, device_id: str = Depends(verify_device_token)):
    if not req.confirm:
        raise HTTPException(status_code=400, detail={"error": "confirmation_required", "message": "Set confirm=true to disconnect."})
    out = g.disconnect(revoke=req.revoke)
    if req.delete_imported:
        out["deleted"] = _delete_imported()
    return out


def _delete_imported() -> Dict[str, int]:
    n_ev = n_pr = n_src = 0
    with get_db() as conn:
        for r in conn.execute("SELECT id FROM events WHERE external_source = 'google' AND deleted = 0;").fetchall():
            server_write(conn, "events", {"id": r["id"], "deleted": 1}, "google", partial=True)
            n_ev += 1
        for r in conn.execute("SELECT id FROM proposals WHERE source_type IN ('gmail','gcal') AND deleted = 0;").fetchall():
            server_write(conn, "proposals", {"id": r["id"], "deleted": 1}, "google", partial=True)
            n_pr += 1
        for r in conn.execute("SELECT id FROM sources WHERE source_type = 'gmail' AND deleted = 0;").fetchall():
            server_write(conn, "sources", {"id": r["id"], "deleted": 1, "content": ""}, "google", partial=True)
            n_src += 1
        conn.execute("DELETE FROM google_messages;")
        conn.execute("UPDATE google_calendars SET sync_token = '';")
    g.log("oauth", "delete_imported", "ok", f"events={n_ev} proposals={n_pr} sources={n_src}")
    return {"events": n_ev, "proposals": n_pr, "sources": n_src}


@router.delete("/imported")
def delete_imported(confirm: bool = Query(False), device_id: str = Depends(verify_device_token)):
    if not confirm:
        raise HTTPException(status_code=400, detail={"error": "confirmation_required", "message": "Add ?confirm=true."})
    return _delete_imported()


@router.get("/calendars")
def calendars(refresh: bool = False, device_id: str = Depends(verify_device_token)):
    if refresh:
        try:
            return calendar_sync.discover_calendars()
        except g.GoogleError as e:
            _gerr(e)
    with get_db() as conn:
        return [dict(r) for r in conn.execute("SELECT calendar_id, summary, access_role, primary_cal, selected, last_sync, status FROM google_calendars ORDER BY primary_cal DESC, summary;")]


@router.put("/calendars/{calendar_id:path}")
def select_calendar(calendar_id: str, selected: bool = Body(..., embed=True), device_id: str = Depends(verify_device_token)):
    if not calendar_sync.set_selected(calendar_id, selected):
        raise HTTPException(status_code=404, detail="Unknown calendar")
    removed = 0 if selected else calendar_sync.purge_unselected()
    worker.trigger("calendar")
    return {"success": True, "selected": selected, "removed_events": removed}


@router.put("/settings")
def settings(req: Settings, device_id: str = Depends(verify_device_token)):
    acc = g.account()
    if not acc:
        raise HTTPException(status_code=409, detail={"error": "not_connected", "message": "Connect a Google account first."})
    cfg = gmail_sync.gmail_config()
    for k in ("lookback_days", "skip_categories", "trusted_senders", "ignored_senders"):
        v = getattr(req, k)
        if v is not None:
            cfg[k] = [str(x).strip().lower()[:200] for x in v] if isinstance(v, list) else v
    fields = {"gmail_config": json.dumps(cfg)}
    if req.gmail_enabled is not None:
        fields["gmail_enabled"] = 1 if req.gmail_enabled else 0
    g.update_account(**fields)
    return {"success": True, "gmail_config": cfg, "gmail_enabled": req.gmail_enabled if req.gmail_enabled is not None else bool(acc["gmail_enabled"])}


@router.post("/sync")
def sync_now(calendar: bool = True, gmail: bool = True, device_id: str = Depends(verify_device_token)):
    """Runs a synchronization immediately and reports what changed."""
    out: Dict[str, Any] = {}
    try:
        if calendar:
            out["calendar"] = calendar_sync.sync_all()
        if gmail:
            out["gmail"] = gmail_sync.sync()
    except g.GoogleError as e:
        _gerr(e)
    return out


@router.get("/log")
def integration_log(limit: int = Query(100, ge=1, le=1000), device_id: str = Depends(verify_device_token)):
    with get_db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM integration_log ORDER BY id DESC LIMIT ?;", (limit,))]


@router.post("/events/{event_id}/push")
def push_event(event_id: str, req: Confirm, device_id: str = Depends(verify_device_token)):
    if not req.confirm:
        raise HTTPException(status_code=400, detail={"error": "confirmation_required", "message": "Writing to Google Calendar needs confirm=true."})
    try:
        return calendar_sync.push_event(event_id, req.calendar_id)
    except g.GoogleError as e:
        _gerr(e)


@router.post("/events/{event_id}/delete")
def delete_google_event(event_id: str, req: Confirm, device_id: str = Depends(verify_device_token)):
    if not req.confirm:
        raise HTTPException(status_code=400, detail={"error": "confirmation_required", "message": "Deleting in Google Calendar needs confirm=true."})
    try:
        return calendar_sync.delete_in_google(event_id)
    except g.GoogleError as e:
        _gerr(e)


@router.post("/calendar/notify", include_in_schema=False)
def calendar_notify(request: Request, x_goog_channel_id: str = Header(""), x_goog_channel_token: str = Header(""),
                    x_goog_resource_state: str = Header("")):
    """Calendar push channel receiver (only reachable through a configured relay).
    The payload is not trusted: a valid channel id + secret token only triggers an
    incremental sync."""
    if not config.GOOGLE_WEBHOOK_URL:
        raise HTTPException(status_code=404)
    cal = calendar_sync.channel_calendar(x_goog_channel_id, x_goog_channel_token)
    if not cal:
        g.log("webhook", "notify", "error", "unknown channel or bad token")
        raise HTTPException(status_code=403)
    if x_goog_resource_state != "sync":
        worker.trigger("calendar")
    return {"ok": True}


# ---------------------------------------------------------------- proposals
@proposals_router.get("")
def list_proposals(status: str = Query("pending", pattern="^(pending|accepted|rejected|superseded|all)$"), limit: int = Query(200, ge=1, le=1000),
                   device_id: str = Depends(verify_device_token)):
    q = "SELECT * FROM proposals WHERE deleted = 0" + ("" if status == "all" else " AND status = ?") + " ORDER BY created_at DESC LIMIT ?;"
    with get_db() as conn:
        rows = conn.execute(q, ((status, limit) if status != "all" else (limit,))).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        for k in ("payload", "reasons"):
            try:
                d[k] = json.loads(d[k]) if d[k] else None
            except ValueError:
                pass
        out.append(d)
    return out


class Accept(BaseModel):
    overrides: Dict[str, Any] = Field(default_factory=dict)
    force: bool = False          # create even though it matches an existing item
    add_to_google: bool = False  # also write the event to Google Calendar (needs write scope)
    confirm: bool = False        # required for changes to existing commitments


def _resolve(conn, pid: str, status: str, entity_id: Optional[str], device_id: str):
    server_write(conn, "proposals", {"id": pid, "status": status, "resolved_entity_id": entity_id}, device_id, partial=True)


@proposals_router.post("/{proposal_id}/accept")
def accept_proposal(proposal_id: str, req: Accept, device_id: str = Depends(verify_device_token)):
    with get_db() as conn:
        p = get_row(conn, "proposals", proposal_id)
        if not p or p["deleted"]:
            raise HTTPException(status_code=404, detail="Proposal not found")
        if p["status"] != "pending":
            raise HTTPException(status_code=409, detail={"error": "already_resolved", "message": f"Proposal is {p['status']}."})
        payload = json.loads(p["payload"] or "{}")
        payload.update(req.overrides or {})
        if p["match_kind"] == "duplicate" and not req.force and p["kind"] in ("task", "event"):
            raise HTTPException(status_code=409, detail={"error": "duplicate", "message": "This already exists.", "entity_id": p["match_entity_id"]})
        src = {"source": p["source_type"], "source_ref": p["source_ref"] or p["source_id"]}
        try:
            if p["kind"] == "task":
                data = {k: payload.get(k) for k in ENTITIES["tasks"].fields if k in payload}
                data.update(src, confidence=p["confidence"], status="todo")
                if not str(data.get("title") or "").strip():
                    raise HTTPException(status_code=422, detail="title is required")
                row = server_write(conn, "tasks", data, device_id)
                _resolve(conn, proposal_id, "accepted", row["id"], device_id)
                return {"success": True, "created": "tasks", "item": row}
            if p["kind"] == "event":
                if not payload.get("start_at"):
                    raise HTTPException(status_code=422, detail={"error": "missing_time", "message": "The commitment has no time; add start_at in overrides."})
                data = {k: payload.get(k) for k in ENTITIES["events"].fields if k in payload}
                data.update(src, confirmed=1, status="confirmed")
                row = server_write(conn, "events", data, device_id)
                _resolve(conn, proposal_id, "accepted", row["id"], device_id)
                result = {"success": True, "created": "events", "item": row}
            elif p["kind"] in ("event_update", "cancellation"):
                if p["classification"] == "calendar_change":
                    _resolve(conn, proposal_id, "accepted", p["match_entity_id"], device_id)
                    return {"success": True, "action": "acknowledged", "replan": payload.get("affected_block_ids", [])}
                ev = get_row(conn, "events", p["match_entity_id"]) if p["match_entity_id"] else None
                if not ev:
                    raise HTTPException(status_code=409, detail={"error": "no_match", "message": "No existing event was matched; accept it as a new event instead (overrides) or reject it."})
                if not req.confirm:
                    raise HTTPException(status_code=400, detail={"error": "confirmation_required", "message": f"This changes the existing commitment \"{ev['title']}\"; set confirm=true."})
                reasons = json.loads(p["reasons"] or "{}")
                if ev["external_source"] == "google":
                    if p["kind"] == "cancellation" and reasons.get("verified"):
                        _resolve(conn, proposal_id, "accepted", ev["id"], device_id)
                        return {"success": True, "action": "already_cancelled_in_google"}
                    acc = g.account()
                    if not (acc and acc["calendar_write"] and req.add_to_google):
                        raise HTTPException(status_code=409, detail={"error": "google_event", "message": "This event lives in Google Calendar. Change it there (Cahangir follows automatically) or enable calendar management and set add_to_google=true."})
                if p["kind"] == "cancellation":
                    row = server_write(conn, "events", {"id": ev["id"], "status": "cancelled"}, device_id, partial=True)
                else:
                    upd = {k: payload[k] for k in ("start_at", "end_at", "location") if payload.get(k) is not None}
                    row = server_write(conn, "events", dict(upd, id=ev["id"]), device_id, partial=True)
                _resolve(conn, proposal_id, "accepted", ev["id"], device_id)
                result = {"success": True, "updated": "events", "item": row}
            else:
                _resolve(conn, proposal_id, "accepted", None, device_id)
                return {"success": True}
        except ValidationError as e:
            raise HTTPException(status_code=422, detail=str(e))
    # Writes to Google happen after the local transaction committed.
    if req.add_to_google and result.get("item"):
        try:
            if p["kind"] == "cancellation" and result["item"]["external_source"] == "google":
                result["google"] = calendar_sync.delete_in_google(result["item"]["id"])
            else:
                result["google"] = calendar_sync.push_event(result["item"]["id"])
        except g.GoogleError as e:
            result["google"] = {"status": "error", "message": str(e)}
    return result


@proposals_router.post("/{proposal_id}/reject")
def reject_proposal(proposal_id: str, device_id: str = Depends(verify_device_token)):
    with get_db() as conn:
        p = get_row(conn, "proposals", proposal_id)
        if not p or p["deleted"]:
            raise HTTPException(status_code=404, detail="Proposal not found")
        _resolve(conn, proposal_id, "rejected", None, device_id)
    return {"success": True}
