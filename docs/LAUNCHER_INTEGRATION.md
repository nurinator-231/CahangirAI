# Cahangir Launcher integration (backend 4.1.0, schema v3, contract v1)

This document describes how CahangirAI (this repository) and Cahangir Launcher
(`nurinator-231/cahangir-launcher`) work together. The machine-readable contract is
[`docs/contract/launcher-contract.json`](contract/launcher-contract.json); a byte-identical copy lives in the
launcher repository and tests on both sides check it. The full API snapshot is
[`docs/contract/openapi.json`](contract/openapi.json).

## 1. Responsibilities

| CahangirAI (Debian server) | Cahangir Launcher (Android) |
|---|---|
| Canonical data, revision-based sync, conflict log | Native launcher UI, Cahangir menu pages |
| Device pairing, token rotation, revocation | Pairing UI, credential in an Android Keystore-encrypted file |
| Free-tier AI router (`/api/ai/*`) | Chat panel (sends only what the user types, only on Send) |
| Backups, schema migrations | Local SQLite cache + durable outbox, JobScheduler sync |
| Reminder ownership cleanup on revoke | AlarmManager reminders for reminders this phone owns |

No second Android assistant app was created and nothing is a WebView. Business rules live once:
the sync rules on the server (`sync_engine.py`), the planner in `shared/planner/planner.js`.

**Not implemented because the backend does not have them** (the launcher shows them as unavailable via
`GET /api/capabilities`): Google OAuth, Gmail, Google Calendar, audio upload, speech-to-text, inbox,
insights, import. `shared/planner/intelligence.js`, mentioned in the integration brief, does not exist
in this repository.

## 2. Planner execution model (decision and evidence)

**Decision:** deterministic planning runs on the device with the **unmodified** `planner.js` on
**Rhino 1.9.2** (pure Java, interpreted mode), lazily and only on user action (the "Understand" button).
The server does **not** execute JavaScript: the clients already run the planner, the Atom D525 server
would gain a Node.js runtime and memory cost for no benefit, and AI parsing stays on `/api/ai/parse`.
Reminder recurrence inside the alarm receiver uses a small Kotlin port, checked against the planner's own
fixtures (starting a JS engine in a `BroadcastReceiver` would be too slow).

**One authoritative source, equivalent fixtures.** `shared/planner/fixtures/` holds 33 engine-independent
cases (EN/AZ parsing, recurrence, three time zones, DST changes in Berlin and New York, scheduling with
priorities, capacity splitting, locked blocks, conflicts, reminders, agenda). `generate.js` produces
`expected.json` with Node (the reference engine) and pins the SHA-256 of `planner.js`, `harness.js` and
`cases.json`. The launcher runs every case through its own `PlannerEngine` and compares byte for byte.

Findings that the fixtures caught (both fixed):
- Rhino 1.8.1 rejects the planner's regex lookbehind; 1.7.15 lacks the needed API. Only 1.9.x works.
- A Rhino `Context` keeps the time zone it saw first → wrong local times after a zone change. The launcher
  sets the zone on every call.
- `toLocaleUpperCase('az')` ignores the locale on Rhino (`i` → `I` instead of `İ`). `planner.js` now spells
  Azerbaijani capitalisation out; Node output is unchanged (all 27 planner tests and all fixtures pass).

The fixtures do not cover task dependencies, undo, import confidence or deduplication: the planner has
no such features.

**Measurements** (this container, x86-64 JDK 21; there was no Android device or emulator, so phone numbers
are not measured):

| Measure | Result |
|---|---|
| Rhino, JVM bytecode interpreter only (`-Xint`, pessimistic stand-in for a cold phone) | load+compile 482 ms, first parse 147 ms, later parses ~33 ms, transient heap 5–10 MB |
| Rhino, JIT warm | load 11–60 ms, parse 2–7 ms |
| Release APK (R8) before → after the whole integration | 3.11 MB → 4.49 MB (+1.38 MB, Rhino + new code) |
| Idle cost | none: the engine is created on first use and released after 60 s without use |
| QuickJS | not measured: its source download is blocked in this environment; it would add native libraries per ABI |
| androidx.javascriptengine (V8 via WebView) | not measured: needs a device; it is the main alternative if Rhino is too slow on low-end phones |

