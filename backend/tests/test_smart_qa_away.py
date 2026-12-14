"""Live status: "indi bərbərə gedirəm" blocks the time now and asks the phone to re-plan; "qayıtdım" ends it."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.database import get_db
from app.intelligence.command import CommandService

TZ = ZoneInfo("Asia/Baku")
NOW = datetime(2026, 12, 14, 12, 40, tzinfo=TZ)
MIN = 60_000


@pytest.fixture
def say(client, make_device):
    dev, _ = make_device("away")

    def run(text, now=NOW):
        with get_db() as conn:
            return CommandService(conn, dev, "Asia/Baku", now).handle(text)
    return run


def event(eid):
    with get_db() as conn:
        return dict(conn.execute("SELECT * FROM events WHERE id = ?;", (eid,)).fetchone())


def test_barber_now_blocks_usual_time_and_replans(say):
    r = say("indi bərbərə gedirəm")
    assert r["intent"] == "away_now", r
    start = int(NOW.timestamp() * 1000)
    ch = r["client_action"]
    assert ch["type"] == "replan"
    assert ch["change"] == {"type": "unavailable", "start": start, "end": start + 45 * MIN, "label": "Bərbər"}
    ev = event(r["data"]["event_id"])
    assert (ev["start_at"], ev["end_at"], ev["time_behavior"]) == (start, start + 45 * MIN, "BUSY")


def test_stated_duration_wins(say):
    r = say("çölə 1 saatlıq gəzməyə çıxıram")
    assert r["intent"] == "away_now", r
    assert r["client_action"]["change"]["label"] == "Gəzinti"
    assert r["client_action"]["change"]["end"] - r["client_action"]["change"]["start"] == 60 * MIN


def test_back_early_ends_the_block(say):
    r = say("indi idmana gedirəm", now=datetime(2026, 12, 14, 18, 0, tzinfo=TZ))
    later = datetime(2026, 12, 14, 18, 50, tzinfo=TZ)
    back = say("qayıtdım", now=later)
    assert back["intent"] == "back_now", back
    assert event(r["data"]["event_id"])["end_at"] == int(later.timestamp() * 1000)
    assert back["client_action"] == {"type": "replan", "change": None}


def test_a_stated_clock_time_is_not_away_now(say):
    assert say("sabah saat 10-da bərbərə gedirəm").get("intent") != "away_now"
    assert say("indi nə var").get("intent") != "away_now"
