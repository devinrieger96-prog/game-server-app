"""Game servers: each one is its own Docker container, with its files in /servers/<slug>/data (the same folder on
the host is mounted into the game's container). Minecraft servers are made from itzg/minecraft-server, Valheim
from the community valheim-server image and Terraria from passivelemon/terraria-docker.

The panel keeps what each server should look like in its database. The container is made from that, and its
"spec" label holds a fingerprint of it, so when a setting, the whitelist or the image changes, the container is
made again the next time the server starts. The world is in the data folder, so nothing in it is lost."""
import hashlib
import json
import logging
import os
import re
import threading
import time

import alerts
import dockerapi
from db import connect, event

log = logging.getLogger("games")

SERVERS_DIR = os.environ.get("SERVERS_DIR", "/servers")
IMAGE = os.environ.get("MC_IMAGE", "itzg/minecraft-server").strip()
VALHEIM_IMAGE = os.environ.get("VALHEIM_IMAGE", "ghcr.io/community-valheim-tools/valheim-server").strip()
TERRARIA_IMAGE = os.environ.get("TERRARIA_IMAGE", "passivelemon/terraria-docker").strip()
SERVER_HOST = os.environ.get("SERVER_HOST", "192.168.3.5").strip()   # Unraid's LAN address
CF_API_KEY = os.environ.get("CF_API_KEY", "").strip()
PREFIX = "mc-"
LABEL = "game-server-app.server"
FIRST_PORT = int(os.environ.get("FIRST_PORT", "25565") or 25565)

# The games the panel can run. first_port: where new servers' ports start. stop_wait: seconds a server gets to
# save and shut down before Docker kills it. console: commands can be run on it from Manage.
GAMES = {
    "minecraft": {"name": "Minecraft", "prefix": "mc-", "first_port": FIRST_PORT, "stop_wait": 60, "console": True,
                  "about": "Java Edition: plain, Paper, modded or a whole modpack", "memory": 4},
    "valheim": {"name": "Valheim", "prefix": "valheim-",
                "first_port": int(os.environ.get("VALHEIM_FIRST_PORT", "2456") or 2456), "stop_wait": 120,
                "console": False, "about": "Viking survival for up to 10 players", "memory": 6},
    "terraria": {"name": "Terraria", "prefix": "terraria-",
                 "first_port": int(os.environ.get("TERRARIA_FIRST_PORT", "7777") or 7777), "stop_wait": 60,
                 "console": True, "about": "2D digging, building and boss fights", "memory": 2},
}
GAME_LIST = [(k, g["name"], g["about"]) for k, g in GAMES.items()]
# Valheim's world presets (the in-game "world modifiers" presets) and Terraria's world difficulties.
VALHEIM_PRESETS = [("normal", "Normal"), ("casual", "Casual"), ("easy", "Easy"), ("hard", "Hard"),
                   ("hardcore", "Hardcore"), ("immersive", "Immersive"), ("hammer", "Hammer (build freely)")]
TERRARIA_DIFFICULTIES = [("classic", "Classic"), ("expert", "Expert"), ("master", "Master"), ("journey", "Journey")]
TERRARIA_SIZES = [("small", "Small"), ("medium", "Medium"), ("large", "Large")]
WORLD_NAME = re.compile(r"^[A-Za-z0-9_-]{1,30}$")

KINDS = [
    ("PAPER", "Paper", "Vanilla Minecraft that runs faster, and takes plugins"),
    ("VANILLA", "Vanilla", "Plain Minecraft, exactly as Mojang makes it"),
    ("FABRIC", "Fabric", "For Fabric mods (add them in the mods folder)"),
    ("FORGE", "Forge", "For Forge mods (add them in the mods folder)"),
    ("NEOFORGE", "NeoForge", "For NeoForge mods (add them in the mods folder)"),
    ("MODRINTH", "Modrinth modpack", "Installs a whole modpack from modrinth.com"),
    ("CURSEFORGE", "CurseForge modpack", "Installs a whole modpack from curseforge.com"),
]
KIND_NAMES = {k: n for k, n, _ in KINDS}
JAVA = [("auto", "Pick for the version"), ("latest", "Newest Java"), ("java21", "Java 21"), ("java17", "Java 17"),
        ("java8", "Java 8")]
DIFFICULTIES = ["peaceful", "easy", "normal", "hard"]
MODES = ["survival", "creative", "adventure", "spectator"]
MC_NAME = re.compile(r"^[A-Za-z0-9_]{3,16}$")

