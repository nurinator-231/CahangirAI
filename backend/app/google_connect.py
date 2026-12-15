"""Google Calendar + Gmail for Cahangir (run on the Cahangir server, as the backend's user, with its env loaded):

  python -m app.google_connect connect      # sign in once; prints an address to open in your browser
  python -m app.google_connect status       # connected or not, last sync, last error
  python -m app.google_connect sync         # sync now (the backend also syncs by itself every 15 minutes)
  python -m app.google_connect disconnect   # revoke the access at Google and delete the tokens here

`connect` listens on 127.0.0.1:8765 on the SERVER only. Reach the server from your PC with an SSH tunnel and
run connect inside that same SSH session:

  ssh -L 8765:127.0.0.1:8765 user@<server>

Then open the printed address in the PC browser. Google sends you back to http://127.0.0.1:8765/..., the tunnel
carries that to the server, and the tokens are stored encrypted on the server only. Access is read-only.
Full guide: docs/GOOGLE.md.
"""
import http.server
import os
import secrets
import sys
import threading
from datetime import datetime
from urllib.parse import parse_qs, urlparse

from app.database import get_db, init_db

PORT = int(os.environ.get("CAHANGIR_GOOGLE_CONNECT_PORT", "8765"))
WAIT_S = 600


def _wait_for_code(state: str) -> dict:
    result: dict = {}
    done = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = parse_qs(urlparse(self.path).query)
            if urlparse(self.path).path != "/" or "state" not in q:
                self.send_response(404)
                self.end_headers()
                return
            if q.get("state", [""])[0] != state:
                msg, result["error"] = "State uyğun gəlmir, yenidən cəhd et.", "state_mismatch"
            elif "error" in q:
                msg, result["error"] = "Google icazə vermədi: " + q["error"][0], q["error"][0]
            else:
                msg, result["code"] = "Hazırdır. Bu səhifəni bağlaya, terminala qayıda bilərsən.", q.get("code", [""])[0]
            body = f"<html><meta charset='utf-8'><body style='font-family:sans-serif'><h2>Cahangir</h2><p>{msg}</p></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())
            done.set()

        def log_message(self, *a):  # keep the code out of the terminal and logs
            pass

    srv = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    done.wait(WAIT_S)
    srv.shutdown()
    return result


def connect() -> int:
    from app.intelligence.integrations import google_oauth, google_sync, token_store
    try:
        cid, _ = google_oauth.client()
    except google_oauth.NotConfigured as e:
        print(f"Xəta: {e}. docs/GOOGLE.md, addım 'Serverə client id və secret yazmaq'.")
        return 1
    if not os.environ.get("CAHANGIR_INTEGRATION_KEY"):
        print("Xəta: CAHANGIR_INTEGRATION_KEY yoxdur. docs/GOOGLE.md, addım 'Şifrələmə açarı'.")
        return 1
    redirect = f"http://127.0.0.1:{PORT}/"
    state = secrets.token_urlsafe(24)
    verifier, challenge = google_oauth.pkce()
    print("1) Bu sessiya PC-dən tunellə açılmalıdır:  ssh -L {0}:127.0.0.1:{0} user@<server>".format(PORT))
    print("2) Bu ünvanı PC brauzerində aç və Google hesabınla icazə ver:\n")
    print(google_oauth.auth_url(cid, redirect, state, challenge))
    print(f"\nGözləyirəm (ən çox {WAIT_S // 60} dəqiqə)...")
    res = _wait_for_code(state)
    if "code" not in res:
        print("Alınmadı:", res.get("error", "vaxt bitdi"))
        return 1
    try:
        tok = google_oauth.exchange(res["code"], verifier, redirect)
    except google_oauth.GoogleError as e:
        print("Alınmadı:", e)
        return 1
    with get_db() as conn:
        google_oauth.save(conn, tok)
    print("Google qoşuldu (yalnız oxuma). İlk sinxronizasiya...")
    return sync()


def status() -> int:
    from app.intelligence.integrations import google_oauth, token_store
    print("OAuth client:", "var" if google_oauth.configured() else "yoxdur (client id/secret və ya şifrələmə açarı çatışmır)")
    with get_db() as conn:
        for r in token_store.status(conn):
            last = datetime.fromtimestamp(r["last_sync_at"] / 1000).strftime("%Y-%m-%d %H:%M") if r.get("last_sync_at") else "-"
            print(f"{r['provider']:16} {r['status']:14} son sinxronizasiya: {last}  xəta: {r.get('last_error') or '-'}")
    return 0


def sync() -> int:
    from app.intelligence.integrations import google_oauth, google_sync
    try:
        with get_db() as conn:
            out = google_sync.sync_all(conn)
    except (google_oauth.NotConnected, google_oauth.NotConfigured) as e:
        print("Sinxronizasiya olmadı:", e)
        return 1
    for provider, counts in out.items():
        print(provider, counts)
    return 0 if not any("error" in c for c in out.values()) else 1


def disconnect() -> int:
    from app.intelligence.integrations import google_oauth
    with get_db() as conn:
        ok = google_oauth.revoke(conn)
    print("Ayrıldı." + ("" if ok else " (Google-a çatmadı; Google hesabında Cahangir-in girişini əl ilə də silə bilərsən.)"))
    print("Gətirilmiş təqvim hadisələri Cahangir-də qalır.")
    return 0


def _main(argv) -> int:
    cmds = {"connect": connect, "status": status, "sync": sync, "disconnect": disconnect}
    if len(argv) < 2 or argv[1] not in cmds:
        print(__doc__)
        return 2
    init_db()
    return cmds[argv[1]]()


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
