# QR pairing milestone: closure report (2026-12-04)

Owner account, device registry and QR pairing between CahangirAI (Debian), Cahangir Copilot (Windows) and the Cahangir
Launcher (Galaxy S25), verified on the real devices and the production server.

## What is done and verified

| Item | Evidence |
|---|---|
| Production runs **4.2.0 / schema 5** | Deployed 2026-12-04 16:48 by the user (audited `deploy.sh`). `/api/health` = 4.2.0/5, service active, 0 restarts, listening only on `100.114.91.32:8000`. |
| Production data preserved | Every row of all 15 schema-3 tables present; the 6 existing devices' credentials (`token_hash`, `prev_token_hash`, `is_revoked`) byte-identical to the pre-deploy backup; `PRAGMA integrity_check` ok. |
| Owner account | `owner` / `homedebian`, created on the server with `python -m app.account create-owner` (password via getpass, never logged). TOTP not yet enabled. |
| Real QR pairing | Copilot 0.3.0 on `WIN-V5GPRKM56EG` showed the QR; the S25 launcher scanned it, the owner signed in on the phone (device-bound owner session) and approved. Request `pr_c099ac2d5f926ed6`: created 16:59:48, decided 17:00:26 via `launcher-sm-s931b-1940f54a`, consumed once 17:00:28, `failed_attempts` 0. |
| New device | `copilot-e676a9e6f9d3` (`windows-copilot`, Ed25519 key, fingerprint `C39A 97EB 31F0 7321…`), scope exactly `devices.read`, own token (hash distinct from every other device). |
| Independent authentication | Copilot re-verifies with its own credential (`registered`, `last_verified_at` updated); the S25 keeps syncing with its pre-existing token on 4.2.0. |
| Credential storage | Copilot: Windows DPAPI blob (`cahangir-identity.bin`, no plaintext key/token). Launcher: unchanged device token storage; the owner session is memory-only. |
| Audit trail | `security_events`: account_created → pairing_requested → login (device session) → pairing_approved → device_paired. |

Not yet exercised on the real devices (covered by automated tests only): rejection, expiry, revocation from the
launcher/portal, TOTP sign-in. The portal is not deployed (no public HTTPS entry point; see `PAIRING.md` §5).

## Merged

| Repo | PR | Merge commit | Notes |
|---|---|---|---|
| CahangirAI | #7 owner account, device registry, QR pairing | `e5e5f5a` | `backend/app` + `requirements.txt` identical to production (`43e93c5`). |
| cahangir-launcher | #8 approve devices by QR | `56acdfa` | CI green. The S25 runs the integration build (QR + the still-open #6/#7 gesture/timetable work), APK `cca8559`. |
| cahangir-copilot | #1 QR registration → desktop branch | `ea0b39b` | |
| cahangir-copilot | #2 desktop cockpit, local API, QR registration → main | `e00cf51` | Code identical to the exe used in the real pairing (`0811acb`). CI green (Windows build, self-test, window launch; Linux). |

Not merged (not part of this milestone): CahangirAI #5 (yearly dates), #6 (Gemini removal); launcher #6/#7 (gestures,
timetable). The portal repo has no `main`; its default branch is the work branch (CI green at `f89b231`).

## Tests

- Backend at `43e93c5`: `cd backend && python -m pytest -q` → 106 passed, 0 failed, 0 skipped.
- Migration rehearsal on a copy of the production database: 21/21 (every row of every table unchanged, legacy devices keep
  full access, integrity ok).
- Deployment/rollback rehearsal (exact scripts, fresh production copy each time): 17/17 scenarios behaved as intended
  (fail-closed path checks, start/migration failure → automatic rollback, interrupted/failed rollback recoverable, tampered
  backup refused).
- Copilot exe end-to-end against a disposable local 4.2.0: 19/19. Copilot pytest: 89 passed, 1 skipped (live).

## Backups and rollback

- `/home/user/cahangir-deploy-4.2.0/predeploy-20261204_164738/`: schema-3 database (integrity-checked), 4.1.0 code,
  requirements, root-only copy of `/etc/cahangir/cahangir.env`, admin token file, `MANIFEST.sha256`.
- `/opt/cahangir-backend/backups/pre_migration_v3_to_v5_20261204_164807.db` (written by the backend before migrating).
- `/opt/cahangir-backend/app.prev-4.1.0` (previous code).
- Rollback (restores 4.1.0 code + the database as of the deploy; keeps the current database aside):
  `bash ~/cahangir-deploy-4.2.0/rollback.sh 20261204_164738`. Data written after the deploy would need to be merged by hand.

## Remaining limitations

- TOTP is off; enabling it needs the portal (the launcher can sign in with a code but cannot set one up).
- The portal needs Node ≥ 24 locally (dev proxy to the Tailscale backend) or a public HTTPS entry point (owner decision).
- Old registration `launcher-sm-s931b-12eb02de` (previous S25 install) is still active; revoke it when convenient.
- The repository has no CI; backend tests run locally.