# What the worker last saw for each server: {id: {"ping": {...} or None, "at": time, "container": {...}}}
STATE = {}
_locks = {}


def lock(server_id):
    return _locks.setdefault(server_id, threading.Lock())


def game_of(s):
    g = s["game"] if "game" in s.keys() else None
    return g if g in GAMES else "minecraft"


def game_name(s):
    return GAMES[game_of(s)]["name"]


def container_name(s):
    return GAMES[game_of(s)]["prefix"] + s["slug"]


def ports_of(s):
    """The host ports a server takes: Valheim uses its port and the next one (Steam's query port)."""
    p = int(s["port"])
    return {p, p + 1} if game_of(s) == "valheim" else {p}


def world_name(s):
    w = (s["world"] if "world" in s.keys() else "") or ""
    return w or (re.sub(r"[^A-Za-z0-9]", "", s["name"] or "")[:30] or "World")


def data_dir(s):
    return os.path.join(SERVERS_DIR, s["slug"], "data")


_host_dir = {}


def host_servers_dir():
    """The /servers folder as the host sees it: game containers are given their folder by its host path."""
    if "v" not in _host_dir:
        v = os.environ.get("HOST_SERVERS_DIR", "").strip()
        if not v:
            try:
                v = dockerapi.own_mount_source(SERVERS_DIR) or ""
            except dockerapi.DockerError:
                v = ""
        if v:
            _host_dir["v"] = v.rstrip("/")
        else:
            return "/mnt/user/appdata/game-servers"
    return _host_dir["v"]


def slugify(name):
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:30].strip("-")
    return s or "server"


def lines(text):
    return [x.strip() for x in re.split(r"[\n,]+", text or "") if x.strip()]


def java_for(s):
    """itzg image tag. Minecraft 1.20.5+ needs Java 21, 1.17 to 1.20.4 Java 17, older ones Java 8."""
    if s["java"] and s["java"] != "auto":
        return s["java"]
    m = re.match(r"^1\.(\d+)(?:\.(\d+))?", s["version"] or "")
    if not m:
        return "latest"
    minor, patch = int(m.group(1)), int(m.group(2) or 0)
    if (minor, patch) >= (20, 5):
        return "java21"
    if minor >= 17:
        return "java17"
    return "java8"


def image_for(s):
    g = game_of(s)
    if g == "valheim":
        return VALHEIM_IMAGE + ":latest"   # the image downloads the newest Valheim server itself
    if g == "terraria":
        v = (s["version"] or "LATEST").strip()
        return "%s:%s" % (TERRARIA_IMAGE, "latest" if v.upper() == "LATEST" else "terraria-" + v)
    return "%s:%s" % (IMAGE, java_for(s))


def whitelist_names(conn):
    return sorted({r["mc_name"] for r in conn.execute(
        "SELECT mc_name FROM users WHERE access = 'approved' AND mc_name IS NOT NULL AND mc_name != ''")}, key=str.lower)


def admin_names(conn):
    return [r["mc_name"] for r in conn.execute(
        "SELECT mc_name FROM users WHERE is_admin = 1 AND mc_name IS NOT NULL AND mc_name != ''")]


def _extra_env(s, env, keep=("UID", "GID")):
    for line in (s["extra_env"] or "").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            k = k.strip()
            if re.match(r"^[A-Z_][A-Z0-9_]*$", k) and k not in keep:
                env[k] = v.strip()
    return env


def _valheim_env(s):
    env = {
        "SERVER_NAME": s["name"], "WORLD_NAME": world_name(s), "SERVER_PASS": s["password"],
        "SERVER_PORT": str(s["port"]), "SERVER_PUBLIC": "false",   # not on the public list: friends come in by address
        "PUID": os.environ.get("PUID", "99"), "PGID": os.environ.get("PGID", "100"),
        "TZ": os.environ.get("TZ", "UTC"),
        "BACKUPS": "false",          # the panel makes its own backups
        "STATUS_HTTP": "false", "SUPERVISOR_HTTP": "false",
    }
    if s["difficulty"] in dict(VALHEIM_PRESETS) and s["difficulty"] != "normal":
        env["SERVER_ARGS"] = "-preset %s" % s["difficulty"]
    return _extra_env(s, env, keep=("PUID", "PGID", "SERVER_PORT"))


