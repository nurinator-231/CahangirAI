"""Owner account: sign-in for the portal (cookie session) and for native clients (device-bound owner
session), session management, password change, TOTP two-factor authentication, recovery codes and the
security event log. No public registration: the owner is created on the server (`python -m app.account`)."""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field

from app import account as acct
from app import audit
from app.auth import _client_key, verify_device_token
from app.database import get_db, now_ms
from app.owner_auth import (
    OwnerContext, SlidingLimiter, clear_session_cookie, create_session, error, owner_session, rate_limited,
    set_session_cookie,
)
from app.security import new_totp_secret, totp_match, totp_uri, verify_password

router = APIRouter(prefix="/api/account", tags=["Owner account"])

# Failed sign-ins: per client address and per username (so one address cannot try many passwords and
# many addresses cannot hammer one account). A correct password with a missing 2FA code is not a failure.
_ip_failures = SlidingLimiter(10, 600)
_user_failures = SlidingLimiter(8, 900)
_sensitive_failures = SlidingLimiter(6, 900)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256)
    otp: Optional[str] = Field(None, max_length=12, description="6-digit authenticator code, when two-factor is on")
    recovery_code: Optional[str] = Field(None, max_length=40, description="Single-use recovery code instead of the authenticator code")


class AccountInfo(BaseModel):
    username: str
    display_name: str = ""
    mfa_enabled: bool


class LoginResponse(BaseModel):
    account: AccountInfo
    csrf_token: str
    session_id: str
    expires_at: int
    idle_timeout_s: int
    recovery_codes_remaining: int
    recovery_code_used: bool = False


class DeviceLoginResponse(BaseModel):
    owner_session: str
    session_id: str
    expires_at: int


class AccountStatus(BaseModel):
    configured: bool
    passkeys: bool = False


class SessionItem(BaseModel):
    session_id: str
    kind: str
    device_id: Optional[str] = None
    created_at: int
    last_used_at: int
    expires_at: int
    ip: str
    user_agent: str
    mfa: bool
    current: bool


class SecurityInfo(BaseModel):
    username: str
    created_at: int
    last_login_at: Optional[int] = None
    password_changed_at: int
    mfa_enabled: bool
    mfa_enabled_at: Optional[int] = None
    recovery_codes_remaining: int
    passkeys_supported: bool = False


class PasswordChange(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=1, max_length=256)


