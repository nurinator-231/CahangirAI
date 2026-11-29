"""Server-side pairing code CLI (no network needed):

  python -m app.pairing create    # prints a single-use code, valid for 10 minutes
"""
import sys

from app.database import init_db


def _main(argv):
    if len(argv) < 2 or argv[1] != "create":
        print(__doc__)
        return 2
    init_db()
    from app.routers.auth_router import issue_pairing_code

    c = issue_pairing_code()
    print(f"Pairing code: {c.code}  (single use, valid 10 minutes)")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
