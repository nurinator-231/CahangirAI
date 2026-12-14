"""Smart schedule (app/intelligence/smart): learning per subject, goals, free-time suggestions, natural
questions, day changes, temporary items, teaching and the /api/smart endpoints. Each test runs on its
own empty database so earlier tests' rows cannot change the answers."""
import json
import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app import database
from app.database import get_db, init_db
from app.intelligence.command import CommandService
from app.intelligence.smart import goals as goals_mod
from app.intelligence.smart import items, learning, profile, slots
from app.intelligence.smart.mail import parse_mail
from app.intelligence.smart.qa import SmartQA
from app.intelligence.smart.subjects import subject_key
from app.sync_engine import server_write

TZ = ZoneInfo("Asia/Baku")
MON = date(2031, 5, 12)  # a Monday
NOW = datetime(2031, 5, 12, 8, 0, tzinfo=TZ)
DEV = "smart_dev"
MIN = 60_000


def ms(d: date, h: int, m: int = 0) -> int:
    return int(datetime(d.year, d.month, d.day, h, m, tzinfo=TZ).timestamp() * 1000)


@pytest.fixture
def db(tmp_path, monkeypatch, client):
    monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "smart.db"))
    init_db()
    with get_db() as conn:
        yield conn


def ask(conn, text, now=NOW):
    return CommandService(conn, DEV, "Asia/Baku", now).handle(text)


def lesson(conn, title, d, h, m, minutes=90):
    return server_write(conn, "events", {"title": title, "start_at": ms(d, h, m), "end_at": ms(d, h, m) + minutes * MIN,
                                          "recurrence": {"type": "weekly"}, "source": "timetable", "time_behavior": "BUSY",
                                          "confirmed": 1}, DEV)


def done_block(conn, task, start, planned, actual):
    return server_write(conn, "plan_blocks", {"task_id": task["id"], "start_at": start, "end_at": start + planned * MIN,
                                               "status": "done", "actual_start": start, "actual_end": start + actual * MIN}, DEV)


# ---- pure rules ------------------------------------------------------------------------------------
def test_subject_key():
    assert subject_key("Fizika imtahanına hazırlıq") == "fizika"
    assert subject_key("Fizikadan ev tapşırığı") == "fizika"
    assert subject_key("Kiber təhlükəsizlik araşdırması") == "kiber"
    assert subject_key("Physics homework") == "physics"
    assert subject_key("imtahan hazırlıq") == ""


def test_learned_ratio_prefers_subject_then_category():
    h = [{"subject": "fizika", "category": "study", "estimated_minutes": 60, "actual_minutes": 90}] * 2 + \
        [{"subject": "tarix", "category": "study", "estimated_minutes": 60, "actual_minutes": 30}] * 4
    fiz = learning.learned_ratio(h, "study", "fizika")
    assert fiz["level"] == "subject" and fiz["ratio"] > 1.1  # physics runs over
    tar = learning.learned_ratio(h, "study", "tarix")
    assert tar["level"] == "subject" and tar["ratio"] < 0.9  # history finishes early
    other = learning.learned_ratio(h, "study", "kimya")
    assert other["level"] == "category"
    assert learning.suggest_minutes(h, "Tarix testi", "study", 60)["minutes"] < 60
    assert learning.suggest_minutes(h, "Fizika məsələləri", "study", 60)["minutes"] > 60


