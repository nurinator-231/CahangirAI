"""Google Calendar + Gmail sync with fake Google endpoints (no network, no real credentials)."""
import base64
import json
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet

from app.database import get_db, init_db
from app.intelligence.integrations import google_oauth, google_sync, token_store

SCOPE = " ".join(google_oauth.SCOPES)
NOW = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)


@pytest.fixture()
def env():
    return {"CAHANGIR_GOOGLE_CLIENT_ID": "cid.apps.googleusercontent.com", "CAHANGIR_GOOGLE_CLIENT_SECRET": "sec",
            "CAHANGIR_INTEGRATION_KEY": Fernet.generate_key().decode()}


@pytest.fixture()
def conn():
    init_db()
    with get_db() as c:
        c.execute("DELETE FROM integration_state;")
        c.execute("DELETE FROM events WHERE external_id LIKE 'gcal:%';")
        c.execute("DELETE FROM sources WHERE kind='gmail';")
        yield c


def _token(expires_in=3600):
    return {"access_token": "at1", "refresh_token": "rt1", "expires_at": int(time.time()) + expires_in, "scope": SCOPE}


def test_auth_url_asks_read_only_offline_with_pkce():
    v, ch = google_oauth.pkce()
    assert len(v) >= 43 and ch and "=" not in ch
    q = parse_qs(urlparse(google_oauth.auth_url("cid", "http://127.0.0.1:8765/", "st", ch)).query)
    assert q["access_type"] == ["offline"] and q["code_challenge_method"] == ["S256"] and q["state"] == ["st"]
    scopes = q["scope"][0].split()
    assert set(scopes) == {"https://www.googleapis.com/auth/calendar.readonly", "https://www.googleapis.com/auth/gmail.readonly"}


def test_exchange_requires_refresh_token_and_all_scopes(env):
    ok = lambda url, data: (200, {"access_token": "a", "refresh_token": "r", "expires_in": 3599, "scope": SCOPE})
    tok = google_oauth.exchange("code", "ver", "http://127.0.0.1:8765/", env, ok)
    assert tok["refresh_token"] == "r" and tok["expires_at"] > time.time()
    with pytest.raises(google_oauth.GoogleError):
        google_oauth.exchange("c", "v", "r", env, lambda u, d: (200, {"access_token": "a", "scope": SCOPE}))
    with pytest.raises(google_oauth.GoogleError):
        google_oauth.exchange("c", "v", "r", env, lambda u, d: (200, {"access_token": "a", "refresh_token": "r",
                                                                       "scope": google_oauth.SCOPES[0]}))
    with pytest.raises(google_oauth.NotConfigured):
        google_oauth.exchange("c", "v", "r", {}, ok)


def test_tokens_are_encrypted_refreshed_and_revoked(conn, env):
    google_oauth.save(conn, _token(), env)
    raw = conn.execute("SELECT token_cipher FROM integration_state WHERE provider='gmail';").fetchone()[0]
    assert "rt1" not in raw and "at1" not in raw
    assert google_oauth.access_token(conn, env, post=lambda u, d: pytest.fail("no refresh needed")) == "at1"

    google_oauth.save(conn, _token(expires_in=10), env)
    calls = []
    def post(url, data):
        calls.append(data)
        return 200, {"access_token": "at2", "expires_in": 3600}
    assert google_oauth.access_token(conn, env, post) == "at2"
    assert calls[0]["grant_type"] == "refresh_token" and calls[0]["refresh_token"] == "rt1"
    assert token_store.load(conn, "google_calendar", env)["refresh_token"] == "rt1"  # kept when Google omits it

    google_oauth.save(conn, _token(expires_in=10), env)
    with pytest.raises(google_oauth.NotConnected):
        google_oauth.access_token(conn, env, lambda u, d: (400, {"error": "invalid_grant"}))
    st = {r["provider"]: r for r in token_store.status(conn)}
    assert st["gmail"]["status"] == "disconnected" and st["gmail"]["last_error"]


def _cal_item(i, etag="e1", status="confirmed", **kw):
    item = {"id": i, "etag": etag, "status": status, "summary": f"Dərs {i}",
            "start": {"dateTime": "2026-12-16T09:00:00+04:00"}, "end": {"dateTime": "2026-12-16T10:30:00+04:00"}}
    item.update(kw)
    return item


