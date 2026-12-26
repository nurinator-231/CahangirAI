# Production deployment scripts

Audited scripts used for the 4.1.0 → 4.2.0 production deployment on 2026-12-04 (executed by the owner; sudo is
needed for `systemctl`). Kept as executed for the record and as the template for the next deployment.

- `4.2.0/deploy.sh`: run as `user` on the server from `~/cahangir-deploy-4.2.0/` next to the package tarball and its
  `SHA256SUMS`. Fail-closed pre-checks (version, health, Tailscale address, ownership, effective database path from the
  unit, drop-ins, EnvironmentFile and the running process), venv dependencies, stop, verified backup to
  `predeploy-<TS>/` (SQLite backup API, integrity + row counts, old code, requirements, env copy, admin token file,
  `MANIFEST.sha256`), code swap, start, wait for the new version/schema, row-by-row data check, automatic rollback.
- `4.2.0/rollback.sh <TS>`: restores the old code and the backed-up database (manifest-checked); keeps the current
  database as `cahangir.db.before-rollback-<now>`; safe to re-run after an interruption.
- `rehearsal/`: the local rehearsal used before the real run (paths are the developer PC's; adjust before reuse).
  `run_sim.sh <scenario>` runs the exact scripts with stubbed `sudo`/`systemctl` against the real old/new code and a
  **copy** of a production snapshot (17 scenarios: success, manual rollback, fail-closed path checks, start/migration
  failure, error after stop, failed code copy, tampered backup, interrupted and failed rollback).
  `rehearse_prod_copy.py <snapshot.db>` checks the migration on a copy (every row of every table unchanged).
  `migration_token_rehearsal.py` creates data with the real old version through its API (device pairing + sync), starts
  the new version on the same files and checks that the old device token, tasks, reminders and ownership survive (12 checks).

`4.3.0/` (prepared 2026-12-10, NOT executed): the same scripts for 4.2.0 → 4.3.0 (schema 5 → 6). `deploy.sh` refuses to
run until `COMMIT` is replaced by the released commit id. `rehearsal/migration_rehearsal_4_3.py` (paths from
`REHEARSAL_OLD`/`REHEARSAL_NEW`) passed 15/15 on throw-away data. See `docs/RELEASE_4.3.0.md`.

Never commit production databases, snapshots, `cahangir.env` or the admin token. For the next version copy `4.2.0/` to a
new folder and update the version strings, package name and expected schema.

`4.4.0/` (prepared 2026-12-13): production → 4.4.0. Production turned out to run 4.3.1 (= `claude/elegant-cori-kp5wrs`
59e7286 with the version renamed by the owner, schema 6, deployed on top of 4.3.0 a97f5e0), so the scripts expect 4.3.1 /
schema 6 and migrate 6 → 7 (tables and columns added only; v7 also creates `pairing_invites`, which a database that
reached schema 6 on a97f5e0 never got). The owner's older copies (`app-4.2.0-live`, `app-4.3.0-live`) are not touched. The server builds the
package itself from the public GitHub source archive: `prepare.sh` checks the code against the reviewed content checksum,
then writes `~/cahangir-deploy-4.4.0/` (package, `SHA256SUMS`, `deploy.sh`, `rollback.sh`). `deploy.sh` runs every
read-only check first and then asks for `YES` before it changes anything (venv, stop, backup, swap, migration).
`rehearsal/migration_rehearsal_4_4.py` passed 18/18 (old phone token, tasks, reminders, Flight mesh key and address).
The scripts were rehearsed on Linux with stubbed sudo/systemctl against the real 4.3.0 → "4.3.1" history and 4.4.0: success,
answer other than YES (nothing changed), manual rollback, and 4.4.0 failing to start (automatic rollback).

`4.5.0/` (prepared 2026-12-14, NOT executed): production 4.4.0 → 4.5.0 (admin mode + device removal, schema 7 → 8:
adds `account_sessions.admin_until` and the `admin_codes` table only; no new packages). Same flow as `4.4.0/`:
`prepare.sh` (content checksum of the reviewed code) → `deploy.sh` (read-only checks, then `YES`) → `rollback.sh <TS>`.
`rehearsal/migration_rehearsal_4_5.py` passed 21/21 (data made by the real 4.4.0 code: owner account, two devices,
sync; then 4.5.0 on the same files: old tokens and data kept, admin code from the CLI, admin mode, removal, own-device refusal).
After the deploy, an admin code is made on the server with `python -m app.admin_code create` (same environment as
`python -m app.pairing create`).

`4.5.1/` (prepared 2026-12-20): production 4.5.0 → 4.5.1, code only (schema stays 8, no new packages): the smart
planner (what an item is and when it can happen), holidays known by name, weekly events checked for clashes. Same flow
as `4.5.0/`: `prepare.sh` → `deploy.sh` (read-only checks, then `YES`) → `rollback.sh <TS>`. Backend 253 tests and the
planner's 87 tests passed.

Schema 9, notes on calendar items (branch `claude/calendar-notes`, 2026-12-26, **not deployed, no deploy scripts yet**):
adds the synced `calendar_notes` table, its CRUD at `/api/calendar/notes` and `GET /api/calendar/notes/export` (every note
in one text file). Additive, no new packages. Before a release: run the whole test suite, regenerate
`docs/contract/openapi.json` (`CAHANGIR_UPDATE_OPENAPI=1`, `test_openapi_snapshot_matches` fails until then), rehearse 8 → 9
on a copy and make `prepare/deploy/rollback` scripts with a new version. Only the three tests in
`tests/test_calendar_notes.py` that need no web packages ran on the machine that wrote it (export, normalize, 8 → 9).
