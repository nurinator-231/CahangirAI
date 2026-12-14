# Cahangir ecosystem: architecture, state and operations (2026-12-04)

The single entry point for a developer joining the project. Details live in each repository; this page says what
exists, where it runs, how the parts trust each other and how to build, test, deploy and recover them.
No secrets belong in any repository: keys and tokens live only in `/etc/cahangir/cahangir.env` (server),
Windows DPAPI (Copilot) and the phone's app storage (launcher).

## 1. Parts and responsibilities

| Repository | Role | Runs on | Production state |
|---|---|---|---|
| `CahangirAI` | Central backend (FastAPI + SQLite): memory, planner data, sync, AI routing (free providers only), owner account, device registry, QR pairing | Debian `homedebian`, `100.114.91.32:8000`, Tailscale only | **4.2.0 / schema 5** (`43e93c5`, merged as `e5e5f5a`), deployed 2026-12-04 |
| `cahangir-launcher` | Android home-screen app (`com.cahangir.launcher`): launcher, planner, reminders/alarms, sync client, QR approval of new devices | Galaxy S25 (`RFGL80ANT0K`) | Integration build `cca8559` (QR + gestures/timetable); `main` = `56acdfa` (see §8) |
| `cahangir-copilot` | Windows desktop app: flight simulation, ESP32 scanner monitor, read-only local API, QR registration with CahangirAI | `WIN-V5GPRKM56EG` (`100.100.44.111`) | 0.3.0 (`main` `e00cf51`; exe built from identical code `0811acb`) |
| `cahangir-pairing-portal` | Owner web portal (React/Vite): sign-in, TOTP, device registry, approve/reject pairing requests | Not deployed | Default branch `ccr-9cbf2cc8-u43000` (`f89b231`, CI green); no `main` branch |

Rules that hold everywhere: the Debian backend is the only persistent store (the phone and Copilot cache); no second
backend or database; repositories stay separate; ESP32 code only lives in `cahangir-copilot` (reference firmware).

## 2. Network topology

```
 Galaxy S25 (launcher) ──Tailscale──┐
                                    ├──▶ homedebian 100.114.91.32:8000 (CahangirAI, bound to the Tailscale IP only)
 Windows PC (Copilot)  ──Tailscale──┘
 Windows PC (Copilot) ◀── Wi-Fi ── ESP32-S3 "Radar-ESP32" soft-AP 192.168.4.1 (GET /d, read-only)   [not yet in use]
 Galaxy S25 ──(paired phone token)──▶ Copilot local API :8765 (127.0.0.1 by default; LAN only when enabled)
```

- Tailscale is required for every client ↔ backend path; the backend is plain HTTP inside the tailnet and has no
  public entry point (see `PAIRING.md` §5 for the HTTPS plan, an owner decision).
- Android runs one VPN at a time: another VPN app (e.g. a firewall VPN) disconnects Tailscale and the phone stops syncing.
- The PC has one Wi-Fi adapter; joining the ESP32's soft-AP drops internet/Tailscale (topologies in
  `cahangir-copilot/docs/NETWORK_AND_HARDWARE_PLAN.md`). ESP32 work is paused.

## 3. Trust, authentication and permissions

| Credential | Holder | Stored | Used for |
|---|---|---|---|
| Admin token | server operator | `/opt/cahangir-backend/data/admin_token.txt` (or env) | legacy device registration and 6-digit pairing codes only; never a device token |
| Device token (`Authorization: Bearer`) | each device | hashed on the server (`devices.token_hash`); phone app storage; Copilot DPAPI | all API calls; scopes enforced per request (`require_scope`); `NULL` scopes = legacy full access |
| Device key (Ed25519) | QR-paired devices (Copilot) | private key in DPAPI; public key + fingerprint on the server | signed claims, key-bound token re-issue |
| Owner password (+ optional TOTP) | the owner (`homedebian`) | scrypt hash in `accounts` | owner sign-in: portal (HttpOnly `__Host-` cookie + CSRF) or on a paired device (`X-Owner-Session`, minutes, memory only) |

QR pairing (`PAIRING.md`): the new device creates a request (public key, requested scopes) → shows a QR with only
`v`, `r` (request id), `s` (secret, hashed server-side), `f` (key fingerprint) → the owner scans it on an already-paired
device, signs in, sees identity/fingerprint/scopes and approves or rejects → the new device claims its token once with
a signature (request TTL 120 s, claim TTL 300 s, single use, failed-attempt counter) → `security_events` records every
step. Revocation stops the token and key at once.

Current registry (2026-12-04): 7 devices: the S25 launcher `launcher-sm-s931b-1940f54a` (legacy, full scopes), Copilot
`copilot-e676a9e6f9d3` (QR, `devices.read`), four older legacy registrations and one revoked one. The old S25 install
`launcher-sm-s931b-12eb02de` is still active (revoke when convenient).

## 4. Backend (Debian)

- Code: `/opt/cahangir-backend/app` (copied files, not a git checkout), venv `/opt/cahangir-backend/venv`, data
  `/opt/cahangir-backend/data/cahangir.db` (WAL), backups `/opt/cahangir-backend/backups` (daily, 14 kept),
  config `/etc/cahangir/cahangir.env` (root, 0600), unit `cahangir-backend.service` (runs as `user`, drop-in binds
  `CAHANGIR_HOST=100.114.91.32`).
- Owner account: created on the server only: `cd /opt/cahangir-backend && venv/bin/python -m app.account create-owner`
  (also `status`, `reset-password`, `disable-mfa`). No public sign-up.
