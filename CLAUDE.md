# CLAUDE.md — CahangirAI

Backend (FastAPI + SQLite, `backend/`), old Android app (`app/`, WebView), Windows app (`desktop/`, Tauri),
shared planner (`shared/planner/planner.js`, the single authoritative planning engine).

Read first: `docs/ARCHITECTURE.md`, `docs/LAUNCHER_INTEGRATION.md` (Cahangir Launcher, contract v1, schema 3).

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

Known gaps: the Windows app ignores reminder ownership; no Google/Gmail/Calendar/audio/STT endpoints exist.
