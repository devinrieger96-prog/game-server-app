"""Tailscale: how friends reach the game servers without opening ports on the router.

Tailscale runs once on Unraid (the Tailscale plugin). The game servers publish their ports on the Unraid machine,
so anyone who can reach that machine over Tailscale can join. Friends don't join your tailnet: the Unraid machine
is *shared* with them (Tailscale's device sharing), so they see that one machine and nothing else of yours.

With TAILSCALE_API_KEY set (an API access token from login.tailscale.com/admin/settings/keys), the app makes the
share invite for each approved player itself and shows them the link. Without it, it shows the address and you
share the machine by hand in the Tailscale admin console."""
import os
import time

import requests

API = os.environ.get("TAILSCALE_API_URL", "").strip().rstrip("/") or "https://api.tailscale.com/api/v2"
API_KEY = os.environ.get("TAILSCALE_API_KEY", "").strip()
TAILNET = os.environ.get("TAILSCALE_TAILNET", "").strip() or "-"
TIMEOUT = 15
_cache = {"at": 0, "devices": None}


class TailscaleError(Exception):
    pass


def configured():
    return bool(API_KEY)


def _call(method, path, **kw):
    try:
        r = requests.request(method, API + path, headers={"Authorization": "Bearer " + API_KEY,
                                                          "Accept": "application/json"}, timeout=TIMEOUT, **kw)
    except requests.RequestException as e:
        raise TailscaleError("Can't reach Tailscale (%s)." % type(e).__name__) from e
    if r.status_code in (401, 403):
        raise TailscaleError("Tailscale didn't accept TAILSCALE_API_KEY. API keys expire after at most 90 days: "
                             "make a new one at login.tailscale.com/admin/settings/keys.")
    if r.status_code >= 400:
        try:
            msg = r.json().get("message") or ""
        except ValueError:
            msg = r.text[:200]
        raise TailscaleError("Tailscale answered %d: %s" % (r.status_code, msg))
    return r.json() if r.content else None


_key_cache = {"at": 0, "value": None}
WARN_DAYS = int(os.environ.get("TAILSCALE_KEY_WARN_DAYS", "14") or 14)


def key_id():
    """The key's id from the token itself: tskey-api-<id>-<secret>."""
    if not API_KEY.startswith("tskey-api-"):
        return None
    return API_KEY[len("tskey-api-"):].split("-")[0] or None


def key_status(fresh=False):
    """{"expires": datetime or None, "days": whole days left or None, "error": text or None}, checked with
    Tailscale at most every 6 hours. A key Tailscale refuses counts as expired (days = 0)."""
    import datetime as dt
    if not configured():
        return None
    if not fresh and _key_cache["value"] is not None and time.time() - _key_cache["at"] < 6 * 3600:
        return _key_cache["value"]
    out = {"expires": None, "days": None, "error": None}
    kid = key_id()
    try:
        if not kid:
            raise TailscaleError("TAILSCALE_API_KEY doesn't look like an API access token (tskey-api-…).")
        k = _call("GET", "/tailnet/%s/keys/%s" % (TAILNET, kid)) or {}
        if k.get("expires"):
            exp = dt.datetime.fromisoformat(k["expires"].replace("Z", "+00:00"))
            out["expires"] = exp
            out["days"] = max(0, int((exp - dt.datetime.now(dt.timezone.utc)).total_seconds() // 86400))
    except TailscaleError as e:
        out["error"] = str(e)
        if "didn't accept" in str(e):
            out["days"] = 0
    _key_cache.update(at=time.time(), value=out)
    return out


def devices(fresh=False):
    """The tailnet's machines: [{"id", "name", "hostname", "ipv4", "dns", "online"}]."""
    if not fresh and _cache["devices"] is not None and time.time() - _cache["at"] < 300:
        return _cache["devices"]
    out = []
    for d in (_call("GET", "/tailnet/%s/devices" % TAILNET) or {}).get("devices") or []:
        addrs = d.get("addresses") or []
        out.append({"id": d.get("nodeId") or d.get("id"), "name": (d.get("name") or "").rstrip("."),
                    "hostname": d.get("hostname") or "",
                    "ipv4": next((a for a in addrs if "." in a), ""),
                    "dns": (d.get("name") or "").rstrip("."),
                    "online": bool(d.get("connectedToControl"))})
    out.sort(key=lambda d: d["hostname"].lower())
    _cache.update(at=time.time(), devices=out)
    return out


def device(device_id):
    for d in devices():
        if d["id"] == device_id:
            return d
    return None


def invite(device_id, email=None):
    """A one-time share invite for the machine. Tailscale emails it to `email` too when one is given.
    Returns (invite id, invite link)."""
    body = [{"multiUse": False, "allowExitNode": False}]
    if email:
        body[0]["email"] = email
    res = _call("POST", "/device/%s/device-invites" % device_id, json=body)
    if not res:
        raise TailscaleError("Tailscale didn't send an invite back.")
    inv = res[0]
    return str(inv.get("id")), inv.get("inviteUrl") or ""


def invite_accepted(invite_id):
    try:
        return bool((_call("GET", "/device-invites/%s" % invite_id) or {}).get("accepted"))
    except TailscaleError:
        return False


def delete_invite(invite_id):
    try:
        _call("DELETE", "/device-invites/%s" % invite_id)
    except TailscaleError:
        pass
