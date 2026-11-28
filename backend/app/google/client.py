"""Google OAuth 2.0 (PKCE, loopback redirect) and an HTTP client with retries.

No Google SDK is used: plain HTTPS via httpx keeps the dependency footprint small on the
Debian server. The HTTP transport is injectable so the whole integration is tested
against a fake Google (tests/fake_google.py).

Token handling:
* Only the refresh token and the current access token are stored, encrypted with Fernet
  (key from CAHANGIR_SECRET_KEY_FILE, mode 600, never in the database or backups).
* Access tokens are refreshed shortly before expiry and once more on a 401.
* `invalid_grant` on refresh means the user revoked access (or the token expired): the
  account is marked `revoked` and every sync stops until the user reconnects.
"""
import base64
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from app import config
from app.database import get_db, get_meta, now_ms, set_meta

logger = logging.getLogger("cahangir.google")

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

SCOPE_GMAIL_READ = "https://www.googleapis.com/auth/gmail.readonly"
SCOPE_CAL_READ = "https://www.googleapis.com/auth/calendar.readonly"
SCOPE_CAL_WRITE = "https://www.googleapis.com/auth/calendar.events"
SCOPE_PUBSUB = "https://www.googleapis.com/auth/pubsub"
BASE_SCOPES = ["openid", "email", SCOPE_CAL_READ, SCOPE_GMAIL_READ]

ACCOUNT = "primary"
_transport: Optional[httpx.BaseTransport] = None  # tests inject a fake Google here
_lock = threading.RLock()


class GoogleError(Exception):
    def __init__(self, message: str, status: int = 0, reason: str = "", body: Any = None):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.body = body


class NotConnected(GoogleError):
    pass


class AuthRevoked(GoogleError):
    pass


class QuotaExceeded(GoogleError):
    pass


def set_transport(t: Optional[httpx.BaseTransport]):
    global _transport
    _transport = t


def _http() -> httpx.Client:
    return httpx.Client(transport=_transport, timeout=30.0) if _transport else httpx.Client(timeout=30.0)


def configured() -> bool:
    return bool(config.GOOGLE_CLIENT_ID)


# ---------------------------------------------------------------- encryption at rest
def _fernet():
    from cryptography.fernet import Fernet

    path = config.SECRET_KEY_FILE
    with _lock:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(Fernet.generate_key())
        return Fernet(path.read_bytes().strip())


def encrypt(obj: Dict[str, Any]) -> str:
    return _fernet().encrypt(json.dumps(obj).encode()).decode()


def decrypt(blob: str) -> Dict[str, Any]:
    if not blob:
        return {}
    return json.loads(_fernet().decrypt(blob.encode()).decode())


# ---------------------------------------------------------------- integration log
def log(service: str, action: str, outcome: str, detail: str = ""):
    """Audit log. Never contains tokens or message bodies."""
    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO integration_log (at, service, action, outcome, detail) VALUES (?, ?, ?, ?, ?);",
                (now_ms(), service, action, outcome, detail[:1000]),
            )
            conn.execute("DELETE FROM integration_log WHERE id < (SELECT MAX(id) - 5000 FROM integration_log);")
    except Exception:  # logging must never break a sync
        logger.exception("integration log write failed")


# ---------------------------------------------------------------- account state
def account(conn=None) -> Optional[Dict[str, Any]]:
    def q(c):
        r = c.execute("SELECT * FROM google_accounts WHERE account_id = ?;", (ACCOUNT,)).fetchone()
        return dict(r) if r else None

    if conn is not None:
        return q(conn)
    with get_db() as c:
        return q(c)


def set_status(status: str, detail: str = ""):
    with get_db() as conn:
        conn.execute("UPDATE google_accounts SET status = ?, status_detail = ?, updated_at = ? WHERE account_id = ?;",
                     (status, detail[:500], now_ms(), ACCOUNT))


def update_account(**fields):
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    with get_db() as conn:
        conn.execute(f"UPDATE google_accounts SET {cols}, updated_at = ? WHERE account_id = ?;", (*fields.values(), now_ms(), ACCOUNT))


# ---------------------------------------------------------------- OAuth (PKCE)
def scopes_for(calendar_write: bool) -> list:
    s = list(BASE_SCOPES)
    if calendar_write:
        s.append(SCOPE_CAL_WRITE)
    if config.GOOGLE_PUBSUB_SUBSCRIPTION:
        s.append(SCOPE_PUBSUB)
    return s


