"""Who's on a Valheim or Terraria server, read from its log.

Minecraft answers the server list ping (mcping.py), but these two don't have anything like it that works on a
private server: Valheim only answers Steam's queries when it's on the public list, and Terraria logs every
connection to its port, so knocking on it would fill the log. Both write to their log when the world is ready
and when someone joins or leaves, so the worker reads the new lines every check.

Valheim's log is the less exact of the two: it says "Connections N" every so often, which is the true count,
and the names come from the "Got character ZDOID from <name>" line written when someone's character appears."""
import calendar
import re
import time

import dockerapi

# server id -> what's been read so far from the container's current run
_W = {}

TS = re.compile(r"^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d+))?Z$")

V_READY = re.compile(r"Game server connected|Session \".*\" with join code|Opened Steam server")
V_VERSION = re.compile(r"Valheim version: ?l?-?([0-9][\w.]*)")
V_HELLO = re.compile(r"(?:Got handshake from client|Got connection SteamID) (\d+)")
V_BYE = re.compile(r"(?:Closing socket|Peer) (\d+)(?: has wrong password)?")
V_CHAR = re.compile(r"Got character ZDOID from (.+?) : (-?\d+):(-?\d+)")
V_COUNT = re.compile(r"Connections (\d+) ZDOS")

T_READY = re.compile(r"^Server started")
T_VERSION = re.compile(r"^Terraria version: ?(\S+)")
T_JOIN = re.compile(r"^(.+?)(?: \([\d.:a-fA-F\[\]]+\))? has joined\.?$")
T_LEAVE = re.compile(r"^(.+?)(?: \([\d.:a-fA-F\[\]]+\))? has left\.?$")


def _epoch(ts):
    """A Docker log timestamp (RFC 3339 with nanoseconds, UTC) as a Unix time, or None."""
    m = TS.match(ts or "")
    if not m:
        return None
    y, mo, d, h, mi, s, frac = m.groups()
    t = calendar.timegm((int(y), int(mo), int(d), int(h), int(mi), int(s), 0, 0, 0))
    return t + (float("0." + frac) if frac else 0.0)


def _fresh(started):
    return {"started": started, "last": 0.0, "ready": False, "version": "", "ids": {}, "pending": [],
            "names": [], "count": None}


def _valheim(w, text):
    if V_READY.search(text):
        w["ready"] = True
    m = V_VERSION.search(text)
    if m:
        w["version"] = m.group(1)
    m = V_HELLO.search(text)
    if m:
        w["ids"].setdefault(m.group(1), None)
        w["pending"].append(m.group(1))
        w["count"] = None   # changed since the last count: go by who's come and gone until the next one
        return
    m = V_CHAR.search(text)
    if m:
        name, a, b = m.group(1).strip(), m.group(2), m.group(3)
        if (a, b) == ("0", "0"):   # written when a character dies
            return
        if name not in w["ids"].values():
            sid = w["pending"].pop(0) if w["pending"] else "name:" + name
            w["ids"][sid] = name
        return
    m = V_BYE.search(text)
    if m and ("Closing socket" in text or "wrong password" in text):
        w["ids"].pop(m.group(1), None)
        w["count"] = None
        if m.group(1) in w["pending"]:
            w["pending"].remove(m.group(1))
        return
    m = V_COUNT.search(text)
    if m:
        w["count"] = int(m.group(1))
        if w["count"] == 0:
            w["ids"].clear()
            w["pending"] = []


def _terraria(w, text):
    text = re.sub(r"^(?::\s*)+", "", text.strip())
    if T_READY.search(text):
        w["ready"] = True
    m = T_VERSION.search(text)
    if m:
        w["version"] = m.group(1)
        return
    m = T_JOIN.match(text)
    if m:
        if m.group(1) not in w["names"]:
            w["names"].append(m.group(1))
        return
    m = T_LEAVE.match(text)
    if m and m.group(1) in w["names"]:
        w["names"].remove(m.group(1))


def check(s, c, game, container_name):
    """{"online", "max", "names", "version"} once the world is ready, else None. c = the container's details."""
    state = (c or {}).get("State") or {}
    if not state.get("Running"):
        _W.pop(s["id"], None)
        return None
    started = state.get("StartedAt") or ""
    w = _W.get(s["id"])
    if not w or w["started"] != started:
        w = _W[s["id"]] = _fresh(started)
    since = int(w["last"]) if w["last"] else int(_epoch(started[:19] + "Z") or time.time() - 3600)
    raw = dockerapi.logs(container_name, tail=5000, since=since, timestamps=True)
    for line in raw.splitlines():
        ts, _, text = line.partition(" ")
        t = _epoch(ts)
        if t is None or t <= w["last"]:
            continue
        w["last"] = t
        (_valheim if game == "valheim" else _terraria)(w, text)
    if not w["ready"]:
        return None
    if game == "valheim":
        names = sorted({n for n in w["ids"].values() if n}, key=str.lower)
        online = w["count"] if w["count"] is not None else len(w["ids"])
        if online < len(names):   # the count is the true number
            names = names[:online]
        return {"online": online, "max": 10, "names": names, "version": w["version"]}
    names = sorted(w["names"], key=str.lower)
    return {"online": len(names), "max": int(s["max_players"]), "names": names, "version": w["version"]}


def forget(sid):
    _W.pop(sid, None)
