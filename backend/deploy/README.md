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
