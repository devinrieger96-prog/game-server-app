"""Backups of each game server's files (the world, settings and mods), as .tar.gz files in /backups/<slug>.

Made every day at BACKUP_HOUR (4 am) for servers that were played since their last backup, and kept for
WORLD_BACKUP_KEEP (7) copies per server. While a Minecraft server is running, it's told to write everything to disk
and pause saving until the copy is made, so the copy is never half-written. Terraria is told to save first;
Valheim saves to a new file and swaps it in, so its files are always whole."""
import datetime as dt
import glob
import logging
import os
import shutil
import tarfile

import dockerapi
import games

log = logging.getLogger("games.backup")
BACKUPS_DIR = os.environ.get("BACKUPS_DIR", "/backups")
KEEP = max(1, int(os.environ.get("WORLD_BACKUP_KEEP", "7") or 7))
SKIP = {"logs", "crash-reports", ".cache", "debug"}


def folder(s):
    return os.path.join(BACKUPS_DIR, s["slug"])


def listing(s):
    """[{"name", "size", "at"}], newest first."""
    out = []
    for p in sorted(glob.glob(os.path.join(folder(s), "*.tar.gz")), reverse=True):
        try:
            out.append({"name": os.path.basename(p), "size": os.path.getsize(p), "at": os.path.getmtime(p)})
        except OSError:
            pass
    return out


def path_of(s, name):
    name = os.path.basename(name or "")
    p = os.path.join(folder(s), name)
    if not name.endswith(".tar.gz") or not os.path.isfile(p):
        return None
    return p


def _running(s):
    return bool((games.STATE.get(s["id"]) or {}).get("ping"))


def run(s, why="manual"):
    """Make a backup now. Returns its path."""
    src = games.data_dir(s)
    if not os.path.isdir(src):
        raise FileNotFoundError("This server has no files yet. Start it once first.")
    os.makedirs(folder(s), exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y-%m-%d-%H%M")
    path = os.path.join(folder(s), "%s-%s.tar.gz" % (s["slug"], stamp))
    live = _running(s)
    after = None
    if live:
        try:
            after = games.save_now(s)
        except dockerapi.DockerError as e:
            log.warning("couldn't pause saving on %s: %s", s["name"], e)
            live = False
    try:
        tmp = path + ".part"
        with tarfile.open(tmp, "w:gz", compresslevel=6) as tar:
            for name in sorted(os.listdir(src)):
                if name in SKIP:
                    continue
                tar.add(os.path.join(src, name), arcname=name,
                        filter=lambda ti: None if ti.name.endswith(("session.lock", ".tmp")) else ti)
        os.replace(tmp, path)
    finally:
        if live and after:
            try:
                after()
            except dockerapi.DockerError:
                pass
        if os.path.exists(path + ".part"):
            os.remove(path + ".part")
    for old in sorted(glob.glob(os.path.join(folder(s), "*.tar.gz")))[:-KEEP]:
        try:
            os.remove(old)
        except OSError:
            pass
    log.info("backed up %s to %s (%s)", s["name"], path, why)
    return path


def restore(s, name):
    """Put a backup back. The server must be stopped. The files it replaces are kept in data.before-restore
    until the next restore."""
    p = path_of(s, name)
    if not p:
        raise FileNotFoundError("That backup isn't there any more.")
    src = games.data_dir(s)
    keep = src + ".before-restore"
    if os.path.exists(keep):
        shutil.rmtree(keep)
    if os.path.exists(src):
        os.rename(src, keep)
    os.makedirs(src)
    with tarfile.open(p, "r:gz") as tar:
        tar.extractall(src, filter="data")
    uid, gid = int(os.environ.get("PUID", "99")), int(os.environ.get("PGID", "100"))
    for root, dirs, files in os.walk(src):
        for n in dirs + files:
            try:
                os.lchown(os.path.join(root, n), uid, gid)
            except OSError:
                pass


def restore_into(src, name, dest):
    """Unpack `src`'s backup `name` into the new server `dest`'s empty folder (a copy of the world to play on)."""
    p = path_of(src, name)
    if not p:
        raise FileNotFoundError("That backup isn't there any more.")
    target = games.data_dir(dest)
    if os.path.isdir(target) and os.listdir(target):
        raise FileExistsError("The new server's folder isn't empty, so the backup wasn't put in it.")
    os.makedirs(target, exist_ok=True)
    with tarfile.open(p, "r:gz") as tar:
        tar.extractall(target, filter="data")
    _own(target)


def _own(top):
    uid, gid = int(os.environ.get("PUID", "99")), int(os.environ.get("PGID", "100"))
    for root, dirs, files in os.walk(top):
        for n in [""] + dirs + files:
            try:
                os.lchown(os.path.join(root, n) if n else root, uid, gid)
            except OSError:
                pass


def remove(s, name):
    p = path_of(s, name)
    if p:
        os.remove(p)


def needs_daily(s):
    """Played (or running) since the newest backup."""
    b = listing(s)
    if not b:
        return os.path.isdir(games.data_dir(s))
    newest = b[0]["at"]
    return _running(s) or (s["last_players_at"] or 0) > newest or (s["started_at"] or 0) > newest