- Deploying (never by hand, the user runs it because it needs sudo): `backend/deploy/` holds the audited 4.2.0
  scripts. Pattern: stage a tarball of the exact commit in `~user/cahangir-deploy-<ver>/`; `deploy.sh` checks the
  version, the *effective* database path (unit, drop-ins, EnvironmentFile and the running process), ownership and the
  Tailscale address before touching anything; stops the service, takes an integrity-checked SQLite backup + old code +
  env copy + manifest; swaps code; starts; waits for the new version/schema; verifies every original row; on any failure
  rolls back automatically. Rehearse first on a copy of the production database (`backend/deploy/rehearsal/`).
- Rollback of 4.2.0: `bash ~/cahangir-deploy-4.2.0/rollback.sh 20261204_164738` (restores 4.1.0 code and the database as
  of the deploy; keeps the current database aside; data written since then must be merged by hand).
- Backups now on the server: `~/cahangir-deploy-4.2.0/predeploy-20261204_164738/`,
  `/opt/cahangir-backend/backups/pre_migration_v3_to_v5_20261204_164807.db`, `app.prev-4.1.0`, `app.prev-4.0.0`.

## 5. Windows Copilot

- Install: GitHub Actions artifact or release draft (`windows-desktop.yml`), or build: `pip install -r requirements-desktop.txt`
  then `pyinstaller --noconfirm --clean packaging/CahangirCopilot.spec`. Details: `cahangir-copilot/docs/DESKTOP.md`.
- Data location: `%APPDATA%\CahangirCopilot`, or any folder via `CAHANGIR_COPILOT_HOME` (on the user's PC:
  `E:\CAHANGIR\copilot-home`, started by `Start-Copilot.cmd` next to the exe). `settings.json` (no secrets),
  `devices.json` (paired phones), `cahangir-identity.bin` (DPAPI: Ed25519 key + device token).
- Backend: Settings › CahangirAI URL = `http://100.114.91.32:8000` (needs Tailscale on the PC). Register: Settings ›
  "Register with CahangirAI" → scan the QR with the launcher (Devices › Add a device) → approve.
- Local API: `127.0.0.1:8765`, read-only; `/api/v1/local/*` needs loopback + local Host + the per-process desktop session.

## 6. Android launcher

- Build: `./gradlew assembleDebug testDebugUnitTest` (JDK 25 for the Gradle daemon). CI does the same on `main`, `claude/**`
  and PRs.
- Signing: debug key with certificate SHA-256 `e4bfb6f3…e514` (the key on the user's PC). Another key cannot update the
  installed app (it would need an uninstall, which deletes local data). No release key exists yet.
- Safe update (never uninstall, never clear data): verify the installed certificate, back up app data
  (`adb exec-out run-as com.cahangir.launcher tar -cf - databases files shared_prefs`), confirm nothing is waiting to sync,
  `adb install -r`, then verify layout, reminders, sync and that `dumpsys alarm` still shows exact alarms. Full procedure:
  launcher `CLAUDE.md`.
- Pairing with the backend: existing devices keep working (legacy token, full scopes); new devices use QR.

## 7. Pairing portal

- Local use without exposing anything: Node 24, `npm ci`, `.env.local` with `DEV_API_PROXY=http://100.114.91.32:8000`,
  `npm run dev` → `http://localhost:5173` (same-origin proxy, `__Host-` cookie works on localhost). Not set up on the
  user's PC yet (Node not installed). It is the only place to enable TOTP.
- Public deployment (Vercel + an HTTPS entry point to the backend) is an open owner decision; nothing is exposed today.

## 8. Build and test commands, last results

| Repo | Command | Result (2026-12-04) |
|---|---|---|
| CahangirAI | `cd backend && python -m pytest -q` | 106 passed (at `43e93c5` and on `main`) |
| CahangirAI | `TZ=Asia/Baku node --test shared/planner/*.test.js` | not run on the user's PC (no Node) |
| launcher | `./gradlew assembleDebug testDebugUnitTest` | CI green on `main` `56acdfa` |
| Copilot | `python -m pytest -q` | 89 passed, 1 skipped (live) with PR #3; `main` alone has two Windows timing flakes fixed by #3 |
| portal | `npm run lint && npm run typecheck && npm test && npm run build` | CI green at `f89b231` |
| cross-repo | `launcher-contract.json` | byte-identical in backend, launcher and portal |

## 9. Known limitations and open items (priority order)

1. Launcher `main` lacks the gestures/timetable/yearly-reminder work (#6, #7) that is installed on the S25 through the
   integration branch; bringing `main` to the installed build is an owner decision.
2. TOTP is off; needs the portal (local Node 24) to enable.
3. Portal: no `main` branch, not deployed; public HTTPS entry point undecided.
4. Copilot PR #3 (Windows API body-drain fix) awaits approval.
5. Old S25 registration `launcher-sm-s931b-12eb02de` still active.
6. Unmerged, not part of the finished state: CahangirAI #5 (planner yearly dates), #6 (Gemini removal); launcher
   `feature/apps-panel-design` (unverified redesign), `claude/cahangir-flight-desktop-qeae2y` (Flight Mode client, not
   device-tested); Copilot `docs/network-hardware-plan` (ESP32 plan, paused).
7. Rejection, expiry and revocation of QR pairings are covered by automated tests but not yet exercised on the devices.
8. The user's PC runs on a failing external disk (E:); keep verified copies of builds and backups.
9. ESP32 integration: paused (see the Copilot plan); the firmware's Wi-Fi is not authenticated.
10. CahangirAI 4.3.0 / schema 6 and the launcher Workspace (branch `claude/elegant-cori-kp5wrs` in both repos) are
   built and tested but not deployed or device-tested; deploying is the owner's decision (`docs/RELEASE_4.3.0.md`).
