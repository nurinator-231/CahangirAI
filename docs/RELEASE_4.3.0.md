# CahangirAI 4.3.0 (schema 6): release notes, deployment and rollback

Branch `claude/elegant-cori-kp5wrs` (2026-12-10). **Not deployed.** Production stays on 4.2.0 / schema 5 until the
owner decides; nothing here was run against the live server.

## What changes

- **Schema 6 (additive, migration with automatic pre-migration backup).** New synced entities `birthdays`,
  `holidays`, `schedules` (timetable versions). New optional columns on tasks (`earliest_start`, `preferred_time`, `source`, `source_ref`, `confirmation`),
  events (`time_behavior`, `participation`, `participants`, `schedule_id`, `room`, `teacher`, `valid_from`,
  `valid_until`, `exceptions`, `external_id`, `external_etag`) and reminders (`target_type`, `target_id`,
  `offsets`, `sound`, `enabled`, `source`). New
  server-only tables: `sources`, `vocabulary`, `learning_events`, `command_sessions`, `planning_settings`,
  `integration_state`. No column is renamed or dropped; no row is rewritten.
- **Deterministic intelligence** (`backend/app/intelligence/`, no AI provider needed): Azerbaijani-first dates,
  times, durations and recurrence; intent classification with per-field confidence states; clarification sessions;
  duplicate and conflict detection; learning from confirmed corrections (auditable in `learning_events`,
  reversible, capped).
- **Availability:** waking windows per weekday; BUSY / ALL_DAY_INFO / OPTIONAL_BUSY / FREE. Birthdays and holidays
  are shown but never take time. The same rules are in `planner.js` (shared fixtures `availability.json`, run by
  both the Python and the Node tests).
- **Endpoints:** `POST /api/assistant/command` (one pipeline for typed text and voice transcripts),
  `/api/planning/availability`, `GET/PUT /api/planning/settings`, `/api/planning/impact`, `/api/vocabulary`,
  `/api/learning`, `/api/sources` (text, file, confirm, reject, timetable diff and confirm),
  `/api/intelligence/status`. All need a device token; `docs/contract/openapi.json` regenerated.
- **Prepared but not connected:** Google Calendar and Gmail mapping (`intelligence/integrations/`, read-only,
  no network code), an encrypted token store (Fernet, key from `CAHANGIR_INTEGRATION_KEY`), a speech engine
  registry (whisper.cpp adapter + word error rate), an AI model registry with a deterministic fallback.
  `/api/capabilities` keeps reporting `gmail`, `google_calendar`, `speech_to_text`, `ai_*` as **false**.
- **Join invites (one-scan pairing):** a connected device's owner makes a single-use invite
  (`POST /api/pairing/invites`, owner session, ~3 min, `CAHANGIR_PAIRING_INVITE_TTL_S`); the connected launcher shows it
  as a QR code with the server address (`cahangir://join?…`, contract `join_payload`); the new launcher scans it and
  joins with its own key (`POST /api/pairing/invites/redeem`, signed, no credential). The owner's sign-in on the
  inviting device is the approval. Single use, only a hash of the secret is stored, wrong secrets close the invite,
  an active device with another key is never replaced, everything is audited. New table `pairing_invites` (part of
  schema 6). Status and cancel: `GET /api/pairing/invites/{id}`, `POST …/{id}/cancel`.
- **planner.js:** `time_behavior`, per-weekday waking windows, schedule validity and exceptions; the yearly
  reminder and birthday parsing that existed only in the launcher's copy is now canonical (7 fixtures added;
  all 40 earlier fixture outputs are unchanged).

## Optional server tools (nothing is installed by this release)

| Tool | Used for | Without it |
|---|---|---|
| `tesseract` (+ `aze`, `eng` data) | timetable photos and image sources | the source is stored and marked "could not be read"; the launcher's on-device timetable OCR still works |
| `pdftotext` (poppler-utils) | PDF sources | same honest failure message |
| whisper.cpp binary + model | server speech-to-text (not used by the launcher, which uses the phone's recognizer) | `speech_to_text` stays false |
| `CAHANGIR_INTEGRATION_KEY` in `/etc/cahangir/cahangir.env` | encrypting future Google tokens | integrations stay "not configured" |

## Compatibility

| | Server 4.2.0 (production now) | Server 4.3.0 |
|---|---|---|
| Launcher from this branch | works; commands fall back to the phone's planner (preview, saved on the phone after confirmation); Sources say the server needs an upgrade; birthday/holiday rows stay pending (never lost) until the upgrade | everything |
| Launcher now on the S25 | unchanged | unchanged (new arrays are optional; old device tokens keep working) |
| Windows Copilot | unchanged | unchanged (endpoints it uses are untouched) |

## Evidence

- `cd backend && python -m pytest -q`: 167 passed (incl. impact analysis, the encrypted token store and join invites).
- `TZ=Asia/Baku node --test shared/planner/*.test.js`: 52 passed.
- `deploy/rehearsal/migration_rehearsal_4_3.py`: **15/15** on throw-away data. Old = `main` (4.2.0), new = this
  branch. Data is created through the 4.2.0 API (pairing + sync), then 4.3.0 starts on the same files. Checks:
  backup before migrating, the old token still works, tasks and reminders (with ownership) are unchanged, a
  schema-6 birthday syncs, the command pipeline and availability answer, `integrity_check` = ok.
- Not exercised here: real Tesseract OCR on a photo (`tesseract` is not installed in the build container; the
  table parser is tested on recorded word boxes).

## Deployment (owner runs it; sudo needed)

Same audited pattern as 4.2.0 (`backend/deploy/README.md`), scripts in `backend/deploy/4.3.0/`:

1. Merge the branch, note the commit id, build the package tarball `cahangir-backend-4.3.0-<commit>.tar` plus
   `SHA256SUMS` exactly as for 4.2.0, and replace `COMMIT` in `deploy.sh` (the script refuses to run until then).
2. Optional first: rehearse on a copy of a fresh production snapshot (`rehearsal/rehearse_prod_copy.py`, adjust
   versions) and run `migration_rehearsal_4_3.py` with `REHEARSAL_OLD`/`REHEARSAL_NEW` set.
3. On the server as `user`: `bash ~/cahangir-deploy-4.3.0/deploy.sh`. It checks that production is 4.2.0/schema 5,
   verifies the effective database path, backs up (SQLite backup API, integrity check, row counts, old code,
   env copy, manifest), swaps the code, starts 4.3.0, waits for `"version":"4.3.0","schema_version":6` and compares
   every original row and column. Any failure rolls back automatically.
4. Check from the phone: Cahangir → Devices shows Connected; the Workspace "Today" says "Counted by your server".

## Rollback

`bash ~/cahangir-deploy-4.3.0/rollback.sh <TS>` restores the 4.2.0 code and the database as backed up at `<TS>`.
The current database is kept as `cahangir.db.before-rollback-<now>`. Anything written after `<TS>` (including
schema-6 rows such as birthdays) would have to be merged by hand from that kept file. A 4.2.0 server ignores the
schema-6 arrays, so launchers keep those rows pending instead of losing them.
