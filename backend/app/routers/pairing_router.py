"""QR device pairing.

Lifecycle (see docs/PAIRING.md):

1. The new device (e.g. Copilot on Windows) generates a key pair locally and calls
   `POST /api/pairing/requests` with its public key and metadata. The server stores the request with a
   SHA-256 hash of a random 128-bit secret and returns the secret once, for the QR code:
   `cahangir://pair?v=1&r=<request_id>&s=<secret>&f=<first 16 hex of the key fingerprint>`.
   The QR holds no credential: only this short-lived (default 2 min), single-use challenge.
2. The owner scans it with the portal or the launcher. Both are owner sessions; both call `inspect`, then
   `approve` or `reject`. Scanning alone authorizes nothing. Approval is one conditional UPDATE
   (pending, unexpired, matching secret), so of two concurrent approvals exactly one succeeds.
3. The device polls `POST /api/pairing/requests/{id}/claim`, each call signed with its private key over a
   strictly increasing timestamp (so a captured call cannot be replayed). After approval the first claim
   atomically consumes the request and returns the device token, once. Only its hash is stored.
4. If that response is lost, the device holder can get a new token with its key
   (`/api/auth/key-challenge` + `/api/auth/key-token`), until the owner revokes the device.
"""
from __future__ import annotations

import re
import secrets
from typing import List, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app import audit, config
from app.auth import ALL_SCOPES, _client_key, hash_token
from app.database import get_db, now_ms
from app.owner_auth import OwnerContext, SlidingLimiter, error, owner_session, rate_limited
from app.security import KeyError_, key_fingerprint, load_public_key, sha256_hex, short_fingerprint, verify_signature

router = APIRouter(prefix="/api/pairing", tags=["Device pairing"])
key_router = APIRouter(prefix="/api/auth", tags=["Authentication & Devices"])

DEVICE_TYPES = ("phone", "tablet", "desktop", "laptop", "browser", "server", "sensor", "other")
SCOPE_INFO = {
    "sync": "Read and change your tasks, reminders, events, plans, memories, projects and clipboard",
    "ai": "Use the AI assistant through this server",
    "devices.read": "See the list of your devices",
    "p2p": "Talk directly to your other devices (device-to-device key)",
}
MAX_PENDING = 50
MAX_WRONG_SECRETS = 5
CLAIM_SKEW_MS = 5 * 60 * 1000
CLAIM_MESSAGE = "cahangir-pairing-claim:v1\n{request_id}\n{timestamp}"
KEY_TOKEN_MESSAGE = "cahangir-key-token:v1\n{device_id}\n{nonce}"
KEY_CHALLENGE_TTL_MS = 60 * 1000
INVITE_REDEEM_MESSAGE = "cahangir-invite-redeem:v1\n{invite_id}\n{device_id}"
DEFAULT_INVITE_SCOPES = ("ai", "devices.read", "sync")
MAX_OPEN_INVITES = 5
_INVITE_ID_RE = re.compile(r"^pi_[0-9a-f]{16}$")
_redeem_limiter = SlidingLimiter(20, 600)        # redeem attempts per client address

_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,100}$")
_create_limiter = SlidingLimiter(10, 600)        # new requests per client address
_inspect_limiter = SlidingLimiter(20, 600)       # wrong secrets per client address
_claim_limiter = SlidingLimiter(90, 60)          # claim polls per request
_claim_ip_limiter = SlidingLimiter(300, 60)      # claim polls per client address (request ids are attacker-chosen)
_key_limiter = SlidingLimiter(20, 600)           # key challenges per client address


# ---------------------------------------------------------------- models
class PairingCreate(BaseModel):
    device_id: str = Field(min_length=1, max_length=100)
    device_name: str = Field(min_length=1, max_length=80)
    device_type: str = Field("other", max_length=20)
    app_id: str = Field(min_length=1, max_length=80, description="e.g. cahangir-copilot, com.cahangir.launcher")
    app_version: str = Field("", max_length=40)
    platform: str = Field("", max_length=40)
    public_key: str = Field(min_length=40, max_length=200, description="Base64 SubjectPublicKeyInfo (Ed25519 or ECDSA P-256)")
    scopes: List[str] = Field(default_factory=list, max_length=8)


