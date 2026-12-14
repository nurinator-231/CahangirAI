"""Admin mode: proving that the person behind an owner session is really the owner, right now.

An owner session (portal cookie, or the launcher's short device-bound session) only proves that someone typed the
owner's password. Admin mode adds a second, fresh proof and is required for the actions that can lock someone out
of their own system: revoking and removing devices.

    owner session  +  password again  +  one of
                                          * the current authenticator (TOTP) code        (when 2FA is on)
                                          * an unused recovery code                       (when 2FA is on)
                                          * a single-use admin code printed on the server (always)
                  =  admin mode for CAHANGIR_ADMIN_MODE_MINUTES (default 5), bound to that one session

The admin code is made on the server itself (`python -m app.admin_code create`), so only someone with shell access
to the Cahangir server can make one. Without 2FA it is the only second proof, so a paired device that learned the
password still cannot become admin. Codes: 10 characters (about 50 bits), valid CAHANGIR_ADMIN_CODE_MINUTES (default
10), single use, a new code cancels the previous unused one, only the SHA-256 hash is stored.

Everything is checked here, on the server: a client that hides or shows a button changes nothing.
"""
from __future__ import annotations

import secrets
from typing import Optional

from fastapi import Depends

from app import config
from app.database import now_ms
from app.owner_auth import OwnerContext, error, owner_session
from app.security import sha256_hex

_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I
CODE_LENGTH = 10


def normalize_admin_code(code: str) -> str:
    return "".join(ch for ch in (code or "").upper() if ch.isalnum())


def looks_like_admin_code(code: str) -> bool:
    c = normalize_admin_code(code)
    return len(c) == CODE_LENGTH and all(ch in _ALPHABET for ch in c)


def _hash(code: str) -> str:
    return sha256_hex("admin-code:" + normalize_admin_code(code))


def issue_admin_code(conn) -> dict:
    """A new single-use admin code. Any earlier unused code stops working."""
    now = now_ms()
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(CODE_LENGTH))
    conn.execute("UPDATE admin_codes SET expires_at = ? WHERE used_at IS NULL AND expires_at > ?;", (now, now))
    conn.execute("DELETE FROM admin_codes WHERE expires_at < ?;", (now - 30 * 86400_000,))
    expires = now + config.ADMIN_CODE_TTL_S * 1000
    conn.execute("INSERT INTO admin_codes (code_hash, created_at, expires_at) VALUES (?, ?, ?);", (_hash(raw), now, expires))
    return {"code": f"{raw[:5]}-{raw[5:]}", "expires_at": expires}


def consume_admin_code(conn, code: str, session_id: str) -> bool:
    """Uses the code up (one conditional update, so it can win only once)."""
    if not looks_like_admin_code(code):
        return False
    now = now_ms()
    cur = conn.execute(
        "UPDATE admin_codes SET used_at = ?, used_by_session = ? WHERE code_hash = ? AND used_at IS NULL AND expires_at > ?;",
        (now, session_id, _hash(code), now),
    )
    return cur.rowcount == 1


def admin_until(conn, session_id: str) -> int:
    row = conn.execute("SELECT admin_until FROM account_sessions WHERE session_id = ?;", (session_id,)).fetchone()
    return int(row["admin_until"] or 0) if row else 0


def admin_session(owner: OwnerContext = Depends(owner_session)) -> OwnerContext:
    """Dependency: an owner session that is in admin mode right now. 403 `admin_required` otherwise.
    (owner_session has already checked that the session itself is valid and, for a device, not revoked.)"""
    from app.database import get_db

    with get_db() as conn:
        until = admin_until(conn, owner.session_id)
    if until <= now_ms():
        raise error(403, "admin_required", "Turn on admin mode first.")
    return owner


def end_admin(conn, session_id: str) -> None:
    conn.execute("UPDATE account_sessions SET admin_until = 0 WHERE session_id = ?;", (session_id,))


def start_admin(conn, owner: OwnerContext) -> int:
    row = conn.execute("SELECT expires_at FROM account_sessions WHERE session_id = ?;", (owner.session_id,)).fetchone()
    until = now_ms() + config.ADMIN_MODE_S * 1000
    if row:
        until = min(until, int(row["expires_at"]))
    conn.execute("UPDATE account_sessions SET admin_until = ? WHERE session_id = ?;", (until, owner.session_id))
    return until


def code_kind(code: Optional[str]) -> str:
    """For the audit log only: which kind of second proof was offered (never the code itself)."""
    if not code:
        return "none"
    if looks_like_admin_code(code):
        return "admin code"
    digits = "".join(ch for ch in code if ch.isdigit())
    return "authenticator code" if len(digits) == 6 and len(code.strip()) <= 7 else "recovery code"
