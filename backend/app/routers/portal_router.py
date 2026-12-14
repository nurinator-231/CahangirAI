"""Owner-facing device registry: overview, device list and details, rename, scope changes, revocation and
recent pairing requests. Revocation needs admin mode (app/admin_mode.py). Every endpoint needs an owner session (portal cookie or device-bound owner
session). All numbers come from the database; nothing is estimated or invented."""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app import audit
from app.admin_mode import admin_session
from app.auth import ALL_SCOPES, parse_scopes
from app.database import get_db, now_ms
from app.owner_auth import OwnerContext, error, owner_session
from app.routers.auth_router import _revoke
from app.routers.pairing_router import SCOPE_INFO, _expire_stale, _clean
from app.security import short_fingerprint

router = APIRouter(prefix="/api/portal", tags=["Owner portal"])

ONLINE_WINDOW_MS = 10 * 60 * 1000


class DeviceKey(BaseModel):
    alg: str
    fingerprint: str
    fingerprint_short: str


class RegistryDevice(BaseModel):
    device_id: str
    device_name: str
    device_type: str
    app_id: str
    platform: str
    app_version: str
    created_at: int
    last_seen_at: int
    last_sync_at: int
    status: str            # trusted | restricted | revoked  (authorization)
    connectivity: str      # online | offline              (seen by the server in the last 10 minutes or not)
    scopes: List[str]
    paired_via: str
    revoked_at: Optional[int] = None
    key: Optional[DeviceKey] = None
    p2p_hosts: List[str] = Field(default_factory=list)


class PairingRequestItem(BaseModel):
    request_id: str
    status: str
    device_id: str
    device_name: str
    device_type: str
    app_id: str
    created_at: int
    expires_at: int
    decided_at: Optional[int] = None
    consumed_at: Optional[int] = None
    fingerprint_short: str


class Overview(BaseModel):
    generated_at: int
    online_window_s: int
    devices_total: int
    devices_trusted: int
    devices_restricted: int
    devices_revoked: int
    devices_online: int
    pending_requests: int
    recently_active: List[RegistryDevice]
    recently_revoked: List[RegistryDevice]
    last_login_at: Optional[int] = None
    mfa_enabled: bool
    recovery_codes_remaining: int


class RenameRequest(BaseModel):
    device_name: str = Field(min_length=1, max_length=80)


class ScopesRequest(BaseModel):
    scopes: List[str] = Field(max_length=8)


class RevokeRequest(BaseModel):
    confirm_device_id: str = Field(min_length=1, max_length=100, description="Must repeat the device id (explicit confirmation)")


def _registry_item(r, now: int) -> RegistryDevice:
    d = dict(r)
    scopes = list(parse_scopes(d.get("scopes")))
    if d["is_revoked"]:
        status = "revoked"
    elif set(scopes) == set(ALL_SCOPES):
        status = "trusted"
    else:
        status = "restricted"
    key = None
    if d.get("key_fingerprint"):
        key = DeviceKey(alg=d.get("key_alg") or "", fingerprint=d["key_fingerprint"], fingerprint_short=short_fingerprint(d["key_fingerprint"]))
    return RegistryDevice(
        device_id=d["device_id"], device_name=d["device_name"], device_type=d.get("device_type") or "other",
        app_id=d.get("app_id") or "", platform=d.get("platform") or "", app_version=d.get("app_version") or "",
        created_at=d["created_at"], last_seen_at=d["last_seen_at"], last_sync_at=d.get("last_sync_at") or 0,
        status=status, connectivity="online" if now - d["last_seen_at"] <= ONLINE_WINDOW_MS and not d["is_revoked"] else "offline",
        scopes=scopes, paired_via=d.get("paired_via") or "", revoked_at=d.get("revoked_at"), key=key,
        p2p_hosts=[h for h in (d.get("p2p_hosts") or "").split(",") if h],
    )


@router.get("/overview", response_model=Overview)
def overview(owner: OwnerContext = Depends(owner_session)):
    now = now_ms()
    with get_db() as conn:
        _expire_stale(conn)
        rows = conn.execute("SELECT * FROM devices ORDER BY last_seen_at DESC;").fetchall()
        pending = conn.execute("SELECT COUNT(*) FROM pairing_requests WHERE status = 'pending' AND expires_at > ?;", (now,)).fetchone()[0]
        a = conn.execute("SELECT last_login_at, totp_secret FROM accounts WHERE account_id = ?;", (owner.account_id,)).fetchone()
        rc = conn.execute("SELECT COUNT(*) FROM recovery_codes WHERE account_id = ? AND used_at IS NULL;", (owner.account_id,)).fetchone()[0]
    items = [_registry_item(r, now) for r in rows]
    active = [d for d in items if d.status != "revoked"]
    revoked = sorted([d for d in items if d.status == "revoked"], key=lambda d: d.revoked_at or 0, reverse=True)
    return Overview(
        generated_at=now, online_window_s=ONLINE_WINDOW_MS // 1000, devices_total=len(items),
        devices_trusted=sum(d.status == "trusted" for d in items), devices_restricted=sum(d.status == "restricted" for d in items),
        devices_revoked=len(revoked), devices_online=sum(d.connectivity == "online" for d in items), pending_requests=pending,
        recently_active=active[:5], recently_revoked=revoked[:3], last_login_at=a["last_login_at"] if a else None,
        mfa_enabled=bool(a and a["totp_secret"]), recovery_codes_remaining=rc,
    )


