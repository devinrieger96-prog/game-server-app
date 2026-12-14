"""Profile pictures from Plex, served by this app.

A Plex picture link (plex.tv/users/.../avatar) redirects to other sites (Gravatar, Plex's image servers) that
the page isn't allowed to load from, and needs a referrer some browsers don't send. So the server fetches the
picture once, keeps it in /config/avatars, and the page loads it from here. If Plex can't be reached, the
person's initial is drawn instead, so there's never a broken image.
"""
import hashlib
import html
import os
import urllib.parse

import requests
from flask import Response, send_file

from db import DATA_DIR

AVATAR_DIR = os.path.join(DATA_DIR, "avatars")
MAX_BYTES = 3_000_000
COLORS = ("#7c9cff", "#f59e0b", "#34d399", "#f472b6", "#a78bfa", "#38bdf8", "#fb7185", "#facc15")


def version(thumb):
    """Short hash of the picture link: goes in the page's link so a new picture isn't hidden by the cache."""
    return hashlib.sha1((thumb or "").encode()).hexdigest()[:10]


def allowed(thumb):
    """Only Plex's own picture links are fetched."""
    thumb = thumb or ""
    host = (urllib.parse.urlparse(thumb).hostname or "").lower()
    return thumb.startswith("https://") and (host == "plex.tv" or host.endswith(".plex.tv"))


def initial(name):
    """An SVG circle with the person's first letter, for when there's no picture."""
    name = (name or "?").strip() or "?"
    letter = html.escape(name[:1].upper())
    color = COLORS[int(hashlib.sha1(name.lower().encode()).hexdigest(), 16) % len(COLORS)]
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><circle cx="32" cy="32" r="32" fill="%s"/>'
           '<text x="32" y="32" dy=".35em" text-anchor="middle" font-family="Inter,Arial,sans-serif" font-size="30" '
           'font-weight="700" fill="#0b0c10">%s</text></svg>') % (color, letter)
    resp = Response(svg, mimetype="image/svg+xml")
    resp.headers["Cache-Control"] = "private, max-age=600"
    resp.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
    return resp


def serve(key, thumb, name="", agent="plex-app"):
    """The picture for `key` (a user id, or any short name) from Plex link `thumb`, fetched once and kept."""
    if not allowed(thumb):
        return initial(name)
    safe = "".join(c for c in str(key) if c.isalnum() or c in "-_")[:40] or "x"
    path = os.path.join(AVATAR_DIR, "%s-%s" % (safe, version(thumb)))
    if not os.path.exists(path):
        try:
            r = requests.get(thumb, timeout=10, headers={"User-Agent": agent})
        except requests.RequestException:
            return initial(name)
        kind = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if r.status_code != 200 or not kind.startswith("image/") or kind == "image/svg+xml" or len(r.content) > MAX_BYTES:
            return initial(name)
        os.makedirs(AVATAR_DIR, exist_ok=True)
        for old in os.listdir(AVATAR_DIR):  # an older picture of the same person
            if old.startswith(safe + "-"):
                try:
                    os.remove(os.path.join(AVATAR_DIR, old))
                except OSError:
                    pass
        with open(path + ".type", "w") as fh:
            fh.write(kind)
        with open(path + ".tmp", "wb") as fh:
            fh.write(r.content)
        os.replace(path + ".tmp", path)
    try:
        with open(path + ".type") as fh:
            kind = fh.read().strip() or "image/jpeg"
    except OSError:
        kind = "image/jpeg"
    resp = send_file(path, mimetype=kind, max_age=7 * 86400)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


def forget(key):
    """Delete the kept picture of `key` (someone who deleted their account)."""
    safe = "".join(c for c in str(key) if c.isalnum() or c in "-_")[:40] or "x"
    try:
        names = os.listdir(AVATAR_DIR)
    except OSError:
        return
    for name in names:
        if name.startswith(safe + "-"):
            try:
                os.remove(os.path.join(AVATAR_DIR, name))
            except OSError:
                pass