class PairingCreated(BaseModel):
    request_id: str
    secret: str
    qr_payload: str
    expires_at: int
    poll_interval_s: int
    fingerprint: str
    fingerprint_short: str


class ClaimRequest(BaseModel):
    timestamp: int = Field(description="Client time in epoch ms; must increase with every call")
    signature: str = Field(min_length=40, max_length=200, description="Signature of the claim message, base64url")


class ClaimResponse(BaseModel):
    status: str  # pending | approved | rejected | expired | consumed
    expires_at: Optional[int] = None
    device_id: Optional[str] = None
    device_name: Optional[str] = None
    api_token: Optional[str] = None
    scopes: Optional[List[str]] = None


class ChallengeRef(BaseModel):
    request_id: str = Field(min_length=8, max_length=40)
    secret: str = Field(min_length=16, max_length=64)
    fingerprint: Optional[str] = Field(None, max_length=64, description="The f= value from the QR code, if present")


class ApproveRequest(ChallengeRef):
    scopes: Optional[List[str]] = Field(None, max_length=8, description="Subset of the requested scopes; default all requested")
    device_name: Optional[str] = Field(None, min_length=1, max_length=80)


class ScopeItem(BaseModel):
    scope: str
    description: str


class ExistingDevice(BaseModel):
    device_id: str
    device_name: str
    revoked: bool
    same_key: bool


class PairingDetails(BaseModel):
    request_id: str
    status: str
    device_id: str
    device_name: str
    device_type: str
    app_id: str
    app_version: str
    platform: str
    key_alg: str
    fingerprint: str
    fingerprint_short: str
    requested_scopes: List[ScopeItem]
    created_at: int
    expires_at: int
    requester_ip: str
    existing_device: Optional[ExistingDevice] = None


class DecisionResponse(BaseModel):
    request_id: str
    status: str
    claim_expires_at: Optional[int] = None


class KeyChallengeRequest(BaseModel):
    device_id: str = Field(min_length=1, max_length=100)


class KeyChallengeResponse(BaseModel):
    nonce: str
    expires_at: int


class KeyTokenRequest(BaseModel):
    device_id: str = Field(min_length=1, max_length=100)
    nonce: str = Field(min_length=16, max_length=64)
    signature: str = Field(min_length=40, max_length=200)


class KeyTokenResponse(BaseModel):
    device_id: str
    api_token: str


# ---------------------------------------------------------------- helpers
def _clean(text: str, n: int) -> str:
    return " ".join("".join(ch for ch in (text or "") if ch.isprintable()).split())[:n]


def _secret_hash(secret: str) -> str:
    return sha256_hex("pr:" + secret)


def _expire_stale(conn) -> None:
    now = now_ms()
    conn.execute("UPDATE pairing_requests SET status = 'expired' WHERE status = 'pending' AND expires_at <= ?;", (now,))
    conn.execute("UPDATE pairing_requests SET status = 'expired' WHERE status = 'approved' AND claim_expires_at <= ?;", (now,))
    conn.execute("DELETE FROM pairing_requests WHERE created_at < ?;", (now - 30 * 86400_000,))


def payload_for(request_id: str, secret: str, fingerprint: str) -> str:
    return f"cahangir://pair?v=1&r={request_id}&s={secret}&f={fingerprint[:16]}"


