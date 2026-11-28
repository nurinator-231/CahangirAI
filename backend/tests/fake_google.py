"""In-memory fake of the Google endpoints Cahangir uses (OAuth, Calendar v3, Gmail v1,
Pub/Sub), served through httpx.MockTransport. Behaviour that matters for reliability is
modelled: sync tokens and 410, ETags and 412, history ids and 404, token expiry/revocation,
transient 429/5xx."""
import base64
import json
import re
from urllib.parse import parse_qs, unquote, urlparse

import httpx


def b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


class FakeGoogle:
    def __init__(self):
        self.revoked = False
        self.access_valid = set()
        self.n_tok = 0
        self.calendars = {"primary@x": {"id": "primary@x", "summary": "Me", "primary": True, "accessRole": "owner", "timeZone": "Asia/Baku"},
                          "work@x": {"id": "work@x", "summary": "Work", "accessRole": "reader", "timeZone": "Asia/Baku"}}
        self.events = {cid: {} for cid in self.calendars}
        self.seq = 0
        self.min_valid_token = 0
        self.messages = {}
        self.history = []  # (history_id, message_id)
        self.history_id = 1000
        self.min_history = 0
        self.pubsub = []
        self.fail_next = []  # list of status codes to return for the next API calls
        self.calls = []
        self.granted_scope = "openid email https://www.googleapis.com/auth/calendar.readonly https://www.googleapis.com/auth/gmail.readonly"
        self.writes = []
        self.channels = {}

    # ---------------------------------------------------------------- helpers for tests
    def put_event(self, cal, ev):
        self.seq += 1
        ev = dict(ev)
        ev.setdefault("status", "confirmed")
        ev["etag"] = f'"{self.seq}"'
        ev["_seq"] = self.seq
        ev.setdefault("iCalUID", ev["id"] + "@google.com")
        self.events[cal][ev["id"]] = ev
        return ev

    def delete_event(self, cal, eid):
        ev = self.events[cal][eid]
        self.put_event(cal, dict(ev, status="cancelled"))

    def add_message(self, mid, subject, body, frm="Clinic <info@clinic.az>", ics=None, labels=("INBOX",), headers=None, html=False):
        self.history_id += 1
        parts = [{"mimeType": "text/html" if html else "text/plain", "body": {"data": b64(body)}}]
        if ics:
            parts.append({"mimeType": "text/calendar", "filename": "invite.ics", "body": {"attachmentId": "att_" + mid, "size": len(ics)}})
        hdrs = [{"name": "From", "value": frm}, {"name": "Subject", "value": subject}, {"name": "Date", "value": "Sat, 28 Nov 2026 10:00:00 +0400"}]
        for k, v in (headers or {}).items():
            hdrs.append({"name": k, "value": v})
        self.messages[mid] = {"id": mid, "threadId": "th_" + mid, "labelIds": list(labels), "snippet": body[:120], "historyId": str(self.history_id),
                              "internalDate": "1795860000000", "payload": {"mimeType": "multipart/mixed", "headers": hdrs, "parts": parts}, "_ics": ics}
        self.history.append((self.history_id, mid))
        return mid

    # ---------------------------------------------------------------- transport
    def transport(self):
        return httpx.MockTransport(self.handle)

    def _json(self, code, obj, headers=None):
        return httpx.Response(code, json=obj, headers=headers or {})

    def _auth(self, req):
        h = req.headers.get("authorization", "")
        return h.startswith("Bearer ") and h[7:] in self.access_valid

    def handle(self, req: httpx.Request) -> httpx.Response:
        url = urlparse(str(req.url))
        path = unquote(url.path)
        q = {k: v[-1] for k, v in parse_qs(url.query).items()}
        self.calls.append((req.method, url.netloc + path))
        if url.netloc == "oauth2.googleapis.com" and path == "/token":
            form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            if form.get("grant_type") == "authorization_code":
                if form.get("code") != "good_code" or not form.get("code_verifier"):
                    return self._json(400, {"error": "invalid_grant"})
                self.revoked = False
                return self._new_token(refresh=True)
            if form.get("grant_type") == "refresh_token":
                if self.revoked or form.get("refresh_token") != "rt_1":
                    return self._json(400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
                return self._new_token(refresh=False)
        if url.netloc == "oauth2.googleapis.com" and path == "/revoke":
            self.revoked = True
            self.access_valid.clear()
            return self._json(200, {})
        if not self._auth(req):
            return self._json(401, {"error": {"code": 401, "status": "UNAUTHENTICATED", "errors": [{"reason": "authError"}]}})
        if self.fail_next:
            code = self.fail_next.pop(0)
            reason = {429: "rateLimitExceeded", 403: "dailyLimitExceeded"}.get(code, "backendError")
            return self._json(code, {"error": {"code": code, "errors": [{"reason": reason}]}}, {"Retry-After": "0"} if code == 429 else None)
        if url.netloc == "openidconnect.googleapis.com":
            return self._json(200, {"email": "user@example.com"})
        if url.netloc == "www.googleapis.com" and path.startswith("/calendar/v3"):
            return self._calendar(req, path[len("/calendar/v3"):], q)
        if url.netloc == "gmail.googleapis.com":
            return self._gmail(req, path[len("/gmail/v1/users/me"):], q)
        if url.netloc == "pubsub.googleapis.com":
            if path.endswith(":pull"):
                msgs = [{"ackId": f"ack{i}", "message": {"data": b64(json.dumps(m))}} for i, m in enumerate(self.pubsub)]
                return self._json(200, {"receivedMessages": msgs} if msgs else {})
            if path.endswith(":acknowledge"):
                self.pubsub = []
                return self._json(200, {})
        return self._json(404, {"error": {"code": 404, "errors": [{"reason": "notFound"}]}})

    def _new_token(self, refresh):
        self.n_tok += 1
        tok = f"at_{self.n_tok}"
        self.access_valid = {tok}
        body = {"access_token": tok, "expires_in": 3600, "scope": self.granted_scope, "token_type": "Bearer"}
        if refresh:
            body["refresh_token"] = "rt_1"
        return self._json(200, body)

    def expire_access(self):
        self.access_valid.clear()

    def _public(self, ev):
        return {k: v for k, v in ev.items() if not k.startswith("_")}

    def _calendar(self, req, path, q):
        if path == "/users/me/calendarList":
            return self._json(200, {"items": list(self.calendars.values())})
        if path == "/channels/stop":
            return self._json(204, {})
        m = re.match(r"^/calendars/([^/]+)/events/watch$", path) or re.match(r"^/calendars/([^/]+)/events(?:/([^/]+))?$", path)
        if not m:
            return self._json(404, {})
        watch = path.endswith("/events/watch")
        cal, eid = m.group(1), (None if watch else m.group(2))
        evs = self.events.get(cal)
        if evs is None:
            return self._json(404, {"error": {"code": 404, "errors": [{"reason": "notFound"}]}})
        if watch:
            body = json.loads(req.content)
            self.channels[body["id"]] = {"cal": cal, "token": body["token"]}
            return self._json(200, {"id": body["id"], "resourceId": "res_" + cal, "expiration": str(9999999999999)})
        if req.method == "GET" and not eid:
            if "syncToken" in q:
                s = int(q["syncToken"].split("_")[1])
                if s < self.min_valid_token:
                    return self._json(410, {"error": {"code": 410, "errors": [{"reason": "fullSyncRequired"}]}})
                items = [self._public(e) for e in evs.values() if e["_seq"] > s]
            else:
                items = [self._public(e) for e in evs.values() if e["status"] != "cancelled" or e.get("recurringEventId")]
            return self._json(200, {"items": items, "nextSyncToken": f"tok_{self.seq}"})
        ev = evs.get(eid)
        if req.method == "GET":
            return self._json(200, self._public(ev)) if ev else self._json(404, {})
        if req.method == "POST":
            body = json.loads(req.content)
            self.writes.append(("insert", body))
            new = self.put_event(cal, dict(body, id="created_%d" % (self.seq + 1)))
            return self._json(200, self._public(new))
        if req.method == "PATCH":
            if not ev:
                return self._json(404, {})
            if req.headers.get("if-match") and req.headers["if-match"] != ev["etag"]:
                return self._json(412, {"error": {"code": 412, "errors": [{"reason": "conditionNotMet"}]}})
            body = json.loads(req.content)
            self.writes.append(("patch", body))
            new = self.put_event(cal, dict(ev, **body))
            return self._json(200, self._public(new))
        if req.method == "DELETE":
            if not ev:
                return self._json(410, {})
            if req.headers.get("if-match") and req.headers["if-match"] != ev["etag"]:
                return self._json(412, {})
            self.writes.append(("delete", eid))
            self.delete_event(cal, eid)
            return httpx.Response(204)
        return self._json(405, {})

    def _gmail(self, req, path, q):
        if path == "/profile":
            return self._json(200, {"emailAddress": "user@example.com", "historyId": str(self.history_id)})
        if path == "/watch":
            return self._json(200, {"historyId": str(self.history_id), "expiration": str(9999999999999)})
        if path == "/messages" and req.method == "GET":
            return self._json(200, {"messages": [{"id": m} for m in self.messages], "resultSizeEstimate": len(self.messages)})
        m = re.match(r"^/messages/([^/]+)/attachments/([^/]+)$", path)
        if m:
            return self._json(200, {"data": b64(self.messages[m.group(1)]["_ics"])})
        m = re.match(r"^/messages/([^/]+)$", path)
        if m:
            msg = self.messages.get(m.group(1))
            if not msg:
                return self._json(404, {})
            out = {k: v for k, v in msg.items() if not k.startswith("_")}
            if q.get("format") == "metadata":
                out = dict(out, payload={"headers": msg["payload"]["headers"]})
            return self._json(200, out)
        if path == "/history":
            start = int(q["startHistoryId"])
            if start < self.min_history:
                return self._json(404, {"error": {"code": 404, "errors": [{"reason": "notFound"}]}})
            hist = [{"id": str(h), "messagesAdded": [{"message": {"id": mid}}]} for h, mid in self.history if h > start]
            return self._json(200, {"history": hist, "historyId": str(self.history_id)})
        return self._json(404, {})
