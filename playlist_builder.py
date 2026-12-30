#!/usr/bin/env python3
"""
Build a Spotify playlist from your Liked Songs, keeping only tracks by the artists
listed in docs/artists.txt.

How it works:
  1. Reads the playlist's name and the artists, in order, from docs/artists.txt:
     a line such as "Playlist: My Favorites", then one artist per line. A line that
     starts with # is a heading and is skipped. A list that can't be used stops the
     run instead of being guessed at.
     To pin an artist to exact Spotify artist(s), set it in artist_ids.json,
     e.g. "Some Artist": ["id1", "id2"].
  2. Reads your Liked Songs through a local cache (.playlist_state.json):
     the first run reads everything; later runs fetch only songs liked since
     the last run. A full rescan happens automatically when the liked-song
     total doesn't add up (you unliked something), once a week, or with --full.
  3. Matches liked songs by Spotify artist ID, not by name. IDs are learned
     from your likes the first time an artist appears and saved to
     artist_ids.json, so a different artist with the same name never matches.
  4. Collapses duplicate versions of the same song (remasters, deluxe/bonus
     editions, single vs album version), keeping the original album track.
     Live, demo, acoustic and re-recorded versions stay, and so do two
     different songs that share a title.
  5. Orders by artist (list order), album release date, disc and track number.
  6. Skips the write if nothing changed (checked with the playlist's snapshot
     ID, one request); otherwise fully rebuilds it, so unliked songs drop out,
     then reads it back to verify.
  7. Follows the playlist name in docs/artists.txt: when the name changes, the
     playlist this computer remembers is renamed on Spotify.

A no-change refresh costs about 3 API requests. A Spotify or network failure
ends the run with one line and exit code 1; the next successful run puts
right whatever a failed run left behind.

Flags:
  --dry-run   show what would be written; change nothing on Spotify
  --verify    only compare the existing playlist with your likes
  --full      ignore the local cache: rescan your Liked Songs and look the
              playlist up in your library again (finds it after a rename in
              the Spotify app, replaces it after a delete)
  --public    make a newly created playlist public

Environment (handled by run.sh): SPOTIPY_CLIENT_ID, SPOTIPY_CLIENT_SECRET,
SPOTIPY_REDIRECT_URI=http://127.0.0.1:8888/callback.
Requires: pip install -r requirements.txt.  Tests: python -m unittest discover -s tests
"""

import argparse
import difflib
import errno
import json
import os
import re
import sys
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import requests
import spotipy
from requests.adapters import HTTPAdapter
from spotipy.oauth2 import SpotifyOAuth, SpotifyOauthError
from urllib3.util.retry import Retry

SCOPES = "user-library-read playlist-read-private playlist-modify-private playlist-modify-public"
ARTISTS_FILE = Path("docs/artists.txt")
ID_FILE = Path("artist_ids.json")
STATE_FILE = Path(".playlist_state.json")
FULL_RESCAN_DAYS = 7
CACHE_VERSION = 2        # raise when the cached fields change, to force one full rescan
DEFAULT_DESCRIPTION = "Liked songs by the artists in my list, in album order."
# A line of the artist list that sets something instead of naming an artist.
SETTING = re.compile(r"(playlist|description)\s*:\s*(.*)", re.I)

# A trailing " - Remastered 2015", " (Deluxe Edition)" or " [Bonus Track]" marks a
# re-release of the same recording, so the tag is dropped before titles are compared.
# The words must stand alone ("edit" is not found inside "Meditation"), and a tag that
# also names a different recording, such as "(Live; 2011 Remaster)", is left in place.
BRACKET_TAG = re.compile(r"\s*(?:\(([^()]*)\)|\[([^\[\]]*)\])\s*$")
DASH_TAG = re.compile(r"\s*-\s+([^-]+)$")
EDITION = re.compile(r"\b(?:remaster\w*|deluxe|bonus\w*|mono|stereo|explicit|edit|edition|"
                     r"(?:single|album|clean) version)\b")
OTHER_RECORDING = re.compile(r"\b(?:live|demos?|acoustic|instrumental|unplugged|orchestral|"
                             r"remix\w*|re-?record\w*|rehearsal|sessions?)\b")
