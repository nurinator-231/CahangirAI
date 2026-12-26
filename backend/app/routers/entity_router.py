from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request

from app import idempotency
from app.auth import SCOPE_SYNC, require_scope
from app.database import get_db, now_ms
from app.entities import ENTITIES, ValidationError
from app.sync_engine import get_row, server_write

_scoped = require_scope(SCOPE_SYNC)


def _guard(entity: str, fn: Callable[[Any], Any]) -> Callable[[Any], Any]:
    def run(conn):
        try:
            return fn(conn)
        except ValidationError as e:
            raise HTTPException(status_code=422, detail=str(e))
        except KeyError:
            raise HTTPException(status_code=404, detail=f"{entity} item not found")
    return run


def _mutate(request: Request, device_id: str, key: Optional[str], entity: str, body: Any, fn: Callable[[Any], Any]):
    """Executes a REST mutation, at most once per Idempotency-Key."""
    fp = idempotency.fingerprint(request.method, request.url.path + "?" + str(request.url.query), body)
    return idempotency.run(device_id, key, fp, _guard(entity, fn))


IDEM = Header(None, alias="Idempotency-Key", description="Optional unique operation id; a retry with the same key is not executed twice.")


SEARCH_COLUMNS = {
    "memories": ["fact_text"],
    "reminders": ["text"],
    "projects": ["title", "notes"],
    "tasks": ["title", "description"],
    "events": ["title", "notes", "location"],
    "plan_blocks": ["reason"],
    "clipboard_items": ["text"],
    "birthdays": ["person", "notes", "relationship"],
    "holidays": ["title", "notes"],
    "schedules": ["title", "notes"],
    "calendar_notes": ["title", "note"],
}


def build_router(entity: str, prefix: str, tag: str, order_by: str = "updated_at DESC", default_status: Optional[str] = None) -> APIRouter:
    router = APIRouter(prefix=prefix, tags=[tag])
    fields = ENTITIES[entity].fields

    @router.get("")
    def list_items(
        include_deleted: bool = False,
        updated_since: Optional[int] = None,
        limit: int = Query(1000, ge=1, le=5000),
        offset: int = Query(0, ge=0, le=1_000_000, description="Rows to skip (page with offset += limit until fewer than limit rows return)"),
        q: Optional[str] = Query(None, max_length=200, description="Text search"),
        category: Optional[str] = None,
        status: Optional[str] = Query(default_status, description="Status filter (reminders: active, done, all)"),
        device_id: str = Depends(_scoped),
    ) -> List[Dict[str, Any]]:
        search = q
        q = f"SELECT * FROM {entity} WHERE 1=1"
        params: list = []
        if not include_deleted:
            q += " AND deleted = 0"
        if search:
            cols = SEARCH_COLUMNS.get(entity, [])
            if cols:
                q += " AND (" + " OR ".join(f"{c} LIKE ?" for c in cols) + ")"
                params.extend([f"%{search}%"] * len(cols))
        if category and "category" in fields:
            q += " AND category = ?"
            params.append(category)
        if status and status != "all":
            if entity == "reminders":
                q += " AND done = ?"
                params.append(1 if status == "done" else 0)
            elif "status" in fields:
                q += " AND status = ?"
                params.append(status)
        if updated_since is not None:
            q += " AND updated_at > ?"
            params.append(updated_since)
        q += f" ORDER BY {order_by}, id LIMIT ? OFFSET ?;"
        params.extend([limit, offset])
        with get_db() as conn:
            return [dict(r) for r in conn.execute(q, params)]

    @router.get("/{item_id}")
    def get_item(item_id: str, device_id: str = Depends(_scoped)):
        with get_db() as conn:
            row = get_row(conn, entity, item_id)
        if not row:
            raise HTTPException(status_code=404, detail=f"{entity} item not found")
        return row

    @router.post("")
    def create_item(request: Request, payload: Dict[str, Any] = Body(...), device_id: str = Depends(_scoped), idempotency_key: Optional[str] = IDEM):
        """Create (or replace by id). Unknown fields are ignored."""
        payload = dict(payload)
        payload["deleted"] = 0
        return _mutate(request, device_id, idempotency_key, entity, payload, lambda c: server_write(c, entity, payload, device_id))

    @router.put("/{item_id}")
    def update_item(item_id: str, request: Request, payload: Dict[str, Any] = Body(...), device_id: str = Depends(_scoped), idempotency_key: Optional[str] = IDEM):
        """Partial update: only the provided fields change."""
        payload = {k: v for k, v in payload.items() if k in fields or k == "deleted"}
        payload["id"] = item_id
        return _mutate(request, device_id, idempotency_key, entity, payload, lambda c: server_write(c, entity, payload, device_id, partial=True))

    @router.delete("/{item_id}")
    def delete_item(item_id: str, request: Request, device_id: str = Depends(_scoped), idempotency_key: Optional[str] = IDEM):
        """Soft delete (tombstone) so the deletion propagates to every device."""
        def act(c):
            server_write(c, entity, {"id": item_id, "deleted": 1}, device_id, partial=True)
            return {"success": True, "id": item_id, "deleted": True}
        return _mutate(request, device_id, idempotency_key, entity, None, act)

    return router


def reminders_extras(router: APIRouter):
    @router.put("/{reminder_id}/complete")
    def complete_reminder(reminder_id: str, request: Request, device_id: str = Depends(_scoped), idempotency_key: Optional[str] = IDEM):
        def act(c):
            server_write(c, "reminders", {"id": reminder_id, "done": 1, "snooze": None}, device_id, partial=True)
            return {"success": True, "id": reminder_id, "done": True}
        return _mutate(request, device_id, idempotency_key, "reminders", None, act)

    @router.put("/{reminder_id}/snooze")
    def snooze_reminder(reminder_id: str, request: Request, minutes: int = Query(10, ge=1, le=1440), device_id: str = Depends(_scoped), idempotency_key: Optional[str] = IDEM):
        def act(c):
            until = now_ms() + minutes * 60_000
            server_write(c, "reminders", {"id": reminder_id, "snooze": until}, device_id, partial=True)
            return {"success": True, "id": reminder_id, "snooze": until}
        return _mutate(request, device_id, idempotency_key, "reminders", None, act)