class PasswordConfirm(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class TotpSetupResponse(BaseModel):
    secret: str
    otpauth_uri: str


class CodeConfirm(BaseModel):
    code: str = Field(min_length=1, max_length=40)


class StepUp(BaseModel):
    password: str = Field(min_length=1, max_length=256)
    code: Optional[str] = Field(None, max_length=40, description="Authenticator code or a recovery code")


class RecoveryCodesResponse(BaseModel):
    recovery_codes: List[str]


class SecurityEvent(BaseModel):
    id: int
    at: int
    kind: str
    actor: str
    device_id: Optional[str] = None
    ip: str
    detail: str


class EventsResponse(BaseModel):
    events: List[SecurityEvent]
    has_more: bool


def _authenticate(req: LoginRequest, ip: str) -> dict:
    """Verifies password and second factor. Failures are audited in their own transaction (an exception
    would otherwise roll the audit record back) and only then raised."""
    user_key = req.username.strip().lower()
    for limiter, key in ((_ip_failures, ip), (_user_failures, user_key)):
        wait = limiter.blocked(key)
        if wait:
            raise rate_limited(wait, "Too many failed sign-in attempts. Try again later.")
    failure = None
    used_recovery = False
    with get_db() as conn:
        account = acct.get_by_username(conn, req.username)
        ok = verify_password(req.password, account["password_hash"] if account else None)
        if not ok:
            failure = ("invalid_credentials", "Incorrect username or password.", "password")
        elif acct.mfa_enabled(account):
            if req.otp:
                if not acct.check_totp(conn, account, req.otp):
                    failure = ("mfa_invalid", "That code is not valid. Use the current code from your authenticator.", "otp")
            elif req.recovery_code:
                if acct.use_recovery_code(conn, account, req.recovery_code):
                    used_recovery = True
                    audit.record(conn, "recovery_code_used", actor="login", ip=ip,
                                 detail=f"{acct.recovery_codes_remaining(conn, account['account_id'])} left")
                else:
                    failure = ("mfa_invalid", "That recovery code is not valid or was already used.", "recovery_code")
            else:
                # Correct password, second factor still needed. Not counted as a failure.
                raise error(401, "mfa_required", "Enter the code from your authenticator app.")
        if not failure:
            conn.execute("UPDATE accounts SET last_login_at = ? WHERE account_id = ?;", (now_ms(), account["account_id"]))
            account = acct.get_owner(conn) if account["account_id"] == acct.OWNER_ID else account
    if failure:
        _ip_failures.hit(ip)
        _user_failures.hit(user_key)
        with get_db() as conn:
            if account:
                audit.record(conn, "login_failed", actor="login", ip=ip, detail=f"wrong {failure[2]}")
        raise error(401, failure[0], failure[1])
    _user_failures.clear(user_key)
    account["_used_recovery"] = used_recovery
    return account


@router.get("/status", response_model=AccountStatus)
def status():
    """Whether an owner account exists on this server (so the portal can explain how to create one)."""
    with get_db() as conn:
        return AccountStatus(configured=acct.get_owner(conn) is not None)


@router.post("/login", response_model=LoginResponse)
def login(req: LoginRequest, request: Request, response: Response):
    """Browser sign-in. Sets the HttpOnly session cookie; a new session id is issued on every sign-in
    (no session fixation). Errors: 401 invalid_credentials | mfa_required | mfa_invalid, 429 rate_limited."""
    ip = _client_key(request)
    account = _authenticate(req, ip)
    mfa = acct.mfa_enabled(account)
    with get_db() as conn:
        s = create_session(conn, account["account_id"], "browser", ip, request.headers.get("user-agent", ""), mfa)
        audit.record(conn, "login", actor=f"browser-session:{s['session_id'][:8]}", ip=ip,
                     detail="with recovery code" if account["_used_recovery"] else ("with 2FA" if mfa else "password only"))
        remaining = acct.recovery_codes_remaining(conn, account["account_id"])
    set_session_cookie(response, s["token"], s["expires_at"] // 1000 - now_ms() // 1000)
    response.headers["Cache-Control"] = "no-store"
    return LoginResponse(
        account=AccountInfo(username=account["username"], display_name=account["display_name"], mfa_enabled=mfa),
        csrf_token=s["csrf_token"], session_id=s["session_id"], expires_at=s["expires_at"],
        idle_timeout_s=s["idle_timeout_s"], recovery_codes_remaining=remaining, recovery_code_used=account["_used_recovery"],
    )


@router.post("/device-login", response_model=DeviceLoginResponse)
def device_login(req: LoginRequest, request: Request, device_id: str = Depends(verify_device_token)):
    """A paired native client (e.g. the launcher) signs the owner in to approve a device. The returned
    `owner_session` works only with this device's bearer token, expires after a few minutes and must be
    kept in memory only. Send it as `X-Owner-Session`."""
    ip = _client_key(request)
    account = _authenticate(req, ip)
    with get_db() as conn:
        s = create_session(conn, account["account_id"], "device", ip, request.headers.get("user-agent", ""),
                           acct.mfa_enabled(account), device_id=device_id)
        audit.record(conn, "login", actor=f"device-session:{s['session_id'][:8]}", device_id=device_id, ip=ip,
                     detail="owner sign-in on a paired device")
    return DeviceLoginResponse(owner_session=s["token"], session_id=s["session_id"], expires_at=s["expires_at"])


@router.post("/logout")
def logout(response: Response, owner: OwnerContext = Depends(owner_session)):
    with get_db() as conn:
        conn.execute("UPDATE account_sessions SET revoked_at = ? WHERE session_id = ?;", (now_ms(), owner.session_id))
        audit.record(conn, "logout", actor=owner.actor, ip=owner.ip)
    clear_session_cookie(response)
    return {"success": True}


@router.get("/session", response_model=LoginResponse)
def current_session(response: Response, owner: OwnerContext = Depends(owner_session)):
    """The signed-in account and this session's CSRF token (the portal calls this after a reload)."""
    with get_db() as conn:
        a = acct.get_owner(conn)
        s = conn.execute("SELECT * FROM account_sessions WHERE session_id = ?;", (owner.session_id,)).fetchone()
        remaining = acct.recovery_codes_remaining(conn, owner.account_id)
    response.headers["Cache-Control"] = "no-store"
    return LoginResponse(
        account=AccountInfo(username=a["username"], display_name=a["display_name"], mfa_enabled=acct.mfa_enabled(a)),
        csrf_token=s["csrf_token"], session_id=s["session_id"], expires_at=s["expires_at"],
        idle_timeout_s=s["idle_timeout_ms"] // 1000, recovery_codes_remaining=remaining,
    )


@router.get("/sessions", response_model=List[SessionItem])
def list_sessions(owner: OwnerContext = Depends(owner_session)):
    now = now_ms()
    with get_db() as conn:
        rows = conn.execute(
            """SELECT * FROM account_sessions WHERE account_id = ? AND revoked_at IS NULL AND expires_at > ?
               AND last_used_at + idle_timeout_ms > ? ORDER BY last_used_at DESC;""",
            (owner.account_id, now, now),
        ).fetchall()
    return [SessionItem(session_id=r["session_id"], kind=r["kind"], device_id=r["device_id"], created_at=r["created_at"],
                        last_used_at=r["last_used_at"], expires_at=min(r["expires_at"], r["last_used_at"] + r["idle_timeout_ms"]),
                        ip=r["ip"], user_agent=r["user_agent"], mfa=bool(r["mfa"]), current=r["session_id"] == owner.session_id)
            for r in rows]


@router.post("/sessions/{session_id}/revoke")
def revoke_session(session_id: str, response: Response, owner: OwnerContext = Depends(owner_session)):
    with get_db() as conn:
        cur = conn.execute("UPDATE account_sessions SET revoked_at = ? WHERE session_id = ? AND account_id = ? AND revoked_at IS NULL;",
                           (now_ms(), session_id[:32], owner.account_id))
        if cur.rowcount == 0:
            raise error(404, "not_found", "That session has already ended.")
        audit.record(conn, "session_revoked", actor=owner.actor, ip=owner.ip, detail=f"session {session_id[:8]}")
    if session_id == owner.session_id:
        clear_session_cookie(response)
    return {"success": True, "current": session_id == owner.session_id}


def _step_up(conn, owner: OwnerContext, password: str, code: Optional[str], need_code: bool) -> dict:
    """Re-authentication for sensitive changes. Returns the account or raises (after auditing)."""
    wait = _sensitive_failures.blocked(owner.account_id)
    if wait:
        raise rate_limited(wait)
    a = acct.get_owner(conn)
    ok = verify_password(password, a["password_hash"])
    if ok and need_code and acct.mfa_enabled(a):
        ok = bool(code) and (acct.check_totp(conn, a, code) or acct.use_recovery_code(conn, a, code))
    if not ok:
        _sensitive_failures.hit(owner.account_id)
        return {}
    return a


def _fail_step_up(owner: OwnerContext, what: str):
    with get_db() as conn:
        audit.record(conn, "reauth_failed", actor=owner.actor, ip=owner.ip, detail=what)
    raise error(403, "reauth_failed", "The password or code is not correct.")


@router.get("/security", response_model=SecurityInfo)
def security(owner: OwnerContext = Depends(owner_session)):
    with get_db() as conn:
        a = acct.get_owner(conn)
        remaining = acct.recovery_codes_remaining(conn, owner.account_id)
    return SecurityInfo(username=a["username"], created_at=a["created_at"], last_login_at=a["last_login_at"],
                        password_changed_at=a["password_changed_at"], mfa_enabled=acct.mfa_enabled(a),
                        mfa_enabled_at=a["totp_enabled_at"], recovery_codes_remaining=remaining)


@router.post("/password")
def change_password(req: PasswordChange, owner: OwnerContext = Depends(owner_session)):
    """Changes the password. Every other session is signed out; this one stays."""
    with get_db() as conn:
        a = _step_up(conn, owner, req.current_password, None, need_code=False)
        if a:
            try:
                n = acct.set_password(conn, a, req.new_password, owner.actor, owner.ip, keep_session=owner.session_id)
            except acct.AccountError as e:
                raise error(e.status, e.code, e.message)
    if not a:
        _fail_step_up(owner, "password change")
    return {"success": True, "sessions_signed_out": n}


@router.post("/mfa/totp/setup", response_model=TotpSetupResponse)
def totp_setup(req: PasswordConfirm, owner: OwnerContext = Depends(owner_session)):
    """Starts TOTP enrolment: a new secret that becomes active only after /confirm with a valid code."""
    with get_db() as conn:
        a = _step_up(conn, owner, req.password, None, need_code=False)
        if a:
            if acct.mfa_enabled(a):
                raise error(409, "already_enabled", "Two-factor authentication is already on.")
            secret = new_totp_secret()
            conn.execute("UPDATE accounts SET totp_pending_secret = ? WHERE account_id = ?;", (secret, a["account_id"]))
    if not a:
        _fail_step_up(owner, "2FA setup")
    return TotpSetupResponse(secret=secret, otpauth_uri=totp_uri(secret, a["username"]))


@router.post("/mfa/totp/confirm", response_model=RecoveryCodesResponse)
def totp_confirm(req: CodeConfirm, owner: OwnerContext = Depends(owner_session)):
    """Turns TOTP on once the authenticator shows a valid code. Returns ten recovery codes, shown once."""
    with get_db() as conn:
        a = acct.get_owner(conn)
        pending = a.get("totp_pending_secret")
        if not pending:
            raise error(409, "no_setup", "Start the setup again.")
        step = totp_match(pending, req.code, 0)
        if step is None:
            raise error(400, "mfa_invalid", "That code is not valid. Check the time on your phone and try the current code.")
        conn.execute("UPDATE accounts SET totp_secret = ?, totp_pending_secret = NULL, totp_last_step = ?, totp_enabled_at = ? WHERE account_id = ?;",
                     (pending, step, now_ms(), a["account_id"]))
        codes = acct.new_recovery_codes(conn, a["account_id"])
        conn.execute("UPDATE account_sessions SET mfa = 1 WHERE session_id = ?;", (owner.session_id,))
        audit.record(conn, "mfa_enabled", actor=owner.actor, ip=owner.ip, detail="TOTP")
    return RecoveryCodesResponse(recovery_codes=codes)


@router.post("/mfa/totp/disable")
def totp_disable(req: StepUp, owner: OwnerContext = Depends(owner_session)):
    with get_db() as conn:
        a = _step_up(conn, owner, req.password, req.code, need_code=True)
        if a:
            if not acct.mfa_enabled(a):
                raise error(409, "not_enabled", "Two-factor authentication is off.")
            acct.disable_mfa(conn, a["account_id"], owner.actor, owner.ip)
    if not a:
        _fail_step_up(owner, "2FA disable")
    return {"success": True}


@router.post("/recovery-codes", response_model=RecoveryCodesResponse)
def regenerate_recovery_codes(req: StepUp, owner: OwnerContext = Depends(owner_session)):
    """Replaces all recovery codes (the old ones stop working). Needs the password and a current code."""
    with get_db() as conn:
        a = _step_up(conn, owner, req.password, req.code, need_code=True)
        if a:
            if not acct.mfa_enabled(a):
                raise error(409, "not_enabled", "Turn on two-factor authentication first.")
            codes = acct.new_recovery_codes(conn, a["account_id"])
            audit.record(conn, "recovery_codes_regenerated", actor=owner.actor, ip=owner.ip)
    if not a:
        _fail_step_up(owner, "recovery codes")
    return RecoveryCodesResponse(recovery_codes=codes)


@router.get("/events", response_model=EventsResponse)
def events(limit: int = Query(50, ge=1, le=200), before: Optional[int] = Query(None, ge=1),
           owner: OwnerContext = Depends(owner_session)):
    with get_db() as conn:
        audit.prune(conn)
        rows = conn.execute(
            "SELECT * FROM security_events WHERE id < ? ORDER BY id DESC LIMIT ?;", (before or 2 ** 62, limit + 1)
        ).fetchall()
    items = [SecurityEvent(**dict(r)) for r in rows[:limit]]
    return EventsResponse(events=items, has_more=len(rows) > limit)
