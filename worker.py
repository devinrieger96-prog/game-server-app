"""The background loop: every 20 seconds it looks at each game server, asks who's online, puts idle servers to
sleep, notices crashes (and tells the admin through Pushover), and once a day makes world backups and downloads
the newest game images so servers update the next time they start."""
import datetime as dt
import logging
import os
import threading
import time

import alerts
import dockerapi
import games
import logwatch
import mcping
import tailscale
import worldbackup
from db import connect, event, get_setting, set_setting

log = logging.getLogger("games.worker")
TICK = 20
BACKUP_HOUR = int(os.environ.get("BACKUP_HOUR", "4") or 4)
AUTO_UPDATE = os.environ.get("AUTO_UPDATE", "true").strip().lower() not in ("0", "false", "no", "off")
WORLD_BACKUPS = os.environ.get("WORLD_BACKUPS", "true").strip().lower() not in ("0", "false", "no", "off")
HISTORY_DAYS = 30        # days of the players-on chart kept
_crash_noted = {}
_online_before = {}
_pruned = [0]


def _join_alert(s, names, p):
    """Pushover: someone joined a server (switched on under Manage, Phone notifications)."""
    who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    others = [n for n in p["names"] if n not in names]
    text = "%s joined %s." % (who, s["name"])
    if others:
        text += " Also on: %s." % ", ".join(others)
    alerts.send("%s joined %s" % (who, s["name"]), text)


def _check_server(conn, s):
    sid = s["id"]
    name = games.container_name(s)
    c = dockerapi.inspect(name)
    st = games.STATE.setdefault(sid, {})
    st["container"] = c
    st["at"] = time.time()
    if s["busy"] or not c:
        st["ping"] = None
        return
    state = c.get("State") or {}
    now = time.time()
    if state.get("Running"):
        game = games.game_of(s)
        if game == "minecraft":
            host, port = games.ping_target(s, c)
            p = mcping.ping(host, port, timeout=2)
            if p is None and host != games.SERVER_HOST:   # not on the same Docker network as this app
                p = mcping.ping(games.SERVER_HOST, s["port"], timeout=2)
        else:   # Valheim and Terraria: read from the log
            p = logwatch.check(s, c, game, name)
        st["ping"] = p
        _crash_noted.pop(sid, None)
        if s["want"] != "running":   # started outside the panel (Unraid's Docker page)
            conn.execute("UPDATE servers SET want = 'running', started_at = ?, last_players_at = ? WHERE id = ?",
                         (now, now, sid))
        if p is not None:
            hour = int(now) // 3600 * 3600
            conn.execute("INSERT INTO player_hours (server_id, hour, peak) VALUES (?,?,?) ON CONFLICT(server_id, hour) "
                         "DO UPDATE SET peak = MAX(peak, excluded.peak)", (sid, hour, int(p["online"] or 0)))
            if now - _pruned[0] > 3600:
                conn.execute("DELETE FROM player_hours WHERE hour < ?", (now - HISTORY_DAYS * 86400,))
                _pruned[0] = now
        if p and p["names"]:
            known = sid in _online_before   # right after the app starts, everyone on is already on: don't announce them
            before = _online_before.get(sid, set())
            joined = []
            for n in p["names"]:
                conn.execute("INSERT INTO seen (server_id, name, first_seen, last_seen) VALUES (?,?,?,?) "
                             "ON CONFLICT(server_id, name) DO UPDATE SET last_seen = excluded.last_seen",
                             (sid, n, now, now))
                if n not in before:
                    event(sid, "join", "%s joined" % n, conn)
                    joined.append(n)
            _online_before[sid] = set(p["names"])
            if joined and known and get_setting("join_alerts") == "1":
                _join_alert(s, joined, p)
        elif p is not None:
            _online_before[sid] = set()
        if p and p["online"]:
            conn.execute("UPDATE servers SET last_players_at = ? WHERE id = ?", (now, sid))
        elif p and s["idle_minutes"] and s["want"] == "running":
            quiet_since = max(s["last_players_at"] or 0, s["started_at"] or 0)
            if now - quiet_since > s["idle_minutes"] * 60:
                conn.commit()
                games.stop(sid, "panel", kind="sleep",
                           text="Went to sleep after %d minutes with nobody on" % s["idle_minutes"])
        restarts = int(state.get("RestartCount") or c.get("RestartCount") or 0)
        if restarts < (s["restart_count"] or 0):
            # Docker counts from zero again each time the container is started by hand. Follow it down, or the
            # next crashes go unnoticed until they pass the old count.
            conn.execute("UPDATE servers SET restart_count = ? WHERE id = ?", (restarts, sid))
        elif restarts > (s["restart_count"] or 0):
            conn.execute("UPDATE servers SET restart_count = ? WHERE id = ?", (restarts, sid))
            event(sid, "crash", "Crashed and was restarted", conn)
            games.alert_crash(s, "%s stopped unexpectedly and Docker restarted it (restart %d of 3)." % (s["name"], restarts))
    else:
        st["ping"] = None
        _online_before.pop(sid, None)
        code = state.get("ExitCode") or 0
        if s["want"] == "running" and not state.get("Restarting"):
            if code and not _crash_noted.get(sid):
                _crash_noted[sid] = True
                event(sid, "crash", "Crashed (exit code %s) and didn't come back" % code, conn)
                games.alert_crash(s, "%s crashed and is down (exit code %s). Manage has its log." % (s["name"], code))
            elif not code:
                conn.execute("UPDATE servers SET want = 'stopped' WHERE id = ?", (sid,))
                event(sid, "stop", "Stopped from inside the game or Unraid", conn)
    conn.commit()


