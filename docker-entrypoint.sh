#!/bin/sh
# Container entrypoint.
#   serve (default)        -> scheduler + web UI
#   anything else          -> passed to musicsync.py, e.g.  doctor | status | audit | spotify-auth | rebase-paths OLD NEW
set -eu
PUID="${PUID:-1000}"
PGID="${PGID:-100}"
export HOME=/data/home

# Phase 1 (root): make sure the state volume belongs to the chosen user, then drop privileges.
if [ "$(id -u)" = "0" ] && [ "$PUID" != "0" ]; then
  mkdir -p /data /data/home
  chown -R "$PUID:$PGID" /data
  exec gosu "$PUID:$PGID" /usr/local/bin/docker-entrypoint.sh "$@"
fi

# Phase 2 (unprivileged)
mkdir -p "$HOME"
cmd="${1:-serve}"

if [ "$cmd" = "serve" ] && [ "${UPDATE_YTDLP:-1}" = "1" ]; then
  # YouTube changes break old yt-dlp releases quickly; refresh it at start (non-fatal).
  if timeout 120 pip install --user -q -U yt-dlp >/dev/null 2>&1; then
    echo "[entrypoint] yt-dlp is up to date"
  else
    echo "[entrypoint] could not update yt-dlp (offline?) - continuing with the bundled version"
  fi
fi

case "$cmd" in
  serve) shift || true; exec python /app/supervisor.py "$@" ;;
  *)     exec python /app/musicsync.py "$@" ;;
esac
