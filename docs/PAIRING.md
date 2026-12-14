# Device registry, owner account and QR pairing (backend 4.2.0, schema 5)

CahangirAI is the single source of truth for which devices belong to the owner's Cahangir system. Three clients use
the same rules, enforced here:

| Client | Role |
|---|---|
| **Cahangir Pairing Portal** (`nurinator-231/cahangir-pairing-portal`, browser) | Owner sign-in, scan/approve/reject, device registry, sessions, 2FA, recovery codes, security log |
| **Cahangir Launcher** (Android) | Owner approves a device from the phone (Devices › Add a device) |
| **Cahangir Copilot** (Windows) | A new device: shows a QR code, receives its credential after approval |

No client can declare a device authorized. Scanning a QR code authorizes nothing.

## 1. Owner account

* One owner (`accounts`, id `owner`). **No public sign-up.** Created on the server by someone with shell access:
  `python -m app.account create-owner` (asks for the password twice; ≥ 12 characters).
* Passwords: scrypt (N=2^15, r=8, p=1, random 16-byte salt), parameters stored per hash. Unknown usernames are
  verified against a dummy hash, so timing and messages do not reveal whether a username exists.
* Two-factor: TOTP (RFC 6238, SHA-1, 30 s, 6 digits; ±1 step). A used step is remembered: a code cannot be replayed.
  Enrolment needs the password; activation needs a valid code. Ten single-use **recovery codes** (hashed) are
  shown once. Disabling 2FA or regenerating codes needs the password **and** a current code.
* Recovery without the phone: a recovery code replaces the TOTP code at sign-in. Without any code (administrator
  recovery, needs server shell): `python -m app.account reset-password` (signs out every session) and
  `python -m app.account disable-mfa`. There is no e-mail recovery (no mail system exists; it would be an account
  takeover path). **Passkeys/WebAuthn are not implemented**; the portal says so and shows no control for them.
* Throttling (in memory, one worker): 10 failed sign-ins per address per 10 min, 8 per username per 15 min, 6 failed
  re-authentications per 15 min, plus the existing per-address device-token throttle. `429` + `Retry-After`.

## 2. Sessions

| | Browser (portal) | Native client (launcher) |
|---|---|---|
| Created by | `POST /api/account/login` | `POST /api/account/device-login` + the device's bearer token |
| Carried in | `__Host-cg_session` cookie: HttpOnly, Secure, SameSite=Strict, Path=/ | `X-Owner-Session` header, together with the same device's `Authorization: Bearer` |
| Lifetime | idle 30 min, absolute 12 h (`CAHANGIR_SESSION_IDLE_MINUTES`, `_MAX_HOURS`) | 10 min (`CAHANGIR_DEVICE_OWNER_SESSION_MINUTES`), memory only on the client |
| CSRF | every POST/PATCH needs `X-CSRF-Token` (per session, returned by login/`/session`, kept in JS memory) and an allowed `Origin` when the browser sends one | not applicable (no cookie) |
| Ends on | logout, revoke in the portal, password change (other sessions), `disable-mfa` CLI | the same, and revoking that device |

Only SHA-256 hashes of session tokens are stored. A new session id is issued on every sign-in (no fixation).
The admin token is not an owner session and does not open the owner API.

## 3. QR pairing lifecycle

```
New device (Copilot)                CahangirAI                            Owner (portal or launcher)
 key pair (private key stays) ──▶ POST /api/pairing/requests
                                   pending, expires in 120 s,
                                   stores sha256(secret) only
 shows QR  ◀── qr_payload ──────── cahangir://pair?v=1&r=<id>&s=<secret>&f=<fp16>
                                                                     ◀── scans the QR
                                   POST /api/pairing/inspect  ◀────── owner session + id + secret (+ f)
                                   device details from the server ──▶ owner reviews
                                   POST /api/pairing/approve|reject ◀ explicit decision
 signed claims every 2 s ───────▶ POST /api/pairing/requests/{id}/claim
 (strictly increasing timestamps)   approved → consumed atomically,
 device token, exactly once ◀────── token hash stored, device installed
```

