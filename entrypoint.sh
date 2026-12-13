#!/bin/sh
# Start as root only long enough to hand the folders to the app user, then drop to it.
# PUID/PGID default to Unraid's nobody:users (99:100). The game servers run as the same user, so the app can
# back up and restore their files. The app user also joins the group that owns the Docker socket.
set -e
PUID="${PUID:-99}"
PGID="${PGID:-100}"
if [ "$(id -u)" = "0" ]; then
  mkdir -p "$DATA_DIR" "$SERVERS_DIR" "$BACKUPS_DIR"
  chown -R "$PUID:$PGID" "$DATA_DIR" "$BACKUPS_DIR"
  chown "$PUID:$PGID" "$SERVERS_DIR" 2>/dev/null || true
  umask 0002
  GROUPS_ARG="--clear-groups"
  SOCK="${DOCKER_HOST#unix://}"
  [ -z "$DOCKER_HOST" ] && SOCK=/var/run/docker.sock
  if [ -S "$SOCK" ]; then
    SGID="$(stat -c %g "$SOCK")"
    GROUPS_ARG="--groups=$SGID"
  fi
  exec setpriv --reuid="$PUID" --regid="$PGID" $GROUPS_ARG -- "$@"
fi
exec "$@"