def _terraria_env(s):
    env = {
        "WORLDNAME": world_name(s),
        # Makes the world on the first start (and is ignored once it exists): 1 small, 2 medium, 3 large.
        "AUTOCREATE": {"small": "1", "medium": "2", "large": "3"}.get(s["world_size"], "2"),
        "DIFFICULTY": str(dict(zip([k for k, _ in TERRARIA_DIFFICULTIES], range(4))).get(s["difficulty"], 0)),
        "MAXPLAYERS": str(s["max_players"]), "PORT": "7777",
        "PUID": os.environ.get("PUID", "99"), "PGID": os.environ.get("PGID", "100"),
        "TZ": os.environ.get("TZ", "UTC"),
    }
    if s["password"]:
        env["PASSWORD"] = s["password"]
    if s["motd"]:
        env["MOTD"] = s["motd"]
    if s["seed"]:
        env["SEED"] = s["seed"]
    return _extra_env(s, env, keep=("PUID", "PGID", "PORT"))


def _env(s, conn):
    env = {
        "EULA": "TRUE", "TYPE": s["kind"], "VERSION": s["version"] or "LATEST",
        "MEMORY": "%dM" % int(float(s["memory_gb"]) * 1024),
        "UID": os.environ.get("PUID", "99"), "GID": os.environ.get("PGID", "100"),
        "TZ": os.environ.get("TZ", "UTC"),
        "DIFFICULTY": s["difficulty"], "MODE": s["gamemode"], "MAX_PLAYERS": str(s["max_players"]),
        "PVP": "true" if s["pvp"] else "false",
        "MOTD": s["motd"] or s["name"], "SERVER_NAME": s["name"],
        "ENABLE_RCON": "true", "SNOOPER_ENABLED": "false", "USE_AIKAR_FLAGS": "true",
        "STOP_SERVER_ANNOUNCE_DELAY": "5",
    }
    if s["seed"]:
        env["SEED"] = s["seed"]
    if s["kind"] == "MODRINTH":
        env["MODRINTH_MODPACK"] = s["modpack"]
        env.pop("VERSION")   # the modpack says which Minecraft it needs
    elif s["kind"] == "CURSEFORGE":
        env["TYPE"] = "AUTO_CURSEFORGE"
        env["CF_API_KEY"] = CF_API_KEY
        mp = s["modpack"]
        env["CF_PAGE_URL" if mp.startswith("http") else "CF_SLUG"] = mp
        env.pop("VERSION")
    if s["whitelist"]:
        names = sorted(set(whitelist_names(conn) + admin_names(conn) + lines(s["extra_players"])), key=str.lower)
        env.update(ENABLE_WHITELIST="true", ENFORCE_WHITELIST="true", WHITELIST=",".join(names),
                   EXISTING_WHITELIST_FILE="SYNCHRONIZE")
    else:
        env["ENABLE_WHITELIST"] = "false"
    ops = sorted(set(admin_names(conn) + lines(s["ops"])), key=str.lower)
    if ops:
        env.update(OPS=",".join(ops), EXISTING_OPS_FILE="SYNCHRONIZE")
    return _extra_env(s, env)


