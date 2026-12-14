"""Closed beta: ask the invite app whether a friend may use Games.

Set ACCESS_API_URL (e.g. http://192.168.3.5:8090/api/access) and ACCESS_API_KEY on the
container to turn it on. Without ACCESS_API_URL everyone with Plex access can sign in, as before.
The server owner is never checked."""
import os

import requests

ACCESS_API_URL = os.environ.get("ACCESS_API_URL", "").strip()
ACCESS_API_KEY = os.environ.get("ACCESS_API_KEY", "").strip()
APP = "games"
TIMEOUT = 6
RECHECK_SECONDS = 24 * 3600   # how often a signed-in friend is checked again
RETRY_SECONDS = 3600          # after the invite app couldn't be reached


class Unreachable(Exception):
    pass


def enabled():
    return bool(ACCESS_API_URL)


def allowed(username, email):
    """True or False from the invite app. Raises Unreachable if it can't answer."""
    try:
        r = requests.get(ACCESS_API_URL, params={"app": APP, "user": username or "", "email": email or ""},
                         headers={"Authorization": "Bearer " + ACCESS_API_KEY, "Accept": "application/json"},
                         timeout=TIMEOUT)
    except requests.RequestException:
        raise Unreachable("couldn't reach the invite app")
    if r.status_code == 403:
        raise Unreachable("the invite app refused ACCESS_API_KEY")
    if r.status_code != 200:
        raise Unreachable("the invite app answered %d" % r.status_code)
    try:
        return r.json().get("allowed") is True
    except ValueError:
        raise Unreachable("the invite app sent something unexpected")


def revoke(username, email):
    """Take this person off the invite app's list for this app (they deleted their account here), so signing in
    again needs a new invite. Other apps' access stays. True when it worked, None when the list isn't used."""
    if not enabled():
        return None
    try:
        r = requests.delete(ACCESS_API_URL, params={"app": APP, "user": username or "", "email": email or ""},
                            headers={"Authorization": "Bearer " + ACCESS_API_KEY, "Accept": "application/json"},
                            timeout=TIMEOUT)
    except requests.RequestException:
        return False
    return r.status_code == 200
