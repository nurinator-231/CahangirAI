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
APP_VERSION = "4.0.0"

# CORS: native clients (Android/Kotlin, Windows/Rust) do not need CORS at all.
# Only enable explicit origins if a browser-based client is ever used.
CORS_ORIGINS = [o.strip() for o in os.environ.get("CAHANGIR_CORS_ORIGINS", "").split(",") if o.strip()]

# Automatic daily backup (hours between backups, 0 disables) and retention count.
BACKUP_INTERVAL_HOURS = float(os.environ.get("CAHANGIR_BACKUP_INTERVAL_HOURS", "24"))
BACKUP_KEEP = int(os.environ.get("CAHANGIR_BACKUP_KEEP", "14"))

# Maximum number of rows returned in a single sync delta (client pages with has_more).
SYNC_PAGE_LIMIT = int(os.environ.get("CAHANGIR_SYNC_PAGE_LIMIT", "2000"))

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

# ---------------- Google Workspace integration (optional) ----------------
# OAuth client of type "Desktop app" created in the user's own Google Cloud project.
GOOGLE_CLIENT_ID = os.environ.get("CAHANGIR_GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("CAHANGIR_GOOGLE_CLIENT_SECRET", "")
# Loopback redirect: the browser lands on this URL after consent; the user pastes it back
# into Cahangir (the Debian server itself stays Tailscale-only and is never exposed).
GOOGLE_REDIRECT_URI = os.environ.get("CAHANGIR_GOOGLE_REDIRECT_URI", "http://127.0.0.1:8765/oauth2callback")
# Optional Gmail push: Pub/Sub topic for users.watch and a PULL subscription the server
# polls outbound (no public endpoint needed). Requires the pubsub OAuth scope.
GOOGLE_PUBSUB_TOPIC = os.environ.get("CAHANGIR_GOOGLE_PUBSUB_TOPIC", "")
GOOGLE_PUBSUB_SUBSCRIPTION = os.environ.get("CAHANGIR_GOOGLE_PUBSUB_SUBSCRIPTION", "")
# Optional public HTTPS URL (e.g. a minimal relay) for Calendar push channels. Without it
# Calendar uses incremental polling with sync tokens.
GOOGLE_WEBHOOK_URL = os.environ.get("CAHANGIR_GOOGLE_WEBHOOK_URL", "")
GOOGLE_CALENDAR_POLL_MINUTES = float(os.environ.get("CAHANGIR_GOOGLE_CALENDAR_POLL_MINUTES", "3"))
GOOGLE_GMAIL_POLL_MINUTES = float(os.environ.get("CAHANGIR_GOOGLE_GMAIL_POLL_MINUTES", "5"))
GOOGLE_PUBSUB_PULL_SECONDS = float(os.environ.get("CAHANGIR_GOOGLE_PUBSUB_PULL_SECONDS", "30"))
GOOGLE_PAST_DAYS = int(os.environ.get("CAHANGIR_GOOGLE_PAST_DAYS", "30"))  # older events are not imported
GOOGLE_WORKER_ENABLED = os.environ.get("CAHANGIR_GOOGLE_WORKER", "1") != "0"

# Key for encrypting OAuth tokens at rest (Fernet, urlsafe base64 32 bytes). If unset a key
# file is generated next to the database (mode 600). Backups contain only ciphertext.
SECRET_KEY_FILE = Path(os.environ.get("CAHANGIR_SECRET_KEY_FILE", str(DATA_DIR / "secret.key")))

# ---------------- Ingestion (TXT / MP3) ----------------
INGEST_MAX_TXT_BYTES = int(os.environ.get("CAHANGIR_INGEST_MAX_TXT_BYTES", str(512 * 1024)))
INGEST_MAX_AUDIO_BYTES = int(os.environ.get("CAHANGIR_INGEST_MAX_AUDIO_BYTES", str(25 * 1024 * 1024)))
INGEST_MAX_AUDIO_SECONDS = int(os.environ.get("CAHANGIR_INGEST_MAX_AUDIO_SECONDS", "1800"))
# Speech-to-text backend: none | faster_whisper | whisper_cpp
STT_BACKEND = os.environ.get("CAHANGIR_STT_BACKEND", "none")
STT_MODEL = os.environ.get("CAHANGIR_STT_MODEL", "base")  # faster-whisper model name or whisper.cpp model path
STT_WHISPER_CPP_BIN = os.environ.get("CAHANGIR_STT_WHISPER_CPP_BIN", "whisper-cli")
STT_LANGUAGE = os.environ.get("CAHANGIR_STT_LANGUAGE", "az")
STT_THREADS = int(os.environ.get("CAHANGIR_STT_THREADS", "2"))
