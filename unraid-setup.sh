#!/bin/bash
# Makes the X-Ray folders with tight permissions and stores the Plex token as a secret file
# the scanner reads. Safe to run again. Run as root in the Unraid terminal, BEFORE installing
# the containers (Docker would otherwise create the folders, and the token path as a folder,
# owned by root).
#
#   Unraid templates:  bash unraid-setup.sh /mnt/user/appdata/liquiflux-xray
#   Docker Compose:    bash unraid-setup.sh            (reads XRAY_APPDATA from .env)
set -euo pipefail
cd "$(dirname "$0")"
APPDATA="${1:-}"
if [ -z "$APPDATA" ]; then
  [ -f .env ] || { echo "Give the appdata folder (e.g. /mnt/user/appdata/liquiflux-xray), or copy .env.example to .env first."; exit 1; }
  APPDATA=$(grep -E '^XRAY_APPDATA=' .env | cut -d= -f2-)
fi
[ -n "$APPDATA" ] || { echo "XRAY_APPDATA isn't set"; exit 1; }
case "$APPDATA" in /*) ;; *) echo "Use an absolute path."; exit 1;; esac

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