def spec(s, conn):
    g = game_of(s)
    root = "%s/%s" % (host_servers_dir(), s["slug"])
    if g == "valheim":
        env = _valheim_env(s)
        # Valheim tells clients its own port, so the ports inside and outside the container are the same.
        ports = {"%d/udp" % p: [{"HostPort": str(p)}] for p in sorted(ports_of(s))}
        # /opt/valheim keeps the downloaded server (about 1 GB), so a remade container doesn't download it again.
        binds = ["%s/data:/config" % root, "%s/server:/opt/valheim" % root]
        mem_limit = int(float(s["memory_gb"]) * 1024 ** 3)
        tty = False
        body_entry = None
    elif g == "terraria":
        env = _terraria_env(s)
        ports = {"7777/tcp": [{"HostPort": str(s["port"])}]}
        binds = ["%s/data:/opt/terraria/config" % root]
        # The image makes a "terraria" user with PUID/PGID, but stops if that group id is already taken (100 is
        # "users" in Debian, and Unraid's PGID is 100). Rename what's there first, then run the image's own start.
        body_entry = ["/bin/sh", "-c",
                      'g=$(getent group "$PGID" | cut -d: -f1); [ -n "$g" ] && [ "$g" != terraria ] && groupmod -n terraria "$g"; '
                      'u=$(getent passwd "$PUID" | cut -d: -f1); [ -n "$u" ] && [ "$u" != terraria ] && usermod -l terraria "$u"; '
                      'exec /opt/terraria/entrypoint.sh']
        mem_limit = int(float(s["memory_gb"]) * 1024 ** 3)
        tty = False
    else:
        body_entry = None
        env = _env(s, conn)
        ports = {"25565/tcp": [{"HostPort": str(s["port"])}]}
        binds = ["%s/data:/data" % root]
        mem_limit = int((float(s["memory_gb"]) * 1.25 + 1) * 1024 ** 3)
        tty = True   # the Minecraft image's console wants this
    body = {
        "Image": image_for(s),
        "Env": ["%s=%s" % kv for kv in sorted(env.items())],
        "Tty": tty, "OpenStdin": tty,
        "ExposedPorts": {k: {} for k in ports},
        "Labels": {LABEL: str(s["id"]), "game-server-app.name": s["name"],
                   "net.unraid.docker.icon": "https://raw.githubusercontent.com/devinrieger96-prog/game-server-app/main/static/icon.png"},
        "HostConfig": {
            "Binds": binds,
            "PortBindings": ports,
            "RestartPolicy": {"Name": "on-failure", "MaximumRetryCount": 3},
            "Memory": mem_limit,
            "LogConfig": {"Type": "json-file", "Config": {"max-size": "20m", "max-file": "2"}},
        },
    }
    if g != "minecraft":   # (kept out of Minecraft's spec, so its existing containers aren't made again)
        body["StopTimeout"] = GAMES[g]["stop_wait"]
        if body_entry:
            body["Entrypoint"] = body_entry
        body["Labels"]["game-server-app.game"] = g
    fp = hashlib.sha1(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]
    body["Labels"]["game-server-app.spec"] = fp
    return body, fp


def get(conn, sid):
    return conn.execute("SELECT * FROM servers WHERE id = ?", (sid,)).fetchone()


def _set(sid, **kw):
    conn = connect()
    try:
        conn.execute("UPDATE servers SET %s WHERE id = ?" % ", ".join("%s = ?" % k for k in kw),
                     list(kw.values()) + [sid])
        conn.commit()
    finally:
        conn.close()


def _ensure_container(s, conn, force_pull=False):
    """Make sure the container matches the settings and the newest downloaded image, making it again if not."""
    name = container_name(s)
    body, fp = spec(s, conn)
    image = body["Image"]
    have = dockerapi.image_id(image)
    if not have or force_pull:
        _set(s["id"], busy="Downloading %s" % game_name(s))
        dockerapi.pull(image)
        have = dockerapi.image_id(image)
    c = dockerapi.inspect(name)
    if c and (c.get("Config") or {}).get("Labels", {}).get("game-server-app.spec") == fp and c.get("Image") == have:
        return False
    if c:
        if (c.get("State") or {}).get("Running"):
            dockerapi.stop(name, wait=GAMES[game_of(s)]["stop_wait"])
        dockerapi.remove(name)
    os.makedirs(data_dir(s), exist_ok=True)
    folders = [os.path.join(SERVERS_DIR, s["slug"]), data_dir(s)]
    if game_of(s) == "valheim":
        folders.append(os.path.join(SERVERS_DIR, s["slug"], "server"))
        os.makedirs(folders[-1], exist_ok=True)
    for f in folders:
        try:
            os.chown(f, int(os.environ.get("PUID", "99")), int(os.environ.get("PGID", "100")))
        except OSError:
            pass
    dockerapi.create(name, body)
    _set(s["id"], restart_count=0)
    return bool(c)


def _job(sid, busy, fn):
    """Run a slow container job in the background, showing `busy` on the server meanwhile."""
    def run():
        with lock(sid):
            _set(sid, busy=busy)
            try:
                fn()
                _set(sid, setup_error=None)
            except Exception as e:
                msg = str(e)[:300]
                _set(sid, setup_error=msg)
                event(sid, "error", msg)
                log.error("%s: %s", busy, msg)
            finally:
                # Look at the container straight away, so the page shows "Starting" (or "Asleep") without
                # waiting for the next check.
                try:
                    conn = connect()
                    row = get(conn, sid)
                    conn.close()
                    STATE[sid] = {"container": dockerapi.inspect(container_name(row)) if row else None,
                                  "ping": None, "at": time.time()}
                except Exception:
                    STATE.pop(sid, None)
                _set(sid, busy=None)
    threading.Thread(target=run, daemon=True, name="job-%d" % sid).start()


