import logging
import secrets
import shutil
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from app.config import BACKUP_DIR, DB_PATH

logger = logging.getLogger("cahangir.db")

CURRENT_SCHEMA_VERSION = 9


def now_ms() -> int:
    return int(time.time() * 1000)


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 15000;")
    return conn


@contextmanager
def get_db():
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def next_rev(conn: sqlite3.Connection) -> int:
    """Monotonic server revision counter. Taking it acquires the SQLite write lock,
    so revisions are strictly ordered across concurrent requests."""
    row = conn.execute(
        "UPDATE sync_meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'rev' RETURNING value;"
    ).fetchone()
    return int(row[0])


def current_rev(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM sync_meta WHERE key = 'rev';").fetchone()
    return int(row[0]) if row else 0


def get_meta(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM sync_meta WHERE key = ?;", (key,)).fetchone()
    return row[0] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str):
    conn.execute(
        "INSERT INTO sync_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value;",
        (key, value),
    )


def schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT MAX(version) FROM schema_version;").fetchone()
    return row[0] if (row and row[0] is not None) else 0


def _pre_migration_backup(from_version: int):
    """Copy the database (consistent snapshot via the SQLite backup API) before any
    schema change touches existing user data."""
    db_file = Path(DB_PATH)
    if not db_file.exists() or db_file.stat().st_size == 0:
        return None
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest = BACKUP_DIR / f"pre_migration_v{from_version}_to_v{CURRENT_SCHEMA_VERSION}_{stamp}.db"
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(str(dest))
    try:
        with dst:
            src.backup(dst)
    finally:
        dst.close()
        src.close()
    logger.info("Pre-migration backup written to %s", dest)
    return str(dest)


def init_db():
    with get_db() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY, applied_at INTEGER NOT NULL);"
        )
        version = schema_version(conn)

    if 0 < version < CURRENT_SCHEMA_VERSION:
        _pre_migration_backup(version)

    with get_db() as conn:
        version = schema_version(conn)
        if version < 1:
            _apply_migration_v1(conn)
            conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (1, ?);", (now_ms(),))
        if version < 2:
            _apply_migration_v2(conn)
            conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (2, ?);", (now_ms(),))
        if version < 3:
            _apply_migration_v3(conn)
            conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (3, ?);", (now_ms(),))
        if version < 4:
            _apply_migration_v4(conn)
            conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (4, ?);", (now_ms(),))
        if version < 5:
            _apply_migration_v5(conn)
            conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (5, ?);", (now_ms(),))
        if version < 6:
            _apply_migration_v6(conn)
            conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (6, ?);", (now_ms(),))
        if version < 7:
            _apply_migration_v7(conn)
            conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (7, ?);", (now_ms(),))
        if version < 8:
            _apply_migration_v8(conn)
            conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (8, ?);", (now_ms(),))
        if version < 9:
            _apply_migration_v9(conn)
            conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (9, ?);", (now_ms(),))


def _columns(conn, table):
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table});").fetchall()}


def _add_column(conn, table, coldef):
    name = coldef.split()[0]
    if name not in _columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {coldef};")


