"""Schema migrations (v1 -> v3, v2 -> v3) preserves data and is preceded by a backup; backup/restore."""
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


def test_v1_to_v3_migration_preserves_data(tmp_path, monkeypatch):
    db = str(tmp_path / "legacy.db")
    bk = tmp_path / "bk"
    bk.mkdir()
    _make_v1_db(db)
    monkeypatch.setattr(database, "DB_PATH", db)
    monkeypatch.setattr(database, "BACKUP_DIR", bk)
    database.init_db()
    backups = list(bk.glob("pre_migration_v1_to_v3_*.db"))
    assert len(backups) == 1
    # The backup is the untouched v1 database.
    b = sqlite3.connect(str(backups[0]))
    assert b.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 1
    b.close()

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 3
    rems = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM reminders")}
    assert rems["1"]["text"] == "Old reminder" and rems["1"]["updated_at"] == 50 and rems["1"]["kind"] == "custom"
    # Revisions assigned in updated_at order across the table.
    assert 0 < rems["2"]["server_rev"] < rems["1"]["server_rev"]
    assert conn.execute("SELECT fact_text FROM memories WHERE id='m1'").fetchone()[0] == "Fact"
    assert conn.execute("SELECT device_name FROM devices WHERE device_id='old_phone'").fetchone()[0] == "Galaxy"
    for t in ("tasks", "events", "plan_blocks", "clipboard_items", "sync_conflicts", "ai_usage", "sync_meta",
              "execution_logs", "preferences", "plan_revisions", "proposals", "sources",
              "google_accounts", "google_calendars", "google_messages", "integration_log", "integration_jobs"):
        conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()
    assert len(conn.execute("SELECT value FROM sync_meta WHERE key='mesh_key'").fetchone()[0]) == 64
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


def test_v2_to_v3_migration_preserves_data(tmp_path, monkeypatch):
    """Simulates a 1.0 (schema v2) server database and upgrades it."""
    from app.entities import V3_FIELDS
    db = str(tmp_path / "v2.db")
    bk = tmp_path / "bk"
    bk.mkdir()
    monkeypatch.setattr(database, "DB_PATH", db)
    monkeypatch.setattr(database, "BACKUP_DIR", bk)
    database.init_db()
    conn = sqlite3.connect(db)
    for t in ("execution_logs", "preferences", "plan_revisions", "proposals", "sources", "google_accounts",
              "google_calendars", "google_messages", "integration_log", "integration_jobs"):
        conn.execute(f"DROP TABLE {t};")
    for idx in ("idx_events_external", "idx_events_ical"):
        conn.execute(f"DROP INDEX {idx};")
    for table, cols in V3_FIELDS.items():
        for c in cols:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {c};")
    conn.execute("DELETE FROM schema_version WHERE version = 3;")
    conn.execute("INSERT INTO tasks (id, title, estimated_minutes, created_at, updated_at, server_rev) VALUES ('t1', 'Essay', 90, 1, 2, 7);")
    conn.execute("INSERT INTO events (id, title, start_at, created_at, updated_at, server_rev) VALUES ('e1', 'Lesson', 1000, 1, 2, 8);")
    conn.commit()
    conn.close()

    database.init_db()
    assert len(list(bk.glob("pre_migration_v2_to_v3_*.db"))) == 1
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 3
    t = dict(conn.execute("SELECT * FROM tasks WHERE id='t1'").fetchone())
    assert t["title"] == "Essay" and t["estimated_minutes"] == 90 and t["server_rev"] == 7
    assert t["splittable"] == 1 and t["difficulty"] is None and t["estimate_source"] == "user"
    e = dict(conn.execute("SELECT * FROM events WHERE id='e1'").fetchone())
    assert e["status"] == "confirmed" and e["travel_minutes"] is None and e["external_source"] == ""
    conn.close()
