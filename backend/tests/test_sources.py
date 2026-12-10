"""Sources inbox, OCR table reconstruction, integrations normalizers, speech metric, AI registry."""
import base64
from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.ai.registry import route
from app.database import get_db
from app.intelligence.integrations.gmail import message_text
from app.intelligence.integrations.google_calendar import to_event
from app.intelligence.ocr.engines import Word, parse_tsv
from app.intelligence.ocr.table import extract_timetable
from app.intelligence.speech.engines import word_error_rate

TZ = ZoneInfo("Asia/Baku")
NOW = datetime(2026, 12, 10, 8, 30, tzinfo=TZ)


def W(text, x, y, conf=95):
    return Word(text, x, y, 10 * len(text), 20, conf)


def test_timetable_grid_reconstruction():
    words = [W("Saat", 10, 10), W("Bazar", 200, 10), W("ertəsi", 260, 10), W("Çərşənbə", 420, 10), W("axşamı", 520, 10),
             W("Çərşənbə", 640, 10), W("Cümə", 860, 10),
             W("09:00-10:20", 10, 60), W("Riyaziyyat", 200, 60), W("305", 320, 60), W("Fizika", 640, 60, conf=50),
             W("10:30-11:50", 10, 110), W("Tarix", 420, 110), W("Kimya", 860, 110)]
    tt = extract_timetable(words)
    got = {(l["weekday"], l["start"], l["title"]) for l in tt["lessons"]}
    assert got == {(1, "09:00", "Riyaziyyat"), (3, "09:00", "Fizika"), (2, "10:30", "Tarix"), (5, "10:30", "Kimya")}
    math = next(l for l in tt["lessons"] if l["title"] == "Riyaziyyat")
    assert math["room"] == "305" and math["end"] == "10:20"
    assert "low_confidence" in next(l for l in tt["lessons"] if l["title"] == "Fizika")["warnings"]


def test_no_header_is_honest():
    assert extract_timetable([W("salam", 1, 1)])["lessons"] == []


def test_tesseract_tsv_parser():
    tsv = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n" \
          "5\t1\t1\t1\t1\t1\t10\t20\t30\t12\t91.5\tSalam\n5\t1\t1\t1\t1\t2\t50\t20\t30\t12\t-1\t\n"
    w = parse_tsv(tsv)
    assert len(w) == 1 and w[0].text == "Salam" and w[0].conf == 91.5


def test_text_source_review_and_confirm(client, make_device):
    _, h = make_device("src")
    r = client.post("/api/sources/text", json={"text": "Cümə gününə qədər layihəni bitirməliyəm.\nAnamın ad günü iyunun 15-dir.\nSalam necəsən"}, headers=h)
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["status"] == "needs_review"
    items = s["extracted"]["items"]
    assert [i["entity"] for i in items] == ["tasks", "birthdays"]
    # nothing imported before confirmation
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM birthdays WHERE source_ref = ?;", (s["id"],)).fetchone()[0] == 0
    task = dict(items[0])
    task["row"] = dict(task["row"], title="Layihəni təhvil vermək")   # the user's correction
    r = client.post("/api/sources/confirm", json={"source_id": s["id"], "items": [task, items[1]]}, headers=h)
    assert r.status_code == 200, r.text
    assert set(r.json()["imported"]) == {"tasks", "birthdays"}
    assert client.post("/api/sources/confirm", json={"source_id": s["id"], "items": [task]}, headers=h).status_code == 422
    learned = client.get("/api/learning", headers=h).json()
    assert any(e["after"] and "Layihəni təhvil vermək" in str(e["after"]) for e in learned)


def test_file_upload_limits_and_dedup(client, make_device):
    _, h = make_device("file")
    bad = base64.b64encode(b"\x00\x01\x02\xff\xfe").decode()
    assert client.post("/api/sources/file", json={"file_name": "../../etc/passwd", "data_base64": bad}, headers=h).status_code == 422
    txt = base64.b64encode("Sabah saat 10-da müəllimlə görüş".encode()).decode()
    a = client.post("/api/sources/file", json={"file_name": "../../x.txt", "data_base64": txt}, headers=h).json()
    assert a["file_name"] == ".._.._x.txt" or "/" not in a["file_name"]
    b = client.post("/api/sources/file", json={"file_name": "y.txt", "data_base64": txt}, headers=h).json()
    assert b["duplicate_of"] == a["id"]
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 100).decode()
    r = client.post("/api/sources/file", json={"file_name": "t.png", "data_base64": png, "purpose": "timetable"}, headers=h).json()
    assert r["extracted"]["type"] == "timetable"  # OCR may be missing: then an honest warning and manual entry


