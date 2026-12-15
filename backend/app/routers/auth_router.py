import hashlib
import json
import secrets
import time
from typing import List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from app.auth import (
    ROTATION_GRACE_MS, SCOPE_DEVICES_READ, SCOPE_P2P, require_scope, _check_throttle, _client_key, _record_failure, admin_dependency, hash_token,
    verify_admin_token, verify_device_token,
)
from app.config import APP_VERSION
from app.database import get_db, get_meta, now_ms, schema_version, set_meta
from app.models import (
    CapabilitiesResponse, DeviceItem, DeviceRegisterRequest, DeviceRegisterResponse, DeviceRevokeRequest,
    P2pInfo, PairingCodeResponse, TokenRotateResponse, WhoAmIResponse,
)
from app import audit
from app.sync_engine import release_device_reminders

API_CONTRACT_VERSION = 1
SYNC_PROTOCOL_VERSION = 2
PAIRING_CODE_TTL_MS = 10 * 60 * 1000
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I

router = APIRouter(prefix="/api/auth", tags=["Authentication & Devices"])
devices_router = APIRouter(prefix="/api", tags=["Authentication & Devices"])


def _device_item(row) -> DeviceItem:
    d = dict(row)
    hosts = [h for h in (d.get("p2p_hosts") or "").split(",") if h]
    return DeviceItem(
        device_id=d["device_id"],
        device_name=d["device_name"],
        created_at=d["created_at"],
        last_seen_at=d["last_seen_at"],
        is_revoked=d["is_revoked"],
        platform=d.get("platform") or "",
        app_version=d.get("app_version") or "",
        p2p_hosts=hosts,
        p2p_port=d.get("p2p_port") or 0,
        last_sync_at=d.get("last_sync_at") or 0,
        app_id=d.get("app_id") or "",
    )


def rotate_mesh_key(conn):
    key_id = int(get_meta(conn, "mesh_key_id", "0")) + 1
    set_meta(conn, "mesh_key", secrets.token_hex(32))
    set_meta(conn, "mesh_key_id", str(key_id))


def _code_hash(code: str) -> str:
    normalized = code.strip().upper().replace("-", "").replace(" ", "")
    return hashlib.sha256(("pair:" + normalized).encode()).hexdigest()


@router.post("/pairing-codes", response_model=PairingCodeResponse)
def create_pairing_code(_: bool = Depends(admin_dependency)):
    """Creates a single-use pairing code (valid 10 minutes), so the admin token itself
    never has to be typed into a phone. Also available on the server as
    `python -m app.pairing create`."""
    return issue_pairing_code()


def issue_pairing_code() -> PairingCodeResponse:
    raw = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
    code = raw[:4] + "-" + raw[4:]
    now = now_ms()
    with get_db() as conn:
        conn.execute("DELETE FROM pairing_codes WHERE expires_at < ?;", (now - 86400_000,))
        conn.execute(
            "INSERT INTO pairing_codes (code_hash, created_at, expires_at) VALUES (?, ?, ?);",
            (_code_hash(code), now, now + PAIRING_CODE_TTL_MS),
        )
    return PairingCodeResponse(code=code, expires_at=now + PAIRING_CODE_TTL_MS)


def _consume_pairing_code(conn, code: str, device_id: str, request: Request) -> None:
    key = _client_key(request)
    _check_throttle(key)
    now = now_ms()
    cur = conn.execute(
        "UPDATE pairing_codes SET used_at = ?, used_by = ? WHERE code_hash = ? AND used_at IS NULL AND expires_at > ?;",
        (now, device_id, _code_hash(code), now),
    )
    if cur.rowcount != 1:
        _record_failure(key)
        raise HTTPException(status_code=403, detail="Invalid, expired or already used pairing code.")


