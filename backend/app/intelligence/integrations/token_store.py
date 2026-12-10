"""Encrypted storage for integration tokens (integration_state.token_cipher).

Key: CAHANGIR_INTEGRATION_KEY (a Fernet key) from the environment, never from the repository or the
database. Without the key, tokens cannot be stored and integrations stay disconnected (said plainly).
"""
import json
import os
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from app.database import now_ms


class NoKey(RuntimeError):
    pass


def _fernet(env=os.environ) -> Fernet:
    key = env.get("CAHANGIR_INTEGRATION_KEY")
    if not key:
        raise NoKey("CAHANGIR_INTEGRATION_KEY is not set on the server")
    return Fernet(key.encode())


def save(conn, provider: str, token: dict, scopes: str, env=os.environ):
    cipher = _fernet(env).encrypt(json.dumps(token).encode()).decode()
    conn.execute("INSERT INTO integration_state (provider, status, token_cipher, scopes, updated_at) VALUES (?, 'connected', ?, ?, ?) "
                 "ON CONFLICT(provider) DO UPDATE SET status='connected', token_cipher=excluded.token_cipher, scopes=excluded.scopes, "
                 "last_error=NULL, updated_at=excluded.updated_at;", (provider, cipher, scopes, now_ms()))


def load(conn, provider: str, env=os.environ) -> Optional[dict]:
    r = conn.execute("SELECT token_cipher FROM integration_state WHERE provider = ?;", (provider,)).fetchone()
    if not r or not r[0]:
        return None
    try:
        return json.loads(_fernet(env).decrypt(r[0].encode()))
    except InvalidToken:
        return None


def disconnect(conn, provider: str):
    conn.execute("UPDATE integration_state SET status='disconnected', token_cipher=NULL, sync_token=NULL, updated_at=? WHERE provider=?;",
                 (now_ms(), provider))


def status(conn) -> list:
    rows = {r["provider"]: dict(r) for r in conn.execute("SELECT provider, status, scopes, last_sync_at, last_error FROM integration_state;")}
    out = []
    for p in ("google_calendar", "gmail"):
        r = rows.get(p, {"provider": p, "status": "not_configured", "scopes": None, "last_sync_at": None, "last_error": None})
        out.append(r)
    return out
