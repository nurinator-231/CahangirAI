"""Notes on calendar items: every note in one text file (the notes themselves are a synced entity with the usual CRUD)."""
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import PlainTextResponse

from app.auth import SCOPE_SYNC, require_scope
from app.calendar_notes import export_text
from app.database import get_db
from app.intelligence.command import load_settings
from app.intelligence.planning.availability import DEFAULT_TZ

router = APIRouter(prefix="/api/calendar/notes", tags=["Calendar: Notes on items"])


@router.get("/export", response_class=PlainTextResponse)
def export_notes(timezone: Optional[str] = None, device_id: str = Depends(require_scope(SCOPE_SYNC))):
    """All live notes, by day, as cahangir-notes.txt (UTF-8). Empty when there are none."""
    with get_db() as conn:
        try:
            tz = ZoneInfo(timezone or load_settings(conn).get("timezone") or DEFAULT_TZ)
        except Exception:  # unknown zone name
            raise HTTPException(400, "unknown timezone")
        rows = conn.execute("SELECT * FROM calendar_notes WHERE deleted = 0;").fetchall()
    return PlainTextResponse(export_text(rows, tz), headers={"Content-Disposition": 'attachment; filename="cahangir-notes.txt"'})