def _apply_migration_v1(conn: sqlite3.Connection):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS devices (
            device_id TEXT PRIMARY KEY,
            device_name TEXT NOT NULL,
            token_hash TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            last_seen_at INTEGER NOT NULL,
            is_revoked INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_devices_token ON devices(token_hash);")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memories (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL DEFAULT 'default',
            category TEXT NOT NULL DEFAULT 'general',
            fact_text TEXT NOT NULL,
            confidence REAL NOT NULL DEFAULT 1.0,
            source TEXT NOT NULL DEFAULT 'user',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            deleted INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_updated ON memories(updated_at);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_deleted ON memories(deleted);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_category ON memories(category);")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reminders (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL DEFAULT 'default',
            text TEXT NOT NULL,
            due INTEGER,
            snooze INTEGER,
            done INTEGER NOT NULL DEFAULT 0,
            timer INTEGER NOT NULL DEFAULT 0,
            repeat TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            deleted INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reminders_updated ON reminders(updated_at);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reminders_deleted ON reminders(deleted);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(due);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reminders_done ON reminders(done);")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS projects (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL DEFAULT 'default',
            title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            notes TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            deleted INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_projects_updated ON projects(updated_at);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_projects_deleted ON projects(deleted);")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sync_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL,
            action TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            timestamp INTEGER NOT NULL
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_log_time ON sync_log(timestamp);")


def _apply_migration_v2(conn: sqlite3.Connection):
    """v2: revision-based sync, planner entities, clipboard, device P2P metadata,
    conflict log, AI usage tracking. Purely additive: no existing column or row is
    removed or rewritten except for assigning initial revisions."""
    from app.entities import ENTITIES, create_table_sql

    conn.execute("CREATE TABLE IF NOT EXISTS sync_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);")
    conn.execute("INSERT OR IGNORE INTO sync_meta (key, value) VALUES ('rev', '0');")
    if get_meta(conn, "mesh_key") is None:
        set_meta(conn, "mesh_key", secrets.token_hex(32))
        set_meta(conn, "mesh_key_id", "1")

    # Legacy tables: new optional columns.
    _add_column(conn, "reminders", "task_id TEXT")
    _add_column(conn, "reminders", "event_id TEXT")
    _add_column(conn, "reminders", "kind TEXT NOT NULL DEFAULT 'custom'")

    # New tables.
    for name, spec in ENTITIES.items():
        if not spec.legacy:
            conn.execute(create_table_sql(name, spec))

    # Revision + origin columns on every synced table, then backfill revisions in
    # updated_at order so existing data is delivered to new-protocol clients.
    for name in ENTITIES:
        _add_column(conn, name, "server_rev INTEGER NOT NULL DEFAULT 0")
        _add_column(conn, name, "origin_device TEXT NOT NULL DEFAULT ''")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{name}_rev ON {name}(server_rev);")
        ids = [r[0] for r in conn.execute(f"SELECT id FROM {name} WHERE server_rev = 0 ORDER BY updated_at, id;")]
        for entity_id in ids:
            conn.execute(f"UPDATE {name} SET server_rev = ? WHERE id = ?;", (next_rev(conn), entity_id))

    _add_column(conn, "devices", "platform TEXT NOT NULL DEFAULT ''")
    _add_column(conn, "devices", "app_version TEXT NOT NULL DEFAULT ''")
    _add_column(conn, "devices", "p2p_hosts TEXT NOT NULL DEFAULT ''")
    _add_column(conn, "devices", "p2p_port INTEGER NOT NULL DEFAULT 0")
    _add_column(conn, "devices", "last_sync_at INTEGER NOT NULL DEFAULT 0")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sync_conflicts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            device_id TEXT NOT NULL,
            winner TEXT NOT NULL,
            kept_json TEXT NOT NULL,
            discarded_json TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            resolved INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_conflicts_open ON sync_conflicts(resolved, created_at);")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ai_usage (
            provider TEXT NOT NULL,
            day TEXT NOT NULL,
            requests INTEGER NOT NULL DEFAULT 0,
            failures INTEGER NOT NULL DEFAULT 0,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (provider, day)
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ai_provider_state (
            provider TEXT PRIMARY KEY,
            cooldown_until INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'ok',
            detail TEXT NOT NULL DEFAULT ''
        );
        """
    )


def _apply_migration_v3(conn: sqlite3.Connection):
    """v3 (launcher integration): reminder notification ownership, token rotation with a
    short grace period, single-use pairing codes and idempotency keys for REST retries.
    Purely additive: new nullable columns and new tables only. Rollback: an older backend
    ignores the extra columns/tables, so restoring the pre-migration backup is only needed
    to remove them (see docs/DEPLOYMENT.md)."""
    _add_column(conn, "reminders", "notify_devices TEXT")
    _add_column(conn, "devices", "prev_token_hash TEXT")
    _add_column(conn, "devices", "prev_valid_until INTEGER NOT NULL DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_devices_prev_token ON devices(prev_token_hash);")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pairing_codes (
            code_hash TEXT PRIMARY KEY,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            used_at INTEGER,
            used_by TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS idempotency_keys (
            device_id TEXT NOT NULL,
            key TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            status_code INTEGER NOT NULL,
            response_json TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            PRIMARY KEY (device_id, key)
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_idem_created ON idempotency_keys(created_at);")


def _apply_migration_v4(conn: sqlite3.Connection):
    """v4 (task intelligence and the schedule engine): user-set difficulty and energy, subtasks
    (parent_id, sort_order), dependencies (depends_on), time really spent (tasks.actual_minutes,
    plan_blocks.actual_start/actual_end) and where a task came from. Purely additive: new nullable
    columns only, existing rows unchanged. Older clients never send these fields, and fields a
    client does not send keep the server value (sync_engine.apply_push_item), so nothing is reset."""
    for coldef in (
        "difficulty INTEGER", "energy TEXT", "parent_id TEXT", "depends_on TEXT", "sort_order INTEGER",
        "actual_minutes INTEGER", "estimate_source TEXT", "parse_confidence REAL",
    ):
        _add_column(conn, "tasks", coldef)
    _add_column(conn, "plan_blocks", "actual_start INTEGER")
    _add_column(conn, "plan_blocks", "actual_end INTEGER")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_id);")


def _apply_migration_v5(conn: sqlite3.Connection):
    """v5 (device registry, owner account, QR pairing): purely additive.

    * devices: identity and trust columns. `scopes` NULL means "every legacy scope", so devices
      paired before v5 keep exactly the access they had. `public_key` is NULL for them (they were
      paired with the admin token or a pairing code, without a device key).
    * accounts / account_sessions / recovery_codes: the owner account for the portal and for
      approving devices. No account exists until the owner creates one on the server
      (`python -m app.account create-owner`); there is no public sign-up.
    * pairing_requests: short-lived, single-use QR pairing challenges (only a hash of the secret).
    * key_challenges: single-use nonces for re-issuing a token to the holder of a device key.
    * security_events: an audit trail shown to the owner (no secrets are written to it).
    Rollback: older backends ignore the new columns and tables."""
    for coldef in (
        "device_type TEXT NOT NULL DEFAULT ''", "app_id TEXT NOT NULL DEFAULT ''", "public_key TEXT",
        "key_fingerprint TEXT", "key_alg TEXT", "scopes TEXT", "paired_via TEXT NOT NULL DEFAULT ''",
        "revoked_at INTEGER",
    ):
        _add_column(conn, "devices", coldef)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_devices_fingerprint ON devices(key_fingerprint);")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS accounts (
            account_id TEXT PRIMARY KEY,
            username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            display_name TEXT NOT NULL DEFAULT '',
            password_hash TEXT NOT NULL,
            password_changed_at INTEGER NOT NULL,
            totp_secret TEXT,
            totp_pending_secret TEXT,
            totp_last_step INTEGER NOT NULL DEFAULT 0,
            totp_enabled_at INTEGER,
            created_at INTEGER NOT NULL,
            last_login_at INTEGER
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_sessions (
            session_id TEXT PRIMARY KEY,
            token_hash TEXT NOT NULL UNIQUE,
            account_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            device_id TEXT,
            csrf_token TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            last_used_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            idle_timeout_ms INTEGER NOT NULL,
            ip TEXT NOT NULL DEFAULT '',
            user_agent TEXT NOT NULL DEFAULT '',
            mfa INTEGER NOT NULL DEFAULT 0,
            revoked_at INTEGER
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_account ON account_sessions(account_id, revoked_at);")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS recovery_codes (
            code_hash TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            used_at INTEGER
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pairing_requests (
            request_id TEXT PRIMARY KEY,
            secret_hash TEXT NOT NULL,
            device_id TEXT NOT NULL,
            device_name TEXT NOT NULL,
            device_type TEXT NOT NULL,
            app_id TEXT NOT NULL,
            app_version TEXT NOT NULL DEFAULT '',
            platform TEXT NOT NULL DEFAULT '',
            public_key TEXT NOT NULL,
            key_alg TEXT NOT NULL,
            key_fingerprint TEXT NOT NULL,
            scopes TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            decided_at INTEGER,
            decided_by TEXT,
            granted_scopes TEXT,
            granted_name TEXT,
            claim_expires_at INTEGER,
            consumed_at INTEGER,
            last_claim_ts INTEGER NOT NULL DEFAULT 0,
            failed_attempts INTEGER NOT NULL DEFAULT 0,
            client_ip TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pairing_status ON pairing_requests(status, expires_at);")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS key_challenges (
            nonce_hash TEXT PRIMARY KEY,
            device_id TEXT NOT NULL,
            expires_at INTEGER NOT NULL,
            used_at INTEGER
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS security_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            at INTEGER NOT NULL,
            kind TEXT NOT NULL,
            actor TEXT NOT NULL DEFAULT '',
            device_id TEXT,
            ip TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_security_events_at ON security_events(at);")
    # Existing devices: derive a type from the platform they reported, so the registry is readable.
    conn.execute(
        """UPDATE devices SET device_type = CASE
               WHEN platform LIKE 'android%' THEN 'phone'
               WHEN platform LIKE 'windows%' OR platform LIKE 'desktop%' THEN 'desktop'
               ELSE 'other' END
           WHERE device_type = '';"""
    )
    conn.execute("UPDATE devices SET paired_via = 'legacy' WHERE paired_via = '';")
    conn.execute("UPDATE devices SET revoked_at = last_seen_at WHERE is_revoked = 1 AND revoked_at IS NULL;")


def _apply_migration_v6(conn: sqlite3.Connection):
    """v6 (personal management): purely additive, no row is rewritten.

    * Synced entities: new nullable columns on tasks/events/reminders (time behaviour, provenance,
      timetable series, reminder targets) and three new tables: birthdays, holidays, schedules.
      Every column comes from entities.py, so a fresh database and a migrated one are identical.
    * Server-only tables: the ingestion inbox (sources), the personal vocabulary and the learning log
      (confirmed corrections only), pending command sessions (multi-turn clarification),
      planning settings (waking windows), integration state (calendar sync tokens, encrypted
      OAuth tokens) and pairing invites (an owner-made, single-use QR invite a new device scans to join).
    Rollback: an older backend ignores the new columns and tables; nothing it reads changed."""
    from app.entities import ENTITIES, create_table_sql, sql_type

    existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';")}
    for name, spec in ENTITIES.items():
        if name not in existing:
            conn.execute(create_table_sql(name, spec))
        for fname, f in spec.fields.items():
            _add_column(conn, name, f"{fname} {sql_type(f)}")
        _add_column(conn, name, "server_rev INTEGER NOT NULL DEFAULT 0")
        _add_column(conn, name, "origin_device TEXT NOT NULL DEFAULT ''")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{name}_rev ON {name}(server_rev);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_external ON events(external_id);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_schedule ON events(schedule_id);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_external ON tasks(external_id);")

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sources (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,                -- text | voice | image | pdf | txt | docx | gmail | calendar
            channel TEXT NOT NULL DEFAULT '',  -- chat | voice | upload | integration
            status TEXT NOT NULL,              -- received | extracted | needs_review | imported | rejected | failed
            device_id TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            original_text TEXT,                -- the user's words or the extracted text (kept for auditing)
            file_name TEXT,
            file_sha256 TEXT,                  -- file deduplication
            file_size INTEGER,
            mime TEXT,
            external_id TEXT,                  -- gmail message id, calendar event id
            extracted_json TEXT,               -- proposed items with per-field states
            warnings_json TEXT,
            error TEXT,
            imported_json TEXT,                -- {entity: [ids]} created on confirmation
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sources_status ON sources(status, created_at);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_sources_file ON sources(file_sha256) WHERE file_sha256 IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_sources_external ON sources(kind, external_id);

        CREATE TABLE IF NOT EXISTS vocabulary (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            term TEXT NOT NULL,                -- canonical spelling
            kind TEXT NOT NULL DEFAULT 'term', -- name | subject | project | term | phrase
            variants_json TEXT NOT NULL DEFAULT '[]',  -- heard/typed variants mapped to the term
            uses INTEGER NOT NULL DEFAULT 0,
            origin TEXT NOT NULL DEFAULT 'user',       -- user | learned (from confirmed corrections)
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(term, kind)
        );
        CREATE TABLE IF NOT EXISTS learning_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,                -- correction | duration | preference
            key TEXT NOT NULL,                 -- what was learned about (e.g. the wrong word)
            before_json TEXT,
            after_json TEXT,
            confirmed INTEGER NOT NULL DEFAULT 1,
            reverted INTEGER NOT NULL DEFAULT 0,
            version INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_learning_key ON learning_events(kind, key);
        CREATE TABLE IF NOT EXISTS command_sessions (
            id TEXT PRIMARY KEY,
            device_id TEXT NOT NULL,
            state_json TEXT NOT NULL,          -- the pending command and what is still missing
            status TEXT NOT NULL DEFAULT 'open', -- open | done | cancelled | expired
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_command_sessions_device ON command_sessions(device_id, status);
        CREATE TABLE IF NOT EXISTS planning_settings (
            key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pairing_invites (
            invite_id TEXT PRIMARY KEY,        -- pi_<16 hex>; the QR code carries it with the secret
            secret_hash TEXT NOT NULL,         -- sha256("pi:" + secret); the secret itself is never stored
            scopes TEXT NOT NULL,              -- what the joining device receives
            created_by TEXT NOT NULL,          -- the owner session that made it (audit)
            created_device TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,              -- pending | used | expired | cancelled
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            used_at INTEGER,
            used_by TEXT,                      -- device_id that joined with it
            used_name TEXT,
            failed_attempts INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_pairing_invites_status ON pairing_invites(status, expires_at);
        CREATE TABLE IF NOT EXISTS integration_state (
            provider TEXT PRIMARY KEY,         -- google_calendar | gmail
            status TEXT NOT NULL DEFAULT 'not_connected',
            token_cipher TEXT,                 -- OAuth tokens, encrypted with CAHANGIR_INTEGRATION_KEY
            sync_token TEXT,                   -- incremental sync cursor
            scopes TEXT,
            last_sync_at INTEGER,
            last_error TEXT,
            updated_at INTEGER NOT NULL
        );
        """
    )