class FakeGoogle:
    def __init__(self):
        self.cal = []
        self.mails = {}
        self.queries = []

    def get(self, url, params, token):
        assert token == "at1"
        if url == google_sync.CAL_URL:
            return {"items": self.cal}
        if url == google_sync.GMAIL_LIST_URL:
            self.queries.append(params["q"])
            return {"messages": [{"id": k} for k in self.mails]}
        mid = url.rsplit("/", 1)[-1]
        return self.mails[mid]


def _mail(mid, subject, body):
    data = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    return {"id": mid, "internalDate": str(int(NOW.timestamp() * 1000)),
            "payload": {"mimeType": "text/plain", "headers": [{"name": "Subject", "value": subject},
                                                              {"name": "From", "value": "Müəllim <t@uni.example>"}],
                        "body": {"data": data}}}


def test_calendar_mirror_create_update_delete(conn, env):
    google_oauth.save(conn, _token(), env)
    g = FakeGoogle()
    g.cal = [_cal_item("a"), _cal_item("b", start={"date": "2026-12-20"}, end={"date": "2026-12-21"}, summary="Bayram")]
    out = google_sync.sync_all(conn, env, get=g.get, now=NOW)
    assert out["google_calendar"]["created"] == 2
    rows = {r["external_id"]: dict(r) for r in conn.execute("SELECT * FROM events WHERE external_id LIKE 'gcal:%' AND deleted=0;")}
    assert rows["gcal:a"]["source"] == "google_calendar" and rows["gcal:a"]["time_behavior"] == "BUSY"
    assert rows["gcal:b"]["all_day"] == 1 and rows["gcal:b"]["time_behavior"] == "ALL_DAY_INFO"

    assert google_sync.sync_all(conn, env, get=g.get, now=NOW)["google_calendar"]["unchanged"] == 2
    g.cal = [_cal_item("a", etag="e2", summary="Dərs a (otaq 305)"), _cal_item("b", status="cancelled")]
    out = google_sync.sync_all(conn, env, get=g.get, now=NOW)["google_calendar"]
    assert out["updated"] == 1 and out["deleted"] == 1
    a = conn.execute("SELECT title, deleted FROM events WHERE external_id='gcal:a';").fetchone()
    b = conn.execute("SELECT deleted FROM events WHERE external_id='gcal:b';").fetchone()
    assert a["title"] == "Dərs a (otaq 305)" and a["deleted"] == 0 and b["deleted"] == 1


def test_gmail_makes_review_items_only(conn, env):
    google_oauth.save(conn, _token(), env)
    g = FakeGoogle()
    g.mails = {"m1": _mail("m1", "Fizika imtahanı", "Fizika imtahanı 20 dekabr saat 10:00-da olacaq."),
               "m2": _mail("m2", "Salam", "Necəsən? Linkə bax: https://evil.example")}
    out = google_sync.sync_all(conn, env, get=g.get, now=NOW)["gmail"]
    assert out["read"] == 2 and out["candidates"] == 1
    src = conn.execute("SELECT * FROM sources WHERE kind='gmail';").fetchall()
    assert len(src) == 1 and src[0]["status"] == "needs_review" and src[0]["external_id"] == "gmail:m1"
    item = json.loads(src[0]["extracted_json"])["items"][0]
    assert item["entity"] == "events" and item["row"]["source"] == "gmail" and item["preview"]["time"] == "10:00"
    assert conn.execute("SELECT COUNT(*) FROM events WHERE source='gmail';").fetchone()[0] == 0  # nothing imported

    out = google_sync.sync_all(conn, env, get=g.get, now=NOW)["gmail"]
    assert out["read"] == 1 and out["skipped"] == 1  # m1 already in Sources, m2 re-read (no candidates)
    assert g.queries[0].endswith("newer_than:14d") and "after:" in g.queries[1]


def test_one_provider_failing_does_not_stop_the_other(conn, env):
    google_oauth.save(conn, _token(), env)
    g = FakeGoogle()
    g.cal = [_cal_item("c")]

    def get(url, params, token):
        if url.startswith(google_sync.GMAIL_LIST_URL):
            raise google_sync.ApiError(403, "Gmail API has not been used in project")
        return g.get(url, params, token)
    out = google_sync.sync_all(conn, env, get=get, now=NOW)
    assert out["google_calendar"]["created"] == 1 and "error" in out["gmail"]
    st = {r["provider"]: r for r in token_store.status(conn)}
    assert st["gmail"]["last_error"] and st["google_calendar"]["last_error"] is None and st["google_calendar"]["last_sync_at"]


def test_not_connected(conn, env):
    with pytest.raises(google_oauth.NotConnected):
        google_sync.sync_all(conn, env, get=FakeGoogle().get, now=NOW)