def start_auth(calendar_write: bool = False) -> Dict[str, str]:
    """Creates the consent URL. The PKCE verifier and state stay on the server."""
    if not configured():
        raise GoogleError("Google integration is not configured (CAHANGIR_GOOGLE_CLIENT_ID).", reason="not_configured")
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    scopes = scopes_for(calendar_write)
    pending = {"verifier": verifier, "state": state, "expires": now_ms() + 15 * 60_000, "calendar_write": calendar_write, "scopes": scopes}
    with get_db() as conn:
        set_meta(conn, "google_oauth_pending", encrypt(pending))
    params = {
        "client_id": config.GOOGLE_CLIENT_ID, "redirect_uri": config.GOOGLE_REDIRECT_URI, "response_type": "code",
        "scope": " ".join(scopes), "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true",
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    }
    log("oauth", "start", "ok", "scopes=" + ",".join(s.rsplit("/", 1)[-1] for s in scopes))
    return {"auth_url": AUTH_URL + "?" + urlencode(params), "state": state, "redirect_uri": config.GOOGLE_REDIRECT_URI}


def _parse_redirect(redirect_or_code: str):
    s = (redirect_or_code or "").strip()
    if s.startswith("http://") or s.startswith("https://"):
        q = parse_qs(urlparse(s).query)
        if "error" in q:
            raise GoogleError("Authorization was denied: " + q["error"][0], reason="access_denied")
        return (q.get("code") or [""])[0], (q.get("state") or [""])[0]
    return s, None


def finish_auth(redirect_or_code: str, state: Optional[str] = None) -> Dict[str, Any]:
    code, url_state = _parse_redirect(redirect_or_code)
    with get_db() as conn:
        blob = get_meta(conn, "google_oauth_pending")
    pending = decrypt(blob) if blob else {}
    if not pending or pending.get("expires", 0) < now_ms():
        raise GoogleError("The authorization request expired. Start the connection again.", reason="expired")
    got_state = url_state or state
    if not got_state or not secrets.compare_digest(str(got_state), pending["state"]):
        log("oauth", "finish", "error", "state mismatch")
        raise GoogleError("State mismatch: this authorization does not belong to the current request.", reason="state_mismatch")
    if not code:
        raise GoogleError("No authorization code found.", reason="no_code")
    data = {
        "client_id": config.GOOGLE_CLIENT_ID, "client_secret": config.GOOGLE_CLIENT_SECRET, "code": code,
        "code_verifier": pending["verifier"], "grant_type": "authorization_code", "redirect_uri": config.GOOGLE_REDIRECT_URI,
    }
    with _http() as h:
        r = h.post(TOKEN_URL, data=data)
    if r.status_code != 200:
        log("oauth", "finish", "error", f"token endpoint HTTP {r.status_code}")
        raise GoogleError(f"Token exchange failed (HTTP {r.status_code}).", status=r.status_code, reason=_err_reason(r))
    tok = r.json()
    if not tok.get("refresh_token"):
        raise GoogleError("Google did not return a refresh token. Remove Cahangir from your Google account's third-party access and connect again.", reason="no_refresh_token")
    granted = tok.get("scope", "").split()
    tokens = {"refresh_token": tok["refresh_token"], "access_token": tok.get("access_token", ""),
              "expires_at": now_ms() + int(tok.get("expires_in", 3600)) * 1000}
    email = ""
    try:
        with _http() as h:
            u = h.get(USERINFO_URL, headers={"Authorization": "Bearer " + tokens["access_token"]})
        if u.status_code == 200:
            email = u.json().get("email", "")
    except httpx.HTTPError:
        pass
    calendar_write = SCOPE_CAL_WRITE in granted
    t = now_ms()
    with get_db() as conn:
        conn.execute(
            """INSERT INTO google_accounts (account_id, email, scopes, token_blob, status, status_detail, calendar_write, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'connected', '', ?, ?, ?)
               ON CONFLICT(account_id) DO UPDATE SET email = excluded.email, scopes = excluded.scopes, token_blob = excluded.token_blob,
                 status = 'connected', status_detail = '', calendar_write = excluded.calendar_write, updated_at = excluded.updated_at;""",
            (ACCOUNT, email, " ".join(granted), encrypt(tokens), 1 if calendar_write else 0, t, t),
        )
        set_meta(conn, "google_oauth_pending", "")
    log("oauth", "finish", "ok", f"granted={len(granted)} scopes, calendar_write={calendar_write}")
    return {"email": email, "scopes": granted, "calendar_write": calendar_write}


def _err_reason(r: httpx.Response) -> str:
    try:
        b = r.json()
    except ValueError:
        return ""
    if isinstance(b.get("error"), str):
        return b["error"]
    e = b.get("error") or {}
    errs = e.get("errors") or [{}]
    return errs[0].get("reason") or e.get("status") or ""


def _tokens() -> Dict[str, Any]:
    acc = account()
    if not acc or acc["status"] in ("disconnected", "") or not acc["token_blob"]:
        raise NotConnected("Google account is not connected.", reason="not_connected")
    if acc["status"] == "revoked":
        raise AuthRevoked("Google access was revoked or expired. Reconnect the account.", reason="revoked")
    return decrypt(acc["token_blob"])