# ---------------------------------------------------------------- device side
@router.post("/requests", response_model=PairingCreated)
def create_request(req: PairingCreate, request: Request):
    """Called by the device that wants to be paired (no credential). Rate limited per address."""
    ip = _client_key(request)
    wait = _create_limiter.blocked(ip)
    if wait:
        raise rate_limited(wait)
    _create_limiter.hit(ip)
    if not _ID_RE.match(req.device_id):
        raise error(422, "bad_device_id", "device_id may contain letters, digits and . _ : - only.")
    try:
        _, alg, der = load_public_key(req.public_key)
    except KeyError_ as e:
        raise error(422, "bad_public_key", str(e))
    scopes = sorted(set(req.scopes))
    unknown = [s for s in scopes if s not in ALL_SCOPES]
    if unknown:
        raise error(422, "bad_scope", f"Unknown scope(s): {', '.join(unknown)}")
    device_type = req.device_type if req.device_type in DEVICE_TYPES else "other"
    fp = key_fingerprint(der)
    request_id = "pr_" + secrets.token_hex(8)
    secret = secrets.token_urlsafe(16)  # 128 bits
    now = now_ms()
    expires = now + config.PAIRING_TTL_S * 1000
    import base64

    spki = base64.urlsafe_b64encode(der).rstrip(b"=").decode()
    with get_db() as conn:
        _expire_stale(conn)
        pending = conn.execute("SELECT COUNT(*) FROM pairing_requests WHERE status = 'pending';").fetchone()[0]
        if pending >= MAX_PENDING:
            raise rate_limited(60, "Too many open pairing requests. Try again in a minute.")
        # One open request per device id: a new one replaces the previous one.
        conn.execute("UPDATE pairing_requests SET status = 'expired' WHERE device_id = ? AND status = 'pending';", (req.device_id,))
        conn.execute(
            """INSERT INTO pairing_requests (request_id, secret_hash, device_id, device_name, device_type, app_id, app_version,
                   platform, public_key, key_alg, key_fingerprint, scopes, status, created_at, expires_at, client_ip)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?);""",
            (request_id, _secret_hash(secret), req.device_id, _clean(req.device_name, 80), device_type, _clean(req.app_id, 80),
             _clean(req.app_version, 40), _clean(req.platform, 40), spki, alg, fp, ",".join(scopes), now, expires, ip),
        )
        audit.record(conn, "pairing_requested", actor="device", device_id=req.device_id, ip=ip,
                     detail=f"{_clean(req.device_name, 60)} ({_clean(req.app_id, 40)})")
    return PairingCreated(request_id=request_id, secret=secret, qr_payload=payload_for(request_id, secret, fp),
                          expires_at=expires, poll_interval_s=2, fingerprint=fp, fingerprint_short=short_fingerprint(fp))


def _install_device(conn, r: dict, token: str, paired_via: str = "qr") -> None:
    now = now_ms()
    conn.execute(
        """INSERT INTO devices (device_id, device_name, token_hash, created_at, last_seen_at, is_revoked, platform, app_version,
               device_type, app_id, public_key, key_fingerprint, key_alg, scopes, paired_via, revoked_at)
           VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
           ON CONFLICT(device_id) DO UPDATE SET
               device_name = excluded.device_name, token_hash = excluded.token_hash, last_seen_at = excluded.last_seen_at,
               is_revoked = 0, revoked_at = NULL, prev_token_hash = NULL, prev_valid_until = 0,
               platform = excluded.platform, app_version = excluded.app_version, device_type = excluded.device_type,
               app_id = excluded.app_id, public_key = excluded.public_key, key_fingerprint = excluded.key_fingerprint,
               key_alg = excluded.key_alg, scopes = excluded.scopes, paired_via = excluded.paired_via;""",
        (r["device_id"], r["granted_name"] or r["device_name"], hash_token(token), now, now, r["platform"], r["app_version"],
         r["device_type"], r["app_id"], r["public_key"], r["key_fingerprint"], r["key_alg"], r["granted_scopes"] or "", paired_via),
    )