def _apply_migration_v7(conn: sqlite3.Connection):
    """v7 (smart schedule): purely additive.

    * Synced: a new goals table and a nullable tasks.goal_id (from entities.py, like v6).
    * Server-only: smart_phrases (what the user taught the assistant) and smart_archive (one line per
      temporary reminder or event that is over; the row itself is then removed from the active lists).
    Rollback: an older backend ignores the new column and tables."""
    from app.entities import ENTITIES, create_table_sql, sql_type

    existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';")}
    for name, spec in ENTITIES.items():
        if name not in existing:
            conn.execute(create_table_sql(name, spec))
        for fname, f in spec.fields.items():
            _add_column(conn, name, f"{fname} {sql_type(f)}")
        _add_column(conn, name, "server_rev INTEGER NOT NULL DEFAULT 0")
        _add_column(conn, name, "origin_device TEXT NOT NULL DEFAULT ''")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{name}_rev ON {name}(server_rev);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_goal ON tasks(goal_id);")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS smart_phrases (
            id TEXT PRIMARY KEY,
            phrase TEXT NOT NULL,              -- what the user says
            phrase_folded TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL,                -- alias (run `target` as the command) | answer (reply with `target`)
            target TEXT NOT NULL,
            uses INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS smart_archive (
            id TEXT PRIMARY KEY,
            entity TEXT NOT NULL,              -- reminders | events
            ref TEXT NOT NULL,                 -- the archived row's id
            day TEXT NOT NULL,                 -- YYYY-MM-DD it happened (local)
            line TEXT NOT NULL,                -- one compact line, e.g. "Fizika imtahanı 09:00"
            created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_smart_archive_day ON smart_archive(day);
        """
    )
    # Repair: a server that reached schema 6 on 4.3.0 before pairing invites were added to v6 has no
    # pairing_invites table (v6 never re-runs). Same definition as in v6; a no-op where it exists.
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS pairing_invites (
            invite_id TEXT PRIMARY KEY,
            secret_hash TEXT NOT NULL,
            scopes TEXT NOT NULL,
            created_by TEXT NOT NULL,
            created_device TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            used_at INTEGER,
            used_by TEXT,
            used_name TEXT,
            failed_attempts INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_pairing_invites_status ON pairing_invites(status, expires_at);
        """
    )


def _apply_migration_v8(conn: sqlite3.Connection):
    """v8 (admin mode, 4.5.0): purely additive.

    * account_sessions.admin_until: until when this owner session is in admin mode (0 = never).
    * admin_codes: single-use admin codes printed on the server shell (`python -m app.admin_code create`).
      Only their SHA-256 hash is stored.
    Rollback: an older backend ignores the new column and table."""
    _add_column(conn, "account_sessions", "admin_until INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_codes (
            code_hash TEXT PRIMARY KEY,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            used_at INTEGER,
            used_by_session TEXT
        );
        """
    )


def _apply_migration_v9(conn: sqlite3.Connection):
    """v9 (notes on calendar items): purely additive, one new synced table (from entities.py).
    Rollback: an older backend ignores the table; launchers then keep their notes on the phone."""
    from app.entities import ENTITIES, create_table_sql

    existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';")}
    if "calendar_notes" not in existing:
        conn.execute(create_table_sql("calendar_notes", ENTITIES["calendar_notes"]))
    _add_column(conn, "calendar_notes", "server_rev INTEGER NOT NULL DEFAULT 0")
    _add_column(conn, "calendar_notes", "origin_device TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_calendar_notes_rev ON calendar_notes(server_rev);")
