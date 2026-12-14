"""Schema migrations (v1 -> current, v2 -> v3) preserve data and is preceded by a backup; backup/restore."""
import sqlite3

import app.backup as backup
import app.config as config
import app.database as database


def _make_v1_db(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at INTEGER NOT NULL);")
    database._apply_migration_v1(conn)
    conn.execute("INSERT INTO schema_version VALUES (1, 1);")
    conn.execute("INSERT INTO devices VALUES ('old_phone', 'Galaxy', 'h', 1, 1, 0);")
    conn.execute("INSERT INTO reminders (id, text, due, created_at, updated_at) VALUES ('1', 'Old reminder', 1730000000000, 5, 50);")
    conn.execute("INSERT INTO reminders (id, text, due, created_at, updated_at) VALUES ('2', 'Older reminder', 1730000000000, 5, 20);")
    conn.execute("INSERT INTO memories (id, fact_text, created_at, updated_at) VALUES ('m1', 'Fact', 5, 30);")
    conn.execute("INSERT INTO projects (id, title, created_at, updated_at) VALUES ('p1', 'Proj', 5, 40);")
    conn.commit()
    conn.close()


def test_v1_to_v2_migration_preserves_data(tmp_path, monkeypatch):
    db = str(tmp_path / "legacy.db")
    bk = tmp_path / "bk"
    bk.mkdir()
    _make_v1_db(db)
    monkeypatch.setattr(database, "DB_PATH", db)
    monkeypatch.setattr(database, "BACKUP_DIR", bk)
    database.init_db()
    backups = list(bk.glob(f"pre_migration_v1_to_v{database.CURRENT_SCHEMA_VERSION}_*.db"))
    assert len(backups) == 1
    # The backup is the untouched v1 database.
    b = sqlite3.connect(str(backups[0]))
    assert b.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 1
    b.close()

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == database.CURRENT_SCHEMA_VERSION
    rems = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM reminders")}
    assert rems["1"]["text"] == "Old reminder" and rems["1"]["updated_at"] == 50 and rems["1"]["kind"] == "custom"
    # Revisions assigned in updated_at order across the table.
    assert 0 < rems["2"]["server_rev"] < rems["1"]["server_rev"]
    assert conn.execute("SELECT fact_text FROM memories WHERE id='m1'").fetchone()[0] == "Fact"
    assert conn.execute("SELECT device_name FROM devices WHERE device_id='old_phone'").fetchone()[0] == "Galaxy"
    for t in ("tasks", "events", "plan_blocks", "clipboard_items", "sync_conflicts", "ai_usage", "sync_meta"):
        conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()
    assert len(conn.execute("SELECT value FROM sync_meta WHERE key='mesh_key'").fetchone()[0]) == 64
    assert rems["1"]["notify_devices"] is None  # v3: legacy reminders stay "not assigned"
    conn.close()

    # Running init again is a no-op (idempotent, no extra backup).
    database.init_db()
    assert len(list(bk.glob("pre_migration_*.db"))) == 1


def test_backup_and_restore_roundtrip(tmp_path, monkeypatch):
    db = str(tmp_path / "live.db")
    bk = tmp_path / "bk"
    bk.mkdir()
    for mod in (database, backup):
        monkeypatch.setattr(mod, "DB_PATH", db)
        monkeypatch.setattr(mod, "BACKUP_DIR", bk)
    database.init_db()
    with database.get_db() as conn:
        conn.execute("INSERT INTO tasks (id, title, created_at, updated_at) VALUES ('t1', 'Keep me', 1, 1);")
    path = backup.create_backup()
    with database.get_db() as conn:
        conn.execute("DELETE FROM tasks;")
    safety = backup.restore_backup(path)
    with database.get_db() as conn:
        assert conn.execute("SELECT title FROM tasks WHERE id='t1'").fetchone()[0] == "Keep me"
    # The pre-restore state was preserved too (restore is undoable).
    s = sqlite3.connect(safety)
    assert s.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    s.close()


def test_backup_rotation(tmp_path, monkeypatch):
    db = str(tmp_path / "rot.db")
    bk = tmp_path / "bk"
    bk.mkdir()
    for mod in (database, backup):
        monkeypatch.setattr(mod, "DB_PATH", db)
        monkeypatch.setattr(mod, "BACKUP_DIR", bk)
    database.init_db()
    for _ in range(5):
        backup.create_backup(keep=3)
    assert len(list(bk.glob("cahangir_backup_*.db"))) == 3