@router.post("/requests/{request_id}/claim", response_model=ClaimResponse)
def claim(request_id: str, req: ClaimRequest, request: Request):
    """Polled by the requesting device, signed with its key. Returns the device token exactly once."""
    ip = _client_key(request)
    if _claim_limiter.blocked(request_id) or _claim_ip_limiter.blocked(ip):
        raise rate_limited(5, "Poll less often.")
    _claim_limiter.hit(request_id)
    _claim_ip_limiter.hit(ip)
    now = now_ms()
    with get_db() as conn:
        _expire_stale(conn)
        row = conn.execute("SELECT * FROM pairing_requests WHERE request_id = ?;", (request_id[:40],)).fetchone()
        if not row:
            raise error(404, "not_found", "Unknown pairing request.")
        r = dict(row)
        message = CLAIM_MESSAGE.format(request_id=r["request_id"], timestamp=req.timestamp).encode()
        if abs(now - req.timestamp) > CLAIM_SKEW_MS or not verify_signature(r["public_key"], message, req.signature):
            raise error(401, "bad_signature", "The claim is not signed by the requesting device, or its clock is far off.")
        # Each signed call is usable once: the timestamp must be newer than any accepted before.
        cur = conn.execute("UPDATE pairing_requests SET last_claim_ts = ? WHERE request_id = ? AND last_claim_ts < ?;",
                           (req.timestamp, r["request_id"], req.timestamp))
        if cur.rowcount != 1:
            raise error(409, "replayed", "This claim was already used. Sign a new one.")
        if r["status"] == "pending":
            return ClaimResponse(status="pending", expires_at=r["expires_at"])
        if r["status"] != "approved":
            return ClaimResponse(status=r["status"])
        token = f"cg_{secrets.token_urlsafe(32)}"
        cur = conn.execute("UPDATE pairing_requests SET status = 'consumed', consumed_at = ? WHERE request_id = ? AND status = 'approved';",
                           (now, r["request_id"]))
        if cur.rowcount != 1:
            return ClaimResponse(status="consumed")
        _install_device(conn, r, token)
        audit.record(conn, "device_paired", actor="device", device_id=r["device_id"], ip=_client_key(request),
                     detail=f"{r['granted_name'] or r['device_name']} received its credential")
    scopes = [s for s in (r["granted_scopes"] or "").split(",") if s]
    return ClaimResponse(status="approved", device_id=r["device_id"], device_name=r["granted_name"] or r["device_name"],
                         api_token=token, scopes=scopes)


# ---------------------------------------------------------------- owner side
def _load_for_owner(conn, ref: ChallengeRef, ip: str) -> dict:
    """Finds the request and checks its secret. Unknown id and wrong secret look the same (404), so request
    ids cannot be probed. Too many wrong secrets for one request close it."""
    wait = _inspect_limiter.blocked(ip)
    if wait:
        raise rate_limited(wait)
    row = conn.execute("SELECT * FROM pairing_requests WHERE request_id = ?;", (ref.request_id,)).fetchone()
    if not row or not secrets.compare_digest(row["secret_hash"], _secret_hash(ref.secret)):
        _inspect_limiter.hit(ip)
        if row and row["status"] == "pending":
            conn.execute("UPDATE pairing_requests SET failed_attempts = failed_attempts + 1 WHERE request_id = ?;", (row["request_id"],))
            if row["failed_attempts"] + 1 >= MAX_WRONG_SECRETS:
                conn.execute("UPDATE pairing_requests SET status = 'rejected', decided_at = ?, decided_by = 'locked' WHERE request_id = ?;",
                             (now_ms(), row["request_id"]))
        return {}
    r = dict(row)
    if ref.fingerprint and not r["key_fingerprint"].startswith(ref.fingerprint.lower()):
        raise error(409, "fingerprint_mismatch", "The device key does not match the QR code. Do not approve; start pairing again on the device.")
    return r


def _not_found():
    return error(404, "invalid_challenge", "This QR code is not a valid pairing request. Start pairing again on the device.")


def _state_error(r: dict):
    if r["status"] == "expired" or (r["status"] == "pending" and r["expires_at"] <= now_ms()):
        return error(410, "expired", "This pairing request expired. Show a new QR code on the device.")
    return error(409, "already_decided", f"This pairing request was already {r['status']}.")


def _details(conn, r: dict) -> PairingDetails:
    existing = conn.execute("SELECT device_id, device_name, is_revoked, key_fingerprint FROM devices WHERE device_id = ?;",
                            (r["device_id"],)).fetchone()
    ex = None
    if existing:
        ex = ExistingDevice(device_id=existing["device_id"], device_name=existing["device_name"], revoked=bool(existing["is_revoked"]),
                            same_key=existing["key_fingerprint"] == r["key_fingerprint"])
    scopes = [s for s in r["scopes"].split(",") if s]
    status = "expired" if r["status"] == "pending" and r["expires_at"] <= now_ms() else r["status"]
    return PairingDetails(
        request_id=r["request_id"], status=status, device_id=r["device_id"], device_name=r["device_name"],
        device_type=r["device_type"], app_id=r["app_id"], app_version=r["app_version"], platform=r["platform"],
        key_alg=r["key_alg"], fingerprint=r["key_fingerprint"], fingerprint_short=short_fingerprint(r["key_fingerprint"]),
        requested_scopes=[ScopeItem(scope=s, description=SCOPE_INFO[s]) for s in scopes if s in SCOPE_INFO],
        created_at=r["created_at"], expires_at=r["expires_at"], requester_ip=r["client_ip"], existing_device=ex,
    )


