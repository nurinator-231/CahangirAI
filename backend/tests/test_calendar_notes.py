"""Notes on calendar items (schema 9): the synced entity, the migration and the text export."""
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from app import database
from app.calendar_notes import export_text
from app.database import get_db, init_db
from app.entities import normalize

TZ = ZoneInfo("Asia/Baku")


def at(day, h=0, m=0):
    return int(datetime(2026, 12, day, h, m, tzinfo=TZ).timestamp() * 1000)


def note(i, title, start, text, end=None, all_day=0, kind="lesson"):
    return {"id": i, "item_entity": "events", "item_id": "e1", "title": title, "start_at": start, "end_at": end,
            "all_day": all_day, "kind": kind, "note": text, "created_at": 1, "updated_at": 2, "deleted": 0}


LESSON = note("cnt_1", "Fizika", at(28, 9), "Səhv vaxtdadır; çox tezdir", at(28, 10, 20))
REPORT = note("cnt_2", "Hesabat | son", at(29), "Lazım deyil", all_day=1, kind="deadline")
# The same example as in the launcher's CalendarNotesTest.
TEXT = ("Cahangir təqvimi üçün qeydlər (2). Növbəti həftənin cədvəlini bunlara görə qur.\n\n"
        "2026-12-28 09:00-10:20 | Fizika | dərs | Səhv vaxtdadır; çox tezdir\n"
        "2026-12-29 | Hesabat / son | tapşırıq | Lazım deyil")


def test_export_is_one_line_per_note_by_day():
    assert export_text([REPORT, LESSON], TZ) == TEXT
    assert export_text([], TZ) == "" and export_text([note("cnt_3", "x", at(28), "  ")], TZ) == ""


def test_row_is_normalized():
    row = normalize("calendar_notes", LESSON)
    assert row["note"] == LESSON["note"] and row["item_id"] == "e1" and row["end_at"] == LESSON["end_at"]


def test_v8_to_v9_migration_is_additive(tmp_path, monkeypatch):
    path = str(tmp_path / "v8.db")
    monkeypatch.setattr(database, "DB_PATH", path)
    init_db()
    with get_db() as conn:  # simulate a v8 database: drop what v9 added
        conn.execute("DROP TABLE calendar_notes;")
        conn.execute("DELETE FROM schema_version WHERE version = 9;")
        conn.execute("INSERT INTO smart_phrases (id, phrase, phrase_folded, kind, target, created_at, updated_at) VALUES ('p', 'a', 'a', 'alias', 'b', 1, 1);")
    init_db()
    init_db()  # a second start changes nothing
    c = sqlite3.connect(path)
    assert c.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 9
    assert c.execute("SELECT COUNT(*) FROM calendar_notes").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM smart_phrases").fetchone()[0] == 1
    c.close()


def test_notes_sync_and_export(client, make_device):
    a, ha = make_device("android")
    b, hb = make_device("windows")
    r = client.post("/api/sync", headers=ha, json={"device_id": a, "since_rev": 0, "calendar_notes": [LESSON, REPORT]}).json()
    assert set(r["acks"]["calendar_notes"]) == {"cnt_1", "cnt_2"}
    got = client.get("/api/calendar/notes/export?timezone=Asia/Baku", headers=hb)
    assert got.status_code == 200 and got.text == TEXT and "cahangir-notes.txt" in got.headers["content-disposition"]
    assert client.get("/api/calendar/notes/export").status_code in (401, 403)
    assert client.delete("/api/calendar/notes/cnt_2", headers=hb).status_code == 200
    assert "Hesabat" not in client.get("/api/calendar/notes/export?timezone=Asia/Baku", headers=hb).text