SAME_LENGTH_MS = 5000    # two tracks this close in length are taken to be one recording
ALBUM_TYPE_RANK = {"album": 0, "single": 1, "compilation": 2}


# ---------- helpers ----------

def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm(name: str) -> str:
    """Lowercase, strip accents and punctuation so 'Mgła' == 'Mgla'. A name made only
    of symbols, such as '!!!', is kept as written, so that it still differs from '?'."""
    s = unicodedata.normalize("NFKD", name)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("ł", "l").replace("Ł", "l").replace("ø", "o").replace("æ", "ae")
    s = s.lower().replace("&", "and")
    return "".join(c for c in s if c.isalnum()) or s.strip()


def base_title(title: str) -> str:
    """Song title with edition/remaster tags removed, normalized for comparison."""
    t = title
    while True:
        # The innermost tag first, so "Part I (Remastered)" loses only "(Remastered)".
        for pattern in (BRACKET_TAG, DASH_TAG):
            m = pattern.search(t)
            tag = " ".join(g for g in m.groups() if g).lower() if m else ""
            if EDITION.search(tag):
                break
        else:
            break                                    # the title doesn't end in an edition tag
        if OTHER_RECORDING.search(tag):
            break
        t = t[:m.start()]
    return norm(t)


def load_json(path: Path, default, strict=False):
    """Read a JSON file; a missing file gives the default. So does a file that can't be
    parsed, unless strict: a file edited by hand must stop the run, not be replaced."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except ValueError as e:
        if strict:
            sys.exit(f"{path} is not valid JSON ({e}). Fix the file, or delete it to start over. "
                     f"Nothing was changed.")
        return default


def save_json(path: Path, data, sort=False):
    """Write through a temporary file, so an interrupted run never leaves half a file."""
    if sort:
        data = dict(sorted(data.items()))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_artist_list(path: Path):
    """Read the artist list. Returns (settings, artist names in order). One artist per
    line; a line starting with # is a heading and, like a blank line, is skipped here.
    'Playlist: name' names the playlist and 'Description: text' describes it. An artist
    listed twice counts once, at the first position."""
    try:
        text = path.read_text(encoding="utf-8-sig")      # -sig: Windows Notepad starts a file with a mark
    except FileNotFoundError:
        sys.exit(f"{path} not found. It names your playlist and lists your artists, one per line. "
                 f"./run.sh creates it.")
    except UnicodeDecodeError:
        sys.exit(f"{path} can't be read as text. Save it as UTF-8 and run again. Nothing was changed.")
    settings, artists, seen = {}, [], set()
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        setting = SETTING.fullmatch(line)
        if setting:
            key = setting.group(1).lower()
            if key in settings:
                sys.exit(f"{path}, line {number}: '{setting.group(1)}:' is there twice. Keep one of them. "
                         f"Nothing was changed.")
            settings[key] = setting.group(2)
        elif norm(line) not in seen:
            seen.add(norm(line))
            artists.append(line)
    if not settings.get("playlist"):
        sys.exit(f"{path} must name your playlist on a line of its own, for example:  Playlist: My Favorites")
    if not artists:
        sys.exit(f"{path} lists no artists yet. Add one artist per line, then run again.")
    return settings, artists


# ---------- liked songs (cached) ----------

def usable(t):
    return bool(t and t.get("uri") and t.get("id") and not t.get("is_local"))


def slim(t):
    """Keep only the fields this script uses, so the cache stays small."""
    album = t.get("album") or {}
    return {
        "id": t["id"],
        "uri": t["uri"],
        "name": t["name"],
        "artists": [{"id": a.get("id"), "name": a["name"]} for a in t["artists"]],
        "album": {k: album.get(k) for k in ("name", "release_date", "album_type")},
        "duration_ms": t.get("duration_ms"),
        "disc_number": t.get("disc_number", 1),
        "track_number": t.get("track_number", 0),
    }


def load_state():
    """The local cache. It only holds copies, so a file that is missing, cut off or not
    in the expected shape counts as empty and is rebuilt from Spotify."""
    state = load_json(STATE_FILE, {})
    intact = (isinstance(state, dict) and isinstance(state.get("liked", {}), dict)
              and isinstance(state.get("playlist", {}), dict))
    return state if intact else {}


def days_since(stamp):
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).days
    except (TypeError, ValueError):
        return FULL_RESCAN_DAYS                  # unreadable: treat the rescan as due


def full_scan(sp):
    tracks, offset, total, newest = [], 0, 0, ""
    while True:
        page = sp.current_user_saved_tracks(limit=50, offset=offset)
        total = page["total"]
        if offset == 0 and page["items"]:
            newest = page["items"][0].get("added_at") or ""
        tracks += [slim(i["track"]) for i in page["items"] if usable(i.get("track"))]
        if not page["next"]:
            break
        offset += 50
    return {"version": CACHE_VERSION, "tracks": tracks, "total": total, "newest": newest,
            "full_at": now_iso()}


def fetch_liked(sp, cache, force_full):
    """Return (liked cache dict, how it was fetched). Liked Songs come newest first and
    each carries the time it was liked, so an incremental fetch reads only the songs
    liked after the newest one seen on the previous run."""
    tracks = cache.get("tracks") or []
    full_at = cache.get("full_at")
    since = cache.get("newest")
    stale = cache.get("version") != CACHE_VERSION or days_since(full_at) >= FULL_RESCAN_DAYS
    if force_full or not tracks or not since or stale:
        return full_scan(sp), "full rescan"

    known = {t["id"] for t in tracks}
    new, added, reliked, offset, newest, caught_up = [], 0, 0, 0, since, False
    while not caught_up:
        page = sp.current_user_saved_tracks(limit=50, offset=offset)
        total = page["total"]
        if offset == 0 and page["items"]:
            newest = page["items"][0].get("added_at") or since
        for item in page["items"]:
            stamp = item.get("added_at") or ""
            if stamp < since:
                caught_up = True
                break
            t = item.get("track")
            if stamp == since and (not usable(t) or t["id"] in known):
                continue                  # liked in the same second as the newest one seen: old
            added += 1
            if not usable(t):
                continue
            if t["id"] in known:
                reliked += 1              # unliked and liked again: already in the cache
            else:
                known.add(t["id"])
                new.append(slim(t))
        if not page["next"]:
            break
        offset += 50

    # Each song liked since the previous run adds one to the total, except a re-liked one,
    # which was counted before. Any other total means something was unliked (or liked
    # while this was running): fall back to a full rescan to stay exact.
    if total != cache.get("total", -1) + added - reliked:
        return full_scan(sp), "full rescan (likes were removed)"
    return ({"version": CACHE_VERSION, "tracks": new + tracks, "total": total, "newest": newest,
             "full_at": full_at}, f"incremental (+{len(new)} new)")


# ---------- matching ----------

def resolve_artist_ids(listed, tracks, save=True):
    """Map each listed artist to its Spotify artist ID(s): the ID(s) saved in artist_ids.json,
    or (first time only) the artist with that name in your likes."""
    saved = load_json(ID_FILE, {}, strict=True)
    if not isinstance(saved, dict):
        sys.exit(f"{ID_FILE} must map artist names to Spotify artist IDs. Nothing was changed.")
    candidates = defaultdict(lambda: defaultdict(int))   # norm(name) -> {artist_id: liked count}
    liked = defaultdict(int)                             # artist_id -> liked count
    for t in tracks:
        for a in t["artists"]:
            if a.get("id"):
                candidates[norm(a["name"])][a["id"]] += 1
                liked[a["id"]] += 1

    ids, changed = {}, False
    for name in listed:
        stored = saved.get(name)
        aid = [stored] if isinstance(stored, str) else stored
        if aid and not (isinstance(aid, list) and all(isinstance(i, str) for i in aid)):
            sys.exit(f'{ID_FILE}: "{name}" must be one Spotify artist ID or a list of them. '
                     f"Nothing was changed.")
        found = candidates.get(norm(name), {})
        if aid:
            # The saved ID was learned by name once. If another artist with that name has
            # since collected more likes, the first guess may have been the wrong artist.
            other = max((i for i in found if i not in aid), key=found.get, default=None)
            mine = sum(liked[i] for i in aid)
            if other and found[other] > mine:
                print(f"Warning: you like more songs by another Spotify artist named '{name}' "
                      f"({other}, {found[other]} liked) than by the saved one ({mine} liked). "
                      f"If {other} is the artist you mean, set it in {ID_FILE}.")
        elif not found:
            continue                                         # no likes yet; learned on a later run
        else:
            best = max(found, key=found.get)
            aid = [best]
            if len(found) > 1:
                options = ", ".join(f"{i} ({n} liked)" for i, n in found.items())
                print(f"Warning: several Spotify artists are named '{name}': {options}. Using {best}. "
                      f"If they're the same artist, set \"{name}\": [\"id1\", \"id2\"] in {ID_FILE}; "
                      f"if not, set the right one there.")
        value = aid[0] if len(aid) == 1 else aid
        if saved.get(name) != value:
            saved[name] = value
            changed = True
        ids[name] = aid
    if changed and save:
        save_json(ID_FILE, saved, sort=True)
        print(f"Saved artist IDs to {ID_FILE}.")
    return ids


def twin_of(row, kept):
    """Index of the kept version of this title that `row` duplicates, or None if `row`
    is a song of its own. A title with an edition tag is always a duplicate, of the
    version nearest to it in length. Two plain titles are separate songs only when both
    are album tracks of different length ("Intro" on two albums, a re-recording); a
    single or compilation track with a plain title is another release of the album track."""
    if not kept:
        return None

    def gap(i):
        a, b = row["ms"], kept[i]["ms"]
        return abs(a - b) if a and b else 0

    nearest = min(range(len(kept)), key=gap)
    other = kept[nearest]
    separate = (row["on_album"] and other["on_album"] and not row["tagged"] and not other["tagged"]
                and gap(nearest) > SAME_LENGTH_MS)
    return None if separate else nearest


def select_tracks(listed, ids, tracks):
    """Match liked tracks by artist ID, collapse duplicate versions, and sort."""
    pos_by_id = {}
    for pos, name in enumerate(listed):
        for aid in ids.get(name, []):
            pos_by_id.setdefault(aid, pos)

    groups = defaultdict(list)                     # (artist position, base title) -> liked versions
    for t in tracks:
        positions = [pos_by_id[a["id"]] for a in t["artists"] if a.get("id") in pos_by_id]
        if not positions:
            continue
        pos = min(positions)
        album = t["album"]
        base = base_title(t["name"])
        row = {
            "pos": pos,
            "date": album.get("release_date") or "",
            "album": album.get("name") or "",
            "disc": t.get("disc_number", 1),
            "track": t.get("track_number", 0),
            "uri": t["uri"],
            "artist": t["artists"][0]["name"],
            "title": t["name"],
            "ms": t.get("duration_ms"),
            "tagged": base != norm(t["name"]),
            "on_album": album.get("album_type") == "album",
            "rank": (ALBUM_TYPE_RANK.get(album.get("album_type"), 3), album.get("release_date") or ""),
        }
        groups[(pos, base)].append(row)

    rows, collapsed = [], []
    for versions in groups.values():
        kept = []
        # Plain titles before tagged ones, best release first, so the outcome does not
        # depend on the order the songs were liked in.
        for row in sorted(versions, key=lambda r: (r["tagged"], r["rank"])):
            twin = twin_of(row, kept)
            if twin is None:
                kept.append(row)
            else:
                keep, drop = sorted([kept[twin], row], key=lambda r: r["rank"])
                kept[twin] = keep
                collapsed.append((drop, keep))
        rows += kept
    rows.sort(key=lambda r: (r["pos"], r["date"], r["album"], r["disc"], r["track"]))
    return rows, collapsed


# ---------- playlist ----------

def own_playlists(sp, user_id):
    """Yield (id, name) for each playlist of the user's own, in library order."""
    offset = 0
    while True:
        page = sp.current_user_playlists(limit=50, offset=offset)
        for pl in page["items"]:
            if pl and pl["owner"]["id"] == user_id:
                yield pl["id"], pl["name"]
        if not page["next"]:
            return
        offset += 50