@router.post("/inspect", response_model=PairingDetails)
def inspect(ref: ChallengeRef, owner: OwnerContext = Depends(owner_session)):
    """What the scanned QR code asks for. Changes nothing (except counting wrong secrets)."""
    with get_db() as conn:
        _expire_stale(conn)
        r = _load_for_owner(conn, ref, owner.ip)
        details = _details(conn, r) if r else None
    if not r:
        raise _not_found()
    if details.status != "pending":
        raise _state_error(r)
    return details


@router.post("/approve", response_model=DecisionResponse)
def approve(req: ApproveRequest, owner: OwnerContext = Depends(owner_session)):
    """Explicit owner approval. Exactly one of any number of concurrent approvals/rejections succeeds."""
    now = now_ms()
    with get_db() as conn:
        _expire_stale(conn)
        r = _load_for_owner(conn, req, owner.ip)
    if not r:  # raised outside the transaction so the wrong-secret counter is kept
        raise _not_found()
    with get_db() as conn:
        requested = [s for s in r["scopes"].split(",") if s]
        granted = requested if req.scopes is None else sorted(set(req.scopes))
        if any(s not in requested for s in granted):
            raise error(422, "bad_scope", "Only scopes the device asked for can be granted.")
        name = _clean(req.device_name, 80) if req.device_name else None
        claim_until = now + config.PAIRING_CLAIM_TTL_S * 1000
        cur = conn.execute(
            """UPDATE pairing_requests SET status = 'approved', decided_at = ?, decided_by = ?, granted_scopes = ?,
                   granted_name = ?, claim_expires_at = ?
               WHERE request_id = ? AND status = 'pending' AND expires_at > ? AND secret_hash = ?;""",
            (now, owner.actor, ",".join(granted), name, claim_until, r["request_id"], now, r["secret_hash"]),
        )
        if cur.rowcount != 1:
            fresh = dict(conn.execute("SELECT * FROM pairing_requests WHERE request_id = ?;", (r["request_id"],)).fetchone())
            raise _state_error(fresh)
        audit.record(conn, "pairing_approved", actor=owner.actor, device_id=r["device_id"], ip=owner.ip,
                     detail=f"{name or r['device_name']} ({r['app_id']}), scopes: {', '.join(granted) or 'none'}")
    return DecisionResponse(request_id=r["request_id"], status="approved", claim_expires_at=claim_until)


@router.post("/reject", response_model=DecisionResponse)
def reject(ref: ChallengeRef, owner: OwnerContext = Depends(owner_session)):
    now = now_ms()
    with get_db() as conn:
        _expire_stale(conn)
        r = _load_for_owner(conn, ref, owner.ip)
    if not r:
        raise _not_found()
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE pairing_requests SET status = 'rejected', decided_at = ?, decided_by = ? WHERE request_id = ? AND status = 'pending' AND expires_at > ?;",
            (now, owner.actor, r["request_id"], now),
        )
        if cur.rowcount != 1:
            fresh = dict(conn.execute("SELECT * FROM pairing_requests WHERE request_id = ?;", (r["request_id"],)).fetchone())
            raise _state_error(fresh)
        audit.record(conn, "pairing_rejected", actor=owner.actor, device_id=r["device_id"], ip=owner.ip, detail=r["device_name"])
    return DecisionResponse(request_id=r["request_id"], status="rejected")


