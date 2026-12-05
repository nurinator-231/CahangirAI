# CLAUDE.md — CahangirAI

Backend (FastAPI + SQLite, `backend/`), old Android app (`app/`, WebView), Windows app (`desktop/`, Tauri),
shared planner (`shared/planner/planner.js`, the single authoritative planning engine).

Read first: `docs/ECOSYSTEM.md` (all four repos, production state, operations, open items), `docs/ARCHITECTURE.md`, `docs/LAUNCHER_INTEGRATION.md` (Cahangir Launcher, contract v1, schema 3),
`docs/PAIRING.md` (owner account, device registry, QR pairing, schema 5).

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

- Owner/portal/pairing (schema v5): no public sign-up (owner via `python -m app.account`); owner errors are
  `{"detail":{"error":...}}` + `X-Cahangir-Error`; device scopes are enforced (`require_scope`), NULL = legacy full access.
  The portal is a separate repo (`cahangir-pairing-portal`); its e2e tests start this backend.

Known gaps: the Windows app ignores reminder ownership; no Google/Gmail/Calendar/audio/STT endpoints exist.

Status (2026-12-04):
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

Status (2026-12-01, new workstation E:\CAHANGIR):
- Branch `fix/no-gemini` (PR open, not merged): Gemini provider removed; 65/65 backend tests pass (venv
  `E:\CAHANGIR\.venvs\cahangirai`, outside the repo). Production still runs the old code: until this is deployed, the
  live router uses Gemini if `GEMINI_API_KEY` is set in `/etc/cahangir/cahangir.env`; removing that line (user, sudo) stops it.
- PR #5 `feature/yearly-dates` still open (not merged). Schema v4 still not deployed (needs backup + rehearsal + user OK).
- Device list on the server has a stale launcher device (`launcher-sm-s931b-12eb02de`, before the 2026-12-01 reinstall);
  revoke only with the user's OK.
