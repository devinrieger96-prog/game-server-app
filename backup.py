"""Nightly copy of the app's database (people, servers and their settings, requests; the worlds have their own backups in worldbackup.py).

Copies go to /config/backups (BACKUP_DIR), one per day, and the newest BACKUP_KEEP (14) are kept.
SQLite's own backup is used, so the copy is consistent even while people are using the app.
To restore one: stop the container, copy it over /config/games.db, and start it again.
Works the same way as the music app's backups.
"""
import datetime as dt
import glob
import logging
import os
import sqlite3
import threading
import time

from db import DATA_DIR, DB_PATH

log = logging.getLogger("games.backup")
BACKUP_DIR = os.environ.get("BACKUP_DIR", os.path.join(DATA_DIR, "backups"))
KEEP = int(os.environ.get("BACKUP_KEEP", "14") or 14)
PREFIX = "games"
_last = {"at": None, "error": None, "path": None, "size": 0}


def _copies():
    return sorted(glob.glob(os.path.join(BACKUP_DIR, PREFIX + "-*.db")))


def run():
    """Make today's copy now (replacing an earlier one from today) and drop the oldest ones."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    path = os.path.join(BACKUP_DIR, "%s-%s.db" % (PREFIX, dt.date.today().isoformat()))
    tmp = path + ".part"
    src = sqlite3.connect(DB_PATH, timeout=30)
    try:
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst, pages=2000, sleep=0.05)  # in steps, so people using the app aren't held up
        finally:
            dst.close()
    finally:
        src.close()
    os.replace(tmp, path)
    for old in _copies()[:-KEEP]:
        try:
            os.remove(old)
        except OSError:
            pass
    _last.update(at=time.time(), error=None, path=path, size=os.path.getsize(path))
    log.info("backed up the database to %s", path)
    return path


def last():
    """{"at", "error", "path", "size", "count"} for the admin page."""
    out = dict(_last)
    copies = _copies()
    out["count"] = len(copies)
    if not out["at"] and copies:
        out["path"] = copies[-1]
        out["at"] = os.path.getmtime(copies[-1])
        out["size"] = os.path.getsize(copies[-1])
    return out


def _loop():
    time.sleep(120)  # let the app start first
    while True:
        copies = _copies()
        newest = os.path.getmtime(copies[-1]) if copies else 0
        if time.time() - newest >= 23 * 3600:
            try:
                run()
            except Exception as e:
                _last["error"] = str(e)[:200]
                log.warning("database backup failed: %s", e)
        time.sleep(3600)


def start():
    if os.environ.get("NO_WORKER") or os.environ.get("BACKUP", "true").lower() in ("0", "false", "no"):
        return
    threading.Thread(target=_loop, name="backup", daemon=True).start()
