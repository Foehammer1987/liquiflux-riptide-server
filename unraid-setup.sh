#!/bin/bash
# Makes the Riptide folders with tight permissions and stores the Plex token as a secret file
# the scanner reads. Safe to run again. Run as root in the Unraid terminal, BEFORE installing
# the containers (Docker would otherwise create the folders, and the token path as a folder,
# owned by root).
#
#   Unraid templates:  bash unraid-setup.sh /mnt/user/appdata/liquiflux-riptide
#   Docker Compose:    bash unraid-setup.sh            (reads RIPTIDE_APPDATA from .env)
set -euo pipefail
cd "$(dirname "$0")"
APPDATA="${1:-}"
if [ -z "$APPDATA" ]; then
  [ -f .env ] || { echo "Give the appdata folder (e.g. /mnt/user/appdata/liquiflux-riptide), or copy .env.example to .env first."; exit 1; }
  APPDATA=$(grep -E '^RIPTIDE_APPDATA=' .env | tail -n1 | cut -d= -f2-)
  # A .env from before the rename (X-Ray) still works.
  [ -n "$APPDATA" ] || APPDATA=$(grep -E '^XRAY_APPDATA=' .env | tail -n1 | cut -d= -f2-)
fi
[ -n "$APPDATA" ] || { echo "RIPTIDE_APPDATA isn't set"; exit 1; }
case "$APPDATA" in /*) ;; *) echo "Use an absolute path."; exit 1;; esac
# Upgrading from X-Ray: if the new default folder doesn't exist yet but the old one sits next to
# where it would be, keep using the old one (nothing is copied or moved).
if [ ! -e "$APPDATA" ] && [ "$(basename "$APPDATA")" = "liquiflux-riptide" ] && [ -d "$(dirname "$APPDATA")/liquiflux-xray" ]; then
  APPDATA="$(dirname "$APPDATA")/liquiflux-xray"
  echo "Using the existing X-Ray folder $APPDATA (point the containers' paths at it too)."
fi

mkdir -p "$APPDATA"/{timelines,status,import,cache,config,secrets}
chown -R 99:100 "$APPDATA"/{timelines,status,import,cache,config}
chmod 750 "$APPDATA" "$APPDATA"/{timelines,status,import,cache,config}
chown 99:100 "$APPDATA"

# The token file is readable only by the scanner's user, inside a folder only root can open
# (the container gets the file through a bind mount, so it doesn't need the folder).
chown root:root "$APPDATA/secrets"
chmod 700 "$APPDATA/secrets"
[ -d "$APPDATA/secrets/plex_token" ] && rmdir "$APPDATA/secrets/plex_token" 2>/dev/null || true
if [ ! -s "$APPDATA/secrets/plex_token" ]; then
  read -rsp "Plex token for your server (typing is hidden): " TOKEN; echo
  # Forgive what people paste: spaces around it, or the "X-Plex-Token=" part of the address.
  TOKEN="${TOKEN//[[:space:]]/}"; TOKEN="${TOKEN#*X-Plex-Token=}"; TOKEN="${TOKEN%%&*}"
  # Only letters, digits, - and _ (what Plex tokens are made of) ever get written to the file.
  [[ "$TOKEN" =~ ^[A-Za-z0-9_-]{8,128}$ ]] || { echo "That doesn't look like a Plex token."; exit 1; }
  umask 077
  printf '%s' "$TOKEN" > "$APPDATA/secrets/plex_token"
  unset TOKEN
fi
chown 99:100 "$APPDATA/secrets/plex_token"
chmod 400 "$APPDATA/secrets/plex_token"
echo "Folders ready under $APPDATA. Next: install the two containers (templates or docker compose up -d)."