| Property | How |
|---|---|
| No credential in the QR | Only the request id, a 128-bit one-time secret and a fingerprint prefix. Tokens never appear in QR codes or URLs. |
| Short-lived | `CAHANGIR_PAIRING_TTL_S` (default 120 s). After approval the device has `CAHANGIR_PAIRING_CLAIM_TTL_S` (300 s) to collect its credential. Expired requests fail safely (`410`, claim → `expired`). |
| Single use | Approve and reject are one conditional `UPDATE … WHERE status='pending' AND expires_at > now AND secret_hash = ?`; exactly one concurrent decision wins (`409 already_decided` for the rest). The claim that releases the token is another conditional update (`approved → consumed`). |
| Bound to the device key | The request stores the device's public key (Ed25519 or ECDSA P-256, canonical SPKI); every claim must be signed by it. The QR's `f` lets the approver detect a swapped key (`409 fingerprint_mismatch`). |
| Replay | Claims carry a timestamp that must be newer than any accepted before for that request (and within ±5 min), so a captured claim is useless. TOTP steps are single-use. Key-token nonces are single-use (60 s). |
| Guessing | Unknown id and wrong secret return the same `404 invalid_challenge`; 5 wrong secrets close the request; wrong secrets are throttled per address. Creation: 10 per address per 10 min, at most 50 pending. Claims: 90 per minute per request. |
| Duplicate devices | One device id = one registry row. A new request for an existing id is flagged to the approver (`existing_device`, `same_key`); approving replaces its key and token. |
| Scopes | `sync`, `ai`, `devices.read`, `p2p`, enforced on every request of the device. Requested by the device, narrowed by the owner. Devices paired before v5 keep all of them (`scopes` NULL). |
| Lost token | The key holder can get a new token: `POST /api/auth/key-challenge` → sign `cahangir-key-token:v1\n<device_id>\n<nonce>` → `POST /api/auth/key-token`. Revoked devices get `403`. |
| Finding a service | A device with `p2p` that serves direct requests (Cahangir Copilot) reports its addresses with `PUT /api/p2p/address`; paired devices read them, with `app_id`, from `GET /api/devices` and sign their requests with the mesh key (`X-Cahangir-Device/Ts/Nonce/Sig`), so the phone needs no second code. |
| Revocation | Portal/launcher (owner **in admin mode**, §3b) or the server admin token: token and key stop working at once, owner sessions bound to the device end, the P2P mesh key rotates, its reminders are released. Re-adding needs a new approved pairing. |
| Audit | `security_events`: sign-ins (and failures), 2FA changes, recovery-code use, pairing requested/approved/rejected, device paired/renamed/scopes/revoked, sessions ended. No secrets are written. Kept 180 days / 5000 rows. |

Signed messages (UTF-8, `\n` separators): claim `cahangir-pairing-claim:v1\n<request_id>\n<timestamp_ms>`;
key token `cahangir-key-token:v1\n<device_id>\n<nonce>`. Signatures: Ed25519 raw (64 bytes) or ECDSA P-256 / SHA-256
DER, base64url.

### 3a. Join invites (4.3.0): the reverse direction, one scan

For adding a phone without typing the server address: on a connected launcher the owner signs in and taps
Devices › Add a device › **Invite a phone**. The server makes a single-use invite (`pi_…` + 128-bit secret, ~3 min);
the launcher shows `cahangir://join?v=1&u=<server URL>&i=<invite>&s=<secret>` as a QR code. The new launcher scans it
(Devices › Scan invite), shows the server address and asks before joining, then calls `POST /api/pairing/invites/redeem`
with its own public key and a signature over `cahangir-invite-redeem:v1\n{invite_id}\n{device_id}`. The token is
returned once. The invite is a short-lived bearer invite (like a pairing code), so the launcher says "show it only to
your own phone". On a 4.2.0 server the launcher falls back to an address-only code (no `i`/`s`): the new phone learns
the address and shows its own pairing QR code, which the connected phone then scans (two scans, nothing typed).

### 3b. Admin mode and removing devices (4.5.0, schema 8)

An owner session only proves that someone typed the owner password. Revoking or removing a device can lock the owner
out, so it needs **admin mode**: a fresh second proof, checked on the server (a client hiding a button changes nothing).

| | |
|---|---|
| Turn on | `POST /api/admin/elevate` with an owner session + `{password, code}`. `code` = a **server admin code** (always accepted), or, when 2FA is on, the current authenticator code or an unused recovery code. Without 2FA the server admin code is the only second proof, so a paired device that learned the password still cannot become admin. |
| Server admin code | Made on the Cahangir server only: `python -m app.admin_code create` (prints `XXXXX-XXXXX`, about 50 bits). Single use, `CAHANGIR_ADMIN_CODE_MINUTES` (default 10), a new code cancels the previous unused one, only its SHA-256 hash is stored (`admin_codes`). |
| Lasts | `CAHANGIR_ADMIN_MODE_MINUTES` (default 5), never longer than its session. Bound to that one owner session, so to that device. `POST /api/admin/exit` ends it; revoking the device or ending the session ends it too. |
| Throttle | 5 failed attempts per 15 min (`429` + `Retry-After`). Every success and failure is in the security log (never the code). |
| Needs it | `POST /api/portal/devices/{id}/revoke` and `POST /api/admin/devices/{id}/remove`. Otherwise `403 admin_required`. |
| Own device | A device can neither revoke nor remove **itself** this way (`409 own_device`); it unpairs itself from its own Devices page. |
| Remove | Revokes the device first if it still works (token, key, owner sessions, mesh key, reminders, as above), then deletes its registry row and key challenges. The security log keeps `device_removed`. Adding it again needs a new, approved pairing. |

