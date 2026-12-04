"""The owner account: one person who owns this Cahangir server and approves its devices.

There is no public sign-up. The account is created, and recovered if every second factor is lost,
on the server itself by someone with shell access (the administrator recovery process):

  python -m app.account create-owner [--username NAME]   # asks for the password twice
  python -m app.account reset-password                    # new password, signs out every session
  python -m app.account disable-mfa                       # removes TOTP and recovery codes
  python -m app.account status

Recovery without the server: one of the ten single-use recovery codes replaces the TOTP code at login.
"""
from __future__ import annotations

import getpass
import sys
from typing import List, Optional

from app import audit
from app.database import get_db, init_db, now_ms
from app.security import (
    hash_password, new_recovery_code, password_problem, recovery_code_hash, totp_match,
)

OWNER_ID = "owner"
RECOVERY_CODE_COUNT = 10


class AccountError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def get_owner(conn) -> Optional[dict]:
    row = conn.execute("SELECT * FROM accounts WHERE account_id = ?;", (OWNER_ID,)).fetchone()
    return dict(row) if row else None


def get_by_username(conn, username: str) -> Optional[dict]:
    row = conn.execute("SELECT * FROM accounts WHERE username = ?;", ((username or "").strip()[:80],)).fetchone()
    return dict(row) if row else None


def valid_username(username: str) -> bool:
    u = (username or "").strip()
    return 3 <= len(u) <= 40 and all(ch.isalnum() or ch in "._-@" for ch in u)


def create_owner(conn, username: str, password: str, display_name: str = "") -> dict:
    if get_owner(conn):
        raise AccountError("exists", "An owner account already exists.", 409)
    if not valid_username(username):
        raise AccountError("bad_username", "Username: 3–40 letters, digits or . _ - @")
    problem = password_problem(password, username)
    if problem:
        raise AccountError("weak_password", problem)
    now = now_ms()
    conn.execute(
        "INSERT INTO accounts (account_id, username, display_name, password_hash, password_changed_at, created_at) VALUES (?, ?, ?, ?, ?, ?);",
        (OWNER_ID, username.strip(), display_name.strip()[:80], hash_password(password), now, now),
    )
    audit.record(conn, "account_created", actor="server-cli", detail=f"username {username.strip()}")
    return get_owner(conn)


def set_password(conn, account: dict, new_password: str, actor: str, ip: str = "", keep_session: Optional[str] = None) -> int:
    """Changes the password and signs out every other session. Returns how many were signed out."""
    problem = password_problem(new_password, account["username"])
    if problem:
        raise AccountError("weak_password", problem)
    now = now_ms()
    conn.execute("UPDATE accounts SET password_hash = ?, password_changed_at = ? WHERE account_id = ?;",
                 (hash_password(new_password), now, account["account_id"]))
    cur = conn.execute(
        "UPDATE account_sessions SET revoked_at = ? WHERE account_id = ? AND revoked_at IS NULL AND session_id != ?;",
        (now, account["account_id"], keep_session or ""),
    )
    audit.record(conn, "password_changed", actor=actor, ip=ip, detail=f"{cur.rowcount} other session(s) signed out")
    return cur.rowcount


def mfa_enabled(account: dict) -> bool:
    return bool(account.get("totp_secret"))


def check_totp(conn, account: dict, code: str) -> bool:
    step = totp_match(account["totp_secret"], code, int(account.get("totp_last_step") or 0))
    if step is None:
        return False
    # Conditional update: two concurrent logins with the same code cannot both succeed.
    cur = conn.execute("UPDATE accounts SET totp_last_step = ? WHERE account_id = ? AND totp_last_step < ?;",
                       (step, account["account_id"], step))
    return cur.rowcount == 1


def use_recovery_code(conn, account: dict, code: str) -> bool:
    cur = conn.execute(
        "UPDATE recovery_codes SET used_at = ? WHERE code_hash = ? AND account_id = ? AND used_at IS NULL;",
        (now_ms(), recovery_code_hash(code), account["account_id"]),
    )
    return cur.rowcount == 1


def recovery_codes_remaining(conn, account_id: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM recovery_codes WHERE account_id = ? AND used_at IS NULL;", (account_id,)).fetchone()[0]


def new_recovery_codes(conn, account_id: str) -> List[str]:
    """Replaces every recovery code. The plain codes are returned once and never stored."""
    conn.execute("DELETE FROM recovery_codes WHERE account_id = ?;", (account_id,))
    codes = [new_recovery_code() for _ in range(RECOVERY_CODE_COUNT)]
    now = now_ms()
    conn.executemany("INSERT INTO recovery_codes (code_hash, account_id, created_at) VALUES (?, ?, ?);",
                     [(recovery_code_hash(c), account_id, now) for c in codes])
    return codes


def disable_mfa(conn, account_id: str, actor: str, ip: str = "") -> None:
    conn.execute(
        "UPDATE accounts SET totp_secret = NULL, totp_pending_secret = NULL, totp_enabled_at = NULL WHERE account_id = ?;",
        (account_id,),
    )
    conn.execute("DELETE FROM recovery_codes WHERE account_id = ?;", (account_id,))
    audit.record(conn, "mfa_disabled", actor=actor, ip=ip)


# ---------------------------------------------------------------- CLI
def _ask_password(username: str) -> str:
    while True:
        pw = getpass.getpass("New password: ")
        problem = password_problem(pw, username)
        if problem:
            print(problem)
            continue
        if getpass.getpass("Repeat it: ") != pw:
            print("The passwords differ.")
            continue
        return pw


def _main(argv: List[str]) -> int:
    if len(argv) < 2 or argv[1] not in ("create-owner", "reset-password", "disable-mfa", "status"):
        print(__doc__)
        return 2
    init_db()
    cmd = argv[1]
    with get_db() as conn:
        owner = get_owner(conn)
    if cmd == "status":
        if not owner:
            print("No owner account. Create one with: python -m app.account create-owner")
            return 0
        with get_db() as conn:
            left = recovery_codes_remaining(conn, owner["account_id"])
        print(f"Owner: {owner['username']}; two-factor (TOTP): {'on' if mfa_enabled(owner) else 'off'}; recovery codes left: {left}")
        return 0
    if cmd == "create-owner":
        if owner:
            print("An owner account already exists. Use reset-password to recover it.")
            return 1
        username = argv[argv.index("--username") + 1] if "--username" in argv else input("Username: ").strip()
        if not valid_username(username):
            print("Username: 3–40 letters, digits or . _ - @")
            return 1
        pw = _ask_password(username)
        with get_db() as conn:
            create_owner(conn, username, pw)
        print(f"Owner account '{username}' created. Sign in to the portal, then turn on two-factor authentication.")
        return 0
    if not owner:
        print("No owner account exists yet.")
        return 1
    if cmd == "reset-password":
        pw = _ask_password(owner["username"])
        with get_db() as conn:
            n = set_password(conn, owner, pw, actor="server-cli")
        print(f"Password changed; {n} session(s) signed out.")
        return 0
    with get_db() as conn:
        disable_mfa(conn, owner["account_id"], actor="server-cli")
        conn.execute("UPDATE account_sessions SET revoked_at = ? WHERE account_id = ? AND revoked_at IS NULL;", (now_ms(), owner["account_id"]))
    print("Two-factor authentication and recovery codes removed; every session signed out. Turn it on again in the portal.")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