@router.get("/devices", response_model=List[RegistryDevice])
def devices(include_revoked: bool = True, owner: OwnerContext = Depends(owner_session)):
    now = now_ms()
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM devices ORDER BY is_revoked ASC, last_seen_at DESC, device_id ASC;").fetchall()
    return [_registry_item(r, now) for r in rows if include_revoked or not r["is_revoked"]]


def _get(conn, device_id: str):
    row = conn.execute("SELECT * FROM devices WHERE device_id = ?;", (device_id,)).fetchone()
    if not row:
        raise error(404, "not_found", "No such device.")
    return row


@router.get("/devices/{device_id}", response_model=RegistryDevice)
def device(device_id: str, owner: OwnerContext = Depends(owner_session)):
    with get_db() as conn:
        return _registry_item(_get(conn, device_id), now_ms())


@router.patch("/devices/{device_id}", response_model=RegistryDevice)
def rename(device_id: str, req: RenameRequest, owner: OwnerContext = Depends(owner_session)):
    name = _clean(req.device_name, 80)
    if not name:
        raise error(422, "bad_name", "Enter a name.")
    with get_db() as conn:
        old = _get(conn, device_id)
        conn.execute("UPDATE devices SET device_name = ? WHERE device_id = ?;", (name, device_id))
        audit.record(conn, "device_renamed", actor=owner.actor, device_id=device_id, ip=owner.ip, detail=f"{old['device_name']} → {name}")
        return _registry_item(_get(conn, device_id), now_ms())


@router.post("/devices/{device_id}/scopes", response_model=RegistryDevice)
def set_scopes(device_id: str, req: ScopesRequest, owner: OwnerContext = Depends(owner_session)):
    """Restricts (or restores) what a device may do. Enforced on every request of that device."""
    scopes = sorted(set(req.scopes))
    if any(s not in ALL_SCOPES for s in scopes):
        raise error(422, "bad_scope", "Unknown scope.")
    with get_db() as conn:
        d = _get(conn, device_id)
        if d["is_revoked"]:
            raise error(409, "revoked", "A revoked device has no access to change.")
        conn.execute("UPDATE devices SET scopes = ? WHERE device_id = ?;", (",".join(scopes), device_id))
        audit.record(conn, "device_scopes_changed", actor=owner.actor, device_id=device_id, ip=owner.ip,
                     detail=", ".join(scopes) or "no access")
        return _registry_item(_get(conn, device_id), now_ms())


@router.post("/devices/{device_id}/revoke", response_model=RegistryDevice)
def revoke(device_id: str, req: RevokeRequest, owner: OwnerContext = Depends(admin_session)):
    """Revokes the device: its token and key stop working at once, the P2P mesh key rotates and its
    reminders are released. Re-adding it needs a new, approved pairing. Needs admin mode (4.5.0); the device
    making the request cannot revoke itself here (it unpairs itself instead)."""
    from app.routers.admin_router import refuse_own_device

    if req.confirm_device_id != device_id:
        raise error(422, "confirmation_mismatch", "The confirmation does not match this device.")
    refuse_own_device(owner, device_id)
    now = now_ms()
    with get_db() as conn:
        d = _get(conn, device_id)
        if d["is_revoked"]:
            raise error(409, "already_revoked", "This device is already revoked.")
        released = _revoke(conn, device_id)
        audit.record(conn, "device_revoked", actor=owner.actor, device_id=device_id, ip=owner.ip,
                     detail=f"{d['device_name']}; {released or 0} reminder(s) released")
        return _registry_item(_get(conn, device_id), now)


@router.get("/pairing-requests", response_model=List[PairingRequestItem])
def pairing_requests(limit: int = Query(20, ge=1, le=100), owner: OwnerContext = Depends(owner_session)):
    """Recent pairing requests (no secrets). A pending one can only be approved by scanning its QR code."""
    with get_db() as conn:
        _expire_stale(conn)
        rows = conn.execute("SELECT * FROM pairing_requests ORDER BY created_at DESC LIMIT ?;", (limit,)).fetchall()
    return [PairingRequestItem(request_id=r["request_id"], status=r["status"], device_id=r["device_id"], device_name=r["device_name"],
                               device_type=r["device_type"], app_id=r["app_id"], created_at=r["created_at"], expires_at=r["expires_at"],
                               decided_at=r["decided_at"], consumed_at=r["consumed_at"],
                               fingerprint_short=short_fingerprint(r["key_fingerprint"])) for r in rows]


@router.get("/scopes")
def scopes(owner: OwnerContext = Depends(owner_session)):
    return [{"scope": s, "description": SCOPE_INFO[s]} for s in ALL_SCOPES]
