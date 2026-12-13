"""Tells the admin on their phone (through Pushover) when the app runs into an error while it keeps running: a
page that crashed, a background job that failed. The same file is in every app.

It listens to the app's own log. The first error is sent straight away; after that the app stays quiet for
ERROR_ALERT_MINUTES (60), counts what else goes wrong, and sends one summary at the end of that time if there was
more. So a job failing every minute is two messages an hour, not sixty. ERROR_ALERTS=false switches it off. Nothing
is sent unless PUSHOVER_USER_KEY and PUSHOVER_APP_TOKEN are set on the container."""
import logging
import os
import threading
import time

import pushover

SERVER = os.environ.get("APP_NAME", "DevinServer")
ON = os.environ.get("ERROR_ALERTS", "true").strip().lower() not in ("0", "false", "no", "off")
try:
    QUIET_SECONDS = max(1.0, float(os.environ.get("ERROR_ALERT_MINUTES", "") or 60)) * 60
except ValueError:
    QUIET_SECONDS = 3600.0
_SKIP = ("erroralerts", "urllib3", "requests")   # never report trouble with sending the report itself


def _describe(record):
    """One or two short lines: what the log said, and the exception behind it."""
    try:
        text = record.getMessage()
    except Exception:
        text = str(record.msg)
    lines = [" ".join(text.split())[:300]]
    if record.exc_info and record.exc_info[1] is not None:
        e = record.exc_info[1]
        lines.append(("%s: %s" % (type(e).__name__, " ".join(str(e).split())))[:200])
    return "\n".join(x for x in lines if x)


class Handler(logging.Handler):
    def __init__(self, label, send=None):
        super().__init__(level=logging.ERROR)
        self.label, self._send = label, send or pushover.send
        self._lock = threading.Lock()
        self._quiet_until, self._more, self._last = 0.0, 0, ""

    def emit(self, record):
        try:
            if record.name.split(".")[0] in _SKIP or not pushover.configured():
                return
            text = _describe(record)
            with self._lock:
                if time.time() < self._quiet_until:
                    self._more += 1
                    self._last = text
                    return
                self._quiet_until = time.time() + QUIET_SECONDS
                self._more = 0
            timer = threading.Timer(QUIET_SECONDS, self._summary)
            timer.daemon = True
            timer.start()
            self._post("%s: %s error" % (SERVER, self.label), text)
        except Exception:   # a problem here must never become a problem for the app
            pass

    def _summary(self):
        """At the end of the quiet time: say how much more went wrong, and stay quiet for as long again."""
        with self._lock:
            n, last = self._more, self._last
            self._more = 0
            if n:
                self._quiet_until = time.time() + QUIET_SECONDS
        if not n:
            return
        timer = threading.Timer(QUIET_SECONDS, self._summary)
        timer.daemon = True
        timer.start()
        mins = int(round(QUIET_SECONDS / 60))
        self._post("%s: %s, %d more error%s" % (SERVER, self.label, n, "" if n == 1 else "s"),
                   "In the last %s. The latest:\n%s" % ("hour" if mins == 60 else "%d minutes" % mins, last))

    def _post(self, title, text):
        def run():
            try:
                self._send(title, text + "\nThe container's log has the details.")
            except Exception as e:
                logging.getLogger("erroralerts").warning("Couldn't send the error alert: %s", e)
        threading.Thread(target=run, daemon=True, name="error-alert").start()


def install(label):
    """Call once at start, with the app's name as the alert should say it ("Music app")."""
    root = logging.getLogger()
    if not ON or any(isinstance(h, Handler) for h in root.handlers):
        return None
    handler = Handler(label)
    root.addHandler(handler)
    return handler
