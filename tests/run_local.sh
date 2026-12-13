#!/bin/sh
# Runs the app against the pretend Docker in tests/fake_docker.py, with data in /tmp/gs.
# Then sign in as the admin with: python3 tests/login_as.py 1  (prints a cookie to set)
cd "$(dirname "$0")/.."
mkdir -p /tmp/gs
python3 tests/fake_docker.py /tmp/fake-docker.sock &
sleep 1
DATA_DIR=/tmp/gs/config SERVERS_DIR=/tmp/gs/servers BACKUPS_DIR=/tmp/gs/backups HOST_SERVERS_DIR=/tmp/gs/servers \
DOCKER_HOST=unix:///tmp/fake-docker.sock SERVER_HOST=127.0.0.1 JOIN_HOST="${JOIN_HOST:-100.101.102.103}" \
PLEX_TOKEN=test FIRST_PORT="${FIRST_PORT:-25565}" exec "${PYTHON:-python3}" -m flask --app app run -p "${PORT:-8098}"