## 3. Security changes (backend)

- **Admin token ≠ device token.** `verify_device_token` no longer accepts the admin token.
  Admin calls use `X-Admin-Token` only.
- **Single-use pairing codes** (`POST /api/auth/pairing-codes`, admin; or `python -m app.pairing create`
  on the server): 8 characters, hashed at rest, valid 10 minutes, consumed atomically, throttled.
- **Token rotation** (`POST /api/auth/rotate-token`): the previous token stays valid for 10 minutes or
  until the new token is first used, so a lost response can be retried.
- **Self-unpair** (`POST /api/auth/unpair`) and admin revoke: token stops immediately, P2P mesh key rotates,
  the device is removed from every reminder's `notify_devices` (an emptied list becomes `null`).
- **Private health.** `GET /api/health` returns only status/version/schema to the public; CPU, RAM, data counts
  and revision need a device token or the admin token.
- **Per-device AI limit** (20/min, `429` + `Retry-After`) on top of the router's free-tier budgets. The router
  itself is unchanged: explicit provider opt-in, configured order, no paid fallback.
- **Idempotency-Key** on REST mutations (stored 24 h per device, executed once inside one `BEGIN IMMEDIATE`
  transaction; same key + different request → `409`). Sync pushes need none (identical content = no-op).
- **Offset pagination** on list endpoints with a stable `ORDER BY …, id`.
- **Unexpected errors** return `{"detail":{"error":"internal_error"}}`; the stack trace is only in the server log.
- **Sync push keeps fields the client did not send** (protects new columns from older clients).

Dependency check: PyPI's advisory data lists no known vulnerabilities for fastapi 0.165.0, starlette 1.10.0,
pydantic 2.14.4, httpx 0.29.0, uvicorn 0.55.0, psutil 7.2.2. Rhino 1.9.2 could not be checked (OSV is not
reachable from this environment).

## 4. Schema v3 (additive) and rollback

New: `reminders.notify_devices`, `devices.prev_token_hash`, `devices.prev_valid_until`, tables
`pairing_codes` and `idempotency_keys`. No column or row is removed or rewritten. A backup
`pre_migration_v2_to_v3_*.db` is written automatically before the migration (tested).

**Rollback:** backend 4.0.0 ignores the extra columns and tables, so rolling the code back is enough. Note
that with 4.0.0 the admin token is accepted as a device token again and ownership cleanup stops. To also
remove the columns, stop the service and run `python -m app.backup restore pre_migration_v2_to_v3_<stamp>.db`
(changes made after the upgrade are then lost; the restore first saves the current database).

## 5. Sync and offline behaviour (launcher)

- Every edit is written to the local SQLite cache first, as a pending row (the durable outbox) with a local
  version number. Deletions are tombstones until acknowledged.
- `POST /api/sync`: up to 500 pending rows per request with `base_rev`; acknowledgements are applied first,
  then rejected rows (parked until edited, never retried in a loop), then the delta, then the cursor, all in
  one SQLite transaction. An acknowledgement for an older version never clears a newer edit; a server-won
  conflict replaces exactly the version that lost. `has_more` is followed page by page.
- Process death at any point leaves rows pending; the re-push is a server no-op (tested by simulating a crash
  while applying a response, and against the real backend).
- Triggers: a debounced JobScheduler job after each edit, a jittered exponential retry (30 s · 2ⁿ, cap 6 h, or
  `Retry-After`), a 6-hour network-constrained periodic job while paired, and a check when the launcher returns
  to the foreground (sync only if older than 15 min). No polling, no service, no wake lock.
- `401`/`403` stop sync, forget the credential, cancel this phone's alarms and notifications, and keep local data.

## 6. Reminder ownership (duplicate prevention)

- `notify_devices` lists the devices that notify. The launcher notifies **only** for reminders that list its
  own id; it never notifies for unassigned (`null`) reminders, so installing it never doubles an alert.
- New reminders created in the launcher are owned by the phone, but only after the notification permission is
  granted (asked at that moment). If it is denied, the reminder is saved unassigned and the user is told.
  Each reminder has a "Notify on this phone" switch.
