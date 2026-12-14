"""Admin mode (4.5.0): turning it on and off, and removing devices.

Turning admin mode on needs an owner session plus a fresh proof (see app/admin_mode.py). Removing or revoking a
device needs admin mode; the device that is making the request can never remove itself here (it unpairs itself
from its own Devices page instead), so the owner cannot lock themselves out by a slip of the finger.
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app import account as acct
from app import audit, config
from app.admin_mode import (
    admin_session, admin_until, code_kind, consume_admin_code, end_admin, looks_like_admin_code, start_admin,
)
from app.database import get_db, now_ms
from app.owner_auth import OwnerContext, SlidingLimiter, error, owner_session, rate_limited
from app.routers.auth_router import _revoke
from app.security import verify_password

router = APIRouter(prefix="/api/admin", tags=["Admin mode"])

# Wrong password or code while turning admin mode on: 5 per account per 15 minutes.
_admin_failures = SlidingLimiter(5, 900)


class AdminStatus(BaseModel):
    admin: bool
    admin_until: Optional[int] = None
    mode_minutes: int
    mfa_enabled: bool
    accepted_proofs: List[str] = Field(description="Second proofs this server accepts right now: admin_code, totp, recovery_code")
    this_device: Optional[str] = None


class ElevateRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)
    code: str = Field(min_length=1, max_length=40, description="Authenticator code, recovery code, or a server admin code")


class RemoveRequest(BaseModel):
    confirm_device_id: str = Field(min_length=1, max_length=100, description="Must repeat the device id (explicit confirmation)")


class RemoveResponse(BaseModel):
    removed: bool
    device_id: str
    device_name: str
    revoked_now: bool
    reminders_released: int


def _status(conn, owner: OwnerContext) -> AdminStatus:
    a = acct.get_owner(conn)
    mfa = bool(a and acct.mfa_enabled(a))
    until = admin_until(conn, owner.session_id)
    on = until > now_ms()
    return AdminStatus(admin=on, admin_until=until if on else None, mode_minutes=config.ADMIN_MODE_S // 60, mfa_enabled=mfa,
                       accepted_proofs=["admin_code"] + (["totp", "recovery_code"] if mfa else []), this_device=owner.device_id)


@router.get("/status", response_model=AdminStatus)
def status(owner: OwnerContext = Depends(owner_session)):
    with get_db() as conn:
        return _status(conn, owner)


@router.post("/elevate", response_model=AdminStatus)
def elevate(req: ElevateRequest, owner: OwnerContext = Depends(owner_session)):
    """Turns admin mode on for this owner session: the password again plus an admin code from the server shell
    (`python -m app.admin_code create`), or, when 2FA is on, the authenticator code or a recovery code."""
    wait = _admin_failures.blocked(owner.account_id)
    if wait:
        raise rate_limited(wait)
    ok = False
    with get_db() as conn:
        a = acct.get_owner(conn)
        if a and verify_password(req.password, a["password_hash"]):
            if looks_like_admin_code(req.code):
                ok = consume_admin_code(conn, req.code, owner.session_id)
            elif acct.mfa_enabled(a):
                ok = acct.check_totp(conn, a, req.code) or acct.use_recovery_code(conn, a, req.code)
        if ok:
            start_admin(conn, owner)
            audit.record(conn, "admin_mode_on", actor=owner.actor, device_id=owner.device_id, ip=owner.ip,
                         detail=f"with {code_kind(req.code)}")
            _admin_failures.clear(owner.account_id)
            return _status(conn, owner)
    _admin_failures.hit(owner.account_id)
    with get_db() as conn:
        audit.record(conn, "admin_mode_failed", actor=owner.actor, device_id=owner.device_id, ip=owner.ip,
                     detail=f"with {code_kind(req.code)}")
    raise error(403, "admin_proof_failed", "The password or code is not correct, or the code was already used.")


@router.post("/exit", response_model=AdminStatus)
def exit_admin(owner: OwnerContext = Depends(owner_session)):
    with get_db() as conn:
        if admin_until(conn, owner.session_id) > now_ms():
            audit.record(conn, "admin_mode_off", actor=owner.actor, device_id=owner.device_id, ip=owner.ip)
        end_admin(conn, owner.session_id)
        return _status(conn, owner)


def refuse_own_device(owner: OwnerContext, device_id: str) -> None:
    if owner.device_id and owner.device_id == device_id:
        raise error(409, "own_device", "This is the device you are using. Unpair it from its own Devices page.")


@router.post("/devices/{device_id}/remove", response_model=RemoveResponse)
def remove_device(device_id: str, req: RemoveRequest, owner: OwnerContext = Depends(admin_session)):
    """Removes a device from the registry. A device that still works is revoked first (token and key stop at once,
    owner sessions bound to it end, the P2P mesh key rotates, its reminders are released). Adding it again needs a
    new, approved pairing. The security log keeps the record."""
    if req.confirm_device_id != device_id:
        raise error(422, "confirmation_mismatch", "The confirmation does not match this device.")
    refuse_own_device(owner, device_id)
    with get_db() as conn:
        d = conn.execute("SELECT * FROM devices WHERE device_id = ?;", (device_id,)).fetchone()
        if not d:
            raise error(404, "not_found", "No such device.")
        revoked_now = not d["is_revoked"]
        released = (_revoke(conn, device_id) or 0) if revoked_now else 0
        conn.execute("DELETE FROM devices WHERE device_id = ?;", (device_id,))
        conn.execute("DELETE FROM key_challenges WHERE device_id = ?;", (device_id,))
        audit.record(conn, "device_removed", actor=owner.actor, device_id=device_id, ip=owner.ip,
                     detail=f"{d['device_name']}; {'revoked and ' if revoked_now else ''}removed; {released} reminder(s) released")
    return RemoveResponse(removed=True, device_id=device_id, device_name=d["device_name"], revoked_now=revoked_now,
                          reminders_released=released)
