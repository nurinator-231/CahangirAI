"""Background scheduler for the Google integration (one lightweight thread).

Every tick (15 s) it decides what is due; nothing runs while the account is not
connected or was revoked. Errors back off exponentially per service (capped at 1 h);
quota errors wait 1 h. All work is outbound HTTPS from the server.
"""
import logging
import threading
import time
from typing import Any, Dict

from app import config
from app.google import calendar_sync, client as g, gmail_sync

logger = logging.getLogger("cahangir.google.worker")


class GoogleWorker:
    def __init__(self):
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self.state: Dict[str, Dict[str, Any]] = {s: {"next": 0.0, "failures": 0, "last_ok": 0.0, "last_error": ""}
                                                for s in ("calendar", "gmail", "pubsub", "maintenance")}

    # ---- control
    def start(self):
        if not (config.GOOGLE_WORKER_ENABLED and g.configured()) or self._thread:
            return
        self._thread = threading.Thread(target=self._run, name="google-sync", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def trigger(self, service: str):
        """Makes a service run on the next tick (webhook / Pub/Sub / 'sync now')."""
        with self._lock:
            if service in self.state:
                self.state[service]["next"] = 0.0

    # ---- loop
    def _run(self):
        while not self._stop.wait(15):
            try:
                self.tick()
            except Exception:
                logger.exception("google worker tick failed")

    def _due(self, s: str, now: float) -> bool:
        return self.state[s]["next"] <= now

    def _done(self, s: str, ok: bool, interval_s: float, err: str = "", quota: bool = False):
        st = self.state[s]
        now = time.time()
        if ok:
            st.update(failures=0, last_ok=now, last_error="", next=now + interval_s)
        else:
            st["failures"] += 1
            backoff = 3600 if quota else min(3600, interval_s * (2 ** min(st["failures"], 6)))
            st.update(last_error=err[:300], next=now + backoff)

    def tick(self) -> Dict[str, Any]:
        acc = g.account()
        if not acc or acc["status"] != "connected":
            return {"skipped": "not connected"}
        now = time.time()
        out: Dict[str, Any] = {}
        for svc, interval, fn in (
            ("maintenance", 6 * 3600, self._maintenance),
            ("pubsub", config.GOOGLE_PUBSUB_PULL_SECONDS, self._pubsub),
            ("calendar", config.GOOGLE_CALENDAR_POLL_MINUTES * 60, calendar_sync.sync_all),
            ("gmail", config.GOOGLE_GMAIL_POLL_MINUTES * 60, gmail_sync.sync),
        ):
            if not self._due(svc, now):
                continue
            if svc == "pubsub" and not config.GOOGLE_PUBSUB_SUBSCRIPTION:
                continue
            try:
                out[svc] = fn()
                self._done(svc, True, interval)
            except g.AuthRevoked as e:
                self._done(svc, False, interval, str(e))
                return {"stopped": "revoked"}
            except g.QuotaExceeded as e:
                self._done(svc, False, interval, str(e), quota=True)
            except Exception as e:  # noqa: BLE001 - recorded, retried with backoff
                logger.warning("google %s failed: %s", svc, e)
                g.log(svc, "worker", "error", str(e)[:300])
                self._done(svc, False, interval, str(e))
        return out

    def _maintenance(self):
        calendar_sync.discover_calendars()
        return {"channels": calendar_sync.ensure_channels(), "gmail_watch": gmail_sync.ensure_watch()}

    def _pubsub(self):
        n = gmail_sync.pubsub_pull()
        if n:
            self.trigger("gmail")
        return n


worker = GoogleWorker()
