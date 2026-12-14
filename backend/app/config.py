import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("CAHANGIR_DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)

BACKUP_DIR = Path(os.environ.get("CAHANGIR_BACKUP_DIR", str(BASE_DIR / "backups")))
BACKUP_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = os.environ.get("CAHANGIR_DB_PATH", str(DATA_DIR / "cahangir.db"))
HOST = os.environ.get("CAHANGIR_HOST", "0.0.0.0")
PORT = int(os.environ.get("CAHANGIR_PORT", "8000"))
LOG_LEVEL = os.environ.get("CAHANGIR_LOG_LEVEL", "INFO")
APP_VERSION = "4.5.0"

# CORS: native clients (Android/Kotlin, Windows/Rust) do not need CORS at all.
# Only enable explicit origins if a browser-based client is ever used.
CORS_ORIGINS = [o.strip() for o in os.environ.get("CAHANGIR_CORS_ORIGINS", "").split(",") if o.strip()]

# Automatic daily backup (hours between backups, 0 disables) and retention count.
BACKUP_INTERVAL_HOURS = float(os.environ.get("CAHANGIR_BACKUP_INTERVAL_HOURS", "24"))
BACKUP_KEEP = int(os.environ.get("CAHANGIR_BACKUP_KEEP", "14"))

# Maximum number of rows returned in a single sync delta (client pages with has_more).
SYNC_PAGE_LIMIT = int(os.environ.get("CAHANGIR_SYNC_PAGE_LIMIT", "2000"))

def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, str(default)))))
    except ValueError:
        return default


# ---- Owner account, portal sessions and QR pairing (schema v5) ----
# Browser origins allowed to call the account/pairing/portal API with the session cookie,
# e.g. "https://pair.example.com". Empty: no cross-origin browser access (same-origin still works,
# e.g. when the portal's host rewrites /api/* to this backend).
PORTAL_ORIGINS = [o.strip().rstrip("/") for o in os.environ.get("CAHANGIR_PORTAL_ORIGINS", "").split(",") if o.strip()]
# The session cookie is Secure by default (HTTPS only). Set to 0 only for plain-http local development.
PORTAL_COOKIE_SECURE = os.environ.get("CAHANGIR_PORTAL_COOKIE_SECURE", "1") != "0"
# strict | lax | none. "none" is only needed when the portal and the API are on different sites
# (and then third-party-cookie blocking in some browsers can break login). Prefer same-site hosting.
PORTAL_COOKIE_SAMESITE = os.environ.get("CAHANGIR_PORTAL_COOKIE_SAMESITE", "strict").lower()
if PORTAL_COOKIE_SAMESITE not in ("strict", "lax", "none"):
    PORTAL_COOKIE_SAMESITE = "strict"
SESSION_IDLE_S = _int_env("CAHANGIR_SESSION_IDLE_MINUTES", 30, 5, 24 * 60) * 60
SESSION_ABSOLUTE_S = _int_env("CAHANGIR_SESSION_MAX_HOURS", 12, 1, 24 * 30) * 3600
# Owner session for a native client (launcher approving a device): short, kept in memory only.
DEVICE_OWNER_SESSION_S = _int_env("CAHANGIR_DEVICE_OWNER_SESSION_MINUTES", 10, 1, 60) * 60
# Admin mode (4.5.0): an owner session that has just proved it is really the owner (password + authenticator code,
# recovery code or a single-use admin code printed on the server shell). Only admin mode may revoke or remove devices.
ADMIN_MODE_S = _int_env("CAHANGIR_ADMIN_MODE_MINUTES", 5, 1, 30) * 60
ADMIN_CODE_TTL_S = _int_env("CAHANGIR_ADMIN_CODE_MINUTES", 10, 1, 60) * 60
PAIRING_TTL_S = _int_env("CAHANGIR_PAIRING_TTL_S", 120, 30, 900)
# After approval, the device has this long to collect its credential.
PAIRING_CLAIM_TTL_S = _int_env("CAHANGIR_PAIRING_CLAIM_TTL_S", 300, 60, 1800)
# An owner-made join invite (QR shown on a connected device, scanned by the new one): single use, short-lived.
PAIRING_INVITE_TTL_S = _int_env("CAHANGIR_PAIRING_INVITE_TTL_S", 180, 30, 900)
# Behind a reverse proxy, the real client address comes from X-Forwarded-For, but only when the
# direct peer is one of these proxy addresses (comma-separated). Empty: the header is ignored.
TRUSTED_PROXIES = [p.strip() for p in os.environ.get("CAHANGIR_TRUSTED_PROXIES", "").split(",") if p.strip()]

# Admin pairing token (stored in data/admin_token.txt if not in env)
TOKEN_FILE = DATA_DIR / "admin_token.txt"
if "CAHANGIR_ADMIN_TOKEN" in os.environ:
    ADMIN_TOKEN = os.environ["CAHANGIR_ADMIN_TOKEN"]
else:
    if TOKEN_FILE.exists():
        ADMIN_TOKEN = TOKEN_FILE.read_text(encoding="utf-8").strip()
    else:
        ADMIN_TOKEN = secrets.token_urlsafe(24)
        TOKEN_FILE.write_text(ADMIN_TOKEN, encoding="utf-8")
        try:
            os.chmod(TOKEN_FILE, 0o600)
        except OSError:
            pass
        print("[*] Generated new admin pairing token securely (stored in admin_token.txt).")
