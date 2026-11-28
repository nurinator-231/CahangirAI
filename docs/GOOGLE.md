# Google Calendar and Gmail

The Debian server keeps an up-to-date, permission-controlled copy of your Google Calendar
and turns relevant Gmail messages into **proposals** you confirm. Everything goes into the
same `events` / `tasks` / `proposals` tables that the apps already sync, so the planner sees
Google commitments like any other.

## What it does and does not do

| Does | Never does |
|---|---|
| Reads selected calendars (incremental sync, recurring events + exceptions, all-day, time zones, declines) | Send, reply to, label or delete email |
| Reads new INBOX mail (metadata first; full message only if it looks like a commitment) | Accept/decline invitations (RSVP) |
| Extracts appointments, deadlines, changes, cancellations (ICS attachments first, then text) | Create events from email without your confirmation |
| Recognises mail about events already in your calendar (iCalUID, time + title) | Write to Google Calendar unless you enabled it **and** confirm each write |
| Tells the planner when a calendar change hits planned sessions | Expose the Debian server to the internet |

## Architecture

```
Google APIs ◄── outbound HTTPS only ── Debian (Tailscale-only)
                                         google/worker.py (1 thread, 15 s tick)
  Calendar: events.list(syncToken) every 3 min   ─┐  calendar_sync.apply_google_event
            optional push channel → relay → POST /api/google/calendar/notify (token-checked) → sync now
  Gmail:    history.list(startHistoryId) every 5 min ─┤  gmail_sync.process_message
            optional users.watch → Pub/Sub topic → server PULLS subscription every 30 s → sync now
                                                  └→ server_write(events|proposals|sources) → device sync
```

* **Why polling by default:** Calendar push channels need a public HTTPS endpoint with a
  valid certificate; the server is intentionally Tailscale-only. Incremental sync with a
  sync token is cheap (one small request when nothing changed). Typical delay: ≤ 3 min.
  Gmail push works without a public endpoint thanks to a Pub/Sub *pull* subscription;
  without Pub/Sub the delay is ≤ 5 min. `GET /api/google/status` reports the real mode —
  Cahangir never claims real-time.
* **Relay (optional):** to receive Calendar pushes, run any minimal HTTPS relay that
  forwards `POST /api/google/calendar/notify` with the `X-Goog-*` headers (for example a
  Tailscale Funnel limited to that path, or a tiny serverless function) and set
  `CAHANGIR_GOOGLE_WEBHOOK_URL`. The relay needs no credentials: the server only accepts
  notifications whose channel id + secret token it issued, and a notification merely
  triggers an incremental sync.

## Reliability

* Sync tokens and Gmail history ids are persisted. HTTP 410 (calendar token invalid) →
  full re-sync; HTTP 404 (history expired) → bounded re-scan of the last 7 days. Rows are
  keyed by (calendar, Google id) and processed message ids are stored, so recovery never
  duplicates.
* Retries with exponential backoff and `Retry-After` for 429/5xx/rate-limit 403;
  `quotaExceeded` waits 1 h; each service backs off independently (capped at 1 h).
* Watches/channels are renewed a day before expiry; periodic sync runs regardless, so a
  lost notification is recovered within one interval.
* OAuth: access token refreshed before expiry and on any 401. `invalid_grant` → account
  `revoked`, all sync stops, the apps show "reconnect".
* Audit log (`GET /api/google/log`) without tokens or message bodies.

## Conflict policy

* Google is the source of truth for events that live in Google. If a device edits the
  Cahangir copy and Google changes too, Google's version is applied and the device's
  version is kept in `sync_conflicts` (reason `google_newer`).
* Writing back (opt-in) uses the event ETag (`If-Match`). If Google changed meanwhile
  (412), nothing is overwritten: Google's version is imported and the local edit is kept in
  `sync_conflicts` (`google_newer_etag`).
* Cancelled in Google → Cahangir copy tombstoned, its reminders tombstoned (they cannot
  come back), and a notice is created if it was within a week.
* Moved in Google → same row updated, its reminder moved, and a `calendar_change`
  proposal lists the affected work sessions; the device re-plans exactly those
  (`replan`), after your confirmation.

## Email interpretation

1. ICS attachments (METHOD REQUEST/CANCEL, UID, TZID) — confidence 0.95.
2. Text: a date is only considered in a sentence that also has a commitment, deadline,
   change or cancellation cue (Azerbaijani + English). A date without a time → *possible*
   commitment. Quoted replies and signatures are ignored. Bulk mail (List-Unsubscribe,
   promotions) is penalised; day-first numeric dates that are ambiguous, and relative dates
   ("sabah"), are flagged.
3. Matching: same iCalUID → existing event (duplicate / update / cancellation); same
   message → duplicate; otherwise time 0.5 + title 0.35 + location 0.15 (title alone never
   makes a duplicate). Cancellations of Google events are verified against Google.
4. Trusted senders (your list) raise confidence by 0.1 but still require confirmation;
   ignored senders and the categories you exclude are skipped.

## Setup (one-time, ~15 min)

1. Google Cloud Console → new project → enable **Google Calendar API** and **Gmail API**
   (and **Cloud Pub/Sub API** if you want Gmail push).
2. OAuth consent screen: *External*, add yourself as test user; scopes
   `gmail.readonly`, `calendar.readonly` (and `calendar.events` only if you want writing).
3. Credentials → OAuth client ID → **Desktop app**. Put the id/secret into
   `/etc/cahangir/cahangir.env` (see CONFIGURATION.md) and restart the service.
4. Optional Gmail push: create topic `gmail-cahangir`, grant
   `gmail-api-push@system.gserviceaccount.com` the *Pub/Sub Publisher* role on it, create a
   **pull** subscription, set `CAHANGIR_GOOGLE_PUBSUB_TOPIC` and
   `CAHANGIR_GOOGLE_PUBSUB_SUBSCRIPTION` (adds the `pubsub` scope).
5. In either app: *Assistant → Google → Connect*. Approve in the browser; the browser then
   lands on `http://127.0.0.1:8765/oauth2callback?...` which does not load — copy that full
   URL into Cahangir and press *Finish*. Select calendars; toggle Gmail analysis.

Disconnect (*Assistant → Google → Disconnect*) revokes the token at Google, deletes it
locally and can delete all imported events/proposals/excerpts.

## Privacy and storage

Stored: Google event fields needed for planning; for mail only the message id, its
classification and short excerpts of the sentences containing a commitment (≤ 2 KB per
message). Tokens: Fernet-encrypted with `data/secret.key` (mode 600, not in backups). If you
restore a backup on another machine without that key file, simply reconnect Google.

## API

`GET /api/google/status` · `POST /api/google/connect/start|finish` · `POST /api/google/disconnect`
· `GET /api/google/calendars` · `PUT /api/google/calendars/{id}` · `PUT /api/google/settings`
· `POST /api/google/sync` · `GET /api/google/log` · `POST /api/google/events/{id}/push|delete`
(confirm) · `DELETE /api/google/imported?confirm=true` · `GET /api/proposals` ·
`POST /api/proposals/{id}/accept|reject`.

## Verification status

Tested against a faithful in-memory fake of the Google endpoints (`backend/tests/fake_google.py`)
covering the 16 acceptance scenarios (see TESTING.md). It has **not** yet been run against a
real Google account in this release; do the 10-minute check in TESTING.md after setup.