# ---------------------------------------------------------------- key-bound token re-issue
@key_router.post("/key-challenge", response_model=KeyChallengeResponse)
def key_challenge(req: KeyChallengeRequest, request: Request):
    """A single-use nonce (60 s) for a device that was paired with a key and lost its token."""
    ip = _client_key(request)
    wait = _key_limiter.blocked(ip)
    if wait:
        raise rate_limited(wait)
    _key_limiter.hit(ip)
    nonce = secrets.token_urlsafe(24)
    now = now_ms()
    with get_db() as conn:
        row = conn.execute("SELECT is_revoked, public_key FROM devices WHERE device_id = ?;", (req.device_id,)).fetchone()
        if row and not row["is_revoked"] and row["public_key"]:
            conn.execute("DELETE FROM key_challenges WHERE expires_at < ?;", (now,))
            conn.execute("INSERT INTO key_challenges (nonce_hash, device_id, expires_at) VALUES (?, ?, ?);",
                         (sha256_hex(nonce), req.device_id, now + KEY_CHALLENGE_TTL_MS))
    # Same answer whether or not the device exists (no enumeration); an unknown device simply cannot use it.
    return KeyChallengeResponse(nonce=nonce, expires_at=now + KEY_CHALLENGE_TTL_MS)


@key_router.post("/key-token", response_model=KeyTokenResponse)
def key_token(req: KeyTokenRequest, request: Request):
    """Issues a new device token to the holder of the device's private key. The previous token stops
    working. 403 if the device was revoked (the owner must approve it again)."""
    ip = _client_key(request)
    now = now_ms()
    failure = None
    with get_db() as conn:
        dev = conn.execute("SELECT * FROM devices WHERE device_id = ?;", (req.device_id,)).fetchone()
        cur = conn.execute("UPDATE key_challenges SET used_at = ? WHERE nonce_hash = ? AND device_id = ? AND used_at IS NULL AND expires_at > ?;",
                           (now, sha256_hex(req.nonce), req.device_id, now))
        message = KEY_TOKEN_MESSAGE.format(device_id=req.device_id, nonce=req.nonce).encode()
        if cur.rowcount != 1 or not dev or not dev["public_key"] or not verify_signature(dev["public_key"], message, req.signature):
            failure = "bad"
        elif dev["is_revoked"]:
            failure = "revoked"
        else:
            token = f"cg_{secrets.token_urlsafe(32)}"
            conn.execute("UPDATE devices SET token_hash = ?, prev_token_hash = NULL, prev_valid_until = 0, last_seen_at = ? WHERE device_id = ?;",
                         (hash_token(token), now, req.device_id))
            audit.record(conn, "device_key_token", actor="device", device_id=req.device_id, ip=ip, detail="new token issued to the device key holder")
    if failure == "revoked":
        raise error(403, "revoked", "This device was revoked. Pair it again.")
    if failure:
        _key_limiter.hit(ip)
        raise error(401, "bad_signature", "The challenge or signature is not valid.")
    return KeyTokenResponse(device_id=req.device_id, api_token=token)


# ---------------------------------------------------------------- invites (the reverse direction)
# A connected device's owner makes a single-use invite; the connected device shows it as a QR code together with
# the server address; the new device scans it and joins with its own key. The owner's sign-in on the inviting
# device IS the approval, given before the code exists. The secret is a short-lived bearer invite (like a pairing
# code): single use, ~3 min, only its hash is stored, wrong secrets close it, and it never replaces an active device
# that holds a different key.
class InviteCreate(BaseModel):
    scopes: Optional[List[str]] = Field(None, max_length=8, description="What the joining device receives; default sync, ai, devices.read")


class InviteCreated(BaseModel):
    invite_id: str
    secret: str
    expires_at: int
    scopes: List[str]


class InviteStatus(BaseModel):
    invite_id: str
    status: str  # pending | used | expired | cancelled
    expires_at: int
    device_id: Optional[str] = None
    device_name: Optional[str] = None


class InviteRedeem(BaseModel):
    invite_id: str = Field(min_length=19, max_length=19)
    secret: str = Field(min_length=16, max_length=64)
    device_id: str = Field(min_length=1, max_length=100)
    device_name: str = Field(min_length=1, max_length=80)
    device_type: str = Field("other", max_length=20)
    app_id: str = Field(min_length=1, max_length=80)
    app_version: str = Field("", max_length=40)
    platform: str = Field("", max_length=40)
    public_key: str = Field(min_length=40, max_length=200, description="Base64 SubjectPublicKeyInfo (Ed25519 or ECDSA P-256)")
    signature: str = Field(min_length=40, max_length=200, description="Signature of 'cahangir-invite-redeem:v1\\n{invite_id}\\n{device_id}', base64url")