The server admin token (`X-Admin-Token`, in `/etc/cahangir/cahangir.env`) still works for `POST /api/auth/revoke-device`:
whoever can read that file already has the server.

## 4. API summary

Public (no credential, rate limited): `GET /api/account/status`, `POST /api/account/login`,
`POST /api/pairing/requests`, `POST /api/pairing/requests/{id}/claim`, `POST /api/auth/key-challenge`,
`POST /api/auth/key-token`.

Owner session: `/api/account/{logout,session,sessions,sessions/{id}/revoke,password,security,mfa/totp/setup,
mfa/totp/confirm,mfa/totp/disable,recovery-codes,events}`, `POST /api/pairing/{inspect,approve,reject}`,
`/api/portal/{overview,devices,devices/{id},devices/{id}/scopes,pairing-requests,scopes}`, `/api/admin/{status,elevate,exit}`.

Owner session in admin mode: `POST /api/portal/devices/{id}/revoke`, `POST /api/admin/devices/{id}/remove`.

Device token: `POST /api/account/device-login`. Full schema: `docs/contract/openapi.json`. Errors are
`{"detail":{"error":"<code>","message":"…"}}`; the code is also sent as `X-Cahangir-Error` (some HTTP clients drop
401 bodies). Launcher-facing parts and the QR payload rules: `docs/contract/launcher-contract.json`.

## 5. Making the portal reach the backend (HTTPS) — not done, needs the owner

The production server is reachable only over Tailscale (`100.114.91.32:8000`, plain HTTP inside the tailnet). A
browser on an arbitrary network (the portal on Vercel) cannot reach it. **Nothing below has been configured.**

Recommended: a reverse proxy with a real certificate that exposes **only** the owner/pairing routes and nothing
else of the API (no sync, no AI, no admin, no docs):

```caddyfile
# /etc/caddy/Caddyfile on the Debian host (example; replace the host name with one you own)
api.example.com {
    @portal path /api/account/* /api/portal/* /api/pairing/* /api/auth/key-challenge /api/auth/key-token /api/health
    handle @portal {
        reverse_proxy 127.0.0.1:8000 {
            header_up X-Forwarded-For {remote_host}
        }
    }
    handle { respond 404 }
    header Strict-Transport-Security "max-age=63072000"
}
```

Backend environment (`/etc/cahangir/cahangir.env`):

```
CAHANGIR_HOST=127.0.0.1                      # or the Tailscale IP; never 0.0.0.0 with a public proxy in front
CAHANGIR_PORTAL_ORIGINS=https://pair.example.com
CAHANGIR_TRUSTED_PROXIES=127.0.0.1           # so throttling sees the real client address
# CAHANGIR_PORTAL_COOKIE_SAMESITE=strict      # keep strict when portal and API share a site (pair./api.example.com)
```

Options for the public entry point, all requiring the owner's decision: a domain + port 443 forwarded to Caddy;
a Cloudflare Tunnel to Caddy (no open port); Tailscale Funnel to Caddy (Funnel exposes the whole port, so the
path filter above must be the thing Funnel points at). Same-site hosting (`pair.example.com` + `api.example.com`) keeps
the SameSite=Strict cookie working in every browser; a `*.vercel.app` portal with an API on another site needs
`CAHANGIR_PORTAL_COOKIE_SAMESITE=none` and is then subject to third-party-cookie blocking. Alternatively the portal's
host can proxy `/api/*` (same origin) — then that host terminates TLS and sees passwords; this is a trust decision.

Not exposed by this plan: `/api/sync`, entity APIs, `/api/ai/*`, `/api/devices`, `/api/p2p/*`, admin routes,
`/docs`, `/openapi.json`.

## 6. Deployment of schema v5 (needs the owner)

Production runs 4.1.0 / schema 3; 4.2.0 brings v4 (merged earlier, not deployed) and v5. Both are additive and the
start-up migration writes `pre_migration_v3_to_v5_*.db` first. As with v4: take a fresh backup, rehearse the migration
on a copy of the production database (`CAHANGIR_DB_PATH=/tmp/copy.db python -c "from app.database import init_db; init_db()"`),
install `cryptography` in the venv (`pip install -r requirements.txt`), restart (needs sudo), then create the owner.
Rollback: 4.1.0 ignores the new tables and columns.

## 7. Known limits

* Rate limits and lockouts are in memory: a restart clears them (single uvicorn worker by design).
* TOTP secrets are stored in the database unencrypted (like every other server secret in it); protect the DB file
  and its backups (`chmod 600`, encrypted disk/backups).
* Copilot's registration gives it a central identity only; it does not create a network path between devices.
* Not tested on the production server, a real S25, a real Windows PC or through a public HTTPS proxy.
