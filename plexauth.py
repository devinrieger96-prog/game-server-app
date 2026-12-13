"""Sign in with Plex (the same PIN flow Seerr uses), and a check that the account
can reach this Plex server. The server owner becomes the app's admin."""
import os
import time
import urllib.parse

import requests

from db import DATA_DIR

PLEX_TOKEN = os.environ.get("PLEX_TOKEN", "").strip()
PLEX_URL = os.environ.get("PLEX_URL", "http://192.168.3.5:32400").rstrip("/")
PRODUCT = os.environ.get("APP_NAME", "DevinServer") + " Games"
TIMEOUT = 12

_machine_id = None


class PlexAuthError(Exception):
    pass


def _client_id():
    path = os.path.join(DATA_DIR, "plex_client_id")
    if not os.path.exists(path):
        import secrets
        with open(path, "w") as f:
            f.write("game-server-app-" + secrets.token_hex(12))
    with open(path) as f:
        return f.read().strip()


def _headers(token=None):
    h = {"Accept": "application/json", "X-Plex-Product": PRODUCT, "X-Plex-Client-Identifier": _client_id()}
    if token:
        h["X-Plex-Token"] = token
    return h


def configured():
    return bool(PLEX_TOKEN)


def _call(method, url, token=None, **kw):
    try:
        r = requests.request(method, url, headers=_headers(token), timeout=TIMEOUT, **kw)
    except requests.RequestException:
        raise PlexAuthError("Couldn't reach plex.tv. Try again in a minute.")
    return r


def create_pin():
    r = _call("POST", "https://plex.tv/api/v2/pins", params={"strong": "true"})
    if r.status_code not in (200, 201):
        raise PlexAuthError("plex.tv refused the sign-in (error %d)." % r.status_code)
    return r.json()


def auth_url(code, forward_url):
    q = urllib.parse.urlencode({
        "clientID": _client_id(), "code": code, "forwardUrl": forward_url,
        "context[device][product]": PRODUCT,
    })
    return "https://app.plex.tv/auth#?" + q


def wait_for_token(pin_id, code, tries=4):
    """Plex sends the person back right after they approve, but the token can lag a moment."""
    for i in range(tries):
        r = _call("GET", "https://plex.tv/api/v2/pins/%d" % int(pin_id), params={"code": code})
        if r.status_code == 200 and r.json().get("authToken"):
            return r.json()["authToken"]
        time.sleep(1)
    return None


def account(token):
    r = _call("GET", "https://plex.tv/api/v2/user", token)
    if r.status_code != 200:
        raise PlexAuthError("plex.tv didn't accept the sign-in. Try again.")
    j = r.json()
    return {"id": int(j["id"]), "username": j.get("username") or j.get("title") or j.get("email", "?"),
            "thumb": j.get("thumb") or "", "email": j.get("email") or ""}


def machine_id():
    global _machine_id
    if _machine_id:
        return _machine_id
    if not PLEX_TOKEN:
        raise PlexAuthError("PLEX_TOKEN isn't set on the container.")
    try:
        r = requests.get(PLEX_URL + "/identity", headers=_headers(PLEX_TOKEN), timeout=TIMEOUT)
        r.raise_for_status()
        _machine_id = r.json()["MediaContainer"]["machineIdentifier"]
    except (requests.RequestException, ValueError, KeyError):
        raise PlexAuthError("Couldn't reach your Plex server at %s." % PLEX_URL)
    return _machine_id


def server_access(token):
    """'owner', 'shared', or None for a Plex account that can't see this server."""
    mid = machine_id()
    r = _call("GET", "https://plex.tv/api/v2/resources", token, params={"includeHttps": 1})
    if r.status_code != 200:
        raise PlexAuthError("plex.tv didn't return your servers. Try again.")
    for res in r.json():
        if res.get("clientIdentifier") == mid:
            return "owner" if res.get("owned") else "shared"
    return None
