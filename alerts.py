"""Pushover messages to the admin's phone about the game servers (a crash, a new request). Sent in the background
so a slow Pushover never holds up a page. Nothing is sent unless PUSHOVER_USER_KEY and PUSHOVER_APP_TOKEN are set."""
import logging
import os
import threading

import pushover

SERVER = os.environ.get("APP_NAME", "DevinServer")
log = logging.getLogger("alerts")


def send(title, text, url=None, priority=0):
    if not pushover.configured():
        return

    def run():
        try:
            pushover.send("%s: %s" % (SERVER, title), text, priority=priority, url=url,
                          url_title="Open Games" if url else None)
        except pushover.PushoverError as e:
            log.warning("Couldn't send the alert: %s", e)
    threading.Thread(target=run, daemon=True, name="alert").start()