- **Old CahangirAI Android app (`app/`):** before this change it fired every reminder, so a reminder owned by
  the launcher would have alerted twice on a phone with both apps. It now notifies only for unassigned
  reminders or ones listing its own id, never sends a `null` `notify_devices` (so it can't erase ownership), and
  its database v3 upgrade triggers one full re-pull so it learns current ownership. Older builds of that app
  still fire everything: update it.
- **Windows app: not changed.** It still notifies for every reminder while it runs. Ownership in the Rust
  reminder engine is a remaining task (it needs a `notify_devices` column in `db/storage.rs`).
- Reboot, app update, clock and time-zone changes re-arm the single alarm; recurrence keeps local wall-clock
  time (DST-safe). Exact alarms are used only if the user granted "Alarms & reminders"; otherwise the alarm is
  inexact-while-idle and the Status page says reminders may be a few minutes late.

## 7. Chat and privacy

Chat calls `/api/ai/chat` with at most the last 8 turns. The conversation is kept in memory only (at most 30
messages), cleared on Clear or unpair, never written to disk and never uploaded except as part of a request
the user sends. Errors are specific: not paired, offline, no free provider available (`503 ai_unavailable`),
rate limited. Server-side conversation history does not exist and was not added (no retention model agreed).

## 8. Production deployment requirements (not done here)

Nothing was deployed and the live Debian server was not touched.

1. Back up: `python -m app.backup create`.
2. Update the code and restart: `git pull && cd backend && sudo bash setup_debian.sh`
   (the migration to schema 3 runs with its own backup).
3. Keep the API reachable only on Tailscale (`CAHANGIR_HOST=<tailscale ip>`). Prefer HTTPS with
   `tailscale serve` and a `*.ts.net` certificate; the launcher accepts plain HTTP only on Tailscale
   addresses, loopback, or a home network after explicit consent.
4. Create a pairing code on the server: `python -m app.pairing create`, then pair the launcher in
   Cahangir → Devices.
5. Update the CahangirAI Android app on phones that also run the launcher (ownership, §6).
6. Check: `curl http://<server>:8000/api/health` shows `"schema_version":3` and no statistics.

## 9. Tests

| Suite | Command | Result (2026-11-28) |
|---|---|---|
| Backend | `cd backend && python -m pytest -q tests` | 64 passed |
| Planner + fixtures | `TZ=Asia/Baku node --test shared/planner/*.test.js` | 28 passed (27 planner + fixture freshness) |
| Old Android app | `./gradlew :app:testDebugUnitTest` | 10 passed, live test skipped unless a server is given |
| Launcher | `./gradlew testDebugUnitTest assembleDebug assembleRelease` (in cahangir-launcher) | 138 passed, 1 live test skipped; builds succeed |
| Live cross-repo | `SKIP_DESKTOP=1 LAUNCHER_DIR=../cahangir-launcher scripts/integration-test.sh` | passed: old app and launcher live tests against a real backend 4.1.0 (desktop Rust part not run: Tauri needs Windows/GTK libraries) |

API drift: `tests/test_contract.py` compares the full OpenAPI document with the snapshot and runs the
launcher's call sequence against the contract; regenerate deliberately with
`CAHANGIR_UPDATE_OPENAPI=1 python -m pytest tests/test_contract.py`. The snapshot depends on the FastAPI
version; regenerate it after upgrading FastAPI.

## 10. Schema 6 (4.3.0, prepared 2026-12-10)

Additive. The launcher syncs `birthdays`, `holidays` and `schedules` like tasks; a schema-5 server ignores those
arrays, so the rows stay pending on the phone until the upgrade. The launcher's command input calls
`/api/assistant/command`; on 404, offline or unpaired it falls back to `planner.js` on the phone (preview, then
saved on the phone after confirmation, labelled as such). Sources and server availability show an honest
"needs the server" state on 4.2.0. Contract: `docs/contract/launcher-contract.json` (`sync_semantics.schema_6`).
Details, deployment and rollback: `docs/RELEASE_4.3.0.md`.