def find_playlist(sp, user_id, name, remembered=None):
    """Find the user's own playlist in their library: the remembered one if it is still
    there (it may have been renamed in Spotify), else the first one with this name."""
    by_name = None
    for pid, pl_name in own_playlists(sp, user_id):
        if pid == remembered:
            return pid
        if by_name is None and pl_name == name:
            by_name = pid
            if remembered is None:
                return by_name
    return by_name


def spelling_hints(unmatched, listed, tracks):
    """For a listed artist without liked songs, point at a liked artist whose name is
    nearly the same: the usual cause is a typing mistake in the list."""
    liked = {}
    for t in tracks:
        for a in t["artists"]:
            liked.setdefault(norm(a["name"]), a["name"])
    for name in listed:
        liked.pop(norm(name), None)
    hints = []
    for name in unmatched:
        close = difflib.get_close_matches(norm(name), list(liked), n=1, cutoff=0.8)
        if close:
            hints.append(f"'{name}' is close to '{liked[close[0]]}', an artist you have liked songs by. "
                         f"Check the spelling in {ARTISTS_FILE}.")
    return hints


def snapshot_of(sp, pid):
    """The playlist's current snapshot ID (changes whenever the playlist is edited),
    or None if the playlist no longer exists."""
    try:
        return sp.playlist(pid, fields="snapshot_id")["snapshot_id"]
    except spotipy.SpotifyException as e:
        if e.http_status == 404:
            return None
        raise


