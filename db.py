import datetime as dt
import os
import sqlite3

DATA_DIR = os.environ.get("DATA_DIR", "/config")
DB_PATH = os.path.join(DATA_DIR, "games.db")


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def utcnow():
    return dt.datetime.utcnow().replace(microsecond=0)


def now_iso():
    return utcnow().isoformat()


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = connect()
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            plex_id INTEGER NOT NULL UNIQUE,
            username TEXT NOT NULL,
            thumb TEXT,
            email TEXT,
            is_admin INTEGER NOT NULL DEFAULT 0,
            color TEXT,
            mc_name TEXT,                 -- their Minecraft (Java) username, for whitelists
            -- none -> requested -> approved. Approved players are on every whitelist and get a Tailscale invite.
            access TEXT NOT NULL DEFAULT 'none',
            requested_at TEXT,
            ts_invite_id TEXT,            -- Tailscale device invite for the server
            ts_invite_url TEXT,
            ts_accepted INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            last_login TEXT
        );
        CREATE TABLE IF NOT EXISTS servers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT NOT NULL UNIQUE,       -- folder and container name (mc-<slug>)
            name TEXT NOT NULL,
            about TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT 'PAPER',   -- itzg TYPE, or MODRINTH / CURSEFORGE for modpacks
            version TEXT NOT NULL DEFAULT 'LATEST',
            modpack TEXT NOT NULL DEFAULT '',
            java TEXT NOT NULL DEFAULT 'latest',  -- image tag
            memory_gb REAL NOT NULL DEFAULT 4,
            port INTEGER NOT NULL UNIQUE,
            difficulty TEXT NOT NULL DEFAULT 'normal',
            gamemode TEXT NOT NULL DEFAULT 'survival',
            max_players INTEGER NOT NULL DEFAULT 10,
            motd TEXT NOT NULL DEFAULT '',
            seed TEXT NOT NULL DEFAULT '',
            pvp INTEGER NOT NULL DEFAULT 1,
            whitelist INTEGER NOT NULL DEFAULT 1,
            extra_players TEXT NOT NULL DEFAULT '',   -- more whitelisted names, one per line
            ops TEXT NOT NULL DEFAULT '',             -- operators, one per line
            extra_env TEXT NOT NULL DEFAULT '',       -- KEY=value lines passed to the container
            idle_minutes INTEGER NOT NULL DEFAULT 30, -- 0 = never sleep
            daily_backup INTEGER NOT NULL DEFAULT 1,
            hidden INTEGER NOT NULL DEFAULT 0,        -- only the admin sees it
            want TEXT NOT NULL DEFAULT 'stopped',     -- running / stopped: what the panel last asked for
            setup_error TEXT,
            busy TEXT,                                -- "Installing", "Updating", "Backing up"... while a job runs
            last_players_at REAL,                     -- last time anyone was online
            started_at REAL,
            started_by TEXT,
            restart_count INTEGER NOT NULL DEFAULT 0,
            game TEXT NOT NULL DEFAULT 'minecraft',   -- minecraft / valheim / terraria
            password TEXT NOT NULL DEFAULT '',        -- Valheim and Terraria: what players type to join
            world TEXT NOT NULL DEFAULT '',           -- Valheim and Terraria: the world's file name
            world_size TEXT NOT NULL DEFAULT 'medium',  -- Terraria: small / medium / large (new worlds only)
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS seen (
            server_id INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            first_seen REAL NOT NULL,
            last_seen REAL NOT NULL,
            PRIMARY KEY (server_id, name)
        );
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            server_id INTEGER,
            at REAL NOT NULL,
            kind TEXT NOT NULL,      -- start, stop, sleep, crash, backup, update, error, join
            text TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS events_server ON events (server_id, at);
        CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            what TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',   -- open / done / declined
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS attempts (
            who TEXT NOT NULL,
            kind TEXT NOT NULL,
            at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS attempts_idx ON attempts (who, kind, at);
        -- The most players on each server in each hour it was running (hour = Unix time of the hour's start).
        CREATE TABLE IF NOT EXISTS player_hours (
            server_id INTEGER NOT NULL,
            hour INTEGER NOT NULL,
            peak INTEGER NOT NULL,
            PRIMARY KEY (server_id, hour)
        ) WITHOUT ROWID;
        """
    )
    _add_columns(conn, "servers", [
        ("game", "TEXT NOT NULL DEFAULT 'minecraft'"), ("password", "TEXT NOT NULL DEFAULT ''"),
        ("world", "TEXT NOT NULL DEFAULT ''"), ("world_size", "TEXT NOT NULL DEFAULT 'medium'"),
    ])
    conn.commit()
    conn.close()


def _add_columns(conn, table, cols):
    """Columns added after a table was first made (CREATE TABLE IF NOT EXISTS leaves old tables as they were)."""
    have = {r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)}
    for name, decl in cols:
        if name not in have:
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, decl))


def get_setting(key, default=None):
    conn = connect()
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    finally:
        conn.close()
    return row["value"] if row and row["value"] is not None else default


def set_setting(key, value):
    conn = connect()
    try:
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (key, value))
        conn.commit()
    finally:
        conn.close()


def event(server_id, kind, text, conn=None):
    import time
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("INSERT INTO events (server_id, at, kind, text) VALUES (?,?,?,?)", (server_id, time.time(), kind, text))
        conn.execute("DELETE FROM events WHERE at < ?", (time.time() - 90 * 86400,))
        conn.commit()
    finally:
        if own:
            conn.close()
