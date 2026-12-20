"""Universal command input: the same pipeline for text and voice, clarification, cancel, confirmation,
dedup, availability (birthdays/holidays never block time), vocabulary learning."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.database import get_db
from app.intelligence.command import CommandService
from app.intelligence.learning import vocabulary
from app.intelligence.planning.availability import day_availability

TZ = ZoneInfo("Asia/Baku")
NOW = datetime(2026, 12, 10, 8, 30, tzinfo=TZ)  # Thursday


def ms(d, h, m=0):
    return int(datetime(d.year, d.month, d.day, h, m, tzinfo=TZ).timestamp() * 1000)


@pytest.fixture
def svc(client, make_device):
    dev, _ = make_device("cmd")
    def run(text, channel="text", session=None, now=NOW, device=dev, items=None):
        with get_db() as conn:
            return CommandService(conn, device, "Asia/Baku", now).handle(text, channel, session, items)
    run.device = dev
    return run


def confirmed(svc, text, **kw):
    """Tasks are shown ("Belə başa düşdüm … Düzdür?") before they are saved; say yes."""
    r = svc(text, **kw)
    assert r["status"] == "needs_confirmation" and r["intent"] == "create_batch", r
    return svc("bəli", session=r["session_id"])


def row(entity, item_id):
    with get_db() as conn:
        return dict(conn.execute(f"SELECT * FROM {entity} WHERE id = ?;", (item_id,)).fetchone())


def test_event_created_from_text(svc):
    r = svc("Sabah saat 10-da müəllimlə görüşüm var.")
    assert r["status"] == "executed", r
    ev = row("events", r["id"])
    assert ev["title"] == "Müəllimlə görüş"
    assert ev["start_at"] == ms(date(2026, 12, 11), 10)
    assert ev["time_behavior"] == "BUSY"
    src = row("sources", ev["source_ref"])
    assert src["kind"] == "text" and src["status"] == "imported"


def test_text_and_voice_create_identical_entities(svc):
    a = svc("Bazar ertəsi saat 14-də stomatoloqa getmək lazımdır görüş", "text")
    b = svc("Cümə saat 16-da Rəşadla görüş", "voice")
    c = svc("Cümə saat 16-da Rəşadla görüş", "text")
    assert b["status"] == "executed"
    # The duplicate (same time, same title) asks first, whatever the channel.
    assert c["status"] == "needs_confirmation"
    c2 = svc("bəli", session=c["session_id"])
    assert c2["status"] == "executed"
    eb, ec = row("events", b["id"]), row("events", c2["id"])
    ignore = {"id", "source_ref", "created_at", "updated_at", "server_rev"}
    assert {k: v for k, v in eb.items() if k not in ignore} == {k: v for k, v in ec.items() if k not in ignore}
    assert row("sources", eb["source_ref"])["kind"] == "voice"
    assert row("sources", ec["source_ref"])["kind"] == "text"
    assert a["status"] in ("executed", "needs_clarification")


def test_task_with_deadline(svc):
    r = confirmed(svc, "Cümə gününə qədər layihəni bitirməliyəm.")
    assert r["status"] == "executed", r
    t = row("tasks", r["id"])
    assert t["title"] == "Layihəni bitirmək"
    assert t["deadline"] == ms(date(2026, 12, 11), 23, 59)
    assert t["status"] == "todo"


def test_reminder_clarification_then_answer(svc):
    r = svc("Saat 18-də mənə bunu xatırlat.")
    assert r["status"] == "needs_clarification"
    assert r["question"] == "Nəyi xatırladım?"
    sid = r["session_id"]
    r2 = svc("Dərmanı içmək", session=sid)
    assert r2["status"] == "executed", r2
    rem = row("reminders", r2["id"])
    assert rem["text"] == "Dərmanı içmək"
    assert rem["due"] == ms(date(2026, 12, 10), 18)
    assert svc.device in rem["notify_devices"]


def test_ambiguous_time_asks_and_numbered_answer(svc):
    r = svc("Bu gün saat 7-də anama zəng etməyi xatırlat.")
    assert r["status"] == "needs_clarification"
    assert r["options"] == ["07:00", "19:00"]
    r2 = svc("2", session=r["session_id"])
    assert r2["status"] == "executed", r2
    assert row("reminders", r2["id"])["due"] == ms(date(2026, 12, 10), 19)


def test_cancel_writes_nothing(svc):
    with get_db() as conn:
        before = conn.execute("SELECT COUNT(*) FROM reminders;").fetchone()[0]
    r = svc("Saat 18-də mənə bunu xatırlat.")
    r2 = svc("ləğv et", session=r["session_id"])
    assert r2["status"] == "cancelled"
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM reminders;").fetchone()[0] == before
    # The session is closed: a late answer is not applied to it.
    r3 = svc("Dərmanı içmək", session=r["session_id"])
    assert "note" in r3


def test_new_command_supersedes_pending_question(svc):
    r = svc("Saat 18-də mənə bunu xatırlat.")
    r2 = svc("Cümə gününə qədər hesabatı yazmalıyam", session=r["session_id"])
    assert r2["status"] == "needs_confirmation" and r2["intent"] == "create_batch", r2
    r2 = svc("bəli", session=r2["session_id"])
    assert r2["status"] == "executed"
    assert row("tasks", r2["id"])["title"].lower().startswith("hesabat")


def test_birthday_is_separate_and_does_not_block_time(svc):
    r = svc("Anamın ad günü dekabrın 12-dir.")
    assert r["status"] == "executed", r
    b = row("birthdays", r["id"])
    assert (b["person"], b["month"], b["day"]) == ("Anam", 12, 12)
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE id = ?;", (r["id"],)).fetchone()[0] == 0
        data = {"events": [], "plan_blocks": [], "birthdays": [b], "holidays": []}
    av = day_availability(date(2026, 12, 12), data, {"waking": {"default": ["07:00", "23:00"]}})
    assert av.free_minutes == 16 * 60
    assert av.info and av.info[0]["kind"] == "birthday"


def test_holiday_info_only(svc):
    r = svc("Novruz bayramı 20 mart")
    assert r["status"] == "executed", r
    h = row("holidays", r["id"])
    assert h["time_behavior"] == "ALL_DAY_INFO"
    av = day_availability(date(2027, 3, 20), {"events": [], "plan_blocks": [], "birthdays": [], "holidays": [h]},
                          {"waking": {"default": ["08:00", "22:00"]}})
    assert av.free_minutes == 14 * 60


def test_holiday_by_name_without_the_word_bayram(svc):
    """Public holidays are known by name (2026-12-20): they go to Holidays, as official ones."""
    r = svc("Novruz 20 mart")
    assert r["status"] == "executed" and r["entity"] == "holidays", r
    assert row("holidays", r["id"])["kind"] == "official"


def test_work_for_a_holiday_is_not_a_holiday(svc):
    r = svc("Yeni il üçün hədiyyə almaq lazımdır")
    assert r.get("intent") != "create_holiday", r


def test_free_time_query_uses_intervals(svc):
    day = date(2026, 12, 15)
    with get_db() as conn:
        from app.sync_engine import server_write
        server_write(conn, "events", {"title": "Universitet", "start_at": ms(day, 9), "end_at": ms(day, 12)}, svc.device)
        server_write(conn, "events", {"title": "Bayram", "start_at": ms(day, 0), "all_day": 1, "time_behavior": "ALL_DAY_INFO"}, svc.device)
    r = svc("15 dekabr boş vaxtım nə qədərdir?")
    assert r["status"] == "answered", r
    d = r["data"]["days"][0]
    assert d["date"] == "2026-12-15"
    assert d["free_minutes"] <= 14 * 60 - 3 * 60  # university blocks; the all-day info entry does not


def test_delete_requires_confirmation(svc):
    t = confirmed(svc, "Kitabxanaya kitabı qaytarmalıyam")
    assert t["status"] == "executed"
    r = svc("Kitabxanaya kitabı qaytarmaq tapşırığını sil")
    assert r["status"] in ("needs_confirmation", "needs_clarification"), r
    if r["status"] == "needs_clarification":
        r = svc("1", session=r["session_id"])
    assert r["status"] == "needs_confirmation"
    assert row("tasks", t["id"])["deleted"] == 0
    r2 = svc("bəli", session=r["session_id"])
    assert r2["status"] == "executed"


def test_complete_task_by_name(svc):
    t = confirmed(svc, "Referatı yazmalıyam")
    r = svc("Referatı yazmaq tamamlandı kimi qeyd et")
    assert r["status"] == "executed", r
    assert row("tasks", t["id"])["status"] == "done"


def test_conflict_asks_before_saving(svc):
    day = date(2026, 12, 16)
    with get_db() as conn:
        from app.sync_engine import server_write
        server_write(conn, "events", {"title": "Mühazirə", "start_at": ms(day, 10), "end_at": ms(day, 12)}, svc.device)
    r = svc("16 dekabr saat 11-də həkimlə görüş")
    assert r["status"] == "needs_confirmation", r
    assert r["conflicts"][0]["title"] == "Mühazirə"


def test_move_event_once(svc):
    r = svc("Sabah saat 13-də komanda ilə görüş")
    assert r["status"] == "executed"
    r2 = svc("Sabah saat 13-dəki görüşümü 14-ə keçir.")
    assert r2["status"] == "executed", r2
    assert row("events", r["id"])["start_at"] == ms(date(2026, 12, 11), 14)
    assert r2["client_action"]["type"] == "replan"


def test_unknown_is_rejected_honestly(svc):
    r = svc("qwerty asdf")
    assert r["status"] == "rejected"


def test_vocabulary_corrects_and_learning_is_reversible(client, svc):
    with get_db() as conn:
        vocabulary.add_term(conn, "Riyaziyyat", "subject", ["riyaziyat"], origin="user")
        text, applied = vocabulary.apply(conn, "riyaziyat dərsi")
        assert text.startswith("Riyaziyyat") and applied
        ev = vocabulary.learn_correction(conn, "fizka", "Fizika")
        assert ev
        assert vocabulary.apply(conn, "fizka")[0] == "Fizika"
        assert vocabulary.revert(conn, ev)
        assert vocabulary.apply(conn, "fizka")[0] == "fizka"
        # unconfirmed corrections are never learned
        assert vocabulary.learn_correction(conn, "kimya", "Kimya", confirmed=False) is None


def test_api_command_and_availability(client, make_device):
    _, h = make_device("api")
    r = client.post("/api/assistant/command", json={"text": "Sabah saat 9-da idman", "channel": "voice"}, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "needs_clarification", r.text
    sid = r.json()["session_id"]
    r = client.post("/api/assistant/command", json={"text": "görüş", "session_id": sid}, headers=h)
    assert r.json()["status"] in ("executed", "needs_confirmation"), r.text
    r = client.get("/api/planning/availability", params={"days": 3}, headers=h)
    assert r.status_code == 200 and len(r.json()["days"]) == 3
    r = client.put("/api/planning/settings", json={"waking": {"default": ["07:00", "23:00"], "7": None}}, headers=h)
    assert r.status_code == 200 and r.json()["waking"]["7"] is None
    r = client.put("/api/planning/settings", json={"waking": {"default": ["23:00", "07:00"]}}, headers=h)
    assert r.status_code == 422
    r = client.post("/api/assistant/interpret", json={"text": "Gələn həftə imtahana hazırlaşmalıyam"}, headers=h)
    assert r.json()["interpretation"]["intent"] == "create_task"
    assert client.post("/api/assistant/command", json={"text": "x"}).status_code == 401
    client.put("/api/planning/settings", json={"waking": {"default": ["08:00", "22:00"]}}, headers=h)


# ---- several things in one message: shown, edited, then saved -------------------------------

def _tasks():
    with get_db() as conn:
        return conn.execute("SELECT COUNT(*) FROM tasks;").fetchone()[0]


def test_compound_message_becomes_two_weighed_tasks(svc):
    before = _tasks()
    r = svc("mən bu gün fizika eləməliyəm, vaxt qalsa Cahangiri inkişaf etdirməliyəm")
    assert r["status"] == "needs_confirmation", r
    assert r["message"].startswith("Belə başa düşdüm:")
    a, b = r["items"]
    assert (a["title"], a["date"], a["priority"], a["optional"], a["category"]) == ("Fizika", "2026-12-10", "high", False, "study")
    assert (b["title"], b["priority"], b["optional"]) == ("Cahangiri inkişaf etdirmək", "low", True)
    assert _tasks() == before  # nothing saved before yes
    done = svc("bəli", session=r["session_id"])
    assert done["status"] == "executed", done
    assert done["client_action"] == {"type": "replan", "change": None}
    ta, tb = row("tasks", done["items"][0]["id"]), row("tasks", done["items"][1]["id"])
    assert ta["deadline"] == ms(date(2026, 12, 10), 23, 59) and ta["priority"] == "high"
    assert tb["deadline"] is None and tb["priority"] == "low" and tb["earliest_start"] == ms(date(2026, 12, 10), 0)
    assert ta["source_ref"] == tb["source_ref"]


def test_compound_edited_list_is_what_gets_saved(svc):
    r = svc("fizika oxumalıyam və referat yazmalıyam")
    items = r["items"]
    items[0].update({"title": "Fizika: 3-cü fəsil", "minutes": 90, "priority": "urgent", "date": "2026-12-11"})
    items[1]["optional"] = True
    done = svc("bəli", session=r["session_id"], items=items)
    assert done["status"] == "executed", done
    t = row("tasks", done["items"][0]["id"])
    assert (t["title"], t["estimated_minutes"], t["estimate_source"], t["priority"]) == ("Fizika: 3-cü fəsil", 90, "explicit", "urgent")
    assert t["deadline"] == ms(date(2026, 12, 11), 23, 59)
    assert row("tasks", done["items"][1]["id"])["deadline"] is None


def test_compound_bad_edit_keeps_the_question(svc):
    before = _tasks()
    r = svc("fizika oxumalıyam və referat yazmalıyam")
    bad = [dict(r["items"][0], minutes=2000)]
    again = svc("bəli", session=r["session_id"], items=bad)
    assert again["status"] == "needs_confirmation" and "dəqiqə" in again["message"]
    assert again["session_id"] == r["session_id"]
    assert _tasks() == before


def test_compound_cancel_saves_nothing(svc):
    before = _tasks()
    r = svc("fizika oxumalıyam və referat yazmalıyam")
    c = svc("ləğv et", session=r["session_id"])
    assert c["status"] == "cancelled"
    assert _tasks() == before


def test_items_without_pending_list_are_rejected(svc):
    r = svc("bəli", items=[{"entity": "tasks", "title": "X"}])
    assert r["status"] == "rejected"


def test_task_and_meeting_in_one_message(svc):
    r = svc("Sabah saat 15-də həkimlə görüş, sonra referat yazmalıyam")
    assert r["status"] == "needs_confirmation", r
    assert [i["entity"] for i in r["items"]] == ["events", "tasks"]
    assert r["items"][1]["date"] == "2026-12-11"
    done = svc("bəli", session=r["session_id"])
    assert row("events", done["items"][0]["id"])["start_at"] == ms(date(2026, 12, 11), 15)


def test_single_meeting_still_saves_at_once(svc):
    assert svc("Bazar günü saat 12-də Nigarla görüş")["status"] == "executed"