def playlist_uris(sp, pid):
    """Read back every track URI in a playlist, in order (GET /playlists/{id}/items).
    Tracks only, which is also what Spotify returns when no item type is named."""
    uris, offset = [], 0
    while True:
        page = sp.playlist_items(pid, limit=100, offset=offset, additional_types=("track",))
        for it in page["items"]:
            track = it.get("item") or it.get("track") or {}
            uris.append(track.get("uri"))
        if not page.get("next"):
            return uris
        offset += 100


def write_playlist(sp, pid, uris):
    """Replace the playlist's contents; returns the new snapshot ID.
    Spotify's February 2026 Web API change moved /playlists/{id}/tracks to /items.
    PUT replaces everything with the first 100 (so unliked songs drop out),
    then the rest are appended in batches of 100."""
    resp = sp.playlist_replace_items(pid, uris[:100])
    for i in range(100, len(uris), 100):
        resp = sp.playlist_add_items(pid, uris[i:i + 100])
    return (resp or {}).get("snapshot_id")


def verify(actual, expected, rows):
    """Compare the playlist on Spotify against what the script intended to write."""
    label = {r["uri"]: f"{r['artist']} - {r['title']}" for r in rows}
    actual_set, expected_set = set(actual), set(expected)
    missing = [u for u in expected if u not in actual_set]
    extra = [u for u in actual if u not in expected_set]
    print(f"Verify: expected {len(expected)} tracks, playlist has {len(actual)}.")
    if actual == expected:
        print("Verify: OK. Every track is present, with no extras, in the intended order.")
        return True
    if missing:
        print(f"Verify: {len(missing)} missing (new likes not added yet?):")
        for u in missing[:25]:
            print(f"  - {label.get(u, u)}")
    if extra:
        print(f"Verify: {len(extra)} not expected (unliked, duplicate version, or other artist):")
        for u in extra[:25]:
            print(f"  + {u}")
    if not missing and not extra:
        print("Verify: same tracks, but the order differs.")
    return False