def start(sid, by):
    def go():
        conn = connect()
        try:
            s = get(conn, sid)
            updated = _ensure_container(s, conn)
            _set(sid, busy="Starting")
            dockerapi.start(container_name(s))
            now = time.time()
            _set(sid, want="running", started_at=now, started_by=by, last_players_at=now)
            event(sid, "start", "Started by %s%s" % (by, " (with new settings)" if updated else ""))
        finally:
            conn.close()
    _set(sid, want="running")
    _job(sid, "Starting", go)


def stop(sid, by, kind="stop", text=None):
    def go():
        conn = connect()
        try:
            s = get(conn, sid)
            _set(sid, want="stopped")
            dockerapi.stop(container_name(s), wait=GAMES[game_of(s)]["stop_wait"])
            event(sid, kind, text or "Stopped by %s" % by)
        finally:
            conn.close()
    _set(sid, want="stopped")
    _job(sid, "Stopping", go)


def restart(sid, by):
    def go():
        conn = connect()
        try:
            s = get(conn, sid)
            _set(sid, want="stopped")
            dockerapi.stop(container_name(s), wait=GAMES[game_of(s)]["stop_wait"])
            _ensure_container(s, conn)
            _set(sid, busy="Starting")
            dockerapi.start(container_name(s))
            now = time.time()
            _set(sid, want="running", started_at=now, started_by=by, last_players_at=now)
            event(sid, "start", "Restarted by %s" % by)
        finally:
            conn.close()
    _job(sid, "Restarting", go)


def setup(sid, by, start_after=True, before=None):
    """A new server: download the image and make its container, then start it so Minecraft installs.
    before(server) runs first (putting another server's backup in its folder)."""
    def go():
        conn = connect()
        try:
            s = get(conn, sid)
            if before:
                _set(sid, busy="Copying the world")
                before(s)
            _ensure_container(s, conn)
            event(sid, "setup", "Set up by %s" % by)
            if start_after:
                _set(sid, busy="Starting")
                dockerapi.start(container_name(s))
                now = time.time()
                _set(sid, want="running", started_at=now, started_by=by, last_players_at=now)
        finally:
            conn.close()
    _job(sid, "Setting up", go)


def update(sid, by):
    """Download the newest image and make the container again. A running server restarts on it."""
    def go():
        conn = connect()
        try:
            s = get(conn, sid)
            c = dockerapi.inspect(container_name(s))
            was_running = bool(c and (c.get("State") or {}).get("Running"))
            _ensure_container(s, conn, force_pull=True)
            event(sid, "update", "Updated by %s" % by)
            if was_running:
                _set(sid, busy="Starting")
                dockerapi.start(container_name(s))
                _set(sid, want="running", started_at=time.time(), last_players_at=time.time())
        finally:
            conn.close()
    _job(sid, "Updating", go)


def delete(sid, keep_files=True):
    conn = connect()
    try:
        s = get(conn, sid)
        dockerapi.remove(container_name(s))
        if not keep_files:
            import shutil
            shutil.rmtree(os.path.join(SERVERS_DIR, s["slug"]), ignore_errors=True)
        conn.execute("DELETE FROM seen WHERE server_id = ?", (sid,))
        conn.execute("DELETE FROM servers WHERE id = ?", (sid,))
        conn.commit()
    finally:
        conn.close()
    STATE.pop(sid, None)


def rcon(s, command):
    """Run a console command on a running server and return its answer. Terraria's console has no way to answer
    back, so its answer shows in the log; Valheim's server has no console."""
    g = game_of(s)
    if g == "terraria":
        return dockerapi.exec_run(container_name(s), ["inject", command])
    if g == "valheim":
        raise dockerapi.DockerError("Valheim servers don't take console commands.")
    return dockerapi.exec_run(container_name(s), ["rcon-cli", command])


def save_now(s):
    """Before a backup of a running server: have the game write everything to disk. Returns a function that
    undoes anything that needs undoing afterwards."""
    g = game_of(s)
    if g == "minecraft":
        rcon(s, "save-off")
        try:
            rcon(s, "save-all flush")
        except dockerapi.DockerError:
            # Saving is paused by now. Don't leave it that way when the backup is called off.
            try:
                rcon(s, "save-on")
            except dockerapi.DockerError:
                pass
            raise
        time.sleep(3)
        return lambda: rcon(s, "save-on")
    if g == "terraria":
        rcon(s, "save")
        time.sleep(5)
    # Valheim saves by itself every 30 minutes (and writes a new file, then swaps it in), so a copy is safe.
    return lambda: None


