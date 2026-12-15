"""Google sign-in for a personal Cahangir server (OAuth 2.0 for installed apps, loopback redirect + PKCE).

How it is used (see docs/GOOGLE.md):
  * The user creates their own Google Cloud project and a "Desktop app" OAuth client, and puts its id and
    secret on the server: CAHANGIR_GOOGLE_CLIENT_ID / CAHANGIR_GOOGLE_CLIENT_SECRET in /etc/cahangir/cahangir.env.
  * `python -m app.google_connect connect` runs on the server and listens on 127.0.0.1 only. The user opens
    the printed address in the PC browser through an SSH tunnel, so the code Google returns reaches the server
    and the tokens never touch the PC.
  * Only read-only scopes are asked for. Tokens are stored encrypted (token_store, CAHANGIR_INTEGRATION_KEY).

Network calls go through `post`, a function (url, data) -> (status, json); tests pass a fake one.
"""
import base64
import hashlib
import os
import secrets
import time
from typing import Callable, Dict, Optional, Tuple
from urllib.parse import urlencode

from app.database import now_ms
from app.intelligence.integrations import gmail, google_calendar, token_store

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
SCOPES = google_calendar.SCOPES + gmail.SCOPES
PROVIDERS = ("google_calendar", "gmail")
REFRESH_MARGIN_S = 120

Post = Callable[[str, Dict[str, str]], Tuple[int, dict]]


class NotConfigured(RuntimeError):
    """No OAuth client on this server yet."""


class NotConnected(RuntimeError):
    """No (valid) Google sign-in stored; the user has to run `connect` again."""


class GoogleError(RuntimeError):
    pass


def client(env=os.environ) -> Tuple[str, str]:
    cid, secret = env.get("CAHANGIR_GOOGLE_CLIENT_ID", "").strip(), env.get("CAHANGIR_GOOGLE_CLIENT_SECRET", "").strip()
    if not cid or not secret:
        raise NotConfigured("CAHANGIR_GOOGLE_CLIENT_ID / CAHANGIR_GOOGLE_CLIENT_SECRET are not set on the server")
    return cid, secret


def configured(env=os.environ) -> bool:
    try:
        client(env)
        return bool(env.get("CAHANGIR_INTEGRATION_KEY"))
    except NotConfigured:
        return False


def pkce() -> Tuple[str, str]:
    """(verifier, challenge): the code from Google is useless to anyone who does not also hold the verifier."""
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def auth_url(client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    return AUTH_URL + "?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
        "scope": " ".join(SCOPES), "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        "access_type": "offline",   # we need a refresh token: the server syncs while nobody is looking
        "prompt": "consent",        # Google only returns a refresh token on consent
    })


def _default_post(url: str, data: Dict[str, str]) -> Tuple[int, dict]:
    import httpx  # imported here so the rest of the backend does not need it at import time
    r = httpx.post(url, data=data, timeout=20.0)
    try:
        body = r.json()
    except ValueError:
        body = {"error": "bad_response"}
    return r.status_code, body


def _with_expiry(tok: dict) -> dict:
    tok = dict(tok)
    tok["expires_at"] = int(time.time()) + int(tok.get("expires_in", 3600))
    tok.pop("expires_in", None)
    tok.pop("id_token", None)
    return tok


def exchange(code: str, verifier: str, redirect_uri: str, env=os.environ, post: Optional[Post] = None) -> dict:
    cid, secret = client(env)
    status, body = (post or _default_post)(TOKEN_URL, {
        "code": code, "client_id": cid, "client_secret": secret, "redirect_uri": redirect_uri,
        "grant_type": "authorization_code", "code_verifier": verifier,
    })
    if status != 200 or "access_token" not in body:
        raise GoogleError(f"token exchange failed: {body.get('error', status)}")
    if not body.get("refresh_token"):
        raise GoogleError("Google returned no refresh token (remove Cahangir's access in your Google account and connect again)")
    granted = set((body.get("scope") or "").split())
    missing = [s for s in SCOPES if s not in granted]
    if missing:
        raise GoogleError("not all permissions were granted: " + ", ".join(s.rsplit("/", 1)[-1] for s in missing))
    return _with_expiry(body)


def save(conn, tok: dict, env=os.environ):
    """One Google sign-in serves both providers; each row keeps its own status, cursor and errors."""
    for p in PROVIDERS:
        token_store.save(conn, p, tok, " ".join(SCOPES), env)


def _mark_error(conn, message: str, disconnect: bool = False):
    for p in PROVIDERS:
        if disconnect:
            token_store.disconnect(conn, p)
        conn.execute("UPDATE integration_state SET last_error=?, updated_at=? WHERE provider=?;", (message[:500], now_ms(), p))


def access_token(conn, env=os.environ, post: Optional[Post] = None) -> str:
    """A valid access token, refreshed when it is about to expire. A revoked or expired sign-in
    disconnects both providers with a plain message instead of failing on every sync."""
    tok = token_store.load(conn, "google_calendar", env) or token_store.load(conn, "gmail", env)
    if not tok or not tok.get("refresh_token"):
        raise NotConnected("Google is not connected")
    if tok.get("access_token") and int(tok.get("expires_at", 0)) - REFRESH_MARGIN_S > time.time():
        return tok["access_token"]
    cid, secret = client(env)
    status, body = (post or _default_post)(TOKEN_URL, {
        "client_id": cid, "client_secret": secret, "refresh_token": tok["refresh_token"], "grant_type": "refresh_token",
    })
    if status != 200 or "access_token" not in body:
        err = body.get("error", str(status))
        if err in ("invalid_grant", "unauthorized_client"):
            _mark_error(conn, "Google girişi etibarsız oldu, yenidən qoşulmaq lazımdır (google_connect connect).", disconnect=True)
            raise NotConnected("Google sign-in was revoked or expired")
        raise GoogleError(f"token refresh failed: {err}")
    new = _with_expiry({**tok, **body})
    new["refresh_token"] = body.get("refresh_token") or tok["refresh_token"]
    save(conn, new, env)
    return new["access_token"]


def revoke(conn, env=os.environ, post: Optional[Post] = None) -> bool:
    """Ask Google to forget the grant, then delete the tokens here (deleted even if Google is unreachable)."""
    tok = token_store.load(conn, "google_calendar", env) or token_store.load(conn, "gmail", env)
    ok = False
    if tok and tok.get("refresh_token"):
        try:
            status, _ = (post or _default_post)(REVOKE_URL, {"token": tok["refresh_token"]})
            ok = status == 200
        except Exception:
            ok = False
    for p in PROVIDERS:
        token_store.disconnect(conn, p)
    return ok