def test_timetable_versions_keep_history(client, make_device):
    _, h = make_device("tt")
    body = {"title": "Qrup 636s", "semester_start": "2027-02-15", "semester_end": "2027-06-10",
            "lessons": [{"weekday": 1, "start": "09:00", "end": "10:20", "title": "Riyaziyyat", "room": "305"},
                        {"weekday": 3, "start": "10:30", "end": "11:50", "title": "Fizika"}]}
    r1 = client.post("/api/sources/timetable-confirm", json=body, headers=h)
    assert r1.status_code == 200, r1.text
    body2 = dict(body, semester_start="2027-03-01", lessons=[dict(body["lessons"][0], start="09:30", end="10:50"), {"weekday": 5, "start": "12:00", "end": "13:20", "title": "Tarix"}])
    d = client.post("/api/sources/timetable-diff", json=body2, headers=h).json()
    assert len(d["added"]) == 1 and len(d["removed"]) == 1 and len(d["changed"]) == 1
    r2 = client.post("/api/sources/timetable-confirm", json=body2, headers=h).json()
    assert r2["replaced"] == r1.json()["schedule"]["id"]
    with get_db() as conn:
        old = conn.execute("SELECT active FROM schedules WHERE id = ?;", (r2["replaced"],)).fetchone()[0]
        assert old == 0
        ev = conn.execute("SELECT * FROM events WHERE schedule_id = ?;", (r2["replaced"],)).fetchall()
        assert len(ev) == 2 and all(e["deleted"] == 0 and e["valid_until"] for e in ev)
    bad = dict(body, lessons=[{"weekday": 1, "start": "11:00", "end": "10:00", "title": "X"}])
    assert client.post("/api/sources/timetable-confirm", json=bad, headers=h).status_code == 422


def test_google_calendar_normalizer():
    bday = to_event({"id": "a", "summary": "Ayşənin ad günü", "start": {"date": "2026-12-20"}, "end": {"date": "2026-12-21"}, "status": "confirmed"})
    assert bday["all_day"] == 1 and bday["time_behavior"] == "ALL_DAY_INFO"
    conf = to_event({"id": "b", "summary": "Konfrans", "start": {"date": "2026-12-20"}, "end": {"date": "2026-12-21"},
                     "attendees": [{"email": "me@x", "self": True, "responseStatus": "accepted"}]})
    assert conf["time_behavior"] == "BUSY" and conf["participation"] == "going"
    opt = to_event({"id": "c", "summary": "Şənlik", "start": {"date": "2026-12-20"}, "end": {"date": "2026-12-21"}})
    assert opt["time_behavior"] == "OPTIONAL_BUSY"
    timed = to_event({"id": "d", "summary": "Görüş", "start": {"dateTime": "2026-12-20T10:00:00+04:00"},
                      "end": {"dateTime": "2026-12-20T11:00:00+04:00"}, "recurrence": ["RRULE:FREQ=WEEKLY;COUNT=5"]})
    assert timed["time_behavior"] == "BUSY" and timed["recurrence"] == {"type": "weekly"}
    assert timed["start_at"] == int(datetime(2026, 12, 20, 10, tzinfo=TZ).timestamp() * 1000)
    assert to_event({"id": "e", "status": "cancelled"}) == {"external_id": "gcal:e", "deleted": 1}


def test_gmail_extraction_is_text_only():
    body = base64.urlsafe_b64encode("<p>Sabah saat 10</p><script>alert(1)</script>".encode()).decode().rstrip("=")
    m = message_text({"id": "1", "payload": {"headers": [{"name": "Subject", "value": "Dəvət"}], "mimeType": "multipart/alternative",
                                             "parts": [{"mimeType": "text/html", "body": {"data": body}}]}})
    assert "alert" not in m["body"] and "Sabah saat 10" in m["body"] and m["is_invitation"]


def test_wer_and_ai_route_without_providers():
    assert word_error_rate("sabah saat on", "sabah saat on") == 0
    assert abs(word_error_rate("sabah saat on", "sabah on") - 1 / 3) < 1e-9
    assert route("parse", env={})["engine"] == "deterministic"
    assert route("chat", env={})["engine"] == "none"


def test_engine_status_has_no_secrets(client, make_device):
    _, h = make_device("st")
    s = client.get("/api/intelligence/status", headers=h).json()
    assert s["parser"]["engine"] == "deterministic"
    assert "token_cipher" not in str(s) and "api_key" not in str(s).lower()