def _refresh(tokens: Dict[str, Any]) -> Dict[str, Any]:
    data = {"client_id": config.GOOGLE_CLIENT_ID, "client_secret": config.GOOGLE_CLIENT_SECRET,
            "refresh_token": tokens["refresh_token"], "grant_type": "refresh_token"}
    with _http() as h:
        r = h.post(TOKEN_URL, data=data)
    if r.status_code in (400, 401) and _err_reason(r) in ("invalid_grant", "unauthorized_client", "invalid_client"):
        set_status("revoked", "Refresh token rejected (" + _err_reason(r) + "): access was revoked or expired.")
        log("oauth", "refresh", "error", "revoked: " + _err_reason(r))
        raise AuthRevoked("Google access was revoked or expired. Reconnect the account.", status=r.status_code, reason="revoked")
    if r.status_code != 200:
        log("oauth", "refresh", "retry", f"HTTP {r.status_code}")
        raise GoogleError(f"Token refresh failed (HTTP {r.status_code}).", status=r.status_code, reason="refresh_failed")
    tok = r.json()
    tokens = dict(tokens, access_token=tok["access_token"], expires_at=now_ms() + int(tok.get("expires_in", 3600)) * 1000)
    if tok.get("refresh_token"):
        tokens["refresh_token"] = tok["refresh_token"]
    update_account(token_blob=encrypt(tokens))
    return tokens


def access_token(force_refresh: bool = False) -> str:
    with _lock:
        tokens = _tokens()
        if force_refresh or not tokens.get("access_token") or tokens.get("expires_at", 0) < now_ms() + 120_000:
            tokens = _refresh(tokens)
        return tokens["access_token"]


def disconnect(revoke: bool = True) -> Dict[str, Any]:
    """Revokes the token at Google (best effort) and deletes it locally."""
    revoked = False
    try:
        tokens = _tokens()
    except GoogleError:
        tokens = {}
    if revoke and tokens.get("refresh_token"):
        try:
            with _http() as h:
                r = h.post(REVOKE_URL, data={"token": tokens["refresh_token"]})
            revoked = r.status_code == 200
        except httpx.HTTPError:
            revoked = False
    with get_db() as conn:
        conn.execute("UPDATE google_accounts SET token_blob = '', status = 'disconnected', status_detail = '', gmail_history_id = '', "
                     "gmail_watch_expiration = 0, updated_at = ? WHERE account_id = ?;", (now_ms(), ACCOUNT))
        conn.execute("UPDATE google_calendars SET sync_token = '', channel_id = '', channel_resource_id = '', channel_token = '', channel_expiration = 0;")
    log("oauth", "disconnect", "ok", f"revoked_at_google={revoked}")
    return {"revoked_at_google": revoked}


# ---------------------------------------------------------------- API requests
def request(method: str, url: str, *, params=None, json_body=None, headers=None, retries: int = 4, service: str = "api") -> httpx.Response:
    """Authorized request with: one refresh on 401, exponential backoff (honouring
    Retry-After) on 429 / 5xx / rate-limit 403s, and QuotaExceeded for daily quota."""
    attempt, refreshed = 0, False
    while True:
        tok = access_token()
        h = {"Authorization": "Bearer " + tok}
        if headers:
            h.update(headers)
        try:
            with _http() as c:
                r = c.request(method, url, params=params, json=json_body, headers=h)
        except httpx.HTTPError as e:
            if attempt >= retries:
                raise GoogleError(f"Network error: {type(e).__name__}", reason="network")
            _sleep(attempt, None)
            attempt += 1
            continue
        if r.status_code == 401 and not refreshed:
            access_token(force_refresh=True)
            refreshed = True
            continue
        reason = _err_reason(r) if r.status_code >= 400 else ""
        if r.status_code == 403 and reason in ("dailyLimitExceeded", "quotaExceeded"):
            log(service, "request", "error", "quota exceeded")
            raise QuotaExceeded("Google API quota exceeded; will retry later.", status=403, reason=reason)
        transient = r.status_code in (429, 500, 502, 503, 504) or (r.status_code == 403 and reason in ("rateLimitExceeded", "userRateLimitExceeded", "backendError"))
        if transient and attempt < retries:
            _sleep(attempt, r.headers.get("Retry-After"))
            attempt += 1
            continue
        return r


_sleep_fn = time.sleep  # tests replace it to avoid real waiting


def _sleep(attempt: int, retry_after: Optional[str]):
    try:
        delay = float(retry_after) if retry_after else 0
    except ValueError:
        delay = 0
    delay = min(60.0, max(delay, (2 ** attempt) + secrets.randbelow(1000) / 1000.0))
    _sleep_fn(delay)


def check(r: httpx.Response, what: str) -> Dict[str, Any]:
    if r.status_code >= 400:
        raise GoogleError(f"{what} failed (HTTP {r.status_code}).", status=r.status_code, reason=_err_reason(r), body=_safe_json(r))
    return _safe_json(r) or {}


def _safe_json(r: httpx.Response):
    try:
        return r.json()
    except ValueError:
        return None