@router.post("/register-device", response_model=DeviceRegisterResponse)
def register_device(req: DeviceRegisterRequest, request: Request, x_admin_token: Optional[str] = Header(None)):
    """Pairs a device (Android phone, Windows PC) using either a single-use pairing code
    (`pairing_code`) or the admin pairing token (X-Admin-Token header or body field).
    Re-pairing an existing device id issues a new token and invalidates the previous one."""
    now = int(time.time() * 1000)
    api_token = f"cg_{secrets.token_urlsafe(32)}"
    with get_db() as conn:
        if req.pairing_code:
            _consume_pairing_code(conn, req.pairing_code, req.device_id, request)
        else:
            verify_admin_token(x_admin_token or req.admin_token, request)
        conn.execute(
            """
            INSERT INTO devices (device_id, device_name, token_hash, created_at, last_seen_at, is_revoked, platform, paired_via)
            VALUES (?, ?, ?, ?, ?, 0, ?, ?)
            ON CONFLICT(device_id) DO UPDATE SET
                device_name = excluded.device_name,
                token_hash = excluded.token_hash,
                last_seen_at = excluded.last_seen_at,
                platform = CASE WHEN excluded.platform != '' THEN excluded.platform ELSE devices.platform END,
                prev_token_hash = NULL, prev_valid_until = 0,
                is_revoked = 0, revoked_at = NULL,
                paired_via = excluded.paired_via;
            """,
            (req.device_id, req.device_name, hash_token(api_token), now, now, req.platform, "code" if req.pairing_code else "admin"),
        )
        audit.record(conn, "device_paired", actor="pairing-code" if req.pairing_code else "admin-token", device_id=req.device_id,
                     ip=_client_key(request), detail=req.device_name[:80])
    return DeviceRegisterResponse(
        device_id=req.device_id,
        device_name=req.device_name,
        api_token=api_token,
        message="Device successfully registered. Keep api_token secure.",
    )


@router.get("/devices", response_model=List[DeviceItem])
def list_devices_admin(_: bool = Depends(admin_dependency)):
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM devices ORDER BY last_seen_at DESC;").fetchall()
    return [_device_item(r) for r in rows]


@router.post("/revoke-device")
def revoke_device(req: DeviceRevokeRequest, request: Request, x_admin_token: Optional[str] = Header(None)):
    """Revokes a lost/compromised device. The P2P mesh key is rotated so the revoked
    device can no longer talk to the other devices directly either."""
    verify_admin_token(x_admin_token or req.admin_token, request)
    with get_db() as conn:
        released = _revoke(conn, req.device_id)
        if released is None:
            raise HTTPException(status_code=404, detail="Device not found")
        audit.record(conn, "device_revoked", actor="admin-token", device_id=req.device_id, ip=_client_key(request))
    return {"success": True, "message": f"Device '{req.device_id}' revoked.", "reminders_released": released}


def _revoke(conn, device_id: str) -> Optional[int]:
    now = now_ms()
    cur = conn.execute(
        "UPDATE devices SET is_revoked = 1, revoked_at = ?, prev_token_hash = NULL, prev_valid_until = 0 WHERE device_id = ?;", (now, device_id)
    )
    if cur.rowcount == 0:
        return None
    # Owner sign-ins bound to this device end with it.
    conn.execute("UPDATE account_sessions SET revoked_at = ? WHERE device_id = ? AND revoked_at IS NULL;", (now, device_id))
    rotate_mesh_key(conn)
    return release_device_reminders(conn, device_id)


@router.post("/rotate-token", response_model=TokenRotateResponse)
def rotate_token(device_id: str = Depends(verify_device_token)):
    """Issues a new device token. The previous token stays valid for 10 minutes or until
    the new one is first used, whichever comes first, so a lost response can be retried."""
    api_token = f"cg_{secrets.token_urlsafe(32)}"
    until = now_ms() + ROTATION_GRACE_MS
    with get_db() as conn:
        row = conn.execute("SELECT token_hash, prev_token_hash, prev_valid_until FROM devices WHERE device_id = ?;", (device_id,)).fetchone()
        # When called with the previous token (retry after a lost response), keep that one as
        # the grace token; otherwise the current token becomes the grace token.
        prev = row["prev_token_hash"] if row["prev_token_hash"] and row["prev_valid_until"] > now_ms() else row["token_hash"]
        conn.execute(
            "UPDATE devices SET token_hash = ?, prev_token_hash = ?, prev_valid_until = ? WHERE device_id = ?;",
            (hash_token(api_token), prev, until, device_id),
        )
    return TokenRotateResponse(device_id=device_id, api_token=api_token, previous_valid_until=until)


@router.post("/unpair")
def unpair(request: Request, device_id: str = Depends(verify_device_token)):
    """The calling device removes itself: its token stops working immediately, the P2P mesh
    key is rotated and the device is removed from every reminder's notify_devices."""
    with get_db() as conn:
        released = _revoke(conn, device_id)
        audit.record(conn, "device_unpaired", actor="device", device_id=device_id, ip=_client_key(request))
    return {"success": True, "device_id": device_id, "reminders_released": released or 0}


