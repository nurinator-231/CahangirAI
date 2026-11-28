"""Google Calendar + Gmail integration against an in-memory fake Google.

Covers the 16 acceptance scenarios of the integration brief plus OAuth/security checks.
"""
import json
import time
from urllib.parse import parse_qs, urlparse

import pytest

import app.config as config
from app.database import get_db, now_ms
from app.google import calendar_sync, client as g, gmail_sync
from app.google.worker import GoogleWorker
from fake_google import FakeGoogle

H = 3_600_000
D = 86_400_000


def iso(ms):
    from datetime import datetime, timezone, timedelta
    return datetime.fromtimestamp(ms / 1000, timezone(timedelta(hours=4))).isoformat()


@pytest.fixture
def fake(monkeypatch, tmp_path):
    f = FakeGoogle()
    monkeypatch.setattr(config, "GOOGLE_CLIENT_ID", "cid.apps.googleusercontent.com")
    monkeypatch.setattr(config, "GOOGLE_CLIENT_SECRET", "csecret")
    monkeypatch.setattr(config, "GOOGLE_WORKER_ENABLED", False)
    monkeypatch.setattr(config, "SECRET_KEY_FILE", tmp_path / "secret.key")
    monkeypatch.setattr(g, "_sleep_fn", lambda s: None)
    g.set_transport(f.transport())
    with get_db() as conn:
        for t in ("google_accounts", "google_calendars", "google_messages", "integration_log"):
            conn.execute(f"DELETE FROM {t};")
        conn.execute("DELETE FROM events WHERE external_source = 'google' OR source IN ('gmail','google');")
        conn.execute("DELETE FROM proposals;")
        conn.execute("DELETE FROM sources;")
        conn.execute("DELETE FROM plan_blocks;")
    yield f
    g.set_transport(None)


@pytest.fixture
def dev(make_device):
    return make_device("gdev")


def connect(client, h, write=False):
    r = client.post("/api/google/connect/start", headers=h, json={"calendar_write": write})
    assert r.status_code == 200, r.text
    url = r.json()["auth_url"]
    q = parse_qs(urlparse(url).query)
    assert q["code_challenge_method"] == ["S256"] and q["access_type"] == ["offline"]
    redirect = f"http://127.0.0.1:8765/oauth2callback?code=good_code&state={q['state'][0]}"
    r = client.post("/api/google/connect/finish", headers=h, json={"redirect_url": redirect})
    assert r.status_code == 200, r.text
    return r.json()


def events(client, h, **kw):
    return {e["external_id"]: e for e in client.get("/api/events", headers=h, params=dict({"include_deleted": True}, **kw)).json() if e["external_source"] == "google"}


def gev(eid, start, hours=1, **kw):
    return dict({"id": eid, "summary": "Meeting " + eid, "start": {"dateTime": iso(start)}, "end": {"dateTime": iso(start + hours * H)}}, **kw)


# ---------------------------------------------------------------- OAuth & security
def test_oauth_pkce_state_and_encrypted_tokens(client, fake, dev):
    _, h = dev
    r = client.post("/api/google/connect/start", headers=h, json={})
    state = parse_qs(urlparse(r.json()["auth_url"]).query)["state"][0]
    bad = client.post("/api/google/connect/finish", headers=h, json={"redirect_url": "http://127.0.0.1:8765/cb?code=good_code&state=forged"})
    assert bad.status_code == 400 and bad.json()["detail"]["error"] == "state_mismatch"
    ok = client.post("/api/google/connect/finish", headers=h, json={"redirect_url": f"http://127.0.0.1:8765/cb?code=good_code&state={state}"})
    assert ok.status_code == 200 and ok.json()["email"] == "user@example.com"
    assert ok.json()["calendar_write"] is False, "read-only by default"
    with get_db() as conn:
        blob = conn.execute("SELECT token_blob FROM google_accounts").fetchone()[0]
    assert "rt_1" not in blob and blob.startswith("gAAAA"), "tokens encrypted at rest"
    st = client.get("/api/google/status", headers=h).json()
    assert st["connected"] and st["calendars"][0]["selected"] == 1 and st["calendars"][1]["selected"] == 0
    assert st["mode"]["calendar"].startswith("poll"), "no false real-time claim without push"


def test_requires_device_auth(client, fake):
    assert client.get("/api/google/status").status_code == 401
    assert client.get("/api/proposals").status_code == 401