def test_v2_to_v3_migration_is_additive(tmp_path, monkeypatch):
    """A v2 database (schema 1.0) gains ownership/rotation columns and new tables; every
    existing row, revision and token hash is unchanged, and a backup is taken first."""
    db = str(tmp_path / "v2.db")
    bk = tmp_path / "bk"
    bk.mkdir()
    _make_v1_db(db)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    database._apply_migration_v2(conn)
    conn.execute("INSERT INTO schema_version VALUES (2, 2);")
    conn.execute("INSERT INTO tasks (id, title, created_at, updated_at, server_rev) VALUES ('t1', 'Task', 1, 2, 99);")
    conn.commit()
    before = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM reminders")}
    conn.close()

    monkeypatch.setattr(database, "DB_PATH", db)
    monkeypatch.setattr(database, "BACKUP_DIR", bk)
    database.init_db()
    assert len(list(bk.glob(f"pre_migration_v2_to_v{database.CURRENT_SCHEMA_VERSION}_*.db"))) == 1

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == database.CURRENT_SCHEMA_VERSION
    after = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM reminders")}
    for rid, old in before.items():
        assert {k: after[rid][k] for k in old} == old
        assert after[rid]["notify_devices"] is None
    assert dict(conn.execute("SELECT server_rev, title FROM tasks WHERE id='t1'").fetchone()) == {"server_rev": 99, "title": "Task"}
    assert conn.execute("SELECT token_hash, prev_token_hash FROM devices WHERE device_id='old_phone'").fetchone()[:] == ("h", None)
    for t in ("pairing_codes", "idempotency_keys"):
        assert conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0
    conn.close()


def test_v3_to_v4_migration_adds_task_intelligence_columns(tmp_path, monkeypatch):
    """A v3 database gains the nullable task-intelligence columns; existing tasks, blocks and
    revisions are unchanged and every new column starts empty (nothing is invented)."""
    db = str(tmp_path / "v3.db")
    bk = tmp_path / "bk"
    bk.mkdir()
    _make_v1_db(db)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    database._apply_migration_v2(conn)
    database._apply_migration_v3(conn)
    conn.execute("INSERT INTO schema_version VALUES (2, 2);")
    conn.execute("INSERT INTO schema_version VALUES (3, 3);")
    conn.execute("INSERT INTO tasks (id, title, estimated_minutes, created_at, updated_at, server_rev) VALUES ('t1', 'Essay', 120, 1, 2, 7);")
    conn.execute("INSERT INTO plan_blocks (id, task_id, start_at, end_at, created_at, updated_at, server_rev) VALUES ('b1', 't1', 10, 20, 1, 2, 8);")
    conn.commit()
    before_t = dict(conn.execute("SELECT * FROM tasks WHERE id='t1'").fetchone())
    before_b = dict(conn.execute("SELECT * FROM plan_blocks WHERE id='b1'").fetchone())
    conn.close()

    monkeypatch.setattr(database, "DB_PATH", db)
    monkeypatch.setattr(database, "BACKUP_DIR", bk)
    database.init_db()
    assert len(list(bk.glob("pre_migration_v3_to_v*.db"))) == 1

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == database.CURRENT_SCHEMA_VERSION
    t = dict(conn.execute("SELECT * FROM tasks WHERE id='t1'").fetchone())
    b = dict(conn.execute("SELECT * FROM plan_blocks WHERE id='b1'").fetchone())
    assert {k: t[k] for k in before_t} == before_t and {k: b[k] for k in before_b} == before_b
    for col in ("difficulty", "energy", "parent_id", "depends_on", "sort_order", "actual_minutes", "estimate_source", "parse_confidence"):
        assert t[col] is None
    assert b["actual_start"] is None and b["actual_end"] is None



