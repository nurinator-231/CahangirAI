"""Email commitment extraction: Azerbaijani/English dates and times, ICS, classification."""
from datetime import datetime
from zoneinfo import ZoneInfo

from app.google import email_extract as X

BAKU = ZoneInfo("Asia/Baku")
REF = int(datetime(2026, 11, 28, 12, tzinfo=BAKU).timestamp() * 1000)


def ms(y, mo, d, h=0, mi=0):
    return int(datetime(y, mo, d, h, mi, tzinfo=BAKU).timestamp() * 1000)


def ex(subject, body, **kw):
    return X.extract(subject, body, kw.pop("ics", []), REF, "Asia/Baku", **kw)


def test_azerbaijani_appointment_with_time_range():
    r = ex("Rezervasiya təsdiqi", "Sizin rezervasiyanız 5 dekabr saat 19:00-21:00 üçün təsdiq edildi. Ünvan: Fəvvarələr meydanı 3")
    c = r["candidates"][0]
    assert r["classification"] == "commitment"
    assert (c.start_ms, c.end_ms) == (ms(2026, 12, 5, 19), ms(2026, 12, 5, 21))
    assert c.location.startswith("Fəvvarələr")


def test_english_formats_and_pm():
    r = ex("Interview scheduled", "Your interview is on December 3, 2026 at 3 PM.")
    assert r["candidates"][0].start_ms == ms(2026, 12, 3, 15)
    r = ex("Exam", "The exam takes place on 2026-12-10 at 09:30.")
    assert r["candidates"][0].start_ms == ms(2026, 12, 10, 9, 30)


def test_numeric_day_first_and_ambiguity_flag():
    r = ex("Görüş", "Görüş 03.12.2026 saat 10:00-da olacaq.")
    c = r["candidates"][0]
    assert c.start_ms == ms(2026, 12, 3, 10)
    assert "ambiguous_or_relative_date" in c.uncertain and c.confidence < 0.75


def test_deadline_vs_commitment():
    r = ex("Assignment", "Please submit the report no later than 4 December 2026.")
    c = r["candidates"][0]
    assert r["classification"] == "deadline" and c.deadline_ms == ms(2026, 12, 4, 23, 59)


def test_date_without_commitment_cue_is_information():
    r = ex("Office hours", "Our office will be closed on 25 December 2026.")
    assert r["candidates"] == [] and r["classification"] == "irrelevant"


def test_quoted_reply_dates_ignored():
    body = "Thanks, see you!\n\nOn Mon, Nov 23, 2026 Ali wrote:\n> Meeting on 30 November 2026 at 10:00"
    assert ex("Re: hi", body)["candidates"] == []


def test_without_time_is_only_a_possible_commitment():
    r = ex("Qəbul", "Həkim qəbulu 7 dekabr 2026 tarixindədir.")
    c = r["candidates"][0]
    assert r["classification"] == "possible_commitment" and c.all_day and "no_time" in c.uncertain


def test_update_takes_the_new_time():
    r = ex("Meeting rescheduled", "The meeting on 2 December 2026 has been moved to 3 December 2026 at 14:00.")
    c = r["candidates"][0]
    assert r["classification"] == "update" and c.start_ms == ms(2026, 12, 3, 14)


def test_ics_with_tzid_and_cancel():
    ics = "BEGIN:VCALENDAR\nMETHOD:CANCEL\nBEGIN:VEVENT\nUID:abc\nSUMMARY:Seminar\\, room 5\nDTSTART;TZID=Asia/Baku:20261205T100000\nDTEND;TZID=Asia/Baku:20261205T113000\nEND:VEVENT\nEND:VCALENDAR"
    r = ex("Cancelled", "", ics=[ics])
    c = r["candidates"][0]
    assert r["classification"] == "cancellation" and c.uid == "abc" and c.title == "Seminar, room 5"
    assert (c.start_ms, c.end_ms) == (ms(2026, 12, 5, 10), ms(2026, 12, 5, 11, 30))


def test_html_body_and_bulk_mail_penalty():
    html = "<html><body><p>Webinar invitation: <b>8 December 2026 at 18:00</b></p><a>Unsubscribe</a></body></html>"
    plain = X.html_to_text(html)
    r = X.extract("Webinar", plain, [], REF, "Asia/Baku", headers={"List-Unsubscribe": "<x>"})
    assert all("bulk_mail" in c.uncertain for c in r["candidates"])
    assert all(c.confidence <= 0.5 for c in r["candidates"])