@devices_router.get("/devices", response_model=List[DeviceItem])
def list_devices(device_id: str = Depends(require_scope(SCOPE_DEVICES_READ))):
    """Paired devices with their last reported P2P addresses (no secrets)."""
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM devices WHERE is_revoked = 0 ORDER BY last_seen_at DESC;").fetchall()
    return [_device_item(r) for r in rows]


@devices_router.get("/p2p/credentials")
def p2p_credentials(device_id: str = Depends(require_scope(SCOPE_P2P))):
    """Shared secret used to authenticate direct device-to-device requests
    (HMAC-SHA256). Only paired, non-revoked devices can obtain it."""
    with get_db() as conn:
        return {
            "mesh_key": get_meta(conn, "mesh_key"),
            "key_id": int(get_meta(conn, "mesh_key_id", "1")),
            "device_id": device_id,
        }


@devices_router.put("/p2p/address")
def p2p_address(info: P2pInfo, device_id: str = Depends(require_scope(SCOPE_P2P))):
    """A device that serves direct requests (e.g. Cahangir Copilot) reports where it can be reached,
    so paired devices find it through GET /api/devices without typing an address. Does not count as a sync."""
    with get_db() as conn:
        _store_p2p(conn, device_id, info)
    return {"ok": True}


@devices_router.get("/whoami", response_model=WhoAmIResponse)
def whoami(device_id: str = Depends(verify_device_token)):
    with get_db() as conn:
        row = conn.execute("SELECT device_name, platform FROM devices WHERE device_id = ?;", (device_id,)).fetchone()
    return WhoAmIResponse(device_id=device_id, device_name=row["device_name"] if row else "", platform=(row["platform"] or "") if row else "")


@devices_router.get("/capabilities", response_model=CapabilitiesResponse)
def capabilities(device_id: str = Depends(verify_device_token)):
    """Feature flags reflect what is implemented and configured on this server. Google flags are true only
    when an OAuth client is set up and the owner has connected Google (read-only). Audio upload and
    speech-to-text do not exist in this backend yet."""
    from app.ai.router import get_router

    ai = any(p["available"] for p in get_router().status())
    with get_db() as conn:
        ver = schema_version(conn)
        owner = conn.execute("SELECT COUNT(*) FROM accounts;").fetchone()[0] > 0
        google = {r[0] for r in conn.execute("SELECT provider FROM integration_state WHERE status='connected' AND token_cipher IS NOT NULL;")}
    return CapabilitiesResponse(
        api_contract=API_CONTRACT_VERSION,
        sync_protocol=SYNC_PROTOCOL_VERSION,
        schema_version=ver,
        server_version=APP_VERSION,
        features={
            "sync": True,
            "reminder_ownership": True,
            "token_rotation": True,
            "pairing_codes": True,
            "qr_pairing": True,
            "pairing_invites": True,
            "admin_mode": True,
            "owner_account": owner,
            "idempotency_keys": True,
            "smart_schedule": True,
            "ai_chat": ai,
            "ai_parse": ai,
            "google_oauth": bool(google),
            "gmail": "gmail" in google,
            "google_calendar": "google_calendar" in google,
            "audio_upload": False,
            "speech_to_text": False,
        },
    )


def record_device_sync(conn, device_id: str, p2p) -> None:
    now = int(time.time() * 1000)
    if p2p is None:
        conn.execute("UPDATE devices SET last_sync_at = ? WHERE device_id = ?;", (now, device_id))
        return
    conn.execute("UPDATE devices SET last_sync_at = ? WHERE device_id = ?;", (now, device_id))
    _store_p2p(conn, device_id, p2p)


def _store_p2p(conn, device_id: str, p2p) -> None:
    hosts = [h.strip() for h in p2p.hosts if h and len(h) <= 64 and "," not in h][:8]
    conn.execute(
        """UPDATE devices SET p2p_hosts = ?, p2p_port = ?,
           platform = CASE WHEN ? != '' THEN ? ELSE platform END,
           app_version = CASE WHEN ? != '' THEN ? ELSE app_version END
           WHERE device_id = ?;""",
        (",".join(hosts), max(0, min(65535, p2p.port)), p2p.platform[:40], p2p.platform[:40],
         p2p.app_version[:40], p2p.app_version[:40], device_id),
    )
