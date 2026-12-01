"""Owner sessions: how the portal (browser) and a native client (the launcher) act as the owner.

* Browser session: an opaque random token in an HttpOnly, Secure, SameSite cookie (never readable by
  JavaScript, never in a URL). Every state-changing request also needs the session's CSRF token in the
  `X-CSRF-Token` header, and a browser Origin, when sent, must be an allowed portal origin.
* Device owner session: a native client that is already a paired device signs the owner in with the same
  account credentials and gets a short-lived token (default 10 minutes) for `X-Owner-Session`. It is bound
  to that device: it works only together with that device's own bearer token. The client keeps it in memory.

Only SHA-256 hashes of session tokens are stored. Idle and absolute timeouts apply to both kinds.
"""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Optional

from fastapi import Header, HTTPException, Request

from app import config
from app.auth import _client_key, _lookup_device, _parse_bearer
from app.database import get_db, now_ms
from app.security import sha256_hex

COOKIE_SECURE_NAME = "__Host-cg_session"
COOKIE_DEV_NAME = "cg_session"
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def cookie_name() -> str:
    # The __Host- prefix makes browsers refuse the cookie unless it is Secure, host-only and Path=/.
    return COOKIE_SECURE_NAME if config.PORTAL_COOKIE_SECURE else COOKIE_DEV_NAME


def set_session_cookie(response, token: str, max_age_s: int) -> None:
    response.set_cookie(
        cookie_name(), token, max_age=max_age_s, path="/", secure=config.PORTAL_COOKIE_SECURE,
        httponly=True, samesite=config.PORTAL_COOKIE_SAMESITE,
    )


def clear_session_cookie(response) -> None:
    response.delete_cookie(cookie_name(), path="/", secure=config.PORTAL_COOKIE_SECURE, httponly=True,
                           samesite=config.PORTAL_COOKIE_SAMESITE)


class SlidingLimiter:
    """At most `limit` events per `window_s` per key (in memory; the backend runs one worker)."""

    _all = []

    def __init__(self, limit: int, window_s: int):
        self.limit, self.window_s = limit, window_s
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()
        SlidingLimiter._all.append(self)

    def _trim(self, key):
        q = self._hits[key]
        cutoff = time.time() - self.window_s
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def blocked(self, key: str) -> Optional[int]:
        """Seconds until the key may try again, or None."""
        with self._lock:
            q = self._trim(key)
            if len(q) >= self.limit:
                return max(1, int(self.window_s - (time.time() - q[0])) + 1)
            return None

    def hit(self, key: str) -> None:
        with self._lock:
            self._trim(key).append(time.time())

    def clear(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)

    @classmethod
    def reset_all(cls):
        for lim in cls._all:
            with lim._lock:
                lim._hits.clear()


# The error code is also sent as a header: some HTTP clients (the JDK's HttpURLConnection in streaming mode) drop
# the body of a 401, and a client must never mistake "owner sign-in expired" for "this device is no longer paired".
ERROR_HEADER = "X-Cahangir-Error"


def rate_limited(retry_s: int, message: str = "Too many attempts. Try again later."):
    return HTTPException(status_code=429, detail={"error": "rate_limited", "message": message, "retry_after_s": retry_s},
                         headers={"Retry-After": str(retry_s), ERROR_HEADER: "rate_limited"})


def error(status: int, code: str, message: str):
    return HTTPException(status_code=status, detail={"error": code, "message": message}, headers={ERROR_HEADER: code})


@dataclass
class OwnerContext:
    account_id: str
    username: str
    session_id: str
    kind: str              # browser | device
    device_id: Optional[str]
    ip: str
    mfa: bool

    @property
    def actor(self) -> str:
        return f"{self.kind}-session:{self.session_id[:8]}" + (f" via {self.device_id}" if self.device_id else "")


def create_session(conn, account_id: str, kind: str, ip: str, user_agent: str, mfa: bool,
                   device_id: Optional[str] = None) -> dict:
    token = secrets.token_urlsafe(32)
    session_id = secrets.token_hex(8)
    now = now_ms()
    if kind == "browser":
        lifetime, idle = config.SESSION_ABSOLUTE_S, config.SESSION_IDLE_S
    else:
        lifetime = idle = config.DEVICE_OWNER_SESSION_S
    csrf = secrets.token_urlsafe(24) if kind == "browser" else ""
    conn.execute(
        """INSERT INTO account_sessions (session_id, token_hash, account_id, kind, device_id, csrf_token, created_at,
               last_used_at, expires_at, idle_timeout_ms, ip, user_agent, mfa)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);""",
        (session_id, sha256_hex("s:" + token), account_id, kind, device_id, csrf, now, now, now + lifetime * 1000,
         idle * 1000, ip[:64], (user_agent or "")[:200], 1 if mfa else 0),
    )
    # Housekeeping: sessions that ended more than 30 days ago are removed.
    conn.execute("DELETE FROM account_sessions WHERE expires_at < ? OR revoked_at < ?;", (now - 30 * 86400_000, now - 30 * 86400_000))
    return {"token": token, "session_id": session_id, "csrf_token": csrf, "expires_at": now + lifetime * 1000,
            "idle_timeout_s": idle}


def _load_session(conn, token: str, kind: str) -> Optional[dict]:
    row = conn.execute("SELECT s.*, a.username FROM account_sessions s JOIN accounts a ON a.account_id = s.account_id "
                       "WHERE s.token_hash = ? AND s.kind = ?;", (sha256_hex("s:" + token), kind)).fetchone()
    if not row:
        return None
    s = dict(row)
    now = now_ms()
    if s["revoked_at"] or s["expires_at"] <= now or s["last_used_at"] + s["idle_timeout_ms"] <= now:
        return None
    return s


def _origin_allowed(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return True  # non-browser client, or a same-origin request from an older browser; CSRF token still required
    origin = origin.rstrip("/")
    if origin in config.PORTAL_ORIGINS:
        return True
    host = request.headers.get("host", "")
    return origin in (f"https://{host}", f"http://{host}") and bool(host)


def owner_session(request: Request, authorization: Optional[str] = Header(None),
                  x_owner_session: Optional[str] = Header(None), x_csrf_token: Optional[str] = Header(None)) -> OwnerContext:
    """Dependency: the request acts as the signed-in owner. 401 `session_required` otherwise."""
    ip = _client_key(request)
    with get_db() as conn:
        if x_owner_session:
            # Native client: owner session bound to the paired device that presents it.
            token = _parse_bearer(authorization)
            dev = _lookup_device(conn, token)
            if dev is None or dev["is_revoked"]:
                raise error(401, "session_required", "Sign in again.")
            s = _load_session(conn, x_owner_session, "device")
            if s is None or s["device_id"] != dev["device_id"]:
                raise error(401, "session_required", "The owner sign-in on this device expired. Sign in again.")
        else:
            token = request.cookies.get(cookie_name())
            s = _load_session(conn, token, "browser") if token else None
            if s is None:
                raise error(401, "session_required", "Your session ended. Sign in again.")
            if request.method in UNSAFE_METHODS:
                if not _origin_allowed(request):
                    raise error(403, "bad_origin", "This request did not come from the Cahangir portal.")
                if not x_csrf_token or not hmac.compare_digest(x_csrf_token, s["csrf_token"]):
                    raise error(403, "csrf_failed", "The page is out of date. Reload it and try again.")
        conn.execute("UPDATE account_sessions SET last_used_at = ? WHERE session_id = ?;", (now_ms(), s["session_id"]))
    return OwnerContext(s["account_id"], s["username"], s["session_id"], s["kind"], s["device_id"], ip, bool(s["mfa"]))
