"""Server-side admin code CLI (run on the Cahangir server; no network needed):

  python -m app.admin_code create    # prints a single-use admin code (default: valid 10 minutes)

Type the code, with the owner password, into Devices › Admin mode on the launcher (or the portal). It turns admin
mode on for that one owner session only; making a new code cancels the previous unused one. Only someone with shell
access to this server can make one, which is the point: it proves the person is really the administrator.
"""
import sys

from app.database import get_db, init_db


def _main(argv):
    if len(argv) < 2 or argv[1] != "create":
        print(__doc__)
        return 2
    init_db()
    from app import audit
    from app.admin_mode import issue_admin_code
    from app import config

    with get_db() as conn:
        c = issue_admin_code(conn)
        audit.record(conn, "admin_code_created", actor="server shell")
    print(f"Admin code: {c['code']}  (single use, valid {config.ADMIN_CODE_TTL_S // 60} minutes)")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
