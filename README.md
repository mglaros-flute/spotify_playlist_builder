# Spotify Playlist Builder

Builds a private Spotify playlist ("Heavy Rotation Favorites") from your Liked Songs, keeping only tracks by the bands in your Heavy Rotation Queue tracker (`docs/index.html`), ordered by band, then album release date and track number.

- Matches by Spotify artist ID (learned once and saved in `artist_ids.json`), so bands with the same name don't mix.
- Collapses duplicate versions of a song (remasters, deluxe/bonus editions, single vs album version).
- Caches your Liked Songs locally, so a refresh with no changes costs about 3 API requests.
- Rebuilds the playlist only when something changed (new likes, unlikes, or manual edits), then verifies it.

## Setup

1. Create an app at https://developer.spotify.com/dashboard
   - Redirect URI: `http://127.0.0.1:8888/callback`
   - API: Web API
2. Copy the app's Client ID and Client Secret.
3. Run:

   ```bash
   chmod +x run.sh
   ./run.sh --dry-run
   ```

   The first run asks for your Client ID and Secret, saves them to `.env` (readable only by you, never committed), creates a virtual environment, installs `spotipy`, and opens your browser once to approve access.

## Usage

```bash
./run.sh              # build or refresh the playlist
./run.sh --dry-run    # preview matches and collapsed duplicates; change nothing
./run.sh --verify     # compare the playlist with your likes; change nothing
./run.sh --full       # force a full rescan of your Liked Songs
./run.sh --name "My Mix" --public
./run.sh --reset      # re-enter your Spotify credentials
```

## Where the band list comes from

The script reads bands, in tracker order, straight from the Heavy Rotation Queue page at `docs/index.html`, so the tracker is the single source of truth. Add a band to the tracker and the next run picks it up.

`artist_ids.json` maps each band to its Spotify artist ID. It fills in automatically the first time a band shows up in your likes. To pin a band to exact artist(s), edit it, for example when Spotify splits one band across two profiles:

```json
"Acrania": ["6D3PbIyyqH2NaqPZSE6X5N", "2Lvo1Nds7kn1ecNwHqxQZa"]
```

## Files that stay local (in .gitignore)

- `.env`: your Spotify Client ID and Secret
- `.cache`: your Spotify login token
- `.playlist_state.json`: cached Liked Songs and playlist state
- `.venv/`: Python virtual environment

## Notes

- Requires Python 3.9+.
- Uses Spotify's post-February-2026 Web API endpoints (`POST /me/playlists`, `/playlists/{id}/items`).
- Development-mode Spotify apps have a small request quota. If you hit it, the script stops and tells you when to retry.
