# Cahangir — notes for development sessions

Personal planning assistant: Debian home server (FastAPI + SQLite), Windows app (Tauri 2:
Rust + React/TS), Android app (Kotlin + WebView). One shared planning/intelligence engine
in JavaScript runs on both apps, offline. No paid or cloud AI is required for anything
essential; the optional free-tier AI router only helps parse text.

Read first: `docs/ARCHITECTURE.md` (system), `docs/INTELLIGENCE.md` (algorithms and
their rules), `docs/GOOGLE.md` (Gmail/Calendar), `docs/TESTING.md` (what is verified).

## Layout
```
backend/app/            FastAPI: entities.py (synced schema, single source), database.py (migrations),
                        sync_engine.py (revision sync), routers/, google/ (OAuth, calendar_sync,
                        gmail_sync, email_extract, matching, worker), ingest/stt.py, ai/
shared/planner/         planner.js (NLU + scheduler), intelligence.js (analysis, estimation,
                        learning, priority, availability, conflicts, replan/undo, ingestion,
                        request understanding, operation builders) + node tests
desktop/src/            React UI (PlannerView, AssistantView, services/intelligence.ts)
desktop/src-tauri/src/  Rust: db/storage.rs (entity spec mirror), sync.rs, reminders.rs, lib.rs commands
app/src/main/           Android: java/... (EntitySpec.kt mirror, bridge, sync, alarms),
                        assets/www (WebView UI: planner_ui.js, assistant_ui.js; copies of shared/*)
scripts/                sync-shared.sh, integration-test.sh, ui-e2e.js
```

## Rules that keep the system consistent
* **One schema.** A synced column/entity is declared in `backend/app/entities.py` and mirrored
  in `desktop/src-tauri/src/db/storage.rs` and `app/.../data/local/EntitySpec.kt` in the SAME
  order (an Android unit test fails on drift). Add a server migration (`database.py`, bump
  `CURRENT_SCHEMA_VERSION`) and bump `SCHEMA_VERSION` (Rust) / `DATABASE_VERSION` (Kotlin);
  client upgrades are generic (create missing tables, add missing columns). Migrations are
  additive only and preceded by a backup.
* **Old clients.** A push that omits a field keeps the server value (sync_engine). Never
  rely on a client sending columns it may not know.
* **One engine.** Planning, analysis and every user action's data changes are built in
  `shared/planner/*.js` (operation builders return `{upsert, remove}`); UIs only apply
  them. After editing shared files run `scripts/sync-shared.sh` (a test fails otherwise).
* **Never invent facts.** Unstated deadlines/durations/times stay null and become
  questions or proposals; learned durations never overwrite a stated estimate; unknown
  travel time is not guessed; Gmail-derived items are never created without confirmation.
* **Explanations come from the algorithm** (block `reason`, priority `explanation`,
  conflict `why`) — do not write free-text rationales elsewhere.
* **External writes need confirmation.** Google Calendar writes are opt-in (scope +
  `confirm: true`); mail is never modified/sent. The WebViews can reach only allow-listed
  server paths (`/api/google/`, `/api/proposals`, `/api/ingest/`).
* Do not touch the live Debian server, its database or configuration during development.

## Commands
```bash
cd backend && python -m pytest -q tests                 # backend (80 tests)
TZ=Asia/Baku node --test shared/planner/*.test.js       # shared engine
TZ=America/New_York node --test shared/planner/*.test.js # + DST test
cd desktop && npx tsc --noEmit && npm run build && (cd src-tauri && cargo test --lib)
ANDROID_HOME=<sdk> ./gradlew :app:testDebugUnitTest :app:assembleDebug
scripts/integration-test.sh                             # Rust + Kotlin sync vs live backend
node scripts/ui-e2e.js                                  # both UIs headless vs live backend
```
Linux builds of the Tauri app need `libgtk-3-dev libwebkit2gtk-4.1-dev libsoup-3.0-dev
libayatana-appindicator3-dev librsvg2-dev`. Android needs SDK platform `android-37.0`.

## Known gaps (keep this list honest)
* Real-device behaviour (Android alarms under Doze/reboot, Windows toasts/autostart) is
  verified only by the manual checklist in docs/TESTING.md.
* Real Google APIs were not exercised in CI (a faithful fake is); real local Whisper
  transcription was not run (model download blocked in the build sandbox).
* Calendar push needs a public HTTPS relay; default is incremental polling (3 min).