# 11. OAuth token expiration
def test_access_token_expiry_is_refreshed(client, fake, dev):
    _, h = dev
    connect(client, h)
    fake.put_event("primary@x", gev("a1", now_ms() + D))
    fake.expire_access()
    r = client.post("/api/google/sync", headers=h, params={"gmail": False})
    assert r.status_code == 200, r.text
    assert "a1" in events(client, h)


# 12. Revoked access
def test_revoked_access_detected_and_reported(client, fake, dev):
    _, h = dev
    connect(client, h)
    fake.revoked = True
    fake.expire_access()
    r = client.post("/api/google/sync", headers=h)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "revoked"
    st = client.get("/api/google/status", headers=h).json()
    assert st["status"] == "revoked" and not st["connected"]
    w = GoogleWorker()
    assert w.tick() == {"skipped": "not connected"}


# ---------------------------------------------------------------- Calendar
# 1, 2, 3, 15: new event, external change, deletion, planner impact
def test_calendar_new_changed_deleted_and_planner_impact(client, fake, dev, make_device):
    _, h = dev
    phone, hp = make_device("phone")
    connect(client, h)
    t0 = (now_ms() // H + 48) * H
    fake.put_event("primary@x", gev("e1", t0, summary="Dentist", location="Clinic"))
    client.post("/api/google/sync", headers=h, params={"gmail": False})
    e = events(client, h)["e1"]
    assert e["title"] == "Dentist" and e["start_at"] == t0 and e["end_at"] == t0 + H and e["source"] == "google" and e["deleted"] == 0
    # A device receives it through the normal sync protocol.
    d = client.post("/api/sync", headers=hp, json={"since_rev": 0}).json()["delta"]["events"]
    assert any(x["id"] == e["id"] for x in d)
    # Planned work session at the new time + a reminder for the event.
    client.post("/api/plan-blocks", headers=hp, json={"id": "blk_x", "task_id": "t", "start_at": t0 + 3 * H, "end_at": t0 + 4 * H, "status": "confirmed"})
    client.post("/api/reminders", headers=hp, json={"id": "rem_evt_x", "event_id": e["id"], "text": "Dentist", "due": t0 - 15 * 60_000, "kind": "event"})
    # 2. moved externally
    fake.put_event("primary@x", gev("e1", t0 + 3 * H, summary="Dentist", location="Clinic"))
    client.post("/api/google/sync", headers=h, params={"gmail": False})
    e2 = events(client, h)["e1"]
    assert e2["start_at"] == t0 + 3 * H and e2["id"] == e["id"], "same row updated, no duplicate"
    rem = client.get("/api/reminders/rem_evt_x", headers=hp).json()
    assert rem["due"] == t0 + 3 * H - 15 * 60_000, "reminder follows the event"
    props = client.get("/api/proposals", headers=h).json()
    cc = [p for p in props if p["classification"] == "calendar_change"]
    assert cc and cc[0]["payload"]["affected_block_ids"] == ["blk_x"] and cc[0]["payload"]["change"] == "moved"
    # Accepting the notice only acknowledges it (the planner re-plans on the device).
    acc = client.post(f"/api/proposals/{cc[0]['id']}/accept", headers=hp, json={}).json()
    assert acc["action"] == "acknowledged" and acc["replan"] == ["blk_x"]
    # 3. deleted externally
    fake.delete_event("primary@x", "e1")
    client.post("/api/google/sync", headers=h, params={"gmail": False})
    e3 = events(client, h)["e1"]
    assert e3["deleted"] == 1
    assert client.get("/api/reminders/rem_evt_x", headers=hp).json()["deleted"] == 1, "cancelled reminder will not reappear"


# 4. Recurring events and exceptions
def test_recurring_event_with_exceptions(client, fake, dev):
    _, h = dev
    connect(client, h)
    t0 = (now_ms() // D + 2) * D + 5 * H
    fake.put_event("primary@x", gev("rec", t0, summary="Lecture", recurrence=["RRULE:FREQ=WEEKLY;BYDAY=MO,WE;COUNT=10", "EXDATE;TZID=Asia/Baku:20991231T090000"]))
    fake.put_event("primary@x", gev("rec_1", t0 + 7 * D + 2 * H, summary="Lecture (moved)", recurringEventId="rec", originalStartTime={"dateTime": iso(t0 + 7 * D)}))
    fake.put_event("primary@x", dict(gev("rec_2", t0 + 14 * D), status="cancelled", recurringEventId="rec", originalStartTime={"dateTime": iso(t0 + 14 * D)}))
    client.post("/api/google/sync", headers=h, params={"gmail": False})
    ev = events(client, h)
    master = ev["rec"]
    rec = json.loads(master["recurrence"])
    assert rec["type"] == "rrule" and rec["rrule"] == "FREQ=WEEKLY;BYDAY=MO,WE;COUNT=10" and len(rec["exdates"]) == 1
    assert ev["rec_1"]["recurring_event_id"] == master["id"] and ev["rec_1"]["original_start"] == t0 + 7 * D
    assert ev["rec_2"]["status"] == "cancelled" and ev["rec_2"]["deleted"] == 0, "cancelled instance kept to suppress the occurrence"


def test_all_day_and_declined_events(client, fake, dev):
    _, h = dev
    connect(client, h)
    fake.put_event("primary@x", {"id": "ad", "summary": "Holiday", "start": {"date": "2099-01-01"}, "end": {"date": "2099-01-02"}})
    fake.put_event("primary@x", gev("dec", now_ms() + D, attendees=[{"email": "user@example.com", "self": True, "responseStatus": "declined"}]))
    client.post("/api/google/sync", headers=h, params={"gmail": False})
    ev = events(client, h)
    assert ev["ad"]["all_day"] == 1
    assert "dec" not in ev, "a declined invitation is not imported as a commitment"
    # Declining an event that was already imported cancels the Cahangir copy.
    fake.put_event("primary@x", gev("acc", now_ms() + 2 * D))
    client.post("/api/google/sync", headers=h, params={"gmail": False})
    fake.put_event("primary@x", gev("acc", now_ms() + 2 * D, attendees=[{"email": "user@example.com", "self": True, "responseStatus": "declined"}]))
    client.post("/api/google/sync", headers=h, params={"gmail": False})
    assert events(client, h)["acc"]["status"] == "cancelled"


# 13. Invalid sync token
def test_invalid_sync_token_full_resync_without_duplicates(client, fake, dev):
    _, h = dev
    connect(client, h)
    for i in range(3):
        fake.put_event("primary@x", gev(f"s{i}", now_ms() + (i + 1) * D))
    client.post("/api/google/sync", headers=h, params={"gmail": False})
    n1 = len(events(client, h))
    fake.min_valid_token = 10 ** 9  # every token is now invalid -> 410
    fake.put_event("primary@x", gev("s9", now_ms() + 5 * D))
    r = client.post("/api/google/sync", headers=h, params={"gmail": False}).json()
    assert r["calendar"]["primary@x"].get("full_resync") == 1
    assert len(events(client, h)) == n1 + 1
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE external_id = 's0'").fetchone()[0] == 1


# 10. Calendar push failure / webhook validation
def test_calendar_push_lost_recovered_by_incremental_sync(client, fake, dev, monkeypatch):
    _, h = dev
    monkeypatch.setattr(config, "GOOGLE_WEBHOOK_URL", "https://relay.example/notify")
    connect(client, h)
    assert calendar_sync.ensure_channels() == 1
    cid = next(iter(fake.channels))
    assert client.post("/api/google/calendar/notify", headers={"X-Goog-Channel-ID": cid, "X-Goog-Channel-Token": "wrong", "X-Goog-Resource-State": "exists"}).status_code == 403
    ok = client.post("/api/google/calendar/notify", headers={"X-Goog-Channel-ID": cid, "X-Goog-Channel-Token": fake.channels[cid]["token"], "X-Goog-Resource-State": "exists"})
    assert ok.status_code == 200
    # Notification lost: the periodic incremental sync still finds the change.
    fake.put_event("primary@x", gev("late", now_ms() + D))
    w = GoogleWorker()
    w.state["maintenance"]["next"] = time.time() + 999
    w.state["gmail"]["next"] = time.time() + 999
    w.tick()
    assert "late" in events(client, h)


def test_transient_errors_retry_and_quota(client, fake, dev):
    _, h = dev
    connect(client, h)
    fake.put_event("primary@x", gev("r1", now_ms() + D))
    fake.fail_next = [429, 503]
    assert client.post("/api/google/sync", headers=h, params={"gmail": False}).status_code == 200
    assert "r1" in events(client, h)
    fake.fail_next = [403]
    w = GoogleWorker()
    for s in ("maintenance", "gmail"):
        w.state[s]["next"] = time.time() + 999
    w.tick()
    assert w.state["calendar"]["failures"] == 1 and w.state["calendar"]["next"] > time.time() + 3000, "quota -> 1 h backoff"


def test_deselecting_a_calendar_removes_its_copies(client, fake, dev):
    _, h = dev
    connect(client, h)
    fake.put_event("work@x", gev("w1", now_ms() + D))
    assert client.put("/api/google/calendars/work@x", headers=h, json={"selected": True}).status_code == 200
    client.post("/api/google/sync", headers=h, params={"gmail": False})
    assert "w1" in events(client, h)
    r = client.put("/api/google/calendars/work@x", headers=h, json={"selected": False}).json()
    assert r["removed_events"] == 1 and events(client, h)["w1"]["deleted"] == 1


# 14 + 16: concurrent changes and no unauthorized writes
def test_concurrent_changes_never_silently_overwrite(client, fake, dev, make_device):
    _, h = dev
    phone, hp = make_device("phone2")
    connect(client, h)
    t0 = (now_ms() // H + 30) * H
    fake.put_event("primary@x", gev("c1", t0, summary="Review"))
    client.post("/api/google/sync", headers=h, params={"gmail": False})
    row = events(client, h)["c1"]
    # The phone edits the Cahangir copy while Google also changes it.
    edited = dict(row, title="Review (phone)", base_rev=row["server_rev"], updated_at=now_ms())
    client.post("/api/sync", headers=hp, json={"since_rev": row["server_rev"], "events": [edited]})
    fake.put_event("primary@x", gev("c1", t0 + H, summary="Review (moved in Google)"))
    client.post("/api/google/sync", headers=h, params={"gmail": False})
    now_row = events(client, h)["c1"]
    assert now_row["title"] == "Review (moved in Google)"
    confl = client.get("/api/sync/conflicts", headers=h).json()
    lost = [c for c in confl if c["entity_id"] == row["id"] and c["reason"] == "google_newer"]
    assert lost and lost[0]["discarded"]["title"] == "Review (phone)", "local edit preserved, inspectable"
    # 16. Without the write scope nothing is written to Google.
    r = client.post(f"/api/google/events/{row['id']}/push", headers=h, json={"confirm": True})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "write_disabled"
    assert client.post(f"/api/google/events/{row['id']}/push", headers=h, json={}).status_code == 400
    assert fake.writes == []
    assert all(m == "GET" or "watch" in p or "token" in p for m, p in fake.calls if "gmail" in p)


def test_write_back_with_etag_conflict(client, fake, dev):
    _, h = dev
    fake.granted_scope += " https://www.googleapis.com/auth/calendar.events"
    info = connect(client, h, write=True)
    assert info["calendar_write"] is True
    # Cahangir-created event -> Google (explicit, confirmed)
    ev = client.post("/api/events", headers=h, json={"title": "Study group", "start_at": now_ms() + 2 * D, "end_at": now_ms() + 2 * D + H}).json()
    r = client.post(f"/api/google/events/{ev['id']}/push", headers=h, json={"confirm": True}).json()
    assert r["status"] == "ok"
    gid = r["google_id"]
    assert fake.writes[0][0] == "insert" and fake.writes[0][1]["extendedProperties"]["private"]["cahangir_id"] == ev["id"]
    # Re-import does not duplicate it.
    client.post("/api/google/sync", headers=h, params={"gmail": False})
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE external_id = ? AND deleted = 0", (gid,)).fetchone()[0] == 1
    # Google changes it; our stale edit is rejected by If-Match (412) and Google's version kept.
    cur = fake.events["primary@x"][gid]
    fake.put_event("primary@x", dict(cur, summary="Study group (moved)"))
    client.put(f"/api/events/{ev['id']}", headers=h, json={"title": "Study group (local)"})
    r = client.post(f"/api/google/events/{ev['id']}/push", headers=h, json={"confirm": True}).json()
    assert r == {"status": "conflict", "kept": "google"}
    assert client.get(f"/api/events/{ev['id']}", headers=h).json()["title"] == "Study group (moved)"


# ---------------------------------------------------------------- Gmail
CLINIC = "Hörmətli istifadəçi, sizin həkim qəbulunuz 3 dekabr 2099, saat 11:30-da təsdiq edildi. Ünvan: Nizami küç. 12"


# 5 + 6: clear appointment vs informational date
def test_gmail_appointment_detected_info_ignored(client, fake, dev):
    _, h = dev
    connect(client, h)
    fake.add_message("m1", "Həkim qəbulu təsdiqləndi", CLINIC)
    fake.add_message("m2", "Weekly newsletter", "Our office is closed on 5 December 2099. Read our tips!", frm="News <no-reply@shop.az>",
                     headers={"List-Unsubscribe": "<mailto:x>"})
    fake.add_message("m3", "Hello", "How are you? Let's catch up sometime.", frm="Friend <f@x.az>")
    r = client.post("/api/google/sync", headers=h, params={"calendar": False}).json()
    assert r["gmail"]["mode"] == "initial"
    props = client.get("/api/proposals", headers=h).json()
    assert len(props) == 1
    p = props[0]
    assert p["kind"] == "event" and p["status"] == "pending" and p["source_ref"] == "gmail:m1" and p["confidence"] >= 0.7
    assert p["payload"]["location"].startswith("Nizami")
    with get_db() as conn:
        cls = dict(conn.execute("SELECT message_id, classification FROM google_messages").fetchall())
        assert cls == {"m1": "commitment", "m2": "informational", "m3": "irrelevant"}
        assert conn.execute("SELECT COUNT(*) FROM events WHERE source = 'gmail'").fetchone()[0] == 0, "never created automatically"
    # Accept -> event linked to its email; accepting twice is refused.
    acc = client.post(f"/api/proposals/{p['id']}/accept", headers=h, json={}).json()
    assert acc["created"] == "events" and acc["item"]["source_ref"] == "gmail:m1" and acc["item"]["source"] == "gmail"
    assert client.post(f"/api/proposals/{p['id']}/accept", headers=h, json={}).status_code == 409
    # Same information in a reminder email -> not proposed again.
    fake.add_message("m4", "Xatırlatma: həkim qəbulu", CLINIC)
    client.post("/api/google/sync", headers=h, params={"calendar": False})
    assert [x["id"] for x in client.get("/api/proposals", headers=h).json()] == []


# 7. Gmail event that already exists in Google Calendar
def test_invitation_matching_existing_calendar_event_is_not_duplicated(client, fake, dev):
    _, h = dev
    connect(client, h)
    start = 4102462800000  # 2100-01-01 05:00Z
    fake.put_event("primary@x", gev("inv1", start, summary="Project sync", iCalUID="uid-123@google.com"))
    client.post("/api/google/sync", headers=h, params={"gmail": False})
    ics = "BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nUID:uid-123@google.com\r\nSUMMARY:Project sync\r\nDTSTART:21000101T050000Z\r\nDTEND:21000101T060000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    fake.add_message("inv", "Invitation: Project sync", "You have been invited.", ics=ics)
    # Text-only mail about the same event (no UID): matched by time + title.
    fake.add_message("txt", "Meeting: Project sync", "Reminder: our meeting Project sync is on 2100-01-01 at 09:00.")
    client.post("/api/google/sync", headers=h, params={"calendar": False})
    allp = {p["source_ref"]: p for p in client.get("/api/proposals", headers=h, params={"status": "all"}).json()}
    assert allp["gmail:inv"]["match_kind"] == "duplicate" and allp["gmail:inv"]["status"] == "superseded"
    assert allp["gmail:txt"]["match_kind"] == "duplicate"
    assert client.get("/api/proposals", headers=h).json() == []
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE ical_uid = 'uid-123@google.com' AND deleted = 0").fetchone()[0] == 1


# 8. Cancellation email -> verified possible cancellation
def test_cancellation_email_recognised_and_verified(client, fake, dev):
    _, h = dev
    connect(client, h)
    start = 4102462800000
    fake.put_event("primary@x", gev("can1", start, summary="Physics class", iCalUID="uid-can@google.com"))
    client.post("/api/google/sync", headers=h, params={"gmail": False})
    ics = "BEGIN:VCALENDAR\nMETHOD:CANCEL\nBEGIN:VEVENT\nUID:uid-can@google.com\nSUMMARY:Physics class\nDTSTART:21000101T050000Z\nSTATUS:CANCELLED\nEND:VEVENT\nEND:VCALENDAR\n"
    fake.delete_event("primary@x", "can1")  # Google already cancelled it
    fake.add_message("c1", "Canceled event: Physics class", "This event has been canceled.", ics=ics)
    client.post("/api/google/sync", headers=h, params={"calendar": False})
    p = [x for x in client.get("/api/proposals", headers=h, params={"status": "all"}).json() if x["source_ref"] == "gmail:c1"][0]
    assert p["kind"] == "cancellation" and p["match_kind"] == "cancellation" and p["reasons"]["verified"] is True
    assert client.post(f"/api/proposals/{p['id']}/accept", headers=h, json={}).status_code == 400, "confirmation required"
    r = client.post(f"/api/proposals/{p['id']}/accept", headers=h, json={"confirm": True}).json()
    assert r["action"] == "already_cancelled_in_google"
    # Text-only cancellation of a Cahangir-native event: unverified, user decides.
    ev = client.post("/api/events", headers=h, json={"title": "Ingilis dili dərsi", "start_at": 4102462800000 + D}).json()
    fake.add_message("c2", "Dərs ləğv edildi", "2100-01-02 tarixində ingilis dili dərsi ləğv edildi.", frm="School <s@school.az>")
    client.post("/api/google/sync", headers=h, params={"calendar": False})
    p2 = [x for x in client.get("/api/proposals", headers=h).json() if x["source_ref"] == "gmail:c2"][0]
    assert p2["kind"] == "cancellation" and p2["match_entity_id"] == ev["id"] and p2["reasons"]["verified"] is False
    r2 = client.post(f"/api/proposals/{p2['id']}/accept", headers=h, json={"confirm": True}).json()
    assert r2["item"]["status"] == "cancelled"


# 9. Gmail push lost -> reconciliation
def test_gmail_push_lost_recovered_by_history_reconciliation(client, fake, dev, monkeypatch):
    _, h = dev
    monkeypatch.setattr(config, "GOOGLE_PUBSUB_TOPIC", "projects/p/topics/gmail")
    monkeypatch.setattr(config, "GOOGLE_PUBSUB_SUBSCRIPTION", "projects/p/subscriptions/cahangir")
    connect(client, h)
    client.post("/api/google/sync", headers=h, params={"calendar": False})  # initial scan
    assert gmail_sync.ensure_watch() > now_ms()
    # Notification delivered -> worker triggers a Gmail sync.
    fake.pubsub.append({"emailAddress": "user@example.com", "historyId": 1})
    w = GoogleWorker()
    w.state["maintenance"]["next"] = w.state["calendar"]["next"] = time.time() + 999
    w.state["gmail"]["next"] = time.time() + 999
    w.tick()
    assert fake.pubsub == [] and w.state["gmail"]["last_ok"] > 0, "acknowledged, and the triggered Gmail sync ran in the same tick"
    # Notification lost: history reconciliation still finds the new message.
    fake.add_message("lost", "Görüş təsdiqi", "Müsahibəniz 2099-12-05 saat 15:00-da olacaq. Təsdiq edirik.")
    r = gmail_sync.sync()
    assert r["mode"] == "incremental" and r["messages"] == 1 and r["proposals"] == 1
    # History id expired -> bounded re-scan, still no duplicates.
    fake.min_history = 10 ** 9
    r2 = gmail_sync.sync()
    assert r2["mode"] == "initial" and r2["proposals"] == 0


def test_disconnect_revokes_and_can_delete_imported(client, fake, dev):
    _, h = dev
    connect(client, h)
    fake.put_event("primary@x", gev("x1", now_ms() + D))
    fake.add_message("m1", "Həkim qəbulu", CLINIC)
    client.post("/api/google/sync", headers=h)
    assert client.post("/api/google/disconnect", headers=h, json={}).status_code == 400
    r = client.post("/api/google/disconnect", headers=h, json={"confirm": True, "delete_imported": True}).json()
    assert r["revoked_at_google"] is True and r["deleted"]["events"] >= 1 and r["deleted"]["proposals"] >= 1
    assert fake.revoked
    assert events(client, h)["x1"]["deleted"] == 1
    assert client.get("/api/google/status", headers=h).json()["status"] == "disconnected"
    with get_db() as conn:
        assert conn.execute("SELECT token_blob FROM google_accounts").fetchone()[0] == ""
