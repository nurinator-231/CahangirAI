"""Impact analysis (what a change makes the planner recalculate) and the encrypted integration token store."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from cryptography.fernet import Fernet

from app.database import get_db, init_db
from app.intelligence.integrations import token_store
from app.intelligence.planning.impact import analyze

TZ = ZoneInfo("Asia/Baku")
H = 3_600_000


def ms(d, h, m=0):
    return int(datetime(2026, 12, d, h, m, tzinfo=TZ).timestamp() * 1000)


NOW = ms(14, 8)
BLOCKS = [
    {"id": "b1", "task_id": "essay", "start_at": ms(14, 10), "end_at": ms(14, 11), "status": "confirmed", "locked": 0},
    {"id": "b2", "task_id": "essay", "start_at": ms(14, 11), "end_at": ms(14, 12), "status": "confirmed", "locked": 1},
    {"id": "b3", "task_id": "read", "start_at": ms(15, 16), "end_at": ms(15, 17), "status": "confirmed", "locked": 0},
    {"id": "old", "task_id": "read", "start_at": ms(13, 9), "end_at": ms(13, 10), "status": "confirmed", "locked": 0},
]


def test_new_meeting_moves_only_overlapping_unlocked_sessions_and_reports_locked_ones():
    ev = {"id": "ev1", "title": "Görüş", "start_at": ms(14, 10, 30), "end_at": ms(14, 11, 30), "time_behavior": "BUSY"}
    imp = analyze("events", None, ev, BLOCKS, NOW)
    assert imp.scope == "local"
    assert imp.affected_blocks == ["b1"]                      # b3 (tomorrow) and the past block stay
    assert [c["block_id"] for c in imp.protected_conflicts] == ["b2"]  # locked: reported, never moved
    assert imp.replan_change["type"] == "unavailable"


def test_birthday_and_holiday_change_nothing():
    for tb in ("ALL_DAY_INFO", "FREE"):
        ev = {"id": "bd", "title": "Ad günü", "start_at": ms(14, 0), "end_at": ms(15, 0), "all_day": 1, "time_behavior": tb}
        imp = analyze("events", None, ev, BLOCKS, NOW)
        assert imp.scope == "none" and not imp.affected_blocks


def test_optional_event_blocks_only_when_going():
    ev = {"id": "p", "title": "Party", "start_at": ms(14, 10), "end_at": ms(14, 11), "time_behavior": "OPTIONAL_BUSY", "participation": "undecided"}
    assert analyze("events", None, ev, BLOCKS, NOW).scope == "none"
    assert analyze("events", None, {**ev, "participation": "going"}, BLOCKS, NOW).affected_blocks == ["b1"]


def test_recurring_event_widens_to_weekly_scope():
    ev = {"id": "lesson", "title": "Dərs", "start_at": ms(14, 10), "end_at": ms(14, 11), "time_behavior": "BUSY",
          "recurrence": '{"type":"weekly"}'}
    assert analyze("events", None, ev, BLOCKS, NOW).scope == "weekly"


def test_deadline_change_touches_only_that_tasks_unlocked_sessions():
    before = {"id": "essay", "deadline": ms(20, 23)}
    after = {"id": "essay", "deadline": ms(14, 11, 30)}
    imp = analyze("tasks", before, after, BLOCKS, NOW)
    assert imp.scope == "local" and imp.affected_blocks == ["b1"]
    assert [c["block_id"] for c in imp.protected_conflicts] == ["b2"]  # locked and past the new deadline
    assert imp.replan_change == {"type": "deadline", "task_id": "essay", "deadline": ms(14, 11, 30)}


def test_finished_task_removes_its_future_unlocked_sessions_only():
    imp = analyze("tasks", {"id": "read", "status": "todo"}, {"id": "read", "status": "done"}, BLOCKS, NOW)
    assert imp.change == "task_closed" and imp.affected_blocks == ["b3"]


def test_missed_session_keeps_the_deadline_and_replans_the_rest():
    imp = analyze("plan_blocks", BLOCKS[0], {**BLOCKS[0], "status": "skipped"}, BLOCKS, NOW)
    assert imp.change == "missed" and imp.replan_change == {"type": "missed", "block_id": "b1"}


def test_unrelated_edit_recalculates_nothing():
    assert analyze("tasks", {"id": "essay", "title": "a"}, {"id": "essay", "title": "b"}, BLOCKS, NOW).scope == "none"


# ---- token store ---------------------------------------------------------------------------------

@pytest.fixture()
def conn():
    init_db()
    with get_db() as c:
        c.execute("DELETE FROM integration_state;")
        yield c


def test_tokens_are_encrypted_at_rest_and_round_trip(conn):
    env = {"CAHANGIR_INTEGRATION_KEY": Fernet.generate_key().decode()}
    token_store.save(conn, "gmail", {"refresh_token": "r-123-secret"}, "gmail.readonly", env)
    raw = conn.execute("SELECT token_cipher FROM integration_state WHERE provider='gmail'").fetchone()[0]
    assert "r-123-secret" not in raw
    assert token_store.load(conn, "gmail", env) == {"refresh_token": "r-123-secret"}
    # A different key cannot read it (returns None, never raises with the secret in the message).
    assert token_store.load(conn, "gmail", {"CAHANGIR_INTEGRATION_KEY": Fernet.generate_key().decode()}) is None


def test_no_key_means_nothing_is_stored(conn):
    with pytest.raises(token_store.NoKey):
        token_store.save(conn, "gmail", {"refresh_token": "x"}, "", {})
    assert conn.execute("SELECT COUNT(*) FROM integration_state").fetchone()[0] == 0


def test_disconnect_removes_the_token_and_status_never_shows_it(conn):
    env = {"CAHANGIR_INTEGRATION_KEY": Fernet.generate_key().decode()}
    token_store.save(conn, "google_calendar", {"refresh_token": "abc"}, "calendar.readonly", env)
    token_store.disconnect(conn, "google_calendar")
    assert token_store.load(conn, "google_calendar", env) is None
    st = {r["provider"]: r for r in token_store.status(conn)}
    assert st["google_calendar"]["status"] == "disconnected"
    assert st["gmail"]["status"] == "not_configured"
    assert all("token" not in k for r in st.values() for k in r)
