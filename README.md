# Spotify Playlist Builder

Builds a Spotify playlist, "Heavy Rotation Favorites", from your Liked Songs. It keeps only the songs by bands listed in the [Heavy Rotation Queue](https://michaelglaros.github.io/spotify_playlist_builder/) tracker page (`docs/index.html`) and orders them by band, then by album release date and track number. Run it again after you like or unlike songs, or add a band to the tracker, and the playlist follows.

**Live tracker page:** <https://michaelglaros.github.io/spotify_playlist_builder/>

## What it does

- **Matches bands by Spotify artist ID, not by name.** IDs are learned from your likes the first time a band appears and saved in `artist_ids.json`, so two bands with the same name do not mix.
- **Collapses re-releases of the same recording.** A remaster, a deluxe or bonus edition, or a single version counts as the same song, and the original album track is kept. Live, demo, acoustic and re-recorded versions stay.
- **Uses few requests.** Liked Songs are cached locally, so a refresh with nothing new costs about three requests to Spotify.
- **Writes only when something changed,** then reads the playlist back to confirm that it matches.
- **Stops instead of guessing.** If the tracker page or `artist_ids.json` cannot be read, the run ends with a message and changes nothing.

## Requirements

- macOS or Linux with Bash, Git and Python 3.9 or newer. Check with `python3 --version`. On Debian and Ubuntu, also install the `python3-venv` package.
- A web browser on the same computer, for the one-time Spotify sign-in.
- A Spotify Premium account. In step 2 you create your own Spotify developer app, and Spotify lets an app's owner use the Web API only with Premium. See [Spotify's access tiers](https://developer.spotify.com/documentation/web-api/concepts/access-tiers).

## Setup

You do this once.

1. **Get the code.**

   ```bash
   git clone https://github.com/michaelglaros/spotify_playlist_builder.git
   cd spotify_playlist_builder
   ```

2. **Create a Spotify app.** Open <https://developer.spotify.com/dashboard>, sign in with the Spotify account whose Liked Songs you want to use, and click **Create app**. Fill in the form:
   - **App name** and **App description:** anything you like, for example "Playlist builder".
   - **Redirect URI:** `http://127.0.0.1:8888/callback`, exactly as written here. Spotify does not accept `localhost`.
   - If the form asks which API you plan to use, select **Web API**.
   - Accept the terms and click **Save**.

3. **Find the app's credentials.** The app's page shows the **Client ID**, and **View client secret** shows the **Client Secret**. Keep the secret private, as you would a password.

4. **Run a preview.**

   ```bash
   ./run.sh --dry-run
   ```

   The first run sets everything up:
   - It asks for the Client ID and the Client Secret. Paste each one and press Enter. The secret stays hidden while you paste it. Both are saved in `.env`, which only your user can read and which Git ignores.
   - It creates a Python virtual environment in `.venv` and installs the exact package versions listed in `requirements.txt`.
   - It opens a Spotify page in your browser that asks you to approve access. Approve with the same Spotify account that created the app. The browser then shows "Authentication status: successful" and you can close the tab. The login is saved in `.cache`, so later runs skip this step.

   The preview then reads your Liked Songs and prints the songs the playlist would contain, the duplicate versions it would leave out, and the bands with no liked songs yet. It changes nothing on Spotify.

5. **Build the playlist.**

   ```bash
   ./run.sh
   ```

   The playlist "Heavy Rotation Favorites" appears in your Spotify library. It is private unless you add `--public` on this first build.

Run `./run.sh` again whenever you like or unlike songs or change the band list. If a step fails, see [Troubleshooting](#troubleshooting).

The bands come from the tracker page in `docs/index.html`. To build the playlist from your own bands, edit the list in that file before step 4. [Bands](#bands) describes the format.

## Usage

| Command | What it does |
| --- | --- |
| `./run.sh` | Builds the playlist, or refreshes it if it exists. |
| `./run.sh --dry-run` | Lists the songs it would write and the duplicates it would collapse. Changes nothing on Spotify. |
| `./run.sh --verify` | Compares the playlist with your likes and lists the differences, up to 25 of each kind. Changes nothing. Exits with code 1 when they differ. |
| `./run.sh --full` | Ignores the local cache: rescans all Liked Songs and looks the playlist up in your library again. It finds the playlist even if you renamed it in Spotify, and creates a new one if you deleted it. |
| `./run.sh --name "My Mix" --public` | Uses a playlist with another name. `--public` applies only when the playlist is created. |
| `./run.sh --tracker path/to/page.html` | Reads the bands from another copy of the tracker page. |
| `./run.sh --reset` | Asks for your Spotify credentials again, then runs as usual. `--reset` must be the first argument. |

A run exits with code 0 on success. Any failure exits with a non-zero code and one line that says what went wrong.

## How songs are chosen

### Bands

The band list is read from the source of the tracker page, in page order, so the tracker is the only place to maintain it. Add a band there and the next run picks it up. The script reads two things:

- the finished bands, from `const DONE_BANDS=["Name", "Name"];`
- every other band, one per line, written as `["Name", "note", "tag", ["Album|year"]]`

If one of them cannot be read, the run stops and says which. It does not skip the entry, because that would quietly remove the band's songs from the playlist. The script also counts the band entries in a second way that ignores layout, so an entry that shares its line with other code is reported too. A line that starts with `//` is a comment and is ignored.

### Artist IDs

`artist_ids.json` maps each band to its Spotify artist ID. An entry is added the first time one of the band's songs shows up in your likes, by matching the artist name. After that only the ID counts. A song is included when any of its credited artists is a tracker band, so collaborations are included too.

Edit the file to correct a match, or to cover a band that Spotify splits across two profiles:

```json
"Acrania": ["6D3PbIyyqH2NaqPZSE6X5N", "2Lvo1Nds7kn1ecNwHqxQZa"]
```

The script prints a warning when several artists share a band's name, and when another artist with that name has more of your likes than the saved one.

### Duplicate versions

When you like several versions of one song, one of them stays in the playlist:

- A title that ends in an edition tag, such as `- Remastered 2015`, `(Deluxe Edition)`, `[Bonus Track]` or `(Radio Edit)`, is treated as the same song as the plain title. If you like several recordings with that title, the tagged one joins the recording closest to it in length.
- A single or a compilation track with the same title as an album track is treated as another release of that album track.
- Two album tracks with the same title count as the same song when their lengths are within five seconds, which is what a reissue of the same recording looks like. An "Intro" on two different albums, or a re-recording on a later album, stays in as a separate song.
- A tag that names another recording, such as `(Live)`, `- Demo`, `(Acoustic)` or `(Re-Recorded)`, keeps the song separate, even next to an edition word, as in `(Live; 2011 Remaster)`.

Of the versions that collapse, the script keeps an album track over a single, a single over a compilation, and then the earliest release. The result does not depend on the order you liked the songs in. `--dry-run` lists every collapsed pair.

### Order

Bands appear in tracker order. Within a band, songs are ordered by album release date, then album name, disc and track number.

## Cache and request use

Spotify limits how many requests an app may make (see [rate limits](https://developer.spotify.com/documentation/web-api/concepts/rate-limits)), so the script keeps a local copy of your Liked Songs in `.playlist_state.json`.

- The first run reads all Liked Songs, 50 per request.
- Later runs read only the songs liked since the previous run.
- A full rescan happens when the number of liked songs shows that something was unliked, once a week, and with `--full`.
- The playlist is rewritten only when its songs changed or someone edited it. A rewrite replaces the whole playlist, 100 songs per request, and reads it back to check.

A brief Spotify server error is retried up to three times. A rate limit is never waited out: the run stops and reports it.

## Troubleshooting

**The browser shows "INVALID_CLIENT: Invalid redirect URI".** The redirect URI saved in your Spotify app differs from `http://127.0.0.1:8888/callback`. Open the app on the dashboard, edit it under Basic Information, and make the two match character for character. Then press Ctrl-C in the terminal and run again.

**The browser shows another Spotify error, the terminal says "Spotify sign-in failed", or you changed the app's credentials.** The saved Client ID or Client Secret is wrong. Press Ctrl-C if the script is still waiting, then run `./run.sh --reset` and enter both again.

**"Spotify sign-in needs the port in http://127.0.0.1:8888/callback, and another program on this computer is using it."** The first sign-in listens on port 8888 for the browser's answer. Jupyter uses the same port by default. `lsof -i :8888` shows which program holds it. Close that program and run again.

**"Spotify returned an error (403)."** Spotify refused the request for this account. A personal app works only while its owner has Premium, and only for the owner and the accounts the owner added under User Management ([access tiers](https://developer.spotify.com/documentation/web-api/concepts/access-tiers)). If the browser was signed in to another Spotify account when you approved access, sign out of Spotify there, delete `.cache` in this folder, and run again.

**"Spotify rate limit reached for this app."** Spotify has paused the app's requests. The message says how long to wait when Spotify provides that. Nothing is lost: if the run stopped while writing, the next successful run rebuilds the playlist.

**A band's songs are missing.** Every run lists the bands without a matched liked song. If you have liked songs by one of them, the ID saved in `artist_ids.json` probably belongs to another artist with the same name. Replace it with the right ID, which is the part after `/artist/` in the artist's Spotify link.

**Another band's songs appear.** The cause and the fix are the same: correct the band's entry in `artist_ids.json`.

**You deleted the playlist in Spotify and it does not come back.** Spotify only removes a deleted playlist from your library ([playlists](https://developer.spotify.com/documentation/web-api/concepts/playlists)). It still exists under its ID, and the script keeps updating that hidden copy. Run `./run.sh --full` once to create a new playlist.

**"can't read the band entry on line N."** Each band in the tracker page must sit alone on one line, in the format shown under [Bands](#bands).

**`artist_ids.json` "is not valid JSON".** A hand edit left a syntax error, often a trailing comma. Fix the line the message points to. The script never overwrites a file it cannot read.

## Files

| File | Purpose | In Git |
| --- | --- | --- |
| `heavy_rotation_playlist.py` | The script. | yes |
| `run.sh` | Sets up credentials and the virtual environment, then runs the script. | yes |
| `requirements.txt` | Exact version of every Python package the script installs. | yes |
| `docs/index.html` | The tracker page and band list. | yes |
| `artist_ids.json` | Map from band to Spotify artist ID. Safe to edit. | yes |
| `tests/` | Test suite. | yes |
| `.env` | Your Spotify Client ID and Secret. | no |
| `.cache` | Your Spotify login token. | no |
| `.playlist_state.json` | Cached Liked Songs and the playlist's last known state. Safe to delete. | no |
| `.venv/` | Python virtual environment. | no |

## Development

The tests run the real script against a stand-in for Spotify that lives inside the test process, and `run.sh` against a stand-in for `python3`. They need no Spotify account, make no requests to Spotify and install nothing.

If `./run.sh` has not created `.venv` yet, create it first:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Then run the tests:

```bash
.venv/bin/python -m unittest discover -s tests
```

GitHub Actions runs the same command on every push to `main` and on every pull request, on Python 3.9 and 3.14.

`requirements.txt` lists an exact version for every package, including the ones `spotipy` pulls in, so `run.sh` and CI build the same environment on Python 3.9 through 3.14. `run.sh` installs from it on first use and again whenever the file changes.

The script talks to Spotify only through spotipy's public methods, and a test fails if a call to an internal one is added. A group of tests runs the real spotipy client against a local server and checks the exact requests it sends for the script. Run the tests after changing any version: a failure there shows which request the upgrade changed. The file's header says how to refresh the versions.
