"""Games: a control panel for DevinServer's game servers: Minecraft, Valheim and Terraria.

Friends sign in with Plex, see each server's status, who's on and the address to join with, and can wake a server
that's asleep. The admin (the Plex server owner) gets Manage, to create, start, stop, update and back up servers,
approve players and answer requests. The servers themselves run in their own containers (one per server), reached
over Tailscale."""
import datetime as dt
import hmac
import os
import re
import secrets
import threading
import time
from functools import wraps

from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template, request, send_file, session,
                   url_for)
from flask.sessions import SecureCookieSessionInterface
from werkzeug.middleware.proxy_fix import ProxyFix

import erroralerts
import pushover

import access as access_mod
import alerts
import avatars
import backup
import dockerapi
import games
import plexauth
import tailscale
import worker
import worldbackup
from db import DATA_DIR, connect, event, get_setting, init_db, now_iso, set_setting

APP_NAME = os.environ.get("APP_NAME", "DevinServer")
OWNER = os.environ.get("OWNER_NAME", "Devin")
TRUST_PROXY = int(os.environ.get("TRUST_PROXY", "0") or 0)
ALLOW_FRIENDS = os.environ.get("ALLOW_FRIENDS", "true").lower() in ("1", "true", "yes")
JOIN_HOST = os.environ.get("JOIN_HOST", "").strip()           # what friends type, if not the Tailscale address
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
MAX_MEMORY_GB = float(os.environ.get("MAX_MEMORY_GB", "12") or 12)
LIMITS = {"login": (20, 15), "request": (10, 60)}

app = Flask(__name__)
erroralerts.install("Games")   # errors in the log go to the admin's phone, at most one an hour
if TRUST_PROXY:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=TRUST_PROXY, x_proto=TRUST_PROXY, x_host=TRUST_PROXY)


def _secret_key():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, "secret_key")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
        os.chmod(path, 0o600)
    with open(path) as f:
        return f.read().strip()


