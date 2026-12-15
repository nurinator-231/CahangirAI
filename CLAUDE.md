# CLAUDE.md — CahangirAI

Backend (FastAPI + SQLite, `backend/`), old Android app (`app/`, WebView), Windows app (`desktop/`, Tauri),
shared planner (`shared/planner/planner.js`, the single authoritative planning engine).

Read first: `docs/ECOSYSTEM.md` (all four repos, production state, operations, open items), `docs/ARCHITECTURE.md`, `docs/LAUNCHER_INTEGRATION.md` (Cahangir Launcher, contract v1, schema 3),
`docs/PAIRING.md` (owner account, device registry, QR pairing, schema 5).

Rules:
- Never deploy to or change the live Debian server; never put secrets in the repo (keys live in `/etc/cahangir/cahangir.env`).
- Schema changes are additive, numbered in `database.py` (`_apply_migration_vN`), with a migration test.
- The admin token is never a device token. AI router: explicit opt-in, configured order, no paid fallback.
- API changes: regenerate `docs/contract/openapi.json` deliberately (`CAHANGIR_UPDATE_OPENAPI=1 pytest tests/test_contract.py`);
  launcher-facing changes also update `docs/contract/launcher-contract.json` in BOTH repositories.
- After editing `planner.js`: `scripts/sync-shared.sh ../cahangir-launcher` (regenerates fixtures, copies to both apps).
- Entity columns are mirrored in `backend/app/entities.py`, `app/.../EntitySpec.kt` (drift test) and `desktop/src-tauri/src/db/storage.rs`.

Tests: `cd backend && python -m pytest -q tests`; `TZ=Asia/Baku node --test shared/planner/*.test.js`;
`./gradlew :app:testDebugUnitTest` (Gradle daemon needs JDK 25); live: `scripts/integration-test.sh`.

- Owner/portal/pairing (schema v5): no public sign-up (owner via `python -m app.account`); owner errors are
  `{"detail":{"error":...}}` + `X-Cahangir-Error`; device scopes are enforced (`require_scope`), NULL = legacy full access.
  The portal is a separate repo (`cahangir-pairing-portal`); its e2e tests start this backend.

- Admin mode (4.5.0 / schema 8, branch `feature/admin-device-removal`, NOT deployed, NOT merged; docs/PAIRING.md §3b):
  revoking or removing a device needs an owner session in admin mode (password + server admin code from
  `python -m app.admin_code create`, or TOTP/recovery code when 2FA is on); a device never removes itself there.

Known gaps: the Windows app ignores reminder ownership; server speech-to-text is prepared (engine registry) but has no
network code. Google Calendar/Gmail (branch `feature/google-integration`, NOT deployed, NOT merged; `docs/GOOGLE.md`):
read-only, the owner's own Desktop OAuth client, `python -m app.google_connect connect` over an SSH tunnel, tokens
encrypted with `CAHANGIR_INTEGRATION_KEY`, calendar mirrored by `gcal:<id>`, Gmail only as Sources review items.

Intelligence (4.3.0 / schema 6, branch `claude/elegant-cori-kp5wrs`, NOT deployed; `docs/RELEASE_4.3.0.md`,
audit `docs/MASTER_DIRECTIVE_AUDIT.md`):
- `backend/app/intelligence/` is deterministic Python (no AI provider): parsing, intents with confidence states,
  clarification sessions (`command_sessions`), dedup/conflicts, reversible learning (`vocabulary`, `learning_events`),
  availability (time_behavior BUSY / ALL_DAY_INFO / OPTIONAL_BUSY / FREE, per-weekday waking windows) and impact analysis.
  `planner.js` stays the only scheduler; availability rules exist in both and are pinned by `fixtures/availability.json`.
- `POST /api/assistant/command` is the single pipeline for typed text and voice transcripts. Deletes, duplicates and
  conflicts always ask first. Replans are returned as `client_action` (the launcher previews them with planner.js).
- Sources: uploads are sniffed by magic bytes, ≤ 10 MB, stored by SHA-256 name under `DATA_DIR/sources`; nothing from a
  document is executed or saved without the user's confirmation. OCR needs `tesseract` on the server (optional).

Smart schedule (4.4.0 / schema 7, branch `feature/smart-schedule` on top of 4.3.0, NOT deployed, NOT merged;
`docs/SMART_SCHEDULE.md`):
- `backend/app/intelligence/smart/` is rule-only Python (no model, no network): per-subject learning from done plan
  blocks, weekly `goals` (new synced entity, `tasks.goal_id`), free time split by length, natural questions (when / free at
  / now / next / running late / starts in / goals / learned), day changes as `events.exceptions` on weekly work
  (`source = work`) and lesson series, temporary reminders that compact into `smart_archive`, taught phrases
  (`smart_phrases`). `reasoner.py` is the opt-in seam for a future local model (no paid fallback).
- `subjectKey`, `learnedRatioFor` and `suggestFreeTime` exist in planner.js and Python, pinned by `fixtures/smart.json`.
- The command pipeline asks the smart rules first, so `/api/assistant/command` and `/api/smart/ask` answer the same.

Status (2026-12-04; 4.3.0 prepared 2026-12-10, see above):
- **One Android app:** Cahangir Launcher (`com.cahangir.launcher`, repo `cahangir-launcher`). The old Android app in `app/`
  (`com.cahangir.assistant`) is DEPRECATED and uninstalled from the S25: do not build, update or test it. Its source stays
  until a separate cleanup removes it (entity drift test still references `EntitySpec.kt`).
- **Production (Debian `homedebian`, `100.114.91.32:8000`, Tailscale only) runs 4.2.0 / schema 5** since 2026-12-04 16:48
  (#7 merged as `e5e5f5a`; `/opt/cahangir-backend/app` = `43e93c5`, not a git checkout). Owner account exists (created on the
  server; TOTP not yet enabled). Real QR pairing verified (Copilot on Windows approved from the S25). Details, backups and
  rollback: `docs/QR_PAIRING_MILESTONE.md`. Public HTTPS entry point is NOT configured (docs/PAIRING.md §5); the portal is not
  deployed.
- Deploying: never by hand. The audited script pattern (fail-closed effective-DB-path check, verified backup in
  `~user/cahangir-deploy-*`, automatic rollback) is documented in the milestone doc; the user runs it (sudo).
- Planner (`shared/planner/planner.js`): task intelligence + adaptive replanning (plan/replan/evaluate/capacityReport);
  40 cross-engine fixtures; the launcher runs it on Rhino.