def whitelist_live(name, add=True):
    """Add or take someone off the whitelist of every running server now (the settings catch up on next start)."""
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM servers WHERE whitelist = 1 AND game = 'minecraft'").fetchall()
    finally:
        conn.close()
    for s in rows:
        st = STATE.get(s["id"]) or {}
        if not st.get("ping"):
            continue
        try:
            rcon(s, "whitelist %s %s" % ("add" if add else "remove", name))
            if not add:
                rcon(s, "kick %s You're no longer on this server's whitelist" % name)
        except dockerapi.DockerError as e:
            log.warning("whitelist change on %s failed: %s", s["name"], e)


def used_ports(conn, but=None):
    """{port: server name} for every port the servers take (but one server, when editing it)."""
    used = {}
    for r in conn.execute("SELECT * FROM servers"):
        if r["id"] != but:
            for p in ports_of(r):
                used[p] = r["name"]
    return used


def next_port(conn, game="minecraft"):
    used = used_ports(conn)
    p = GAMES.get(game, GAMES["minecraft"])["first_port"]
    width = 2 if game == "valheim" else 1
    while any(p + i in used for i in range(width)):
        p += width
    return p


def status(s):
    """(key, label) for a server: online, starting, asleep, crashed, busy, failed."""
    st = STATE.get(s["id"]) or {}
    c = st.get("container")
    if s["busy"]:
        return "busy", s["busy"] + "…"
    if s["setup_error"] and not c:
        return "failed", "Couldn't set up"
    if not c:
        return "asleep", "Asleep"
    state = c.get("State") or {}
    if state.get("Running") or state.get("Restarting"):
        if st.get("ping"):
            return "online", "Online"
        return "starting", "Starting…"
    if s["want"] == "running" and state.get("ExitCode"):
        return "crashed", "Crashed"
    return "asleep", "Asleep"


def ping_target(s, c):
    """Where to ask the server who's online: its address on Docker's network, else Unraid's LAN address."""
    if game_of(s) != "minecraft":
        return SERVER_HOST, s["port"]
    nets = ((c or {}).get("NetworkSettings") or {}).get("Networks") or {}
    for n in nets.values():
        if n.get("IPAddress"):
            return n["IPAddress"], 25565
    return SERVER_HOST, s["port"]


def view(s, conn=None):
    """Everything the pages show about a server."""
    key, label = status(s)
    st = STATE.get(s["id"]) or {}
    p = st.get("ping") or {}
    g = game_of(s)
    if g != "minecraft":
        v = (p.get("version") or "")
        if not v and g == "terraria" and (s["version"] or "LATEST") != "LATEST":
            v = s["version"]
        return {
            "id": s["id"], "slug": s["slug"], "name": s["name"], "about": s["about"], "status": key, "label": label,
            "game": g, "game_name": GAMES[g]["name"], "kind": GAMES[g]["name"], "version": v, "modpack": "",
            "online": p.get("online", 0), "max": p.get("max") or (10 if g == "valheim" else s["max_players"]),
            "names": p.get("names") or [], "port": s["port"], "idle": s["idle_minutes"], "hidden": s["hidden"],
            "error": s["setup_error"], "memory": s["memory_gb"], "whitelist": 0, "password": s["password"],
            "world": world_name(s), "console": GAMES[g]["console"],
        }
    return {
        "id": s["id"], "slug": s["slug"], "name": s["name"], "about": s["about"], "status": key, "label": label,
        "kind": "" if (p.get("version") or "").startswith(KIND_NAMES.get(s["kind"], "?")) else KIND_NAMES.get(s["kind"], s["kind"]),
        "version": p.get("version") or (
            "" if s["kind"] in ("MODRINTH", "CURSEFORGE") else ("Latest" if s["version"] == "LATEST" else s["version"])),
        "modpack": s["modpack"], "online": p.get("online", 0), "max": p.get("max") or s["max_players"],
        "names": p.get("names") or [], "port": s["port"], "idle": s["idle_minutes"], "hidden": s["hidden"],
        "error": s["setup_error"], "memory": s["memory_gb"], "whitelist": s["whitelist"],
        "game": "minecraft", "game_name": "Minecraft", "password": "", "world": "", "console": True,
    }


def alert_crash(s, text):
    alerts.send("%s crashed" % s["name"], text)