def test_free_time_is_split_by_length():
    now = ms(MON, 8)
    goals = [{"id": "g_fiz", "title": "Fizika imtahanı", "category": "study", "weekly_minutes": 600, "done_minutes": 0,
              "deadline": ms(MON + timedelta(days=4), 9), "priority": "high"},
             {"id": "g_cyb", "title": "Kiber təhlükəsizlik", "category": "cyber", "weekly_minutes": 300, "done_minutes": 0},
             {"id": "g_sport", "title": "İdman", "category": "sport", "weekly_minutes": 150, "done_minutes": 0}]
    free = [{"start": ms(MON, 9), "end": ms(MON, 9, 10)},     # 10 min: nothing
            {"start": ms(MON, 10), "end": ms(MON, 10, 20)},   # 20 min: short review
            {"start": ms(MON, 12), "end": ms(MON, 12, 40)},   # 40 min: sport
            {"start": ms(MON, 14), "end": ms(MON, 15)},       # 60 min: focus
            {"start": ms(MON, 17), "end": ms(MON, 20)}]       # 180 min: deep + more
    s = slots.suggest_free_time(free, goals, now)
    kinds = [(x["kind"], x["goal_id"], x["minutes"]) for x in s]
    assert kinds[0] == ("review", "g_fiz", 20)  # the exam is close, physics first
    assert kinds[1] == ("sport", "g_sport", 40)
    assert kinds[2][0] == "focus" and kinds[2][2] == 50
    assert kinds[3][0] == "deep" and kinds[3][2] == 90
    assert all(x["start"] >= ms(MON, 10) for x in s)
    assert "Fizika" in s[0]["reason"]
    # with no goals the defaults offer sport and self-development
    assert {x["goal_id"] for x in slots.suggest_free_time([{"start": ms(MON, 9), "end": ms(MON, 9, 40)}], [], now)} == {"default_sport"}


# ---- data-backed -----------------------------------------------------------------------------------
def test_goal_progress_counts_linked_and_same_subject_work(db):
    g = server_write(db, "goals", {"title": "Fizika imtahanı", "category": "study", "weekly_minutes": 300}, DEV)
    t1 = server_write(db, "tasks", {"title": "Mexanika məsələləri", "goal_id": g["id"]}, DEV)
    t2 = server_write(db, "tasks", {"title": "Fizikadan test"}, DEV)
    done_block(db, t1, ms(MON, 9), 60, 70)
    done_block(db, t2, ms(MON, 11), 30, 20)
    server_write(db, "plan_blocks", {"task_id": t2["id"], "start_at": ms(MON, 15), "end_at": ms(MON, 16), "status": "proposed"}, DEV)
    (p,) = goals_mod.progress(db, NOW)
    assert p["done_minutes"] == 90 and p["planned_minutes"] == 60 and p["percent"] == 30


def test_when_finds_next_weekly_lesson_and_deadline(db):
    lesson(db, "Fizika", MON - timedelta(days=7), 11, 0)
    server_write(db, "tasks", {"title": "Kiber referat", "deadline": ms(MON + timedelta(days=2), 23, 59)}, DEV)
    r = ask(db, "Fizika nə vaxtdır?")
    assert r["intent"] == "when" and "11:00" in r["message"] and "bu gün" in r["message"], r
    r = ask(db, "kiber referatın son tarixi nə vaxtdır")
    assert r["intent"] == "when" and "23:59" in r["message"], r


def test_free_at_answers_yes_or_no_with_next_free(db):
    lesson(db, "Riyaziyyat", MON, 9, 40)
    r = ask(db, "saat 10-da boşam?")
    assert r["intent"] == "free_at" and r["data"]["free"] is False and "Riyaziyyat" in r["message"] and "11:10" in r["message"], r
    r = ask(db, "am I free at 14:00")
    assert r["data"]["free"] is True, r


def test_free_at_understands_spoken_question_forms(db):
    # Spoken questions (the "Hey Cahangir" voice flow) usually end in the question particle.
    lesson(db, "Riyaziyyat", MON, 9, 40)
    for text in ["saat 10-da boşammı?", "Saat 10 da boşammı", "men saat 10da bosammi", "saat 10-da boşam mı?"]:
        r = ask(db, text)
        assert r["intent"] == "free_at" and r["data"]["free"] is False and "Riyaziyyat" in r["message"], (text, r)
    r = ask(db, "saat 14-də boşdurmu?")
    assert r["intent"] == "free_at" and r["data"]["free"] is True, r


def test_next_lesson(db):
    lesson(db, "Proqramlaşdırma", MON, 13, 0)
    r = ask(db, "növbəti dərs nədir?")
    assert r["intent"] == "next" and "Proqramlaşdırma" in r["message"] and "13:00" in r["message"], r


