import hashlib
import hmac
import threading
import time
from collections import defaultdict, deque
from typing import Optional

from fastapi import Header, HTTPException, Query, Request, status

from app.config import ADMIN_TOKEN
from app.database import get_db

# Kept for compatibility: existing paired devices' token hashes were created with it.
# Device tokens are 256-bit random values, so a static salt is sufficient.
SALT = "cahangir_tailscale_v3_salt"

_FAIL_WINDOW_S = 600
_FAIL_LIMIT = 10
_failures = defaultdict(deque)
_fail_lock = threading.Lock()


def hash_token(token: str) -> str:
    return hashlib.sha256((token + SALT).encode("utf-8")).hexdigest()


def _client_key(request: Optional[Request]) -> str:
    if request is None or request.client is None:
        return "unknown"
    return request.client.host or "unknown"


def _check_throttle(key: str):
    with _fail_lock:
        q = _failures[key]
        cutoff = time.time() - _FAIL_WINDOW_S
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= _FAIL_LIMIT:
            raise HTTPException(status_code=429, detail="Too many failed authentication attempts. Try again later.")


def _record_failure(key: str):
    with _fail_lock:
        _failures[key].append(time.time())


def reset_throttle():
    with _fail_lock:
        _failures.clear()
    for limiter in _LIMITERS:
        limiter.reset()


_LIMITERS = []


# After a token rotation the previous token keeps working for this long, until the new
# token is used for the first time. A client that lost the rotation response can retry.
ROTATION_GRACE_MS = 10 * 60 * 1000


def _parse_bearer(authorization: Optional[str]) -> str:
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization header missing. Expected: Bearer <device_token>",
        )
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authorization format. Expected: Bearer <device_token>",
        )
    return parts[1]


def _lookup_device(conn, token: str) -> Optional[dict]:
    """Returns the device row for a current token, or for a previous token that is still
    inside its rotation grace period. Admin credentials are never device credentials."""
    thash = hash_token(token)
    now = int(time.time() * 1000)
    row = conn.execute("SELECT device_id, is_revoked, prev_token_hash FROM devices WHERE token_hash = ?;", (thash,)).fetchone()
    if row:
        if row["prev_token_hash"]:
            # First use of the new token ends the grace period of the old one.
            conn.execute("UPDATE devices SET prev_token_hash = NULL, prev_valid_until = 0 WHERE device_id = ?;", (row["device_id"],))
        return {"device_id": row["device_id"], "is_revoked": row["is_revoked"], "via_previous": False}
    row = conn.execute(
        "SELECT device_id, is_revoked FROM devices WHERE prev_token_hash = ? AND prev_valid_until > ?;", (thash, now)
    ).fetchone()
    if row:
        return {"device_id": row["device_id"], "is_revoked": row["is_revoked"], "via_previous": True}
    return None


def verify_device_token(request: Request, authorization: Optional[str] = Header(None)) -> str:
    """Validates `Authorization: Bearer <device_token>` against non-revoked devices and
    returns the device_id. The admin token is NOT accepted here (it only pairs and
    manages devices, through X-Admin-Token)."""
    key = _client_key(request)
    _check_throttle(key)
    token = _parse_bearer(authorization)
    with get_db() as conn:
        dev = _lookup_device(conn, token)
        if dev is None:
            _record_failure(key)
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or unknown device token.")
        if dev["is_revoked"]:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Device access has been revoked.")
        conn.execute(
            "UPDATE devices SET last_seen_at = ? WHERE device_id = ?;",
            (int(time.time() * 1000), dev["device_id"]),
        )
        return dev["device_id"]


def optional_device(request: Request, authorization: Optional[str] = Header(None)) -> Optional[str]:
    """Device id when a valid device token is presented, otherwise None (never raises for a
    missing or bad token; bad tokens still count towards the brute-force throttle)."""
    if not authorization:
        return None
    key = _client_key(request)
    try:
        _check_throttle(key)
        token = _parse_bearer(authorization)
    except HTTPException:
        return None
    with get_db() as conn:
        dev = _lookup_device(conn, token)
    if dev is None:
        _record_failure(key)
        return None
    return None if dev["is_revoked"] else dev["device_id"]


class DeviceRateLimiter:  # noqa: E302
    """Sliding one-minute window per device, for expensive endpoints (AI)."""

    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, device_id: str):
        now = time.time()
        with self._lock:
            q = self._hits[device_id]
            while q and q[0] < now - 60:
                q.popleft()
            if len(q) >= self.per_minute:
                retry = max(1, int(60 - (now - q[0])) + 1)
                raise HTTPException(
                    status_code=429,
                    detail={"error": "rate_limited", "message": "Too many requests from this device.", "retry_after_s": retry},
                    headers={"Retry-After": str(retry)},
                )
            q.append(now)

    def register(self):
        _LIMITERS.append(self)
        return self

    def reset(self):
        with self._lock:
            self._hits.clear()


def verify_admin_token(admin_token: Optional[str], request: Optional[Request] = None):
    key = _client_key(request)
    _check_throttle(key)
    if not admin_token or not hmac.compare_digest(admin_token.encode(), ADMIN_TOKEN.encode()):
        _record_failure(key)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid admin token.")


def admin_dependency(
    request: Request,
    x_admin_token: Optional[str] = Header(None),
    admin_token: Optional[str] = Query(None, description="Deprecated: use the X-Admin-Token header"),
) -> bool:
    """Admin auth for GET/POST endpoints. Prefer the X-Admin-Token header; the query
    parameter is still accepted so existing clients keep working."""
    verify_admin_token(x_admin_token or admin_token, request)
    return True
