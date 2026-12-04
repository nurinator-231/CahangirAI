"""Security primitives for the owner account and device pairing.

Only standard, well-reviewed building blocks are used:

* Passwords: scrypt (RFC 7914, Python's hashlib) with a per-password random salt. The cost
  parameters are stored with each hash, so they can be raised later without a migration.
* TOTP: RFC 6238 (HMAC-SHA1, 30 s steps, 6 digits), the algorithm every authenticator app uses.
* Recovery codes, session ids, pairing codes: `secrets` (CSPRNG); only SHA-256 hashes are stored.
* Device keys: Ed25519 or ECDSA P-256 public keys (SubjectPublicKeyInfo, DER), verified with the
  `cryptography` package. Private keys never leave the device that generated them.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from typing import Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

# ---------------------------------------------------------------- passwords
SCRYPT_N = 2 ** 15
SCRYPT_R = 8
SCRYPT_P = 1
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 256


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=128 * 1024 * 1024, dklen=32)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    return "scrypt${}${}${}${}${}".format(SCRYPT_N, SCRYPT_R, SCRYPT_P, _b64(salt), _b64(digest))


# A real hash of a random password: verifying against it costs the same as a real account, so
# response time does not reveal whether a username exists.
_DUMMY_HASH: Optional[str] = None


def verify_password(password: str, stored: Optional[str]) -> bool:
    global _DUMMY_HASH
    if not stored:
        if _DUMMY_HASH is None:
            _DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
        stored, real = _DUMMY_HASH, False
    else:
        real = True
    try:
        algo, n, r, p, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        got = _scrypt(password[:MAX_PASSWORD_LENGTH], _unb64(salt), int(n), int(r), int(p))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, _unb64(digest)) and real


def password_problem(password: str, username: str = "") -> Optional[str]:
    """Why a new password is not acceptable, or None. Length is what matters most (NIST SP 800-63B)."""
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Use at least {MIN_PASSWORD_LENGTH} characters."
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"Use at most {MAX_PASSWORD_LENGTH} characters."
    if username and password.strip().lower() == username.strip().lower():
        return "The password must not be the username."
    if len(set(password)) < 5:
        return "The password is too repetitive."
    return None


# ---------------------------------------------------------------- tokens
def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def random_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- TOTP (RFC 6238)
TOTP_STEP_S = 30
TOTP_DIGITS = 6


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _hotp(secret_b32: str, counter: int) -> str:
    key = base64.b32decode(secret_b32 + "=" * (-len(secret_b32) % 8), casefold=True)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    value = struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10 ** TOTP_DIGITS)).zfill(TOTP_DIGITS)


def totp_now(secret_b32: str, at: Optional[float] = None) -> str:
    return _hotp(secret_b32, int((time.time() if at is None else at) // TOTP_STEP_S))


def totp_match(secret_b32: str, code: str, last_step: int, at: Optional[float] = None) -> Optional[int]:
    """Returns the matched time step (one step of clock drift either way), or None. A step at or
    before `last_step` is refused, so an observed code cannot be replayed."""
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(code) != TOTP_DIGITS:
        return None
    now_step = int((time.time() if at is None else at) // TOTP_STEP_S)
    for step in (now_step - 1, now_step, now_step + 1):
        if step > last_step and hmac.compare_digest(_hotp(secret_b32, step), code):
            return step
    return None


def totp_uri(secret_b32: str, username: str, issuer: str = "Cahangir") -> str:
    from urllib.parse import quote

    label = quote(f"{issuer}:{username}")
    return f"otpauth://totp/{label}?secret={secret_b32}&issuer={quote(issuer)}&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP_S}"


# ---------------------------------------------------------------- recovery codes
_RC_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o/1/l/i


def new_recovery_code() -> str:
    raw = "".join(secrets.choice(_RC_ALPHABET) for _ in range(12))
    return f"{raw[:4]}-{raw[4:8]}-{raw[8:]}"


def normalize_recovery_code(code: str) -> str:
    return "".join(ch for ch in (code or "").lower() if ch.isalnum())


def recovery_code_hash(code: str) -> str:
    return sha256_hex("rc:" + normalize_recovery_code(code))


# ---------------------------------------------------------------- device keys
KEY_ALGORITHMS = ("ed25519", "ecdsa-p256")
MAX_PUBLIC_KEY_B64 = 200


class KeyError_(ValueError):
    pass


def load_public_key(spki_b64: str) -> Tuple[object, str, bytes]:
    """Parses a base64 / base64url SubjectPublicKeyInfo. Returns (key, algorithm, der)."""
    if not spki_b64 or len(spki_b64) > MAX_PUBLIC_KEY_B64:
        raise KeyError_("public_key must be a base64 SubjectPublicKeyInfo")
    try:
        der = _unb64(spki_b64.replace("+", "-").replace("/", "_").strip())
        key = serialization.load_der_public_key(der)
    except (ValueError, TypeError) as e:
        raise KeyError_("public_key is not a valid SubjectPublicKeyInfo") from e
    if isinstance(key, ed25519.Ed25519PublicKey):
        alg = "ed25519"
    elif isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1):
        alg = "ecdsa-p256"
    else:
        raise KeyError_("only Ed25519 and ECDSA P-256 device keys are accepted")
    # Canonical DER, so the fingerprint does not depend on how the client encoded it.
    der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return key, alg, der


def key_fingerprint(der: bytes) -> str:
    """SHA-256 of the canonical SubjectPublicKeyInfo, lowercase hex."""
    return hashlib.sha256(der).hexdigest()


def short_fingerprint(fp_hex: str) -> str:
    """First 64 bits, grouped for reading aloud: `ab12 cd34 ef56 7890`."""
    s = fp_hex[:16].upper()
    return " ".join(s[i:i + 4] for i in range(0, 16, 4))


def verify_signature(spki_b64: str, message: bytes, signature_b64: str) -> bool:
    try:
        key, alg, _ = load_public_key(spki_b64)
        sig = _unb64(signature_b64.replace("+", "-").replace("/", "_").strip())
    except (KeyError_, ValueError, TypeError):
        return False
    try:
        if alg == "ed25519":
            key.verify(sig, message)  # type: ignore[attr-defined]
        else:
            key.verify(sig, message, ec.ECDSA(hashes.SHA256()))  # type: ignore[attr-defined]
        return True
    except InvalidSignature:
        return False