class InviteRedeemed(BaseModel):
    device_id: str
    device_name: str
    api_token: str
    scopes: List[str]


def _invite_hash(secret: str) -> str:
    return sha256_hex("pi:" + secret)


def _expire_invites(conn) -> None:
    now = now_ms()
    conn.execute("UPDATE pairing_invites SET status = 'expired' WHERE status = 'pending' AND expires_at <= ?;", (now,))
    conn.execute("DELETE FROM pairing_invites WHERE created_at < ?;", (now - 30 * 86400_000,))


def _invite_row(conn, invite_id: str) -> dict:
    row = conn.execute("SELECT * FROM pairing_invites WHERE invite_id = ?;", (invite_id[:40],)).fetchone()
    if not row:
        raise error(404, "not_found", "Unknown invite.")
    return dict(row)


@router.post("/invites", response_model=InviteCreated)
def create_invite(req: InviteCreate, owner: OwnerContext = Depends(owner_session)):
    """The signed-in owner makes a single-use invite for a new device (shown as a QR code on the inviting device)."""
    scopes = sorted(set(req.scopes)) if req.scopes is not None else sorted(DEFAULT_INVITE_SCOPES)
    unknown = [x for x in scopes if x not in ALL_SCOPES]
    if unknown:
        raise error(422, "bad_scope", f"Unknown scope(s): {', '.join(unknown)}")
    now = now_ms()
    invite_id = "pi_" + secrets.token_hex(8)
    secret = secrets.token_urlsafe(16)  # 128 bits
    expires = now + config.PAIRING_INVITE_TTL_S * 1000
    with get_db() as conn:
        _expire_invites(conn)
        open_count = conn.execute("SELECT COUNT(*) FROM pairing_invites WHERE status = 'pending';").fetchone()[0]
        if open_count >= MAX_OPEN_INVITES:
            raise rate_limited(60, "Too many open invites. Wait a minute or cancel one.")
        conn.execute(
            """INSERT INTO pairing_invites (invite_id, secret_hash, scopes, created_by, created_device, status, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?, 'pending', ?, ?);""",
            (invite_id, _invite_hash(secret), ",".join(scopes), owner.actor, owner.device_id or "", now, expires),
        )
        audit.record(conn, "invite_created", actor=owner.actor, device_id=owner.device_id, ip=owner.ip,
                     detail=f"scopes: {', '.join(scopes) or 'none'}")
    return InviteCreated(invite_id=invite_id, secret=secret, expires_at=expires, scopes=scopes)


@router.get("/invites/{invite_id}", response_model=InviteStatus)
def invite_status(invite_id: str, owner: OwnerContext = Depends(owner_session)):
    """Lets the inviting device show "joined" as soon as the new device used the invite."""
    with get_db() as conn:
        _expire_invites(conn)
        r = _invite_row(conn, invite_id)
    return InviteStatus(invite_id=r["invite_id"], status=r["status"], expires_at=r["expires_at"],
                        device_id=r["used_by"], device_name=r["used_name"])


@router.post("/invites/{invite_id}/cancel", response_model=InviteStatus)
def cancel_invite(invite_id: str, owner: OwnerContext = Depends(owner_session)):
    with get_db() as conn:
        _expire_invites(conn)
        conn.execute("UPDATE pairing_invites SET status = 'cancelled' WHERE invite_id = ? AND status = 'pending';", (invite_id[:40],))
        r = _invite_row(conn, invite_id)
    return InviteStatus(invite_id=r["invite_id"], status=r["status"], expires_at=r["expires_at"],
                        device_id=r["used_by"], device_name=r["used_name"])


