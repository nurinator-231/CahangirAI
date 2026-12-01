# CLAUDE.md — CahangirAI

Backend (FastAPI + SQLite, `backend/`), old Android app (`app/`, WebView), Windows app (`desktop/`, Tauri),
shared planner (`shared/planner/planner.js`, the single authoritative planning engine).

Read first: `docs/ARCHITECTURE.md`, `docs/LAUNCHER_INTEGRATION.md` (Cahangir Launcher, contract v1, schema 3).

Rules:
- Never deploy to or change the live Debian server; never put secrets in the repo (keys live in `/etc/cahangir/cahangir.env`).
- Schema changes are additive, numbered in `database.py` (`_apply_migration_vN`), with a migration test.
- The admin token is never a device token. AI router: explicit opt-in, configured order, no paid fallback.
- AI providers: free tiers only; OpenRouter only ':free' models; **Gemini is not allowed** (removed 2026-12-01,
  `FORBIDDEN_PROVIDERS`, a leftover `gemini` in the env is ignored). Core features must work without any AI provider.
- API changes: regenerate `docs/contract/openapi.json` deliberately (`CAHANGIR_UPDATE_OPENAPI=1 pytest tests/test_contract.py`);
  launcher-facing changes also update `docs/contract/launcher-contract.json` in BOTH repositories.
- After editing `planner.js`: `scripts/sync-shared.sh ../cahangir-launcher` (regenerates fixtures, copies to both apps).
- Entity columns are mirrored in `backend/app/entities.py`, `app/.../EntitySpec.kt` (drift test) and `desktop/src-tauri/src/db/storage.rs`.

Tests: `cd backend && python -m pytest -q tests`; `TZ=Asia/Baku node --test shared/planner/*.test.js`;
`./gradlew :app:testDebugUnitTest` (Gradle daemon needs JDK 25); live: `scripts/integration-test.sh`.

Known gaps: the Windows app ignores reminder ownership; no Google/Gmail/Calendar/audio/STT endpoints exist.

Status (2026-11-29):
- **One Android app:** Cahangir Launcher (`com.cahangir.launcher`, repo `cahangir-launcher`). The old Android app in `app/`
  (`com.cahangir.assistant`) is DEPRECATED and uninstalled from the S25: do not build, update or test it. Its source stays
  until a separate cleanup removes it (entity drift test still references `EntitySpec.kt`).
- Production (Debian, `100.114.91.32:8000`) runs backend 4.1.0, **schema 3**. Schema v4 (task intelligence columns,
  `_apply_migration_v4`, additive) is merged but **not deployed**: deploy only with the user's OK, after a fresh backup and a
  migration rehearsal on a copy of the production DB (the restart needs the user's sudo).
- Planner (`shared/planner/planner.js`): task intelligence + adaptive replanning (plan/replan/evaluate/capacityReport);
  40 cross-engine fixtures; the launcher runs it on Rhino.

Status (2026-12-01, new workstation E:\CAHANGIR):
- Branch `fix/no-gemini` (PR open, not merged): Gemini provider removed; 65/65 backend tests pass (venv
  `E:\CAHANGIR\.venvs\cahangirai`, outside the repo). Production still runs the old code: until this is deployed, the
  live router uses Gemini if `GEMINI_API_KEY` is set in `/etc/cahangir/cahangir.env`; removing that line (user, sudo) stops it.
- PR #5 `feature/yearly-dates` still open (not merged). Schema v4 still not deployed (needs backup + rehearsal + user OK).
- Device list on the server has a stale launcher device (`launcher-sm-s931b-12eb02de`, before the 2026-12-01 reinstall);
  revoke only with the user's OK.
