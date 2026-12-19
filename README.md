# Games (game server panel)

A control panel for DevinServer's game servers: Minecraft (Java Edition), Valheim and Terraria. It doesn't run the
games itself: each server is its own Docker container, and this app creates, starts, stops, updates and backs them
up through the Docker socket. Minecraft servers are made from
[itzg/minecraft-server](https://docker-minecraft-server.readthedocs.io/), Valheim from
[valheim-server](https://github.com/community-valheim-tools/valheim-server-docker) and Terraria from
[terraria-docker](https://github.com/PassiveLemon/terraria-docker).

## For players

- **Sign in with Plex**, like the other apps. Anyone your Plex server is shared with can sign in
  (`ALLOW_FRIENDS=false` keeps it to you). The server owner's account is the admin.
- **Closed beta (optional):** with `ACCESS_API_URL` and `ACCESS_API_KEY` set, a friend can sign in only if the
  invite app allows them to use Games (`?app=games`), checked again every day.
- **Getting set up** (one time): add your Minecraft username (optional once there's a Valheim or Terraria
  server), ask to play (you get a Pushover message), and once
  approved, install Tailscale and accept the invite shown on the page.
- **Delete my account** (*Settings*): after typing DELETE, a player's account goes with their requests, and their
  Minecraft name comes off every whitelist (live on running servers), the seen-players lists and join history. An
  unaccepted Tailscale invite is cancelled. Servers and worlds are shared, so they stay. With the access list on,
  they also come off Games' list in the invite app (`DELETE ?app=games&…`), so coming back needs a new invite;
  other apps and Plex aren't touched. You get a Pushover note if it's set up (it says if their Tailscale share
  needs removing by hand). The owner's account can't be deleted.
- **Servers**: each one shows if it's online, asleep, starting or crashed, who's on (from the game's own server
  list ping, or from the log for Valheim and Terraria), the address to join with and a copy button, and how to
  join in that game. Valheim and Terraria servers show their password to approved players. Approved players can **start a server that's asleep**.
  The cards update by themselves every few seconds.
- **Ask for a server**: a new world, version or modpack. You get a Pushover message and answer it in Manage.

## For you (Manage)

- **New Server** starts with the game: Minecraft, Valheim or Terraria.

- **New Server**: Paper, Vanilla, Fabric, Forge, NeoForge, a **Modrinth modpack** (paste its link) or a
  **CurseForge modpack** (needs `CF_API_KEY`, a free key from console.curseforge.com). Pick the version, memory,
  players, difficulty, game mode, seed, PvP and whitelist. Java is picked to match the version. More: extra
  whitelisted names, operators and any other itzg setting as `NAME=value` lines.
- **Valheim**: world name, password (at least 5 characters, and not part of the server's name, or Valheim won't
  start), world preset (Normal, Casual, Easy, Hard, Hardcore, Immersive, Hammer) and a memory limit (4 to 8 GB).
  It's kept off the public server list; friends join with the address. Ports start at 2456, and each server takes
  two (its port and the next, both UDP). The first start downloads the Valheim server (about 1 GB) into
  `/servers/<name>/server`, and the image keeps it up to date by itself while nobody's on. No console commands;
  admins go in `adminlist.txt` (Steam IDs) in the server's files.
- **Terraria**: world name, size and difficulty (Classic, Expert, Master, Journey) for the new world, password
  (optional), max players, message and seed, and the version (`LATEST`, or e.g. `1.4.4.9`; players need the same
  version). Ports start at 7777. The console sends commands (`say`, `save`, `playing`, `kick`…) and the answer shows
  in the log.
- Each Minecraft server gets the next free port from 25565. Its files are in `/servers/<name>/data`
  (`/mnt/user/appdata/game-servers` on Unraid), so you can add mods or plugins over the network.
- **Start, Stop, Restart, Update** (download the newest image and make the container again), **Back Up Now**,
  **Settings**, and **Delete** (keeps the files unless you tick the box).
- **Console**: the server's log, refreshing every few seconds, and a box to run server commands (through the
  image's `rcon-cli`).
- **Backups** per server: download, restore (stop the server first; the files it replaces go to
  `data.before-restore`) or delete.
- **New Server From This** on a backup: a new server (same game, settings copied, next free port) that starts with
  that backup's world. The original server isn't touched, so it's a safe way to try a mod or go back in time.
- **Players on, last 7 days**: a bar for each hour the server ran, as high as the most players on in it, with the
  busiest hour and how many days it was played. Kept for 30 days.
- **Join notifications** (Manage, Phone notifications, off at first): a Pushover message when someone joins a
  server, with who else is on.
- **Activity** (started by whom, went to sleep, crashed, joined, backups) and **who's played** each server.
- **Players**: approve, decline or remove people, fix their Minecraft name, and make or remake their Tailscale
  invite. Approved players are on every whitelisted server (added live with `whitelist add` on running servers),
  and you're an operator everywhere with the Minecraft name in your Settings.

Settings, the whitelist and the image are fingerprinted on the container, so a change is used the next time the
server starts (the container is made again; the world is in the data folder and isn't touched).

## Sleeping, crashes, backups, updates

- **Sleep**: a server with nobody on for its sleep time (30 minutes by default, 0 = never) is stopped to give
  its memory back. Every game saves the world as it stops (Valheim gets 2 minutes for that). Anyone approved can wake it from the Servers page.
- **Crashes**: containers restart up to 3 times on a crash. Each crash is a Pushover message, and a server that
  stays down shows as Crashed with its log in Manage.
- **World backups**: every day after `BACKUP_HOUR` (4 am), each server that was played since its last backup is
  saved as a .tar.gz in `/backups/<name>` (`/mnt/user/backups/game-servers`), keeping `WORLD_BACKUP_KEEP` (7).
  Running Minecraft servers are told to `save-all flush` and pause saving while the copy is made; Terraria is told
  to `save` first; Valheim's save files are always whole, so they're copied as they are.
- **Database backups**: the app's own database is copied to `/config/backups` daily, 14 kept, like the other apps.
- **Auto update**: the game images in use are downloaded again each night (`AUTO_UPDATE=false` turns it off),
  and a server picks up a new image the next time it starts. With `VERSION=LATEST` the server also moves to the
  newest Minecraft then.

## Tailscale (how friends get in)

Run Tailscale once on Unraid (the Tailscale plugin in Unraid 7). The game servers publish their ports on the
Unraid machine, so anyone who can reach it over Tailscale can join, and no ports are opened on the router.

Friends don't join your tailnet. The Unraid machine is **shared** with them (Tailscale's machine sharing), so
they see that one machine and nothing else. Each friend needs the free Tailscale app and account.

- With `TAILSCALE_API_KEY` (an API access token from login.tailscale.com/admin/settings/keys; they last at most
  90 days), pick the Unraid machine under Tailscale on Manage. The join address becomes its 100.x address, and
  approving a player makes a one-time share invite for them, shown on their page and emailed to their Plex email.
  The app notices when they accept it.
- **Key reminder**: the app reads the key's expiry date from Tailscale. Manage shows it under Tailscale, puts a
  banner at the top once it's `TAILSCALE_KEY_WARN_DAYS` (14) days away or expired, and sends a Pushover reminder
  14, 7, 3 and 1 days before and when it runs out. Replace the key in the container's settings.
- Without it, type the Unraid machine's Tailscale address on Manage, share the machine with each player in the
  Tailscale admin console, and mark them connected on Players.
- A shared machine can be reached on all its ports by default. To limit friends to the game ports, add a rule for
  `autogroup:shared` in your tailnet's access controls.
- `JOIN_HOST` overrides the address players see (for example a MagicDNS name).

## Phone alerts (Pushover)

Set `PUSHOVER_USER_KEY` and `PUSHOVER_APP_TOKEN` (the same two names in every app) for messages about crashes,
people asking to play, server requests, and errors in the app's log (the first straight away, then at most one
summary per `ERROR_ALERT_MINUTES`). Manage has a Send a Test Notification button.

## Setup on Unraid

Add the container from `unraid-template.xml` (port 8098). It needs `/var/run/docker.sock`, the `/servers` and
`/backups` folders, and `PLEX_TOKEN`. The app finds the host path of `/servers` by itself, to give each game
server its folder (`HOST_SERVERS_DIR` overrides it). Game servers run as `PUID`/`PGID` (99:100), like the app.

Memory is the real limit: plain Minecraft wants 3 to 4 GB, big modpacks 6 to 10, Valheim 4 to 8 and Terraria 1 to
3. `MAX_MEMORY_GB` caps one server. The app gives each Minecraft container a memory limit a bit above its Java
memory, and Valheim and Terraria containers the limit set on them, so a runaway server can't take Unraid down.

`VALHEIM_IMAGE`, `TERRARIA_IMAGE`, `VALHEIM_FIRST_PORT` (2456) and `TERRARIA_FIRST_PORT` (7777) change the images
and where new servers' ports start.

## Run locally

    python3 -m venv venv && venv/bin/pip install -r requirements.txt
    PYTHON=venv/bin/python tests/run_local.sh        # pretend Docker and Minecraft, data in /tmp/gs

`tests/fake_docker.py` answers the Docker calls the app makes and pretends to be running Minecraft, Valheim and
Terraria servers (with `FAKE_PLAYERS` on).
`tests/login_as.py <user id>` prints a session cookie for signing in without Plex.

`tools/make_icons.py` makes the icons in the dark glass style of the other apps, one per app colour.

## Docker

Every push to `main` builds `ghcr.io/devinrieger96-prog/game-server-app:latest` with GitHub Actions (and again
every Monday for security updates).

## Server dashboard

Set `DASHBOARD_KEY` to the same key as the [server dashboard](https://github.com/devinrieger96-prog/unraid-dashboard) and its **App health** tile shows servers online and crashed, players on, people asking to play and server requests waiting, and the last backup. `GET /api/dashboard/health` (with `Authorization: Bearer <key>`) answers with counts only.