def test_running_late_moves_following_work(db):
    t = server_write(db, "tasks", {"title": "Hesabat"}, DEV)
    t2 = server_write(db, "tasks", {"title": "Kiber oxu"}, DEV)
    server_write(db, "plan_blocks", {"task_id": t["id"], "start_at": ms(MON, 9), "end_at": ms(MON, 10), "status": "confirmed"}, DEV)
    server_write(db, "plan_blocks", {"task_id": t2["id"], "start_at": ms(MON, 10, 15), "end_at": ms(MON, 11), "status": "confirmed"}, DEV)
    r = ask(db, "9-da başlayan iş hələ bitməmiş olacaq", now=datetime(2031, 5, 12, 9, 50, tzinfo=TZ))
    assert r["intent"] == "running_late", r
    ch = r["client_action"]["change"]
    assert ch["type"] == "unavailable" and ch["start"] == ms(MON, 10) and ch["end"] == ms(MON, 10, 30)
    assert "Kiber oxu" in r["message"]


def test_starts_in_makes_a_temporary_reminder_on_this_device(db):
    r = ask(db, "15 dəqiqə sonra iclas başlayacaq")
    assert r["intent"] == "starts_in", r
    rem = dict(db.execute("SELECT * FROM reminders WHERE id = ?;", (r["id"],)).fetchone())
    assert rem["due"] == ms(MON, 8, 15) and json.loads(rem["notify_devices"]) == [DEV] and rem["source"] == "smart"
    assert rem["text"] == "İclas"


def test_stay_late_and_skip_university(db):
    profile.set_work_hours(db, DEV, TZ, MON, [1, 2, 3, 4, 5], "09:00", "17:00")
    lesson(db, "Fizika", MON, 18, 0)
    r = ask(db, "bu gün işdə 19:00-a qədər qalacam")
    assert r["intent"] == "day_change" and "19:00" in r["message"], r
    qa = SmartQA(db, DEV, TZ, NOW)
    work = [i for i in qa.availability(MON).busy if i.title == "İş"]
    assert work and work[0].end == ms(MON, 19)
    # next Monday is unchanged
    assert [i.end for i in qa.availability(MON + timedelta(days=7)).busy if i.title == "İş"] == [ms(MON + timedelta(days=7), 17)]
    r = ask(db, "bu gün universitetə getmirəm")
    assert r["intent"] == "day_change", r
    assert not [i for i in qa.availability(MON).busy if i.title == "Fizika"]


def test_suggest_and_goals_and_learned_questions(db):
    server_write(db, "goals", {"title": "Kiber təhlükəsizlik", "category": "cyber", "weekly_minutes": 300}, DEV)
    r = ask(db, "boş vaxtımda nə edim?")
    assert r["intent"] == "suggest" and r["data"]["suggestions"][0]["goal_id"], r
    r = ask(db, "məqsədlərim necə gedir?")
    assert r["intent"] == "goals" and "Kiber" in r["message"], r
    t = server_write(db, "tasks", {"title": "Fizika məsələləri", "category": "study"}, DEV)
    for k in range(3):
        done_block(db, t, ms(MON - timedelta(days=k + 1), 10), 60, 90)
    r = ask(db, "fizika adətən nə qədər çəkir?")
    assert r["intent"] == "learned" and "çox çəkir" in r["message"], r


def test_teaching_alias_and_answer(db):
    lesson(db, "Fizika", MON, 11, 0)
    r = ask(db, "blabla zibil sual")
    assert r["status"] == "rejected" and r.get("teachable") is True
    r = ask(db, "öyrən: fiz haçandır = Fizika nə vaxtdır")
    assert r["intent"] == "teach" and r["data"]["phrase"]["kind"] == "alias", r
    r = ask(db, "fiz haçandır")
    assert r["intent"] == "when" and "11:00" in r["message"], r
    r = ask(db, "öyrən: wifi parolu = cavab: kitabın arxasındadır")
    assert r["data"]["phrase"]["kind"] == "answer"
    assert ask(db, "wifi parolu")["message"] == "kitabın arxasındadır"
    # teaching never runs the meaning: no reminder was created by probing a "starts in" meaning
    ask(db, "öyrən: tez = 15 dəqiqə sonra iclas başlayacaq")
    assert db.execute("SELECT COUNT(*) FROM reminders;").fetchone()[0] == 0


def test_creation_commands_still_work(db):
    r = ask(db, "Sabah saat 10-da müəllimlə görüş")
    assert r["status"] == "executed" and r.get("entity") == "events", r