# ---------- main ----------

def retry_session(backoff=1):
    """HTTP session for the Spotify client. It retries a brief server error (500, 502,
    503, 504) on requests that are safe to repeat, which excludes the POST that appends
    songs. It never waits out a rate limit: a 429 is raised at once with its Retry-After
    time, so main() can report it. spotipy's own retry settings can't do both, because
    retrying server errors there also sleeps through a Retry-After of several hours."""
    retry = Retry(total=3, backoff_factor=backoff, status_forcelist=(500, 502, 503, 504),
                  respect_retry_after_header=False, raise_on_status=False)
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.mount("http://", HTTPAdapter(max_retries=retry))
    return session


def make_client():
    auth = SpotifyOAuth(scope=SCOPES, open_browser=True)
    if not auth.cache_handler.get_cached_token():
        # The first sign-in waits, with nothing on screen, for the browser to answer.
        print("Opening your browser so you can approve access to your Spotify account. "
              "If the browser shows an error instead, press Ctrl-C and see Troubleshooting in README.md.")
    return spotipy.Spotify(auth_manager=auth, requests_session=retry_session())


def run(argv=None):
    ap = argparse.ArgumentParser(description="Build or refresh a Spotify playlist of your Liked Songs "
                                             f"by the artists listed in {ARTISTS_FILE}.")
    ap.add_argument("--public", action="store_true", help="make a newly created playlist public")
    ap.add_argument("--dry-run", action="store_true", help="show what would be written; change nothing")
    ap.add_argument("--verify", action="store_true", help="only check the existing playlist; change nothing")
    ap.add_argument("--full", action="store_true",
                    help="ignore the local cache: rescan your Liked Songs and look the playlist up again")
    args = ap.parse_args(argv)
    read_only = args.dry_run or args.verify

    settings, listed = load_artist_list(ARTISTS_FILE)
    name = settings["playlist"]
    print(f"Artists: {len(listed)} from {ARTISTS_FILE}.")
    state = load_state()
    sp = make_client()
    user_id = sp.current_user()["id"]

    liked, how = fetch_liked(sp, state.get("liked") or {}, args.full)
    state["liked"] = liked
    save_json(STATE_FILE, state)          # caching likes is safe in every mode
    tracks = liked["tracks"]

    ids = resolve_artist_ids(listed, tracks, save=not read_only)
    rows, collapsed = select_tracks(listed, ids, tracks)
    uris = [r["uri"] for r in rows]
    matched = {r["pos"] for r in rows}

    print(f"Liked Songs: {len(tracks)} ({how}); {len(rows)} are by {len(matched)} "
          f"of your {len(listed)} listed artists.")
    if collapsed:
        print(f"Collapsed {len(collapsed)} duplicate versions (kept the original album track).")
    unmatched = [artist for pos, artist in enumerate(listed) if pos not in matched]
    if unmatched:
        print(f"No liked songs yet from {len(unmatched)} artists:")
        print("  " + ", ".join(unmatched))
        for hint in spelling_hints(unmatched, listed, tracks):
            print("  " + hint)

    # The playlist follows its name in the artist list. A name that differs from the one
    # remembered from the last run means the list was edited, so the playlist is renamed.
    pl = state.get("playlist") or {}
    old_name = pl.get("name") if pl.get("id") else None
    renaming = old_name not in (None, name)

    if args.dry_run:
        if renaming:
            print(f"The playlist's name changed in {ARTISTS_FILE} from '{old_name}' to '{name}'. "
                  f"A run without --dry-run gives the playlist on Spotify the new name.")
        for drop, keep in collapsed:
            print(f"  duplicate: '{drop['title']}' ({drop['album']}) -> keeping '{keep['title']}' ({keep['album']})")
        for r in rows:
            print(f"  {r['artist']} - {r['title']} ({r['album']}, {r['date'][:4]})")
        return

    # Locate the playlist: remembered ID first (1 request), search the library only if
    # needed. --full always searches the library, which is how a playlist deleted in
    # Spotify gets replaced: Spotify only removes it from the library, so its ID still
    # answers and a plain run can't tell that it is gone.
    remembered = pl.get("id")
    if args.full:
        pl = {}
    pid = pl.get("id")
    snapshot = snapshot_of(sp, pid) if pid else None
    if snapshot is None:
        pid = find_playlist(sp, user_id, name, remembered)
        snapshot = snapshot_of(sp, pid) if pid else None
    renaming = renaming and pid == remembered

    if args.verify:
        if pid is None:
            sys.exit(f"No playlist named '{name}' found to verify.")
        if renaming:
            print(f"The playlist's name changed in {ARTISTS_FILE} from '{old_name}' to '{name}'. "
                  f"A run without --verify gives the playlist on Spotify the new name.")
        sys.exit(0 if verify(playlist_uris(sp, pid), uris, rows) else 1)

    if not uris:
        sys.exit(f"No matching liked songs found. Check {ARTISTS_FILE} and {ID_FILE}.")

    if renaming:
        library = dict(own_playlists(sp, user_id))
        if pid not in library:
            # Deleted in Spotify: it still answers by its ID, but renaming it would only
            # rename a playlist nobody can see.
            sys.exit(f"The playlist this computer remembers, '{old_name}', is no longer in your Spotify "
                     f"library. Run ./run.sh --full to carry on with '{name}'. Nothing was changed.")
        if library[pid] != name:                     # else: already renamed, from another computer
            if name in library.values():
                sys.exit(f"You already have another playlist named '{name}'. Rename or delete one of the "
                         f"two in Spotify, or choose a different name in {ARTISTS_FILE}. Nothing was changed.")
            sp.playlist_change_details(pid, name=name)
            print(f"Renamed playlist '{old_name}' to '{name}'.")
            snapshot = snapshot_of(sp, pid)
        # A rename is an edit too, whichever computer made it, so the remembered snapshot no
        # longer says whether the songs changed: forget it, and the songs are compared once
        # by reading them below. The new name is saved there with them. A run that fails
        # before that finds the playlist already renamed next time and carries on from here.
        pl = dict(pl, snapshot_id=None)

    if pid is None:
        pid = sp.current_user_playlist_create(
            name, public=args.public,
            description=settings.get("description") or DEFAULT_DESCRIPTION)["id"]
        print(f"Created playlist '{name}'.")
    elif snapshot == pl.get("snapshot_id") and uris == pl.get("uris"):
        # Nobody edited the playlist since our last write, and the songs are the same.
        print(f"Playlist '{name}' is already up to date ({len(uris)} tracks). Nothing to change.")
        return
    elif pl.get("snapshot_id") is None and playlist_uris(sp, pid) == uris:
        # No snapshot to go by (first run with the cache, or a rename): confirm once by
        # reading the playlist.
        state["playlist"] = {"id": pid, "name": name, "snapshot_id": snapshot, "uris": uris}
        save_json(STATE_FILE, state)
        print(f"Playlist '{name}' is already up to date ({len(uris)} tracks). Nothing to change.")
        return

    # Record which playlist is being written before writing it, without a snapshot: if
    # this run fails part-way, the next one goes to the same playlist and finishes it.
    state["playlist"] = {"id": pid, "name": name}
    save_json(STATE_FILE, state)
    new_snapshot = write_playlist(sp, pid, uris)
    print(f"Wrote {len(uris)} tracks to playlist '{name}'.")
    if not verify(playlist_uris(sp, pid), uris, rows):
        sys.exit("The playlist on Spotify doesn't match what was just written (see above). "
                 "Run again to rebuild it.")
    state["playlist"] = {"id": pid, "name": name,
                         "snapshot_id": new_snapshot or snapshot_of(sp, pid), "uris": uris}
    save_json(STATE_FILE, state)