def _daily():
    today = dt.date.today().isoformat()
    if dt.datetime.now().hour < BACKUP_HOUR or get_setting("daily_done") == today:
        return
    set_setting("daily_done", today)
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM servers").fetchall()
    finally:
        conn.close()
    if WORLD_BACKUPS:
        for s in rows:
            if not s["daily_backup"] or s["busy"] or not worldbackup.needs_daily(s):
                continue
            with games.lock(s["id"]):
                try:
                    worldbackup.run(s, "daily")
                    event(s["id"], "backup", "Daily backup made")
                except Exception as e:
                    event(s["id"], "error", "Daily backup failed: %s" % str(e)[:200])
                    log.error("Daily backup of %s failed: %s", s["name"], e)
    if AUTO_UPDATE:
        for image in sorted({games.image_for(s) for s in rows}):
            try:
                dockerapi.pull(image)
            except dockerapi.DockerError as e:
                log.warning("couldn't download %s: %s", image, e)


def _key_reminder():
    """Pushover reminders before the Tailscale API key expires: 14, 7, 3 and 1 days ahead, and once it has."""
    st = tailscale.key_status()
    if not st or st["days"] is None or st["days"] > tailscale.WARN_DAYS:
        return
    days = st["days"]
    step = next((d for d in (0, 1, 3, 7, tailscale.WARN_DAYS) if days <= d), None)
    mark = "%s:%s" % (tailscale.key_id(), step)
    if step is None or get_setting("ts_key_reminded") == mark:
        return
    set_setting("ts_key_reminded", mark)
    if days == 0:
        text = ("The Tailscale API key has expired, so Games can't make invites for new players. Make a new one at "
                "login.tailscale.com/admin/settings/keys and put it in TAILSCALE_API_KEY on the container.")
    else:
        text = ("The Tailscale API key runs out in %d day%s (%s). Make a new one at "
                "login.tailscale.com/admin/settings/keys and put it in TAILSCALE_API_KEY on the container."
                % (days, "" if days == 1 else "s", st["expires"].astimezone().strftime("%b %-d")))
    alerts.send("Tailscale key %s" % ("expired" if days == 0 else "expires soon"), text)


def _tailscale():
    """Notice when players accept their Tailscale invite, and remind about the API key running out."""
    if not tailscale.configured():
        return
    try:
        _key_reminder()
    except Exception:
        log.exception("The Tailscale key check failed")
    conn = connect()
    try:
        for u in conn.execute("SELECT id, ts_invite_id FROM users WHERE ts_invite_id IS NOT NULL AND ts_accepted = 0"):
            if tailscale.invite_accepted(u["ts_invite_id"]):
                conn.execute("UPDATE users SET ts_accepted = 1 WHERE id = ?", (u["id"],))
        conn.commit()
    finally:
        conn.close()


def _loop():
    time.sleep(3)
    n = 0
    while True:
        try:
            conn = connect()
            try:
                for s in conn.execute("SELECT * FROM servers").fetchall():
                    try:
                        _check_server(conn, s)
                    except dockerapi.DockerError as e:
                        games.STATE.setdefault(s["id"], {})["error"] = str(e)
            finally:
                conn.close()
            if n % 30 == 0:
                _tailscale()
            _daily()
        except Exception:
            log.exception("The server check failed")
        n += 1
        time.sleep(TICK)


def start():
    if os.environ.get("NO_WORKER"):
        return
    threading.Thread(target=_loop, daemon=True, name="worker").start()