def test_compact_archives_finished_temporary_items(db):
    old = items.remember(db, DEV, "Kitabxana görüşü", ms(MON - timedelta(days=3), 15))
    keep = items.remember(db, DEV, "Sabahkı zəng", ms(MON + timedelta(days=1), 15))
    mine = server_write(db, "reminders", {"text": "Öz xatırladıcım", "due": ms(MON - timedelta(days=3), 9), "source": "assistant"}, DEV)
    res = items.compact(db, DEV, ms(MON, 8), TZ)
    assert res["archived"] == 1
    live = {r["id"] for r in db.execute("SELECT id FROM reminders WHERE deleted = 0;")}
    assert old["id"] not in live and keep["id"] in live and mine["id"] in live
    assert items.archive(db)[0]["line"] == "15:00 Kitabxana görüşü"


def test_mail_candidates():
    rec = datetime(2031, 5, 12, 10, 0, tzinfo=TZ)
    (c,) = parse_mail("Fizika imtahanı", "İmtahan 20 may saat 09:00-da 305 otaqda olacaq.", rec, TZ)
    assert c["kind"] == "exam" and c["at"] == ms(date(2031, 5, 20), 9) and c["confidence"] == "high"
    assert parse_mail("Salam", "Necəsən?", rec, TZ) == []


# ---- API ---------------------------------------------------------------------------------------------
def test_smart_api(db, client, make_device):
    _, h = make_device("smartapi")
    r = client.post("/api/goals", json={"title": "Fizika imtahanı", "weekly_minutes": 360, "category": "study"}, headers=h)
    assert r.status_code in (200, 201), r.text
    r = client.put("/api/smart/work-hours", json={"weekdays": [1, 2, 3, 4, 5], "start": "09:00", "end": "17:00"}, headers=h)
    assert r.status_code == 200 and len(r.json()["work_hours"]) == 5, r.text
    r = client.get("/api/smart/today", headers=h)
    assert r.status_code == 200 and "suggestions" in r.json() and r.json()["goals"][0]["title"] == "Fizika imtahanı", r.text
    r = client.post("/api/smart/teach", json={"phrase": "salam dostum", "meaning": "Salam! Hazıram.", "kind": "answer"}, headers=h)
    assert r.status_code == 200
    assert client.post("/api/smart/ask", json={"text": "salam dostum"}, headers=h).json()["message"] == "Salam! Hazıram."
    assert client.get("/api/smart/phrases", headers=h).json()["phrases"][0]["phrase"] == "salam dostum"
    r = client.post("/api/smart/day-override", json={"date": "2031-05-12", "mode": "leave_at", "at": "15:00"}, headers=h)
    assert r.status_code == 200 and r.json()["changed"], r.text
    r = client.post("/api/smart/mail/parse", json={"subject": "Görüş", "body": "Sabah saat 14:00-da görüş"}, headers=h)
    assert r.json()["candidates"][0]["kind"] == "event"
    assert client.get("/api/smart/learning", headers=h).status_code == 200
    assert client.get("/api/smart/today").status_code in (401, 403)


def test_goals_sync_like_other_entities(db, client, make_device):
    dev, h = make_device("goalsync")
    body = {"device_id": dev, "since_rev": 0, "goals": [{"id": "gol_phone1", "title": "Kiber", "category": "cyber", "weekly_minutes": 240}]}
    r = client.post("/api/sync", json=body, headers=h)
    assert r.status_code == 200, r.text
    assert db.execute("SELECT title FROM goals WHERE id = 'gol_phone1';").fetchone()[0] == "Kiber"


def test_v6_to_v7_migration_is_additive(tmp_path, monkeypatch):
    path = str(tmp_path / "v6.db")
    monkeypatch.setattr(database, "DB_PATH", path)
    monkeypatch.setattr(database, "CURRENT_SCHEMA_VERSION", 6)
    init_db()
    with get_db() as conn:
        conn.execute("INSERT INTO tasks (id, title, created_at, updated_at, server_rev) VALUES ('t1', 'Essay', 1, 2, 7);")
    monkeypatch.setattr(database, "CURRENT_SCHEMA_VERSION", 7)
    init_db()
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    assert c.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] >= 7  # later migrations run too
    t = dict(c.execute("SELECT * FROM tasks WHERE id='t1'").fetchone())
    assert t["title"] == "Essay" and t["goal_id"] is None and t["server_rev"] == 7
    for table in ("goals", "smart_phrases", "smart_archive"):
        assert c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    c.close()