def main():
    """Run, and turn a Spotify or network failure into one plain line and exit code 1."""
    rebuilds = "If it stopped mid-update, the next successful run rebuilds the playlist."
    try:
        run()
    except spotipy.SpotifyException as e:
        if e.http_status == 429:
            wait = (getattr(e, "headers", None) or {}).get("Retry-After")
            when = (f" in about {int(wait) // 3600}h {int(wait) % 3600 // 60}m"
                    if wait and str(wait).isdigit() else " later")
            sys.exit(f"Spotify rate limit reached for this app. Try again{when}. {rebuilds}")
        sys.exit(f"Spotify returned an error ({e.http_status}): {' '.join(str(e.msg).split())}. {rebuilds}")
    except SpotifyOauthError as e:
        sys.exit(f"Spotify sign-in failed ({' '.join(str(e).split())}). Run ./run.sh --reset to enter "
                 "your app's Client ID and Secret again.")
    except KeyboardInterrupt:
        sys.exit(f"Stopped. {rebuilds}")
    except requests.RequestException as e:
        sys.exit(f"Couldn't reach Spotify ({type(e).__name__}). Check your connection and run again. "
                 f"{rebuilds}")
    except OSError as e:
        # The first sign-in listens on the redirect address for the browser's answer.
        if e.errno != errno.EADDRINUSE:
            raise
        sys.exit(f"Spotify sign-in needs the port in {os.environ.get('SPOTIPY_REDIRECT_URI')}, and another "
                 "program on this computer is using it. Close that program and run again.")


if __name__ == "__main__":
    main()