class _SessionInterface(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        return bool(app.config["SESSION_COOKIE_SECURE"] or request.is_secure)


app.session_interface = _SessionInterface()
app.secret_key = _secret_key()
app.config.update(
    SESSION_COOKIE_NAME="games_app_session",   # own name: browsers share cookies across ports on the same host
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "").lower() in ("1", "true", "yes"),
    PERMANENT_SESSION_LIFETIME=dt.timedelta(days=30),
    MAX_CONTENT_LENGTH=1024 * 1024,
)


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def _close(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


# ---------- formatting ----------

def fmt_size(n):
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return "%d %s" % (n, unit) if unit == "bytes" else "%.1f %s" % (n, unit)
        n /= 1024.0


def fmt_when(ts):
    if not ts:
        return "never"
    d = dt.datetime.fromtimestamp(ts)
    if d.date() == dt.date.today():
        return d.strftime("today %-I:%M %p")
    if d.date() == dt.date.today() - dt.timedelta(days=1):
        return d.strftime("yesterday %-I:%M %p")
    return d.strftime("%b %-d, %-I:%M %p")


def fmt_ago(ts):
    if not ts:
        return "never"
    s = time.time() - ts
    if s < 90:
        return "just now"
    if s < 3600:
        return "%d min ago" % (s // 60)
    if s < 86400:
        h = int(s // 3600)
        return "%d hour%s ago" % (h, "" if h == 1 else "s")
    return fmt_when(ts)


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    if "user" not in g:
        g.user = db().execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    return g.user


def can_play(u):
    return bool(u and (u["is_admin"] or u["access"] == "approved"))


# ---------- app colour ----------

THEMES = {"orange": "#f26b2a", "red": "#e63946", "pink": "#e8448f", "purple": "#7c5cf0",
          "blue": "#2f7cf6", "teal": "#14b8a6", "green": "#22c55e", "yellow": "#eab308"}
THEME_SWATCHES = [("orange", "Orange"), ("red", "Red"), ("pink", "Pink"), ("purple", "Purple"),
                  ("blue", "Blue"), ("teal", "Teal"), ("green", "Green"), ("yellow", "Yellow")]


def _theme():
    u = current_user()
    c = (u["color"] if u else None) or "orange"
    return c if c in THEMES else "orange"


@app.context_processor
def _ctx():
    t = _theme()
    u = current_user()
    pending = 0
    if u and u["is_admin"]:
        pending = db().execute("SELECT (SELECT COUNT(*) FROM users WHERE access = 'requested') + "
                               "(SELECT COUNT(*) FROM requests WHERE status = 'open')").fetchone()[0]
    return {"theme": t, "theme_icon": url_for("theme_icon", color=t), "pending_count": pending,
            "pushover_on": pushover.configured()}


app.jinja_env.globals.update(csrf_token=csrf_token, app_name=APP_NAME, owner=OWNER, current_user=current_user,
                             fmt_size=fmt_size, fmt_when=fmt_when, fmt_ago=fmt_ago, can_play=can_play)
app.jinja_env.globals["support_url"] = os.environ.get("SUPPORT_URL", "https://devinserver.ca/support") + "?app=Games"


def limited(kind, who):
    limit, minutes = LIMITS[kind]
    t = time.time()
    n = db().execute("SELECT COUNT(*) FROM attempts WHERE who = ? AND kind = ? AND at > ?",
                     (who, kind, t - minutes * 60)).fetchone()[0]
    if n >= limit:
        return True
    db().execute("INSERT INTO attempts (who, kind, at) VALUES (?,?,?)", (who, kind, t))
    db().execute("DELETE FROM attempts WHERE at < ?", (t - 86400,))
    db().commit()
    return False


CLOSED_BETA = "Games is in closed beta. Ask %s for an invite." % OWNER


def _recheck_access():
    """Friends are asked about again once a day, so taking someone off the invite list signs them out."""
    u = current_user()
    if not u or u["is_admin"] or not access_mod.enabled():
        return None
    now = time.time()
    if now < session.get("access_ok_until", 0):
        return None
    try:
        ok = access_mod.allowed(u["username"], u["email"])
    except access_mod.Unreachable as e:
        print("access check skipped for %s: %s" % (u["username"], e), flush=True)
        session["access_ok_until"] = now + access_mod.RETRY_SECONDS
        return None
    if ok:
        session["access_ok_until"] = now + access_mod.RECHECK_SECONDS
        return None
    session.clear()
    return message("Closed beta", CLOSED_BETA, 403)


@app.before_request
def _guard():
    if session.get("uid") and current_user() is None:
        session.clear()
    if session.get("uid") and request.endpoint not in ("static", "healthz", "logout", "service_worker", "manifest",
                                                       "offline", "theme_icon"):
        denied = _recheck_access()
        if denied:
            return denied
    if request.method != "POST":
        return
    sent = request.form.get("csrf", "") or request.headers.get("X-CSRF-Token", "")
    if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
        if request.headers.get("Accept") == "application/json":
            return jsonify(error="This page expired. Reload it and try again."), 400
        abort(400, "Form expired. Go back, reload the page and try again.")


@app.after_request
def _headers(resp):
    resp.headers.setdefault("Content-Security-Policy", (
        "default-src 'self'; script-src 'self'; style-src 'self' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; "
        "form-action 'self' https://app.plex.tv; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; "
        "manifest-src 'self'; worker-src 'self'"))
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.is_secure:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    if request.path.startswith("/static/") and request.args.get("v") == ASSET_VERSION and resp.status_code == 200:
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    resp.headers.setdefault("Cache-Control", "no-store")
    return resp


def message(title, text, code=200):
    return render_template("message.html", title=title, text=text), code


@app.errorhandler(404)
def _not_found(_e):
    return message("Not found", "There's nothing here.", 404)


@app.errorhandler(400)
def _bad(e):
    return message("Can't do that", getattr(e, "description", "") or "Something in that form wasn't right.", 400)


@app.errorhandler(403)
def _forbidden(e):
    return message("Can't do that", getattr(e, "description", "") or "You don't have access to that.", 403)


@app.errorhandler(429)
def _too_many(_e):
    return message("Slow down", "That's a lot of tries. Wait a few minutes and try again.", 429)


def login_required(view):
    @wraps(view)
    def wrapper(*a, **kw):
        if not current_user():
            return redirect(url_for("login"))
        return view(*a, **kw)
    return wrapper


def admin_required(view):
    @wraps(view)
    def wrapper(*a, **kw):
        u = current_user()
        if not u:
            return redirect(url_for("login"))
        if not u["is_admin"]:
            abort(404)
        return view(*a, **kw)
    return wrapper


# ---------- profile pictures ----------

def avatar_url(u):
    thumb = u["thumb"] if u is not None and "thumb" in u.keys() else None
    return url_for("avatar", uid=u["id"], v=avatars.version(thumb)) if thumb else url_for("avatar", uid=u["id"])


app.jinja_env.globals["avatar_url"] = avatar_url


@app.route("/avatar/<int:uid>")
@login_required
def avatar(uid):
    row = db().execute("SELECT username, thumb FROM users WHERE id = ?", (uid,)).fetchone()
    if not row:
        abort(404)
    return avatars.serve(uid, row["thumb"], row["username"], "game-server-app")


# ---------- sign in with Plex ----------

@app.route("/login")
def login():
    if current_user():
        return redirect(url_for("home"))
    return render_template("login.html", configured=plexauth.configured())


@app.route("/login/start", methods=["POST"])
def login_start():
    if limited("login", request.remote_addr or "?"):
        abort(429)
    try:
        pin = plexauth.create_pin()
        session["pin"] = {"id": int(pin["id"]), "code": pin["code"]}
    except plexauth.PlexAuthError as e:
        return message("Plex sign-in isn't working", str(e), 502)
    except (ValueError, KeyError, TypeError):
        return message("Plex sign-in isn't working", "plex.tv sent something unexpected. Try again.", 502)
    return redirect(plexauth.auth_url(pin["code"], url_for("login_done", _external=True)))


@app.route("/login/done")
def login_done():
    pin = session.pop("pin", None)
    if not pin:
        return redirect(url_for("login"))
    try:
        token = plexauth.wait_for_token(pin["id"], pin["code"])
        if not token:
            flash("Plex sign-in wasn't finished. Try again.")
            return redirect(url_for("login"))
        account = plexauth.account(token)
        acc = plexauth.server_access(token)
    except plexauth.PlexAuthError as e:
        return message("Plex sign-in isn't working", str(e), 502)
    except (ValueError, KeyError, TypeError):
        return message("Plex sign-in isn't working", "plex.tv sent something unexpected. Try again.", 502)
    if not acc:
        return message("No access yet", "Your Plex account (%s) doesn't have access to %s. Accept the Plex invite "
                       "first, then sign in again." % (account["username"], APP_NAME), 403)
    if acc != "owner" and not ALLOW_FRIENDS:
        return message("Not open yet", "Games on %s is only for the owner right now." % APP_NAME, 403)
    access_ok_until = 0
    if acc != "owner" and access_mod.enabled():
        try:
            if not access_mod.allowed(account["username"], account["email"]):
                return message("Closed beta", CLOSED_BETA, 403)
        except access_mod.Unreachable as e:
            print("access check failed at sign-in for %s: %s" % (account["username"], e), flush=True)
            return message("Try again later", "Games can't check your invite right now. Try again in a few minutes.", 503)
        access_ok_until = time.time() + access_mod.RECHECK_SECONDS
    is_admin = 1 if acc == "owner" else 0
    conn = db()
    conn.execute(
        "INSERT INTO users (plex_id, username, thumb, email, is_admin, access, created_at, last_login) "
        "VALUES (?,?,?,?,?,?,?,?) "
        "ON CONFLICT(plex_id) DO UPDATE SET username=excluded.username, thumb=excluded.thumb, email=excluded.email, "
        "is_admin=excluded.is_admin, last_login=excluded.last_login",
        (account["id"], account["username"], account["thumb"], account["email"], is_admin,
         "approved" if is_admin else "none", now_iso(), now_iso()))
    conn.commit()
    uid = conn.execute("SELECT id FROM users WHERE plex_id = ?", (account["id"],)).fetchone()["id"]
    session.clear()
    session.permanent = True
    session["uid"] = uid
    if access_ok_until:
        session["access_ok_until"] = access_ok_until
    return redirect(url_for("home"))


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------- where to join ----------

def ts_device():
    """The Unraid machine in Tailscale, as picked on Manage (or the only device, if there is only one)."""
    if not tailscale.configured():
        return None
    try:
        devs = tailscale.devices()
    except tailscale.TailscaleError:
        return None
    want = get_setting("ts_device")
    for d in devs:
        if d["id"] == want:
            return d
    return devs[0] if len(devs) == 1 else None


def join_host():
    if JOIN_HOST:
        return JOIN_HOST
    d = ts_device()
    if d:
        return d["ipv4"]
    return get_setting("join_host") or ""


def address(host, port, game="minecraft"):
    if not host:
        return ""
    return host if game == "minecraft" and int(port) == 25565 else "%s:%d" % (host, port)


def server_views(include_hidden=False):
    u = current_user()
    rows = db().execute("SELECT * FROM servers ORDER BY name COLLATE NOCASE").fetchall()
    host = join_host()
    out = []
    for s in rows:
        if s["hidden"] and not include_hidden:
            continue
        v = games.view(s)
        v["address"] = address(host, s["port"], v["game"])
        v["host"] = host
        v["lan"] = address(games.SERVER_HOST, s["port"], v["game"]) if u and u["is_admin"] else ""
        v["recent"] = [r["name"] for r in db().execute(
            "SELECT name FROM seen WHERE server_id = ? ORDER BY last_seen DESC LIMIT 6", (s["id"],))]
        v["started_by"] = s["started_by"]
        v["started_at"] = s["started_at"]
        quiet = max(s["last_players_at"] or 0, s["started_at"] or 0)
        v["sleeps_in"] = max(0, int((quiet + s["idle_minutes"] * 60 - time.time()) / 60)) if s["idle_minutes"] else None
        out.append(v)
    out.sort(key=lambda v: (v["status"] not in ("online", "starting", "busy"), v["name"].lower()))
    return out


# ---------- the players' page ----------

@app.route("/")
@login_required
def home():
    u = current_user()
    mine = db().execute("SELECT * FROM requests WHERE user_id = ? ORDER BY id DESC LIMIT 5", (u["id"],)).fetchall()
    return render_template("home.html", servers=server_views(include_hidden=bool(u["is_admin"])), other_games=other_games(),
                           ts_on=tailscale.configured(), host=join_host(), my_requests=mine, page="home")


@app.route("/servers.part")
@login_required
def servers_part():
    """The server cards on their own: the page swaps them in every few seconds."""
    u = current_user()
    return render_template("_servers.html", servers=server_views(include_hidden=bool(u["is_admin"])))


@app.route("/server/<int:sid>/start", methods=["POST"])
@login_required
def wake(sid):
    u = current_user()
    if not can_play(u):
        abort(403, "%s needs to approve you before you can start servers." % OWNER)
    s = games.get(db(), sid)
    if not s or (s["hidden"] and not u["is_admin"]):
        abort(404)
    if games.status(s)[0] in ("asleep", "crashed", "failed"):
        games.start(sid, u["username"])
        flash("Starting %s. It's usually ready in a minute or two; this page updates by itself." % s["name"])
    return redirect(url_for("home"))


@app.route("/me/minecraft", methods=["POST"])
@login_required
def set_mc_name():
    u = current_user()
    name = request.form.get("mc_name", "").strip()
    if not games.MC_NAME.match(name):
        flash("That doesn't look like a Minecraft username: 3 to 16 letters, numbers or underscores.")
        return redirect(_back(url_for("home")))
    taken = db().execute("SELECT 1 FROM users WHERE mc_name = ? COLLATE NOCASE AND id != ?", (name, u["id"])).fetchone()
    if taken:
        flash("Someone here already uses that Minecraft name.")
        return redirect(_back(url_for("home")))
    old = u["mc_name"]
    db().execute("UPDATE users SET mc_name = ? WHERE id = ?", (name, u["id"]))
    db().commit()
    if can_play(u):
        if old and old.lower() != name.lower():
            games.whitelist_live(old, add=False)
        games.whitelist_live(name, add=True)
    flash("Saved. You're %s in Minecraft." % name)
    return redirect(_back(url_for("home")))


def _back(default):
    """Where a form asked to go back to: only a page of this app, never another site."""
    back = request.form.get("back", "")
    return back if re.match(r"^/(?![/\\])", back) else default


def other_games():
    """Whether there's a server players can see that isn't Minecraft (then a Minecraft name is optional)."""
    return bool(db().execute("SELECT 1 FROM servers WHERE game != 'minecraft' AND hidden = 0 LIMIT 1").fetchone())


@app.route("/me/request-access", methods=["POST"])
@login_required
def request_access():
    u = current_user()
    if u["access"] != "none":
        return redirect(url_for("home"))
    if not u["mc_name"] and not other_games():
        flash("Add your Minecraft username first.")
        return redirect(url_for("home"))
    db().execute("UPDATE users SET access = 'requested', requested_at = ? WHERE id = ?", (now_iso(), u["id"]))
    db().commit()
    alerts.send("%s wants to play" % u["username"],
                "%s%s asked to join the game servers. Approve them in Manage, Players." % (
                    u["username"], " (Minecraft: %s)" % u["mc_name"] if u["mc_name"] else ""), url=PUBLIC_URL + "/manage/players" if PUBLIC_URL else None)
    flash("Asked %s. You'll see your invite here once you're approved." % OWNER)
    return redirect(url_for("home"))


@app.route("/request", methods=["POST"])
@login_required
def game_request():
    u = current_user()
    what = request.form.get("what", "").strip()[:200]
    note = request.form.get("note", "").strip()[:1000]
    if not what:
        flash("Say which game or modpack you'd like.")
        return redirect(url_for("home") + "#ask")
    if limited("request", "u%d" % u["id"]):
        abort(429)
    db().execute("INSERT INTO requests (user_id, what, note, created_at) VALUES (?,?,?,?)", (u["id"], what, note, now_iso()))
    db().commit()
    alerts.send("New server request", "%s asked for: %s%s" % (u["username"], what, ("\n" + note) if note else ""),
                url=PUBLIC_URL + "/manage" if PUBLIC_URL else None)
    flash("Sent to %s. You'll see the answer below." % OWNER)
    return redirect(url_for("home") + "#ask")


# ---------- settings ----------

@app.url_defaults
def _versioned_urls(endpoint, values):
    if "v" in values:
        return
    if endpoint == "theme_icon" and "color" in values:
        path = os.path.join(app.static_folder, "icons", "glass", "%s.svg" % values["color"])
        try:
            values["v"] = int(os.path.getmtime(path))
        except OSError:
            pass


@app.route("/icon/<color>.svg")
def theme_icon(color):
    if color not in THEMES:
        abort(404)
    with open(os.path.join(app.static_folder, "icons", "glass", color + ".svg"), encoding="utf-8") as f:
        svg = f.read()
    return Response(svg, headers={"Content-Type": "image/svg+xml", "Cache-Control": "public, max-age=86400"})


@app.route("/settings")
@login_required
def settings():
    return render_template("settings.html", swatches=THEME_SWATCHES, page="settings")


# ---------- deleting your own account ----------

def delete_account(u):
    """Delete someone's account and their data: their requests, their Minecraft name on the whitelists and in the
    "seen" lists and join history, and an unaccepted Tailscale invite. Servers and worlds are shared, so they stay.
    Returns a note for the owner about anything left to do by hand."""
    conn = db()
    name = (u["mc_name"] or "").strip()
    conn.execute("DELETE FROM requests WHERE user_id = ?", (u["id"],))
    if name:
        conn.execute("DELETE FROM seen WHERE name = ? COLLATE NOCASE", (name,))
        conn.execute("DELETE FROM events WHERE kind = 'join' AND text = ?", ("%s joined" % name,))
    conn.execute("UPDATE servers SET started_by = NULL WHERE started_by = ?", (u["username"],))
    conn.execute("DELETE FROM users WHERE id = ?", (u["id"],))
    conn.commit()
    avatars.forget(u["id"])
    note = ""
    if u["ts_accepted"]:
        note = (" They still have the Unraid machine shared in Tailscale: remove it under Machines, Share, in the "
                "Tailscale admin console.")
    elif u["ts_invite_id"] and tailscale.configured():
        tailscale.delete_invite(u["ts_invite_id"])
    if name and u["access"] == "approved":
        threading.Thread(target=games.whitelist_live, args=(name,), kwargs={"add": False}, daemon=True).start()
    return note


def _tell_owner_deleted(username, email, app_label, extra=""):
    """In the background: take them off the invite app's list for this app, and send the owner a Pushover note."""
    def run():
        revoked = access_mod.revoke(username, email)
        if not pushover.configured():
            return
        text = "%s deleted their %s account and everything they kept in it." % (username, app_label)
        if revoked is True:
            text += " They're off the %s access list, so coming back needs a new invite." % app_label
        elif revoked is False:
            text += " Couldn't take them off the %s access list in the invite app. Remove them there." % app_label
        try:
            pushover.send("Account deleted: %s" % username, text + extra)
        except pushover.PushoverError as e:
            print("account deleted notice failed: %s" % e, flush=True)
    threading.Thread(target=run, daemon=True).start()


@app.route("/account/delete", methods=["GET", "POST"])
@login_required
def account_delete():
    u = current_user()
    if u["is_admin"]:
        return message("This is the owner's account", "The server owner's account runs Games, so it can't be "
                       "deleted here.", 400)
    if request.method == "GET":
        n = db().execute("SELECT COUNT(*) FROM requests WHERE user_id = ?", (u["id"],)).fetchone()[0]
        return render_template("delete_account.html", requests=n, page="settings")
    if request.form.get("confirm", "").strip().lower() != "delete":
        flash("Type DELETE to confirm.")
        return redirect(url_for("account_delete"))
    username, email = u["username"], u["email"]
    note = delete_account(u)
    session.clear()
    _tell_owner_deleted(username, email, "Games", note)
    body, code = message("Your account is deleted", "Your Games account is gone and you're off the server whitelists. "
                         "Your Plex account and the other apps on %s aren't affected." % APP_NAME)
    # Also clear what this browser kept offline (downloads, saved pages, the service worker).
    return body, code, {"Clear-Site-Data": '"cache", "storage"'}


@app.route("/settings/color", methods=["POST"])
@login_required
def set_color():
    c = request.form.get("color", "")
    wants_json = request.headers.get("Accept") == "application/json"
    if c not in THEMES:
        if wants_json:
            return jsonify(error="Unknown colour"), 400
        abort(400, "Unknown colour")
    db().execute("UPDATE users SET color = ? WHERE id = ?", (c, current_user()["id"]))
    db().commit()
    if wants_json:
        return jsonify(ok=True, icon=url_for("theme_icon", color=c))
    return redirect(url_for("settings"))


# ---------- Manage (admin) ----------

def _docker_ok():
    if not dockerapi.available():
        return "The Docker socket isn't mapped into this container. Add /var/run/docker.sock in the template."
    try:
        dockerapi.call("GET", "/version", what="Docker")
    except dockerapi.DockerError as e:
        return str(e)
    return None


@app.route("/manage")
@admin_required
def manage():
    reqs = db().execute("SELECT r.*, u.username FROM requests r JOIN users u ON u.id = r.user_id "
                        "WHERE r.status = 'open' ORDER BY r.id").fetchall()
    waiting = db().execute("SELECT * FROM users WHERE access = 'requested' ORDER BY requested_at").fetchall()
    devs, ts_error = [], None
    if tailscale.configured():
        try:
            devs = tailscale.devices()
        except tailscale.TailscaleError as e:
            ts_error = str(e)
    b = backup.last()
    ts_key = tailscale.key_status() if tailscale.configured() else None
    return render_template("manage.html", ts_key=ts_key, ts_warn_days=tailscale.WARN_DAYS, servers=server_views(include_hidden=True), requests=reqs, waiting=waiting,
                           docker_error=_docker_ok(), ts_on=tailscale.configured(), ts_devices=devs, ts_error=ts_error,
                           ts_device=ts_device(), host=join_host(), backup=b, page="manage",
                           backup_ago=fmt_when(b["at"]) if b.get("at") else None,
                           join_alerts=get_setting("join_alerts") == "1")


def _form_server(form, s=None):
    """Read the server form. Returns (fields, error)."""
    f = {}
    f["name"] = form.get("name", "").strip()[:40]
    if not f["name"]:
        return None, "Give the server a name."
    f["about"] = form.get("about", "").strip()[:300]
    game = form.get("game") or (games.game_of(s) if s else "minecraft")
    if game not in games.GAMES:
        return None, "Pick a game."
    if s and game != games.game_of(s):
        return None, "A server can't change to another game. Make a new server instead."
    f["game"] = game
    if game != "minecraft":
        return _form_other(form, f, s)
    kind = form.get("kind", "PAPER")
    if kind not in games.KIND_NAMES:
        return None, "Pick a server type."
    if kind == "CURSEFORGE" and not games.CF_API_KEY:
        return None, "CurseForge modpacks need CF_API_KEY on the container (a free key from console.curseforge.com)."
    f["kind"] = kind
    version = form.get("version", "").strip() or "LATEST"
    if version.upper() in ("LATEST", "SNAPSHOT"):
        version = version.upper()
    elif not re.match(r"^[0-9A-Za-z._-]{1,24}$", version):
        return None, "The version should look like 1.21.4, or LATEST."
    f["version"] = version
    f["modpack"] = form.get("modpack", "").strip()[:300]
    if kind in ("MODRINTH", "CURSEFORGE"):
        if not f["modpack"]:
            return None, "Paste the modpack's link (or its name from the link)."
        if not re.match(r"^(https://(www\.)?(modrinth\.com|curseforge\.com)/[\w./:-]+|[\w.-]+)$", f["modpack"]):
            return None, "The modpack should be a modrinth.com or curseforge.com link, or the name from one."
    f["java"] = form.get("java", "auto") if form.get("java") in dict(games.JAVA) else "auto"
    err = _form_common(form, f, s)
    if err:
        return None, err
    f["difficulty"] = form.get("difficulty") if form.get("difficulty") in games.DIFFICULTIES else "normal"
    f["gamemode"] = form.get("gamemode") if form.get("gamemode") in games.MODES else "survival"
    f["motd"] = form.get("motd", "").strip()[:120]
    f["seed"] = form.get("seed", "").strip()[:64]
    f["pvp"] = 1 if form.get("pvp") else 0
    f["whitelist"] = 1 if form.get("whitelist") else 0
    for key in ("extra_players", "ops"):
        names = games.lines(form.get(key, ""))
        bad = [n for n in names if not games.MC_NAME.match(n)]
        if bad:
            return None, "%s isn't a Minecraft username." % bad[0]
        f[key] = "\n".join(names)
    f["extra_env"] = "\n".join(x.strip() for x in form.get("extra_env", "").splitlines() if x.strip())[:4000]
    return f, None


def _form_common(form, f, s):
    """Memory, players, sleep time, port, backups and hidden: the same for every game. Returns an error or None."""
    try:
        f["memory_gb"] = round(float(form.get("memory_gb", "4")) * 2) / 2
        f["max_players"] = int(form.get("max_players", "10"))
        f["idle_minutes"] = int(form.get("idle_minutes", "30"))
        port = int(form.get("port") or (s["port"] if s else games.next_port(db(), f["game"])))
    except (ValueError, OverflowError):
        return "Memory, players, sleep time and port need to be numbers."
    if not 1 <= f["memory_gb"] <= MAX_MEMORY_GB:
        return "Memory should be between 1 and %g GB." % MAX_MEMORY_GB
    if not 1 <= f["max_players"] <= 200:
        return "Max players should be between 1 and 200."
    if not 0 <= f["idle_minutes"] <= 24 * 60:
        return "Sleep time should be between 0 (never) and 1440 minutes."
    width = 2 if f["game"] == "valheim" else 1
    if not 1024 < port < 65536 - width + 1:
        return "The port should be between 1025 and 65535."
    used = games.used_ports(db(), but=s["id"] if s else None)
    for p in range(port, port + width):
        if p in used:
            if width == 2:
                return "Valheim uses two ports (%d and %d), and %s already uses %d." % (port, port + 1, used[p], p)
            return "%s already uses port %d." % (used[p], p)
    f["port"] = port
    f["daily_backup"] = 1 if form.get("daily_backup") else 0
    f["hidden"] = 1 if form.get("hidden") else 0
    return None


def _form_other(form, f, s):
    """The settings of a Valheim or Terraria server."""
    game = f["game"]
    if game == "valheim":
        form = form.copy()
        form["max_players"] = "10"   # Valheim's own limit
    err = _form_common(form, f, s)
    if err:
        return None, err
    f["world"] = form.get("world", "").strip()[:30]
    if f["world"] and not games.WORLD_NAME.match(f["world"]):
        return None, "The world name can have letters, numbers, - and _ (no spaces)."
    if not f["world"]:
        # Left empty, the world is named after the server. Keep that name from here on, so renaming the server
        # later doesn't quietly start a new world.
        f["world"] = games.world_name(s if s else {"world": "", "name": f["name"]})
    f["password"] = form.get("password", "").strip()[:64]
    if game == "valheim":
        if len(f["password"]) < 5:
            return None, "Valheim needs a password of at least 5 characters."
        if f["password"].lower() in f["name"].lower():
            return None, "Valheim won't start if the password is part of the server's name. Pick another password."
        f["difficulty"] = form.get("preset") if form.get("preset") in dict(games.VALHEIM_PRESETS) else "normal"
        f["version"] = "LATEST"
    else:
        if f["password"] and not re.match(r"^[^\s=]{1,64}$", f["password"]):
            return None, "The password can't have spaces or = in it."
        f["difficulty"] = form.get("tdifficulty") if form.get("tdifficulty") in dict(games.TERRARIA_DIFFICULTIES) else "classic"
        f["world_size"] = form.get("world_size") if form.get("world_size") in dict(games.TERRARIA_SIZES) else "medium"
        version = form.get("tversion", "").strip() or "LATEST"
        if version.upper() == "LATEST":
            version = "LATEST"
        elif not re.match(r"^1\.[0-9.]{1,16}$", version):
            return None, "The Terraria version should look like 1.4.4.9, or LATEST."
        f["version"] = version
        f["motd"] = form.get("motd", "").strip()[:120]
        f["seed"] = form.get("seed", "").strip()[:64]
    f["extra_env"] = "\n".join(x.strip() for x in form.get("extra_env", "").splitlines() if x.strip())[:4000]
    return f, None


def _form_back(values):
    """A form that had a problem, shown again: put the game-specific boxes back in the names the page uses."""
    g = values.get("game")
    if g == "valheim":
        values["difficulty"] = values.get("preset")
    elif g == "terraria":
        values["difficulty"] = values.get("tdifficulty")
        values["version"] = values.get("tversion")
    return values


def _kind_lists():
    return dict(kinds=games.KINDS, java=games.JAVA, difficulties=games.DIFFICULTIES, modes=games.MODES,
                cf_on=bool(games.CF_API_KEY), max_memory=MAX_MEMORY_GB, game_list=games.GAME_LIST,
                presets=games.VALHEIM_PRESETS, tdifficulties=games.TERRARIA_DIFFICULTIES, sizes=games.TERRARIA_SIZES,
                game_defaults={k: {"port": games.next_port(db(), k), "memory": g["memory"]} for k, g in games.GAMES.items()})


@app.route("/manage/new", methods=["GET", "POST"])
@admin_required
def server_new():
    error = None
    game = request.args.get("game") if request.args.get("game") in games.GAMES else "minecraft"
    values = {"game": game, "kind": "PAPER", "version": "LATEST", "java": "auto",
              "memory_gb": games.GAMES[game]["memory"], "max_players": 10, "world_size": "medium",
              "idle_minutes": 30, "difficulty": "normal", "gamemode": "survival", "pvp": 1, "whitelist": 1,
              "daily_backup": 1, "port": games.next_port(db(), game), "password": _new_password()}
    src, src_backup = _copy_source()
    if src is not None:
        game = games.game_of(src)
        values = dict(src)
        values.update(game=game, name=("%s copy" % src["name"])[:40], port=games.next_port(db(), game),
                      world=games.world_name(src), hidden=0)
    if request.method == "POST":
        f, error = _form_server(request.form)
        if not error and src is not None and f["game"] != games.game_of(src):
            error = "A copy has to be the same game as the server it comes from."
        if not error:
            slug, n = games.slugify(f["name"]), 1
            base = slug
            while db().execute("SELECT 1 FROM servers WHERE slug = ?", (slug,)).fetchone() or \
                    os.path.exists(os.path.join(games.SERVERS_DIR, slug)):
                n += 1
                slug = "%s-%d" % (base, n)
            cols = list(f.keys()) + ["slug", "created_at"]
            cur = db().execute("INSERT INTO servers (%s) VALUES (%s)" % (", ".join(cols), ", ".join("?" * len(cols))),
                               list(f.values()) + [slug, now_iso()])
            db().commit()
            before = None
            if src is not None:
                event(cur.lastrowid, "backup", "Made from %s's backup %s" % (src["name"], src_backup))

                def before(new_row, _src=src, _name=src_backup):
                    worldbackup.restore_into(_src, _name, new_row)
            games.setup(cur.lastrowid, current_user()["username"], start_after=bool(request.form.get("start")),
                        before=before)
            flash("Setting up %s%s. The first start downloads %s%s, so give it a few minutes." % (
                f["name"], " from the backup" if src is not None else "", games.GAMES[f["game"]]["name"],
                " and the modpack" if f.get("kind") in ("MODRINTH", "CURSEFORGE") else ""))
            return redirect(url_for("server_page", sid=cur.lastrowid))
        values = dict(request.form, pvp=request.form.get("pvp"), whitelist=request.form.get("whitelist"),
                      daily_backup=request.form.get("daily_backup"))
        values = _form_back(values)
    return render_template("server_form.html", s=values, new=True, error=error, page="manage", copy_of=src,
                           copy_backup=src_backup, copy_when=_backup_when(src, src_backup), **_kind_lists())


def _copy_source():
    """(server, backup name) when the new server starts from another server's backup (?from=<id>&backup=<name>),
    else (None, None)."""
    try:
        sid = int(request.values.get("from") or 0)
    except ValueError:
        abort(404)
    if not sid:
        return None, None
    src = _server_or_404(sid)
    name = request.values.get("backup", "")
    if not worldbackup.path_of(src, name):
        abort(404)
    return src, os.path.basename(name)


def _backup_when(s, name):
    if s is None:
        return None
    b = next((x for x in worldbackup.listing(s) if x["name"] == name), None)
    return fmt_when(b["at"]) if b else None


def _new_password():
    """A suggestion for a Valheim or Terraria password: two short words and a number, easy to type in a game."""
    words = ["oak", "ash", "elk", "wolf", "troll", "boar", "rune", "axe", "moss", "fjord", "raven", "mead",
             "slime", "ore", "torch", "bee", "frost", "ember", "stone", "pine"]
    return "%s%s%d" % (secrets.choice(words), secrets.choice(words), secrets.randbelow(90) + 10)


def _server_or_404(sid):
    s = games.get(db(), sid)
    if not s:
        abort(404)
    return s


def player_chart(sid, days=7, now=None):
    """The most players on in each hour of the last `days` days, for the bar chart on a server's page.
    None for an hour the server wasn't running."""
    now = time.time() if now is None else now
    end = int(now) // 3600 * 3600 + 3600
    start = end - days * 86400
    got = {r["hour"]: r["peak"] for r in db().execute(
        "SELECT hour, peak FROM player_hours WHERE server_id = ? AND hour >= ?", (sid, start))}
    hours = [got.get(start + i * 3600) for i in range(days * 24)]
    played = [h for h in hours if h]
    top = max(played, default=0)
    busiest = None
    if top:
        i = max(range(len(hours)), key=lambda i: (hours[i] or 0, i))   # the latest of the busiest hours
        busiest = dt.datetime.fromtimestamp(start + i * 3600).strftime("%a %-I %p")
    day_set = {i // 24 for i, h in enumerate(hours) if h}   # 24-hour stretches, counted back from now
    labels = []
    for d in range(days):   # a label under each day, at its local midnight
        t = dt.datetime.fromtimestamp(start + d * 86400 + 43200)
        labels.append(t.strftime("%a"))
    return {"hours": hours, "top": top, "scale": max(top, 2), "busiest": busiest, "days_played": len(day_set),
            "days": days, "labels": labels, "running": sum(1 for h in hours if h is not None),
            "player_hours": sum(played)}


@app.route("/manage/server/<int:sid>")
@admin_required
def server_page(sid):
    s = _server_or_404(sid)
    v = next((x for x in server_views(include_hidden=True) if x["id"] == sid), None)
    events = db().execute("SELECT * FROM events WHERE server_id = ? ORDER BY at DESC LIMIT 30", (sid,)).fetchall()
    seen = db().execute("SELECT * FROM seen WHERE server_id = ? ORDER BY last_seen DESC LIMIT 30", (sid,)).fetchall()
    c = (games.STATE.get(sid) or {}).get("container")
    return render_template("server.html", s=s, v=v, events=events, seen=seen, backups=worldbackup.listing(s), keep=worldbackup.KEEP,
                           chart=player_chart(sid),
                           has_container=bool(c), page="manage", folder=os.path.join(games.host_servers_dir(), s["slug"], "data"))


@app.route("/manage/server/<int:sid>/edit", methods=["GET", "POST"])
@admin_required
def server_edit(sid):
    s = _server_or_404(sid)
    error = None
    values = dict(s)
    if request.method == "POST":
        f, error = _form_server(request.form, s)
        if not error:
            db().execute("UPDATE servers SET %s WHERE id = ?" % ", ".join("%s = ?" % k for k in f),
                         list(f.values()) + [sid])
            db().commit()
            running = games.status(s)[0] in ("online", "starting")
            flash("Saved. %s" % ("Restart the server to use the new settings." if running
                                 else "The new settings are used the next time it starts."))
            return redirect(url_for("server_page", sid=sid))
        values = dict(request.form, pvp=request.form.get("pvp"), whitelist=request.form.get("whitelist"),
                      daily_backup=request.form.get("daily_backup"), hidden=request.form.get("hidden"),
                      game=games.game_of(s))
        values = _form_back(values)
    return render_template("server_form.html", s=values, sid=sid, new=False, error=error, page="manage", **_kind_lists())


@app.route("/manage/server/<int:sid>/<action>", methods=["POST"])
@admin_required
def server_action(sid, action):
    s = _server_or_404(sid)
    who = current_user()["username"]
    if s["busy"] and action != "delete":
        flash("%s is busy (%s). Try again in a moment." % (s["name"], s["busy"].lower()))
    elif action == "start":
        games.start(sid, who)
        flash("Starting %s." % s["name"])
    elif action == "stop":
        games.stop(sid, who)
        flash("Stopping %s. %s saves the world first." % (s["name"], games.game_name(s)))
    elif action == "restart":
        games.restart(sid, who)
        flash("Restarting %s." % s["name"])
    elif action == "update":
        games.update(sid, who)
        flash("Downloading the newest image for %s. %s" % (
            s["name"], "It restarts on it when that's done." if games.status(s)[0] == "online" else ""))
    elif action == "backup":
        def go():
            path = worldbackup.run(games.get(connect(), sid))
            event(sid, "backup", "Backup made by %s" % who)
            return path
        try:
            with games.lock(sid):
                path = go()
            flash("Backed up to %s." % os.path.basename(path))
        except Exception as e:
            flash("Backup failed: %s" % e)
        return redirect(url_for("server_page", sid=sid) + "#backups")
    elif action == "delete":
        if request.form.get("confirm", "").strip().lower() != s["name"].lower():
            flash("Type the server's name to delete it.")
            return redirect(url_for("server_page", sid=sid) + "#danger")
        keep = not request.form.get("delete_files")
        try:
            games.delete(sid, keep_files=keep)
        except dockerapi.DockerError as e:
            flash("Couldn't remove the container: %s" % e)
            return redirect(url_for("server_page", sid=sid))
        flash("Deleted %s.%s" % (s["name"], " Its files are still in the servers folder." if keep else ""))
        return redirect(url_for("manage"))
    else:
        abort(404)
    return redirect(_back(url_for("server_page", sid=sid)))


@app.route("/manage/server/<int:sid>/log")
@admin_required
def server_log(sid):
    s = _server_or_404(sid)
    try:
        text = dockerapi.logs(games.container_name(s), tail=300)
    except dockerapi.NotFound:
        text = "(This server hasn't been set up yet.)"
    except dockerapi.DockerError as e:
        text = "(Couldn't read the log: %s)" % e
    return jsonify(log=text[-60000:])


@app.route("/manage/server/<int:sid>/command", methods=["POST"])
@admin_required
def server_command(sid):
    s = _server_or_404(sid)
    cmd = request.form.get("command", "").strip().lstrip("/")[:300]
    if not cmd:
        return jsonify(error="Type a command."), 400
    if games.status(s)[0] != "online":
        return jsonify(error="The server isn't running."), 409
    try:
        out = games.rcon(s, cmd)
    except dockerapi.DockerError as e:
        return jsonify(error=str(e)), 502
    if games.game_of(s) == "terraria":
        out = "Sent. Terraria's answer shows in the log above."
    event(sid, "command", "%s ran /%s" % (current_user()["username"], cmd[:80]))
    return jsonify(ok=True, output=out or "(done)")


@app.route("/manage/server/<int:sid>/backups/<name>")
@admin_required
def backup_download(sid, name):
    s = _server_or_404(sid)
    p = worldbackup.path_of(s, name)
    if not p:
        abort(404)
    return send_file(p, as_attachment=True, download_name=os.path.basename(p))


@app.route("/manage/server/<int:sid>/backups/<name>/<action>", methods=["POST"])
@admin_required
def backup_action(sid, name, action):
    s = _server_or_404(sid)
    if action == "delete":
        worldbackup.remove(s, name)
        flash("Deleted that backup.")
    elif action == "restore":
        if games.status(s)[0] not in ("asleep", "crashed", "failed"):
            flash("Stop the server first, then restore.")
        else:
            try:
                with games.lock(sid):
                    worldbackup.restore(s, name)
                event(sid, "backup", "Restored %s (by %s)" % (name, current_user()["username"]))
                flash("Restored %s. The files it replaced are in data.before-restore until the next restore." % name)
            except Exception as e:
                flash("Restore failed: %s" % e)
    else:
        abort(404)
    return redirect(url_for("server_page", sid=sid) + "#backups")


# Players

@app.route("/manage/players")
@admin_required
def players():
    people = db().execute("SELECT * FROM users ORDER BY is_admin DESC, CASE access WHEN 'requested' THEN 0 "
                          "WHEN 'approved' THEN 1 ELSE 2 END, last_login DESC").fetchall()
    return render_template("players.html", people=people, ts_on=tailscale.configured(), ts_device=ts_device(),
                           page="players")


def _invite(u):
    """Make a Tailscale share invite for the player, if the API is set up. Returns a message for the page."""
    if not tailscale.configured():
        return "Share the Unraid machine with them in the Tailscale admin console."
    d = ts_device()
    if not d:
        return "Pick the Unraid machine under Tailscale on Manage first, then make their invite."
    try:
        if u["ts_invite_id"] and not u["ts_accepted"]:
            tailscale.delete_invite(u["ts_invite_id"])
        iid, url = tailscale.invite(d["id"], u["email"] or None)
    except tailscale.TailscaleError as e:
        return "Couldn't make their Tailscale invite: %s" % e
    db().execute("UPDATE users SET ts_invite_id = ?, ts_invite_url = ?, ts_accepted = 0 WHERE id = ?", (iid, url, u["id"]))
    db().commit()
    return "Their Tailscale invite is on their Games page%s." % (" and in their email" if u["email"] else "")


@app.route("/manage/players/<int:uid>/<action>", methods=["POST"])
@admin_required
def player_action(uid, action):
    u = db().execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if not u or u["is_admin"]:
        abort(404)
    if action == "approve":
        db().execute("UPDATE users SET access = 'approved' WHERE id = ?", (uid,))
        db().commit()
        if u["mc_name"]:
            games.whitelist_live(u["mc_name"], add=True)
        u = db().execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        note = _invite(u) if not u["ts_accepted"] else ""
        flash("Approved %s. They're on every whitelist. %s" % (u["username"], note))
    elif action == "invite":
        flash(_invite(u))
    elif action == "connected":
        db().execute("UPDATE users SET ts_accepted = 1 WHERE id = ?", (uid,))
        db().commit()
        flash("Marked %s as connected." % u["username"])
    elif action in ("revoke", "decline"):
        db().execute("UPDATE users SET access = 'none', requested_at = NULL WHERE id = ?", (uid,))
        db().commit()
        if action == "revoke" and u["mc_name"]:
            games.whitelist_live(u["mc_name"], add=False)
        if u["ts_invite_id"] and not u["ts_accepted"]:
            tailscale.delete_invite(u["ts_invite_id"])
            db().execute("UPDATE users SET ts_invite_id = NULL, ts_invite_url = NULL WHERE id = ?", (uid,))
            db().commit()
        flash("%s %s." % ("Took away access for" if action == "revoke" else "Declined", u["username"]) +
              (" They still have the Unraid machine shared in Tailscale: remove it under Machines, Share, in the "
               "Tailscale admin console." if u["ts_accepted"] else ""))
    elif action == "mc":
        name = request.form.get("mc_name", "").strip()
        if name and not games.MC_NAME.match(name):
            flash("That isn't a Minecraft username.")
        else:
            db().execute("UPDATE users SET mc_name = ? WHERE id = ?", (name or None, uid))
            db().commit()
            if u["access"] == "approved":
                if u["mc_name"]:
                    games.whitelist_live(u["mc_name"], add=False)
                if name:
                    games.whitelist_live(name, add=True)
            flash("Saved %s's Minecraft name." % u["username"])
    else:
        abort(404)
    return redirect(url_for("players"))


@app.route("/manage/requests/<int:rid>/<status>", methods=["POST"])
@admin_required
def request_status(rid, status):
    if status not in ("done", "declined", "open"):
        abort(404)
    db().execute("UPDATE requests SET status = ? WHERE id = ?", (status, rid))
    db().commit()
    return redirect(url_for("manage") + "#requests")


@app.route("/manage/tailscale/check-key", methods=["POST"])
@admin_required
def tailscale_check_key():
    st = tailscale.key_status(fresh=True)
    if st and st["error"]:
        flash(st["error"])
    elif st and st["expires"]:
        flash("The Tailscale key runs out on %s." % st["expires"].astimezone().strftime("%b %-d, %Y"))
    return redirect(url_for("manage") + "#tailscale")


@app.route("/manage/tailscale", methods=["POST"])
@admin_required
def tailscale_pick():
    set_setting("ts_device", request.form.get("device", ""))
    if not tailscale.configured():
        host = request.form.get("join_host", "").strip()[:100]
        if host and not re.match(r"^[A-Za-z0-9.:-]+$", host):
            flash("That address has characters an address can't have.")
            return redirect(url_for("manage") + "#tailscale")
        set_setting("join_host", host)
    flash("Saved. Players now join at %s." % (join_host() or "(no address yet)"))
    return redirect(url_for("manage") + "#tailscale")


@app.route("/admin/backup", methods=["POST"])
@admin_required
def admin_backup():
    try:
        path = backup.run()
        flash("Backed up to %s." % path)
    except Exception as e:
        flash("Backup failed: %s" % e)
    return redirect(url_for("manage") + "#backups")


@app.route("/admin/join-alerts", methods=["POST"])
@admin_required
def join_alerts():
    on = bool(request.form.get("on"))
    set_setting("join_alerts", "1" if on else "0")
    flash("You'll get a notification when someone joins a server." if on else "Join notifications are off.")
    return redirect(url_for("manage") + "#notifications")


@app.route("/admin/test-alert", methods=["POST"])
@admin_required
def test_alert():
    if not pushover.configured():
        flash("Phone notifications aren't set up. Set PUSHOVER_USER_KEY and PUSHOVER_APP_TOKEN on the container.")
    else:
        try:
            pushover.send("%s: test notification" % APP_NAME, "Notifications from Games will arrive like this one.")
            flash("Test notification sent. It should reach your phone in a few seconds.")
        except pushover.PushoverError as e:
            flash(str(e))
    return redirect(url_for("manage") + "#notifications")


# ---------- the server dashboard's App health tile ----------
# DASHBOARD_KEY is the key shared with the unraid-dashboard container (empty = turned off).
DASHBOARD_KEY = os.environ.get("DASHBOARD_KEY", "").strip()


@app.route("/api/dashboard/health")
def api_dashboard_health():
    """Servers online and crashed, players on, people asking to play and server requests, as counts."""
    sent = request.headers.get("Authorization", "")
    if not (DASHBOARD_KEY and hmac.compare_digest(sent.encode(), ("Bearer " + DASHBOARD_KEY).encode())):
        return jsonify({"error": "Wrong or missing DASHBOARD_KEY"}), 403
    states = [games.status(s)[0] for s in db().execute("SELECT * FROM servers")]
    players = sum(((games.STATE.get(s["id"]) or {}).get("ping") or {}).get("online") or 0
                  for s in db().execute("SELECT id FROM servers"))
    asking = db().execute("SELECT COUNT(*) FROM users WHERE access = 'requested'").fetchone()[0]
    wants = db().execute("SELECT COUNT(*) FROM requests WHERE status = 'open'").fetchone()[0]
    return jsonify({"stats": [
        {"label": "Servers online", "value": states.count("online"), "tone": "", "path": "/manage"},
        {"label": "Players on", "value": players, "tone": "", "path": "/"},
        {"label": "Asking to play", "value": asking, "tone": "warn", "path": "/manage/players"},
        {"label": "Server requests", "value": wants, "tone": "warn", "path": "/manage"},
        {"label": "Crashed", "value": states.count("crashed") + states.count("failed"), "tone": "bad",
         "path": "/manage"}, _backup_stat("/manage")]})


def _backup_stat(path):
    """The last database backup: amber when it failed or is over two days old."""
    b = backup.last()
    if not b["at"]:
        return {"label": "Backup", "value": "None yet", "tone": "", "path": path}
    age = time.time() - b["at"]
    when = "%d min ago" % max(1, age // 60) if age < 3600 else "%d h ago" % (age // 3600) if age < 172800 else \
        "%d days ago" % (age // 86400)
    return {"label": "Backup failed" if b["error"] else "Backup", "value": when,
            "tone": "warn" if b["error"] or age > 2 * 86400 else "", "path": path}


@app.route("/healthz")
def healthz():
    return "ok"


# ---------- installable web app ----------

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
PRECACHE = ["style.css", "app.js", "icon.svg", "icon-192.png", "install.js", "install.css"]


def _asset_version():
    """Changes whenever a static file changes, so a new image (Force Update) replaces the cache."""
    import hashlib
    h = hashlib.sha256()
    for root, _, files in sorted(os.walk(STATIC_DIR)):
        for name in sorted(files):
            with open(os.path.join(root, name), "rb") as f:
                h.update(name.encode() + f.read())
    return h.hexdigest()[:12]


ASSET_VERSION = _asset_version()


def asset(filename):
    return url_for("static", filename=filename, v=ASSET_VERSION)


app.jinja_env.globals.update(asset=asset)


@app.route("/manifest.webmanifest")
def manifest():
    t = _theme()
    resp = jsonify({
        "name": "%s Games" % APP_NAME, "short_name": "Games", "id": "/",
        "description": "Game servers on %s" % APP_NAME,
        "start_url": "/", "scope": "/", "display": "standalone",
        "background_color": "#0f1115", "theme_color": "#0f1115",
        "icons": [
            {"src": asset("icons/glass/%s-192.png" % t), "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": asset("icons/glass/%s-512.png" % t), "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": asset("icons/glass/%s-maskable.png" % t), "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    })
    resp.mimetype = "application/manifest+json"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/sw.js")
def service_worker():
    with open(os.path.join(STATIC_DIR, "sw.js")) as f:
        body = f.read()
    body = body.replace("__VERSION__", ASSET_VERSION).replace(
        "__PRECACHE__", jsonify([asset(n) for n in PRECACHE] + [url_for("offline")]).get_data(as_text=True).strip())
    resp = Response(body, mimetype="text/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/offline")
def offline():
    resp = Response(render_template("offline.html"))
    resp.headers["Cache-Control"] = "no-cache"
    return resp


init_db()
worker.start()
backup.start()