def test_v4_to_v5_migration_keeps_devices_and_access(tmp_path, monkeypatch):
    """v5 is additive: existing devices keep their token and every legacy scope (scopes NULL),
    get a readable device type, and the new tables start empty (no account exists)."""
    db = str(tmp_path / "v4.db")
    bk = tmp_path / "bk"
    bk.mkdir()
    _make_v1_db(db)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    database._apply_migration_v2(conn)
    database._apply_migration_v3(conn)
    database._apply_migration_v4(conn)
    for v in (2, 3, 4):
        conn.execute("INSERT INTO schema_version VALUES (?, ?);", (v, v))
    conn.execute("INSERT INTO devices (device_id, device_name, token_hash, created_at, last_seen_at, is_revoked, platform) VALUES ('s25', 'S25', 'h1', 1, 2, 0, 'android-launcher');")
    conn.execute("INSERT INTO devices (device_id, device_name, token_hash, created_at, last_seen_at, is_revoked, platform) VALUES ('pc', 'PC', 'h2', 1, 5, 1, 'windows');")
    conn.commit()
    before = {r["device_id"]: dict(r) for r in conn.execute("SELECT * FROM devices")}
    conn.close()

    monkeypatch.setattr(database, "DB_PATH", db)
    monkeypatch.setattr(database, "BACKUP_DIR", bk)
    database.init_db()
    assert len(list(bk.glob("pre_migration_v4_to_v*.db"))) == 1
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == database.CURRENT_SCHEMA_VERSION
    after = {r["device_id"]: dict(r) for r in conn.execute("SELECT * FROM devices")}
    for dev_id, row in before.items():
        assert {k: after[dev_id][k] for k in row} == row
        assert after[dev_id]["scopes"] is None and after[dev_id]["public_key"] is None
        assert after[dev_id]["paired_via"] == "legacy"
    assert after["s25"]["device_type"] == "phone" and after["pc"]["device_type"] == "desktop"
    assert after["pc"]["revoked_at"] == 5 and after["s25"]["revoked_at"] is None
    for table in ("accounts", "account_sessions", "recovery_codes", "pairing_requests", "key_challenges", "security_events"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    # Running init_db again changes nothing (idempotent).
    conn.close()
    database.init_db()


def test_v5_to_v6_migration_is_additive(tmp_path, monkeypatch):
    """Production runs v5. v6 keeps every row and value, adds nullable columns and new empty tables,
    and a timed event / all-day event keep their legacy availability meaning (time_behavior NULL)."""
    db = str(tmp_path / "v5.db")
    bk = tmp_path / "bk"
    bk.mkdir()
    _make_v1_db(db)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    for v, fn in ((2, database._apply_migration_v2), (3, database._apply_migration_v3), (4, database._apply_migration_v4), (5, database._apply_migration_v5)):
        fn(conn)
        conn.execute("INSERT INTO schema_version VALUES (?, ?);", (v, v))
    conn.execute("INSERT INTO tasks (id, title, created_at, updated_at, server_rev) VALUES ('t1', 'Essay', 1, 2, 7);")
    conn.execute("INSERT INTO events (id, title, start_at, end_at, all_day, created_at, updated_at, server_rev) VALUES ('e1', 'Lecture', 100, 200, 0, 1, 2, 8);")
    conn.execute("INSERT INTO events (id, title, start_at, all_day, created_at, updated_at, server_rev) VALUES ('e2', 'Novruz', 100, 1, 1, 2, 9);")
    conn.commit()
    before = {t: {r["id"]: dict(r) for r in conn.execute(f"SELECT * FROM {t}")} for t in ("tasks", "events", "reminders", "memories", "projects")}
    conn.close()

    monkeypatch.setattr(database, "DB_PATH", db)
    monkeypatch.setattr(database, "BACKUP_DIR", bk)
    database.init_db()
    assert len(list(bk.glob(f"pre_migration_v5_to_v{database.CURRENT_SCHEMA_VERSION}_*.db"))) == 1
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == database.CURRENT_SCHEMA_VERSION
    for t, rows in before.items():
        after = {r["id"]: dict(r) for r in conn.execute(f"SELECT * FROM {t}")}
        assert set(after) == set(rows)
        for i, row in rows.items():
            assert {k: after[i][k] for k in row} == row
    e = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM events")}
    assert e["e1"]["time_behavior"] is None and e["e2"]["time_behavior"] is None and e["e1"]["schedule_id"] is None
    rem = conn.execute("SELECT enabled FROM reminders WHERE id='1'").fetchone()[0]
    assert rem == 1  # existing reminders stay enabled
    for table in ("birthdays", "holidays", "schedules", "sources", "vocabulary", "learning_events", "command_sessions", "planning_settings", "integration_state"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    # A fresh database and a migrated one have the same synced columns.
    from app.entities import ENTITIES
    for name, spec in ENTITIES.items():
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({name})")}
        assert set(spec.fields) <= cols and {"server_rev", "origin_device"} <= cols, name
    conn.close()
    database.init_db()
    assert len(list(bk.glob("pre_migration_*.db"))) == 1
