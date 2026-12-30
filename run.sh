#!/usr/bin/env bash
# Build or refresh the "Heavy Rotation Favorites" Spotify playlist.
#
# First run: asks for your Spotify app Client ID and Secret once, saves them
# to .env in this folder (readable only by you), sets up a Python virtual
# environment and installs the pinned dependencies from requirements.txt.
# Later runs just use the saved values.
#
# Usage:
#   ./run.sh               build/refresh the playlist
#   ./run.sh --dry-run     list matched songs without changing Spotify
#   ./run.sh --verify      compare the playlist with your likes
#   ./run.sh --full        ignore the local cache and start from Spotify
#   ./run.sh --name "My Mix" --public
#   ./run.sh --reset       re-enter your Spotify credentials (must come first)
set -euo pipefail
cd "$(dirname "$0")"

ENV_FILE=".env"
REDIRECT_URI="http://127.0.0.1:8888/callback"

if [[ "${1:-}" == "--reset" ]]; then
  rm -f "$ENV_FILE" .cache
  shift
fi

if [[ ! -f "$ENV_FILE" ]]; then
  echo "First-time setup. Get these from your app at https://developer.spotify.com/dashboard"
  read -r -p "Spotify Client ID: " client_id
  read -r -s -p "Spotify Client Secret (hidden): " client_secret
  echo
  umask 077
  printf 'SPOTIPY_CLIENT_ID=%q\nSPOTIPY_CLIENT_SECRET=%q\nSPOTIPY_REDIRECT_URI=%q\n' \
    "$client_id" "$client_secret" "$REDIRECT_URI" > "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  echo "Saved credentials to $ENV_FILE (only your user can read it)."
fi

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

# Build the virtual environment on first use. One that an interrupted first run left
# unfinished has no activate script yet, so it is built again from scratch.
if [[ ! -f .venv/bin/activate ]]; then
  if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
    echo "This needs Python 3.9 or newer, run as python3. Check yours with: python3 --version" >&2
    exit 1
  fi
  echo "Creating Python virtual environment..."
  python3 -m venv --clear .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
# Install the pinned dependencies on first use, and again whenever requirements.txt changes.
if [[ requirements.txt -nt .venv/.installed ]]; then
  pip install --quiet -r requirements.txt
  touch .venv/.installed
fi

exec python heavy_rotation_playlist.py "$@"