@router.post("/invites/redeem", response_model=InviteRedeemed)
def redeem_invite(req: InviteRedeem, request: Request):
    """Called by the new device (no credential) with the invite from the QR code and its own key; returns its token once."""
    ip = _client_key(request)
    wait = _redeem_limiter.blocked(ip)
    if wait:
        raise rate_limited(wait)
    if not _INVITE_ID_RE.match(req.invite_id) or not _ID_RE.match(req.device_id):
        _redeem_limiter.hit(ip)
        raise error(422, "bad_request", "Malformed invite or device id.")
    try:
        _, alg, der = load_public_key(req.public_key)
    except KeyError_ as e:
        raise error(422, "bad_public_key", str(e))
    message = INVITE_REDEEM_MESSAGE.format(invite_id=req.invite_id, device_id=req.device_id).encode()
    if not verify_signature(req.public_key, message, req.signature):
        _redeem_limiter.hit(ip)
        raise error(401, "bad_signature", "The request is not signed by the joining device's key.")
    import base64
    spki = base64.urlsafe_b64encode(der).rstrip(b"=").decode()
    fp = key_fingerprint(der)
    now = now_ms()
    with get_db() as conn:
        _expire_invites(conn)
        row = conn.execute("SELECT * FROM pairing_invites WHERE invite_id = ?;", (req.invite_id,)).fetchone()
        if not row or not secrets.compare_digest(row["secret_hash"], _invite_hash(req.secret)):
            _redeem_limiter.hit(ip)
            if row and row["status"] == "pending":
                conn.execute("UPDATE pairing_invites SET failed_attempts = failed_attempts + 1 WHERE invite_id = ?;", (row["invite_id"],))
                if row["failed_attempts"] + 1 >= MAX_WRONG_SECRETS:
                    conn.execute("UPDATE pairing_invites SET status = 'cancelled' WHERE invite_id = ?;", (row["invite_id"],))
            invalid = True
        else:
            invalid = False
    if invalid:  # raised outside the transaction so the wrong-secret counter is kept
        raise error(404, "invalid_invite", "This invite is not valid. Show a new one on your connected device.")
    with get_db() as conn:
        r = dict(conn.execute("SELECT * FROM pairing_invites WHERE invite_id = ?;", (req.invite_id,)).fetchone())
        if r["status"] == "expired" or (r["status"] == "pending" and r["expires_at"] <= now):
            raise error(410, "expired", "This invite expired. Show a new one on your connected device.")
        if r["status"] != "pending":
            raise error(409, "already_used", f"This invite was already {r['status']}.")
        existing = conn.execute("SELECT is_revoked, key_fingerprint FROM devices WHERE device_id = ?;", (req.device_id,)).fetchone()
        if existing and not existing["is_revoked"] and existing["key_fingerprint"] and existing["key_fingerprint"] != fp:
            raise error(409, "device_exists", "Another active device already uses this id. Unpair it first.")
        cur = conn.execute(
            "UPDATE pairing_invites SET status = 'used', used_at = ?, used_by = ?, used_name = ? "
            "WHERE invite_id = ? AND status = 'pending' AND expires_at > ? AND secret_hash = ?;",
            (now, req.device_id, _clean(req.device_name, 80), r["invite_id"], now, r["secret_hash"]),
        )
        if cur.rowcount != 1:
            raise error(409, "already_used", "This invite was just used.")
        token = f"cg_{secrets.token_urlsafe(32)}"
        device_type = req.device_type if req.device_type in DEVICE_TYPES else "other"
        _install_device(conn, {
            "device_id": req.device_id, "granted_name": None, "device_name": _clean(req.device_name, 80),
            "platform": _clean(req.platform, 40), "app_version": _clean(req.app_version, 40), "device_type": device_type,
            "app_id": _clean(req.app_id, 80), "public_key": spki, "key_fingerprint": fp, "key_alg": alg,
            "granted_scopes": r["scopes"],
        }, token, paired_via="invite")
        audit.record(conn, "device_paired", actor="invite", device_id=req.device_id, ip=ip,
                     detail=f"{_clean(req.device_name, 60)} ({_clean(req.app_id, 40)}) joined with an invite from {r['created_by']}")
    return InviteRedeemed(device_id=req.device_id, device_name=_clean(req.device_name, 80), api_token=token,
                          scopes=[x for x in r["scopes"].split(",") if x])
