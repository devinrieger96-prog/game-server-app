"""Phone notifications through Pushover (https://pushover.net). The same file is in every app, and every app reads
the same two variables: PUSHOVER_USER_KEY (your user key) and PUSHOVER_APP_TOKEN (the token of an application you
create at pushover.net/apps/build)."""
import os

import requests

API_URL = os.environ.get("PUSHOVER_API_URL", "").strip() or "https://api.pushover.net/1/messages.json"
TIMEOUT = 15


class PushoverError(Exception):
    pass


def keys():
    return os.environ.get("PUSHOVER_USER_KEY", "").strip(), os.environ.get("PUSHOVER_APP_TOKEN", "").strip()


def configured():
    return all(keys())


def send(title, message, priority=0, url=None, url_title=None):
    """Send one notification. priority 0 is a normal one, 1 gets past the phone's quiet hours. Raises PushoverError
    with a line that can be shown on a page."""
    user, token = keys()
    if not (user and token):
        raise PushoverError("PUSHOVER_USER_KEY and PUSHOVER_APP_TOKEN are not set.")
    data = {"token": token, "user": user, "title": str(title)[:250], "message": str(message)[:1024] or "-",
            "priority": max(-2, min(1, int(priority)))}
    if url:
        data["url"] = str(url)[:512]
        if url_title:
            data["url_title"] = str(url_title)[:100]
    try:
        r = requests.post(API_URL, data=data, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise PushoverError("Can't reach Pushover (%s)" % type(e).__name__) from e
    if r.status_code == 200:
        return
    try:
        why = "; ".join(str(x) for x in r.json().get("errors") or [])
    except ValueError:
        why = ""
    raise PushoverError("Pushover turned the message down (%d)%s" % (r.status_code, ": " + why if why else ""))
