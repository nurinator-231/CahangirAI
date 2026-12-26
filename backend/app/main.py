import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.backup import AutoBackup
from app.config import APP_VERSION, CORS_ORIGINS, HOST, LOG_LEVEL, PORT, PORTAL_ORIGINS
from app.database import init_db
from app.routers import account_router, admin_router, ai_router, auth_router, health_router, intelligence_router, notes_router, pairing_router, portal_router, smart_router, sync_router
from app.routers.entity_router import build_router, reminders_extras

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("cahangir.backend")
_autobackup = AutoBackup()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing Cahangir SQLite database (migrations run with a pre-migration backup)...")
    init_db()
    _autobackup.start()
    logger.info("Cahangir backend %s ready on %s:%s", APP_VERSION, HOST, PORT)
    yield
    _autobackup.stop()
    logger.info("Cahangir backend shutting down cleanly.")


app = FastAPI(
    title="Cahangir Central Memory & Sync API",
    description="Central memory, planner data, synchronization and free-tier AI routing for Cahangir.",
    version=APP_VERSION,
    lifespan=lifespan,
)

@app.exception_handler(Exception)
async def unhandled_error(request: Request, exc: Exception):
    """Unexpected errors: logged on the server with the stack trace, never returned to clients."""
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"detail": {"error": "internal_error", "message": "Internal server error."}})


PORTAL_PREFIXES = ("/api/account", "/api/portal", "/api/pairing")


@app.middleware("http")
async def portal_cors_and_headers(request: Request, call_next):
    """Credentialed CORS only for the owner/pairing API and only for the configured portal origins
    (CAHANGIR_PORTAL_ORIGINS). Everything else keeps the previous behaviour. Adds no-store and basic
    hardening headers to the owner API."""
    path = request.url.path
    portal = path.startswith(PORTAL_PREFIXES)
    origin = (request.headers.get("origin") or "").rstrip("/")
    allowed = portal and origin in PORTAL_ORIGINS
    if portal and request.method == "OPTIONS" and request.headers.get("access-control-request-method"):
        if not allowed:
            return JSONResponse(status_code=403, content={"detail": {"error": "bad_origin", "message": "Origin not allowed."}})
        resp = JSONResponse(status_code=204, content=None)
        resp.headers.update({
            "Access-Control-Allow-Origin": origin, "Access-Control-Allow-Credentials": "true",
            "Access-Control-Allow-Methods": "GET, POST, PATCH", "Access-Control-Allow-Headers": "Content-Type, X-CSRF-Token",
            "Access-Control-Max-Age": "600", "Vary": "Origin",
        })
        return resp
    response = await call_next(request)
    if portal:
        if allowed:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Vary"] = "Origin"
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


if CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-Admin-Token", "Idempotency-Key"],
    )

app.include_router(auth_router.router)
app.include_router(auth_router.devices_router)
app.include_router(sync_router.router)
app.include_router(health_router.router)
app.include_router(ai_router.router)
app.include_router(account_router.router)
app.include_router(pairing_router.router)
app.include_router(pairing_router.key_router)
app.include_router(portal_router.router)
app.include_router(admin_router.router)
app.include_router(intelligence_router.assistant)
app.include_router(intelligence_router.planning)
app.include_router(intelligence_router.learning)
app.include_router(intelligence_router.sources)
app.include_router(intelligence_router.engines)
app.include_router(smart_router.router)

_reminders = build_router("reminders", "/api/reminders", "Reminders", order_by="COALESCE(snooze, due) ASC", default_status="active")
reminders_extras(_reminders)
app.include_router(_reminders)
app.include_router(build_router("memories", "/api/memories", "Structured Memory"))
app.include_router(build_router("projects", "/api/projects", "Projects"))
app.include_router(build_router("tasks", "/api/tasks", "Planner: Tasks", order_by="COALESCE(deadline, 9e15) ASC"))
app.include_router(build_router("events", "/api/events", "Planner: Calendar events", order_by="start_at ASC"))
app.include_router(build_router("plan_blocks", "/api/plan-blocks", "Planner: Scheduled blocks", order_by="start_at ASC"))
app.include_router(build_router("birthdays", "/api/birthdays", "Reminders: Birthdays", order_by="month ASC, day ASC"))
app.include_router(build_router("holidays", "/api/holidays", "Reminders: Holidays", order_by="start_date ASC"))
app.include_router(build_router("schedules", "/api/schedules", "Reminders: Schedules (timetables)", order_by="updated_at DESC"))
app.include_router(build_router("goals", "/api/goals", "Smart schedule: Goals", order_by="created_at ASC"))
# Before the CRUD router: "export" must not be read as a note id.
app.include_router(notes_router.router)
app.include_router(build_router("calendar_notes", "/api/calendar/notes", "Calendar: Notes on items", order_by="start_at ASC"))
app.include_router(build_router("clipboard_items", "/api/clipboard", "Universal clipboard", order_by="created_at DESC"))


@app.get("/", tags=["Root"])
def root():
    return {"app": "Cahangir Central Backend", "version": APP_VERSION, "status": "online", "docs_url": "/docs"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host=HOST, port=PORT, log_level=LOG_LEVEL.lower())
