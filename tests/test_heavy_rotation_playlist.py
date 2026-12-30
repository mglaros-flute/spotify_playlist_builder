"""Tests for heavy_rotation_playlist.py and run.sh. They run the real script against a fake
Spotify that lives inside the test process (tests/fake_spotify.py), and run.sh against a
stand-in for python3, so they need no account, install nothing and send nothing to Spotify.

Run them with:  python -m unittest discover -s tests
"""

import ast
import contextlib
import errno
import io
import itertools
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs

import requests
import spotipy
from spotipy.oauth2 import SpotifyOauthError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import heavy_rotation_playlist as h  # noqa: E402
from fake_spotify import FakeSpotify, track  # noqa: E402

# Same shape as docs/index.html: finished bands first, then one band per line.
TRACKER = """<script>
const DONE_BANDS=["Alpha","Beta"];
const PHASES=[
 {title:"Phase 1",groups:[{bands:[
  ["Gamma","A note.","now",["First|2001","Second|2005"]],
  ["Delta", "Another note.", "", ["Only|2010||o"]]
 ]}]}
];
</script>
"""
PLAYLIST = "Heavy Rotation Favorites"


def uri(tid):
    return f"spotify:track:{tid}"


class ScriptCase(unittest.TestCase):
    """Runs the script in an empty folder with a tracker page and a fake Spotify."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)
        Path("tracker.html").write_text(TRACKER, encoding="utf-8")
        self.sp = FakeSpotify()
        patcher = mock.patch.object(h, "make_client", return_value=self.sp)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_script(self, *flags):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            h.run(["--tracker", "tracker.html", *flags])
        return out.getvalue()

    def playlist(self):
        """Songs in the one playlist the user can see, in order."""
        (pl,) = self.sp.library().values()
        return pl["uris"]


class BuildPlaylist(ScriptCase):
    def test_orders_by_tracker_band_then_album_date_then_disc_and_track_number(self):
        # Album names run against their dates, so sorting by name would get this wrong.
        self.sp.like(
            track("g4", "Late", "G", "Gamma", album="Aftermath", date="2005-03-01", number=1),
            track("x1", "Not in the tracker", "X", "Someone Else"),
            track("g3", "Disc two", "G", "Gamma", album="Zenith", date="2001-06-01", disc=2, number=1),
            track("g2", "Early B", "G", "Gamma", album="Zenith", date="2001-06-01", number=2),
            track("a1", "Opener", "A", "Alpha", date="2010-01-01"),
            track("g1", "Early A", "G", "Gamma", album="Zenith", date="2001-06-01", number=1),
        )
        self.run_script()
        self.assertEqual(self.playlist(), [uri("a1"), uri("g1"), uri("g2"), uri("g3"), uri("g4")])

    def test_long_playlist_arrives_complete_and_in_order(self):
        # Spotify takes 100 songs per request, so 250 songs need three writes.
        songs = [track(f"t{n:03d}", f"Song {n}", "A", "Alpha", number=n) for n in range(1, 251)]
        self.sp.like(*songs)
        self.run_script()
        self.assertEqual(self.playlist(), [s["uri"] for s in songs])

    def test_refresh_without_changes_writes_nothing_and_costs_three_requests(self):
        self.sp.like(track("a1", "Opener", "A", "Alpha"))
        self.run_script()
        self.sp.calls.clear()
        self.run_script()
        self.assertEqual(self.sp.writes, [])
        self.assertLessEqual(len(self.sp.calls), 3)

    def test_new_like_and_unlike_reach_the_playlist(self):
        self.sp.like(track("a1", "Opener", "A", "Alpha"), track("a2", "Closer", "A", "Alpha", number=2))
        self.run_script()
        self.sp.unlike("a1")
        self.sp.like(track("b1", "Newcomer", "B", "Beta"))
        self.run_script()
        self.assertEqual(self.playlist(), [uri("a2"), uri("b1")])

    def test_manual_edit_of_the_playlist_is_repaired(self):
        self.sp.like(track("a1", "Opener", "A", "Alpha"), track("a2", "Closer", "A", "Alpha", number=2))
        self.run_script()
        (pid,) = self.sp.library()
        self.sp.edit_playlist(pid, [uri("a2"), uri("zz")])
        self.run_script()
        self.assertEqual(self.playlist(), [uri("a1"), uri("a2")])

    def test_dry_run_changes_nothing(self):
        self.sp.like(track("a1", "Opener", "A", "Alpha"))
        out = self.run_script("--dry-run")
        self.assertIn("Alpha - Opener", out)
        self.assertEqual(self.sp.writes, [])
        self.assertFalse(h.ID_FILE.exists())


class Duplicates(ScriptCase):
    """Only re-releases of the same recording collapse into one playlist entry."""

    def like_alpha(self, *songs):
        """Like songs by Alpha, given as (id, title, extra track fields)."""
        for number, (tid, title, extra) in enumerate(songs, 1):
            self.sp.like(track(tid, title, "A", "Alpha", **{"number": number, **extra}))

    def test_reissues_collapse_onto_the_original_album_track(self):
        self.like_alpha(
            ("remaster", "Anthem - Remastered 2015", {"album": "Debut (Deluxe Edition)", "date": "2015-01-01"}),
            ("original", "Anthem", {"album": "Debut", "date": "2001-01-01"}),
            ("single", "Anthem (Radio Edit)", {"album": "Anthem", "album_type": "single", "ms": 150_000}),
            ("bonus", "Anthem [Bonus Track]", {"album": "Best Of", "album_type": "compilation"}),
        )
        self.run_script()
        self.assertEqual(self.playlist(), [uri("original")])

    def test_other_recordings_of_a_song_are_kept(self):
        titles = ["Anthem", "Anthem - Live", "Anthem (Live; 2011 Remaster)", "Anthem - Demo / Bonus Track",
                  "Anthem (Instrumental Edit)", "Anthem (Acoustic Version - Bonus)", "Anthem (Re-Recorded) [Bonus Track]"]
        self.like_alpha(*[(f"t{n}", title, {}) for n, title in enumerate(titles)])
        self.run_script()
        self.assertEqual(len(self.playlist()), len(titles))

    def test_ordinary_words_are_not_read_as_edition_tags(self):
        # "edit" inside Meditation and Credit, "stereo" inside Stereotype, "mono" inside
        # Monolith and Kimono.
        titles = ["Ritual", "Ritual (Meditation)", "Signal", "Signal (Stereotype)", "Black Sun", "Black Sun - Monolith",
                  "Debt", "Debt - No Credit", "Paper", "Paper (Kimono)"]
        self.like_alpha(*[(f"t{n}", title, {}) for n, title in enumerate(titles)])
        self.run_script()
        self.assertEqual(len(self.playlist()), len(titles))

    def test_two_songs_that_share_a_title_are_both_kept(self):
        self.like_alpha(
            ("intro1", "Intro", {"album": "First", "date": "2001-01-01", "ms": 62_000}),
            ("intro2", "Intro", {"album": "Second", "date": "2005-01-01", "ms": 95_000}),
        )
        self.run_script()
        self.assertEqual(self.playlist(), [uri("intro1"), uri("intro2")])

    def test_same_recording_on_a_reissue_album_collapses(self):
        self.like_alpha(
            ("reissue", "Anthem", {"album": "Debut (Deluxe Edition)", "date": "2015-01-01", "ms": 201_500}),
            ("original", "Anthem", {"album": "Debut", "date": "2001-01-01", "ms": 200_000}),
        )
        self.run_script()
        self.assertEqual(self.playlist(), [uri("original")])


    def test_result_does_not_depend_on_the_order_of_likes(self):
        # A remaster must pair with the recording it remasters, not with whichever
        # version of the title happened to be liked first.
        songs = [
            ("original", "Anthem", {"album": "Debut", "date": "2001-01-01", "ms": 200_000}),
            ("rerecorded", "Anthem", {"album": "Debut Revisited", "date": "2020-01-01", "ms": 260_000}),
            ("remaster", "Anthem - Remastered 2011", {"album": "Debut (Remastered)", "date": "2011-01-01", "ms": 200_000}),
        ]
        for order in itertools.permutations(songs):
            with self.subTest(liked_in_order=[tid for tid, _, _ in order]):
                self.sp.liked.clear()
                self.sp.playlists.clear()
                h.STATE_FILE.unlink(missing_ok=True)
                self.like_alpha(*order)
                self.run_script()
                self.assertEqual(self.playlist(), [uri("original"), uri("rerecorded")])

    def test_dry_run_pairs_a_remaster_with_the_recording_it_belongs_to(self):
        self.like_alpha(
            ("original", "Anthem", {"album": "Debut", "date": "2001-01-01", "ms": 200_000}),
            ("rerecorded", "Anthem", {"album": "Debut Revisited", "date": "2020-01-01", "ms": 260_000}),
            ("remaster", "Anthem - Remastered", {"album": "Revisited Deluxe", "date": "2022-01-01", "ms": 261_000}),
        )
        out = self.run_script("--dry-run")
        self.assertIn("duplicate: 'Anthem - Remastered' (Revisited Deluxe) -> keeping 'Anthem' (Debut Revisited)", out)

    def test_single_edit_without_a_tag_collapses_onto_the_album_track(self):
        self.like_alpha(
            ("single", "Anthem", {"album": "Anthem", "album_type": "single", "date": "2000-11-01", "ms": 238_000}),
            ("album", "Anthem", {"album": "Debut", "date": "2001-01-01", "ms": 272_000}),
        )
        self.run_script()
        self.assertEqual(self.playlist(), [uri("album")])

    def test_tag_after_a_subtitle_leaves_the_subtitle_alone(self):
        self.like_alpha(
            ("part1", "The Odyssey - Part I (Remastered)", {"album": "Epic (Remastered)"}),
            ("part2", "The Odyssey - Part II (Remastered)", {"album": "Epic (Remastered)"}),
            ("part3", "The Odyssey - Part III [Bonus Track]", {"album": "Epic (Remastered)"}),
        )
        self.run_script()
        self.assertEqual(self.playlist(), [uri("part1"), uri("part2"), uri("part3")])

    def test_tagged_subtitle_still_collapses_onto_its_own_original(self):
        self.like_alpha(
            ("part1", "The Odyssey - Part I", {"album": "Epic", "date": "1999-01-01"}),
            ("part1r", "The Odyssey - Part I (Remastered)", {"album": "Epic (Remastered)", "date": "2019-01-01"}),
        )
        self.run_script()
        self.assertEqual(self.playlist(), [uri("part1")])

    def test_edition_tag_followed_by_a_year_in_brackets_still_collapses(self):
        self.like_alpha(
            ("original", "Anthem", {"album": "Debut", "date": "2001-01-01"}),
            ("remaster", "Anthem - Remastered (2011)", {"album": "Debut (Remastered)", "date": "2011-01-01"}),
        )
        self.run_script()
        self.assertEqual(self.playlist(), [uri("original")])


class TrackerPage(ScriptCase):
    """The tracker page is the band list. A part of it that can't be read must stop the
    run, because skipping it would silently drop that band's songs from the playlist."""

    def use_tracker(self, text):
        Path("tracker.html").write_text(text, encoding="utf-8")

    def assert_stops(self, expected_message):
        """The run ends with this message and without touching Spotify's data."""
        with self.assertRaises(SystemExit) as stop:
            self.run_script()
        self.assertIn(expected_message, str(stop.exception))
        self.assertEqual(self.sp.writes, [])

    def test_shipped_tracker_page_is_readable(self):
        bands = h.load_bands_from_tracker(ROOT / "docs" / "index.html")
        self.assertGreater(len(bands), 0)
        self.assertEqual(len(bands), len({h.norm(b) for b in bands}))

    def test_bands_come_in_page_order_finished_bands_first(self):
        self.assertEqual(h.load_bands_from_tracker(Path("tracker.html")), ["Alpha", "Beta", "Gamma", "Delta"])

    def test_band_listed_twice_counts_once_at_its_first_position(self):
        self.use_tracker(TRACKER.replace('["Delta",', '["ALPHA",'))
        self.assertEqual(h.load_bands_from_tracker(Path("tracker.html")), ["Alpha", "Beta", "Gamma"])

    def test_finished_bands_list_may_span_several_lines(self):
        self.use_tracker(TRACKER.replace('["Alpha","Beta"]', '[\n  "Alpha",\n  "Beta"\n]'))
        self.assertEqual(h.load_bands_from_tracker(Path("tracker.html"))[:2], ["Alpha", "Beta"])

    def test_page_without_a_finished_bands_list_is_fine(self):
        self.use_tracker(TRACKER.replace('const DONE_BANDS=["Alpha","Beta"];', ""))
        self.assertEqual(h.load_bands_from_tracker(Path("tracker.html")), ["Gamma", "Delta"])

    def test_band_entry_that_is_not_valid_json_stops_the_run(self):
        self.use_tracker(TRACKER.replace('["Gamma","A note."', "[\"Gamma\",'A note.'"))
        self.assert_stops("line 5")

    def test_band_entry_split_over_two_lines_stops_the_run(self):
        self.use_tracker(TRACKER.replace('"now",[', '"now",\n   ['))
        self.assert_stops("line 5")

    def test_band_entry_sharing_its_line_with_other_code_stops_the_run(self):
        self.use_tracker(TRACKER.replace('["Only|2010||o"]]\n ]}]}', '["Only|2010||o"]]]}]}'))
        self.assert_stops("line 6")

    def test_band_entry_that_does_not_start_its_line_stops_the_run(self):
        # The first two can only be caught by counting entries; the third fails to parse.
        layouts = {
            "after other code": (TRACKER.replace('bands:[\n  ["Gamma"', 'bands:[["Gamma"'), "1 of the 2 band entries"),
            "after a comment": (TRACKER.replace('  ["Gamma"', '  /* next up */ ["Gamma"'), "1 of the 2 band entries"),
            "two on one line": (TRACKER.replace('["First|2001","Second|2005"]],\n  ["Delta"',
                                                '["First|2001","Second|2005"]], ["Delta"'), "line 5"),
        }
        for layout, (page, message) in layouts.items():
            with self.subTest(layout=layout):
                self.assertNotEqual(page, TRACKER)
                self.use_tracker(page)
                self.assert_stops(message)

    def test_band_entry_in_single_quotes_stops_the_run(self):
        self.use_tracker(TRACKER.replace('["Gamma","A note.","now",["First|2001","Second|2005"]]',
                                         "['Gamma','A note.','now',['First|2001','Second|2005']]"))
        self.assert_stops("line 5")

    def test_spaces_inside_a_band_entry_are_fine(self):
        self.use_tracker(TRACKER.replace('["Gamma","A note."', '[ "Gamma" , "A note."'))
        self.assertEqual(h.load_bands_from_tracker(Path("tracker.html")), ["Alpha", "Beta", "Gamma", "Delta"])

    def test_commented_out_band_is_left_out_without_complaint(self):
        self.use_tracker(TRACKER.replace('  ["Delta",', '  // ["Omega","Dropped for now.","",["Last|2020"]],\n  ["Delta",'))
        self.assertEqual(h.load_bands_from_tracker(Path("tracker.html")), ["Alpha", "Beta", "Gamma", "Delta"])

    def test_finished_bands_list_in_an_unknown_form_stops_the_run(self):
        self.use_tracker(TRACKER.replace("const DONE_BANDS=", "let DONE_BANDS ="))
        self.assert_stops("DONE_BANDS")

    def test_finished_bands_list_that_cannot_be_read_stops_the_run(self):
        self.use_tracker(TRACKER.replace('["Alpha","Beta"]', "['Alpha','Beta']"))
        self.assert_stops("DONE_BANDS")

    def test_page_with_no_bands_stops_the_run(self):
        self.use_tracker("<html><body>Nothing here yet.</body></html>")
        self.assert_stops("No bands found")

    def test_missing_page_stops_the_run(self):
        Path("tracker.html").unlink()
        self.assert_stops("Tracker page not found")


class SavedArtistIds(ScriptCase):
    """artist_ids.json is edited by hand, so a mistake in it must never be papered over."""

    def test_typo_in_the_file_stops_the_run_and_leaves_the_file_alone(self):
        broken = '{\n  "Gamma": "PINNED-BY-HAND",\n}\n'          # trailing comma
        h.ID_FILE.write_text(broken, encoding="utf-8")
        self.sp.like(track("g1", "Song", "SOME-OTHER-GAMMA", "Gamma"))
        with self.assertRaises(SystemExit) as stop:
            self.run_script()
        self.assertIn("artist_ids.json", str(stop.exception))
        self.assertEqual(h.ID_FILE.read_text(encoding="utf-8"), broken)
        self.assertEqual(self.sp.writes, [])

    def test_value_that_is_not_an_id_stops_the_run(self):
        h.ID_FILE.write_text('{"Gamma": 12345}', encoding="utf-8")
        self.sp.like(track("g1", "Song", "G", "Gamma"))
        with self.assertRaises(SystemExit) as stop:
            self.run_script()
        self.assertIn("Gamma", str(stop.exception))
        self.assertEqual(self.sp.writes, [])

    def test_unreadable_cache_file_is_rebuilt_not_fatal(self):
        self.sp.like(track("a1", "Opener", "A", "Alpha"))
        self.run_script()
        h.STATE_FILE.write_text('{"liked": {"tracks": [', encoding="utf-8")    # cut off mid-write
        self.sp.like(track("a2", "Closer", "A", "Alpha", number=2))
        self.run_script()
        self.assertEqual(self.playlist(), [uri("a1"), uri("a2")])


    def test_cache_file_with_the_wrong_shape_is_rebuilt_not_fatal(self):
        self.sp.like(track("a1", "Opener", "A", "Alpha"))
        h.STATE_FILE.write_text("[]", encoding="utf-8")
        self.run_script()
        self.assertEqual(self.playlist(), [uri("a1")])

    def test_interrupted_save_keeps_the_previous_file(self):
        h.save_json(h.ID_FILE, {"Gamma": "PINNED-BY-HAND"})
        write_text = Path.write_text

        def cut_off(path, data, **options):
            write_text(path, data[:len(data) // 2], **options)
            raise KeyboardInterrupt

        with mock.patch.object(Path, "write_text", cut_off), self.assertRaises(KeyboardInterrupt):
            h.save_json(h.ID_FILE, {"Gamma": "PINNED-BY-HAND", "Delta": "D"})
        self.assertEqual(json.loads(h.ID_FILE.read_text(encoding="utf-8")), {"Gamma": "PINNED-BY-HAND"})


class LikedSongsCache(ScriptCase):
    """Later runs read only what was liked since the last run, and still end up exact."""

    def setUp(self):
        super().setUp()
        self.songs = [track(f"a{n:03d}", f"Song {n}", "A", "Alpha", number=n) for n in range(1, 121)]
        self.sp.like(*self.songs)
        self.run_script()
        self.sp.calls.clear()

    def saved_track_requests(self):
        return self.sp.calls.count(("GET", "me/tracks"))

    def liked_uris(self):
        """Every liked song, ordered as the playlist should be (all are by one band)."""
        tracks = [i["track"] for i in self.sp.liked if i["track"] and not i["track"]["is_local"]]
        return [t["uri"] for t in sorted(tracks, key=lambda t: t["track_number"])]

    def edit_cache(self, **changes):
        state = json.loads(h.STATE_FILE.read_text(encoding="utf-8"))
        for key, value in changes.items():
            if value is None:
                state["liked"].pop(key, None)
            else:
                state["liked"][key] = value
        h.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")

    def test_new_likes_are_read_without_a_full_rescan(self):
        self.sp.like(*[track(f"n{n:03d}", f"New {n}", "A", "Alpha", number=200 + n) for n in range(60)])
        out = self.run_script()
        self.assertIn("incremental (+60 new)", out)
        self.assertEqual(self.saved_track_requests(), 2)          # 60 new songs span two pages of 50
        self.assertEqual(self.playlist(), self.liked_uris())

    def test_unlike_is_noticed_and_the_song_leaves_the_playlist(self):
        self.sp.unlike("a050")
        out = self.run_script()
        self.assertIn("full rescan", out)
        self.assertEqual(self.playlist(), self.liked_uris())
        self.assertNotIn(uri("a050"), self.playlist())

    def test_relike_does_not_hide_other_changes(self):
        # A re-liked song jumps to the top of Liked Songs. Stopping at the first song
        # already in the cache would miss the new like below it and the unlike.
        self.sp.like(track("new", "Brand New", "A", "Alpha", number=500))
        self.sp.like(self.songs[30])
        self.sp.unlike("a050")
        self.run_script()
        self.assertEqual(self.playlist(), self.liked_uris())
        self.assertIn(uri("new"), self.playlist())
        self.assertNotIn(uri("a050"), self.playlist())

    def test_relike_alone_changes_nothing_and_needs_no_rescan(self):
        self.sp.like(self.songs[30])
        out = self.run_script()
        self.assertIn("incremental (+0 new)", out)
        self.assertEqual(self.saved_track_requests(), 1)
        self.assertEqual(self.sp.writes, [])

    def test_song_liked_in_the_same_second_as_the_newest_cached_one_is_found(self):
        self.sp.like(track("twin", "Same Second", "A", "Alpha", number=500), at=self.sp.liked[0]["added_at"])
        self.run_script()
        self.assertIn(uri("twin"), self.playlist())

    def test_same_second_like_is_found_wherever_spotify_sorts_it(self):
        newest = self.sp.liked[0]["added_at"]
        self.sp.liked.insert(1, {"added_at": newest, "track": track("twin", "Same Second", "A", "Alpha", number=500)})
        out = self.run_script()
        self.assertIn("incremental (+1 new)", out)
        self.assertIn(uri("twin"), self.playlist())

    def test_same_second_like_together_with_an_unlike_is_caught(self):
        # One like and one unlike leave the total unchanged, so the total alone can't tell.
        self.sp.like(track("twin", "Same Second", "A", "Alpha", number=500), at=self.sp.liked[0]["added_at"])
        self.sp.unlike("a050")
        self.run_script()
        self.assertEqual(self.playlist(), self.liked_uris())

    def test_local_files_and_missing_tracks_are_skipped(self):
        self.sp.like({**track("local", "My Rip", "A", "Alpha"), "is_local": True}, None)
        self.run_script()
        self.assertEqual(self.playlist(), self.liked_uris())
        self.sp.calls.clear()
        out = self.run_script()                                   # and they don't force rescans later
        self.assertIn("incremental (+0 new)", out)
        self.assertEqual(self.saved_track_requests(), 1)

    def test_cache_older_than_a_week_is_rescanned(self):
        self.edit_cache(full_at="2020-01-01T00:00:00+00:00")
        self.assertIn("full rescan", self.run_script())

    def test_cache_with_an_unreadable_rescan_date_is_rescanned(self):
        self.edit_cache(full_at="yesterday")
        self.assertIn("full rescan", self.run_script())

    def test_cache_written_by_an_older_version_is_rescanned(self):
        self.edit_cache(version=None)
        self.assertIn("full rescan", self.run_script())

    def test_cache_without_a_newest_like_time_is_rescanned(self):
        self.edit_cache(newest="")
        self.assertIn("full rescan", self.run_script())

    def test_full_flag_forces_a_rescan(self):
        self.assertIn("incremental", self.run_script())
        self.assertIn("full rescan", self.run_script("--full"))

    def test_no_matching_likes_stops_without_emptying_the_playlist(self):
        for song in self.songs:
            self.sp.unlike(song["id"])
        with self.assertRaises(SystemExit) as stop:
            self.run_script()
        self.assertIn("No matching liked songs", str(stop.exception))
        self.assertEqual(len(self.playlist()), 120)


class Failures(ScriptCase):
    """A failure part-way through leaves nothing the next run can't put right."""

    def setUp(self):
        super().setUp()
        self.songs = [track(f"a{n:03d}", f"Song {n}", "A", "Alpha", number=n) for n in range(1, 151)]
        self.sp.like(*self.songs)

    def test_run_that_fails_between_writes_is_repaired_by_the_next_run(self):
        self.run_script()
        self.sp.like(track("new", "Brand New", "A", "Alpha", number=500))
        self.sp.fail_next["POST"] = spotipy.SpotifyException(502, -1, "Bad gateway")
        with self.assertRaises(spotipy.SpotifyException):
            self.run_script()                            # first 100 written, the rest failed
        self.assertEqual(len(self.playlist()), 100)
        self.run_script()
        self.assertEqual(len(self.playlist()), 151)
        self.assertEqual(self.playlist()[-1], uri("new"))

    def test_write_that_spotify_does_not_keep_is_reported_and_retried(self):
        self.sp.refuses.add(uri("a007"))
        with self.assertRaises(SystemExit) as stop:
            self.run_script()
        self.assertIn("doesn't match", str(stop.exception))
        self.sp.refuses.clear()
        self.sp.calls.clear()
        self.run_script()                                # not recorded as done, so it writes again
        self.assertEqual(len(self.playlist()), 150)
        self.assertNotEqual(self.sp.writes, [])


class ErrorMessages(unittest.TestCase):
    """main() turns each kind of failure into one line and a non-zero exit."""

    def message_for(self, error):
        with mock.patch.object(h, "run", side_effect=error), self.assertRaises(SystemExit) as stop:
            h.main()
        self.assertNotIn("\n", str(stop.exception))
        return str(stop.exception)

    def test_rate_limit_says_how_long_to_wait(self):
        error = spotipy.SpotifyException(429, -1, "limit", headers={"Retry-After": "40000"})
        self.assertIn("in about 11h 6m", self.message_for(error))

    def test_rate_limit_without_a_wait_time(self):
        self.assertIn("Try again later", self.message_for(spotipy.SpotifyException(429, -1, "limit")))

    def test_other_spotify_error_shows_the_status_and_reason(self):
        message = self.message_for(spotipy.SpotifyException(403, -1, "https://api.spotify.com/v1/me:\n Forbidden"))
        self.assertIn("403", message)
        self.assertIn("Forbidden", message)

    def test_sign_in_failure_points_to_reset(self):
        self.assertIn("--reset", self.message_for(SpotifyOauthError("invalid_client")))

    def test_ctrl_c_is_one_line_too(self):
        self.assertIn("Stopped", self.message_for(KeyboardInterrupt()))

    def test_network_failure_is_named(self):
        self.assertIn("Couldn't reach Spotify", self.message_for(requests.ConnectionError("no route")))

    def test_an_unrelated_system_error_is_not_reported_as_a_busy_port(self):
        with mock.patch.object(h, "run", side_effect=PermissionError(errno.EACCES, "denied")):
            self.assertRaises(PermissionError, h.main)


class FirstSignIn(unittest.TestCase):
    """The script's real Spotify client, in an empty folder with made-up credentials. The
    sign-in address points at a port that this test keeps busy, and opening the browser is
    blocked, so nothing here reaches Spotify."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)
        busy = socket.socket()
        self.addCleanup(busy.close)
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        self.address = f"http://127.0.0.1:{busy.getsockname()[1]}/callback"
        for patcher in (
            mock.patch.dict(os.environ, {"SPOTIPY_CLIENT_ID": "id", "SPOTIPY_CLIENT_SECRET": "secret",
                                         "SPOTIPY_REDIRECT_URI": self.address}),
            mock.patch("spotipy.oauth2.SpotifyOAuth._open_auth_url",
                       side_effect=AssertionError("the sign-in went as far as opening a browser")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def printed_by_make_client(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            h.make_client()
        return out.getvalue()

    def test_first_run_says_that_it_waits_for_the_browser(self):
        self.assertIn("browser", self.printed_by_make_client())
        self.assertIn("Ctrl-C", self.printed_by_make_client())

    def test_later_runs_with_a_saved_login_say_nothing(self):
        Path(".cache").write_text(json.dumps({"access_token": "t", "scope": h.SCOPES}), encoding="utf-8")
        self.assertEqual(self.printed_by_make_client(), "")

    def test_sign_in_port_in_use_is_one_line_that_names_the_address(self):
        def first_request():
            h.make_client().current_user()

        with mock.patch.object(h, "run", first_request), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaises(SystemExit) as stop:
            h.main()
        self.assertNotIn("\n", str(stop.exception))
        self.assertIn(self.address, str(stop.exception))
        self.assertIn("another program", str(stop.exception))


class PublicInterfacesOnly(unittest.TestCase):
    def test_script_calls_nothing_private_on_spotipy_or_any_other_object(self):
        # A name that starts with an underscore is internal to its library: it carries
        # no promise to keep working in the next release.
        tree = ast.parse((ROOT / "heavy_rotation_playlist.py").read_text(encoding="utf-8"))
        private = sorted({node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
                          and node.attr.startswith("_") and not node.attr.startswith("__")})
        self.assertEqual(private, [])


class LocalServerCase(unittest.TestCase):
    """Points the real spotipy client, with the script's HTTP session, at a local server."""

    def serve(self, respond):
        """Start a server that answers each request with respond(request) -> (status, json),
        where request is {"method", "path", "body"}. Returns (client, requests seen)."""
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                request = {"method": self.command, "path": self.path, "body": json.loads(raw) if raw else None}
                seen.append(request)
                status, reply = respond(request)
                body = json.dumps(reply).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                if status == 429:
                    self.send_header("Retry-After", "2")     # short, so a regression fails fast
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = answer

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = spotipy.Spotify(auth="token", requests_session=h.retry_session(backoff=0))
        client.prefix = f"http://127.0.0.1:{server.server_port}/v1/"
        return client, seen

    def setUp(self):
        logger = mock.patch("spotipy.client.logger")     # keep expected errors out of the test output
        logger.start()
        self.addCleanup(logger.stop)


class Retries(LocalServerCase):
    def serve_statuses(self, *statuses):
        """Answer with the given statuses in turn; the last one repeats."""
        queue = list(statuses)
        return self.serve(lambda request: (queue.pop(0) if len(queue) > 1 else queue[0], {"id": "me"}))

    def test_brief_server_error_is_retried(self):
        client, seen = self.serve_statuses(502, 503, 200)
        self.assertEqual(client.current_user(), {"id": "me"})
        self.assertEqual(len(seen), 3)

    def test_each_kind_of_server_error_is_retried(self):
        for status in (500, 502, 503, 504):
            with self.subTest(status=status):
                client, seen = self.serve_statuses(status, 200)
                self.assertEqual(client.current_user(), {"id": "me"})
                self.assertEqual(len(seen), 2)

    def test_lasting_server_error_gives_up_after_three_retries(self):
        client, seen = self.serve_statuses(502)
        with self.assertRaises(spotipy.SpotifyException) as failure:
            client.current_user()
        self.assertEqual(failure.exception.http_status, 502)
        self.assertEqual(len(seen), 4)

    def test_rate_limit_is_raised_at_once_with_its_wait_time(self):
        client, seen = self.serve_statuses(429)
        with self.assertRaises(spotipy.SpotifyException) as failure:
            client.current_user()
        self.assertEqual(failure.exception.http_status, 429)
        self.assertEqual(failure.exception.headers["Retry-After"], "2")
        self.assertEqual(len(seen), 1)                   # no second try, so no waiting it out

    def test_failed_append_is_not_sent_twice(self):
        # Repeating a POST that Spotify did act on would add the same songs again.
        client, seen = self.serve_statuses(502)
        with self.assertRaises(spotipy.SpotifyException):
            client.playlist_add_items("p1", [uri("a")])
        self.assertEqual([r["method"] for r in seen], ["POST"])


class WireFormat(LocalServerCase):
    """The exact requests that spotipy's public methods send for the script, checked
    against the endpoints Spotify documents since February 2026. A spotipy upgrade
    that changes one of these requests fails here, and the failure shows the change."""

    def split(self, request):
        """A request's path and its query parameters."""
        path, _, query = request["path"].partition("?")
        return path, {name: values[0] for name, values in parse_qs(query).items()}

    def test_playlist_write_replaces_then_appends_in_hundreds(self):
        replies = itertools.count(1)
        client, seen = self.serve(lambda request: (200, {"snapshot_id": f"s{next(replies)}"}))
        uris = [uri(f"t{n}") for n in range(250)]
        snapshot = h.write_playlist(client, "p1", uris)
        self.assertEqual(seen, [
            {"method": "PUT", "path": "/v1/playlists/p1/items", "body": {"uris": uris[:100]}},
            # spotipy's playlist_add_items sends the songs as a plain list.
            {"method": "POST", "path": "/v1/playlists/p1/items", "body": uris[100:200]},
            {"method": "POST", "path": "/v1/playlists/p1/items", "body": uris[200:]},
        ])
        self.assertEqual(snapshot, "s3")                 # the snapshot of the last write

    def test_playlist_is_read_back_page_by_page_in_either_item_format(self):
        pages = {"0": [{"item": {"uri": uri("a")}}, {"track": {"uri": uri("b")}}], "100": [{"item": {"uri": uri("c")}}]}

        def respond(request):
            offset = request["path"].split("offset=")[1].split("&")[0]
            return 200, {"items": pages[offset], "next": "more" if offset == "0" else None}

        client, seen = self.serve(respond)
        self.assertEqual(h.playlist_uris(client, "p1"), [uri("a"), uri("b"), uri("c")])
        self.assertEqual([r["method"] for r in seen], ["GET", "GET"])
        self.assertEqual([self.split(r) for r in seen], [
            ("/v1/playlists/p1/items", {"limit": "100", "offset": "0", "additional_types": "track"}),
            ("/v1/playlists/p1/items", {"limit": "100", "offset": "100", "additional_types": "track"}),
        ])

    def test_snapshot_lookup_asks_for_one_field_and_treats_404_as_gone(self):
        client, seen = self.serve(lambda request: (200, {"snapshot_id": "s1"}))
        self.assertEqual(h.snapshot_of(client, "p1"), "s1")
        self.assertEqual(self.split(seen[0]),
                         ("/v1/playlists/p1", {"fields": "snapshot_id", "additional_types": "track"}))
        client, _ = self.serve(lambda request: (404, {"error": {"status": 404, "message": "Not found"}}))
        self.assertIsNone(h.snapshot_of(client, "gone"))

    def test_new_playlist_is_created_under_the_current_user(self):
        client, seen = self.serve(lambda request: (200, {"id": "me"} if request["method"] == "GET" else
                                                   {"id": "new", "snapshot_id": "s1"}))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)
        Path("tracker.html").write_text(TRACKER, encoding="utf-8")
        state = {"liked": {"version": h.CACHE_VERSION, "full_at": h.now_iso(), "newest": "2026-01-01T00:00:01Z",
                           "total": 1, "tracks": [h.slim(track("a1", "Opener", "A", "Alpha"))]}}
        h.save_json(h.STATE_FILE, state)

        def respond(request):
            if request["method"] == "GET" and request["path"].startswith("/v1/me/tracks"):
                return 200, {"total": 1, "items": [{"added_at": "2026-01-01T00:00:01Z", "track": None}], "next": None}
            if request["method"] == "GET" and request["path"].startswith("/v1/me/playlists"):
                return 200, {"items": [], "next": None}
            if request["method"] == "GET" and request["path"].startswith("/v1/playlists/new/items"):
                return 200, {"items": [{"item": {"uri": uri("a1")}}], "next": None}
            if request["method"] == "GET":
                return 200, {"id": "me", "snapshot_id": "s1"}
            return 200, {"id": "new", "snapshot_id": "s1"}

        client, seen = self.serve(respond)
        with mock.patch.object(h, "make_client", return_value=client), contextlib.redirect_stdout(io.StringIO()):
            h.run(["--tracker", "tracker.html"])
        created = next(r for r in seen if r["method"] == "POST" and r["path"] == "/v1/me/playlists")
        description = created["body"].pop("description")
        self.assertIn("Liked songs", description)
        self.assertEqual(created["body"], {"name": PLAYLIST, "public": False, "collaborative": False})
        self.assertIn({"method": "PUT", "path": "/v1/playlists/new/items", "body": {"uris": [uri("a1")]}}, seen)


class ArtistMatching(ScriptCase):
    def test_saved_artist_id_wins_over_another_artist_with_the_same_name(self):
        h.save_json(h.ID_FILE, {"Gamma": "G"})
        self.sp.like(track("g1", "Ours", "G", "Gamma"),
                     track("o1", "Theirs", "OTHER", "Gamma"))
        self.run_script()
        self.assertEqual(self.playlist(), [uri("g1")])

    def test_band_split_across_two_spotify_profiles_matches_both(self):
        h.save_json(h.ID_FILE, {"Gamma": ["G", "G-old"]})
        self.sp.like(track("g1", "New profile", "G", "Gamma", number=1),
                     track("g2", "Old profile", "G-old", "Gamma", number=2))
        self.run_script()
        self.assertEqual(self.playlist(), [uri("g1"), uri("g2")])

    def saved_ids(self):
        return json.loads(h.ID_FILE.read_text(encoding="utf-8"))

    def test_id_is_learned_from_the_first_like_and_then_kept(self):
        self.sp.like(track("g1", "Ours", "G", "Gamma"))
        self.run_script()
        self.assertEqual(self.saved_ids(), {"Gamma": "G"})
        self.sp.like(track("o1", "Theirs", "OTHER", "Gamma"))
        self.run_script()
        self.assertEqual(self.playlist(), [uri("g1")])
        self.assertEqual(self.saved_ids(), {"Gamma": "G"})

    def test_name_match_ignores_case_accents_and_punctuation(self):
        Path("tracker.html").write_text(TRACKER.replace('"Delta"', '"Mötley Mgła & Sons"'), encoding="utf-8")
        self.sp.like(track("m1", "Song", "M", "MOTLEY MGLA and sons!"))
        self.run_script()
        self.assertEqual(self.playlist(), [uri("m1")])

    def test_two_artists_with_one_name_warns_and_takes_the_one_liked_most(self):
        self.sp.like(track("g1", "Ours 1", "G", "Gamma", number=1), track("g2", "Ours 2", "G", "Gamma", number=2),
                     track("o1", "Theirs", "OTHER", "Gamma"))
        out = self.run_script()
        self.assertIn("several Spotify artists are named 'Gamma'", out)
        self.assertEqual(self.playlist(), [uri("g1"), uri("g2")])
        self.assertEqual(self.saved_ids(), {"Gamma": "G"})

    def test_warns_when_the_saved_id_is_outnumbered_by_a_namesake(self):
        h.save_json(h.ID_FILE, {"Gamma": "FIRST-GUESS"})
        self.sp.like(track("f1", "Stray like", "FIRST-GUESS", "Gamma"),
                     track("r1", "Real 1", "REAL", "Gamma", number=1), track("r2", "Real 2", "REAL", "Gamma", number=2))
        out = self.run_script()
        self.assertIn("another Spotify artist named 'Gamma' (REAL, 2 liked)", out)
        self.assertEqual(self.playlist(), [uri("f1")])           # it warns; the choice stays with the file
        self.assertEqual(self.saved_ids(), {"Gamma": "FIRST-GUESS"})

    def test_no_warning_while_the_saved_id_has_the_most_likes(self):
        h.save_json(h.ID_FILE, {"Gamma": ["G", "G-old"]})
        self.sp.like(track("g1", "Ours 1", "G", "Gamma", number=1), track("g2", "Ours 2", "G-old", "Gamma", number=2),
                     track("o1", "Theirs", "OTHER", "Gamma"))
        self.assertNotIn("Warning", self.run_script())

    def test_song_that_credits_a_tracker_band_second_is_included(self):
        collab = track("c1", "Collab", "X", "Someone Else")
        collab["artists"].append({"id": "G", "name": "Gamma"})
        self.sp.like(collab)
        self.run_script()
        self.assertEqual(self.playlist(), [uri("c1")])

    def test_bands_without_liked_songs_are_listed(self):
        self.sp.like(track("a1", "Opener", "A", "Alpha"))
        out = self.run_script()
        self.assertIn("No liked songs yet from 3 bands", out)
        self.assertIn("Beta, Gamma, Delta", out)


class VerifyMode(ScriptCase):
    """--verify compares the playlist with the likes and changes nothing."""

    def setUp(self):
        super().setUp()
        self.sp.like(track("a1", "Opener", "A", "Alpha", number=1), track("a2", "Closer", "A", "Alpha", number=2))
        self.run_script()
        (self.pid,) = self.sp.library()
        self.sp.calls.clear()

    def verify(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as stop:
            h.run(["--tracker", "tracker.html", "--verify"])
        self.assertEqual(self.sp.writes, [])
        return stop.exception.code, out.getvalue()

    def test_matching_playlist_passes(self):
        code, out = self.verify()
        self.assertEqual(code, 0)
        self.assertIn("Verify: OK", out)

    def test_missing_and_unexpected_songs_are_listed(self):
        self.sp.edit_playlist(self.pid, [uri("a1"), uri("stranger")])
        code, out = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("1 missing", out)
        self.assertIn("Alpha - Closer", out)
        self.assertIn("1 not expected", out)
        self.assertIn(uri("stranger"), out)
        self.assertEqual(self.playlist(), [uri("a1"), uri("stranger")])      # reported, not repaired

    def test_wrong_order_is_reported(self):
        self.sp.edit_playlist(self.pid, [uri("a2"), uri("a1")])
        code, out = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("order differs", out)

    def test_new_like_shows_as_missing_until_the_next_refresh(self):
        self.sp.like(track("a3", "Encore", "A", "Alpha", number=3))
        code, out = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("Alpha - Encore", out)

    def test_verify_does_not_save_newly_learned_artist_ids(self):
        before = h.ID_FILE.read_text(encoding="utf-8")
        self.sp.like(track("g1", "Ours", "G", "Gamma"))
        self.verify()
        self.assertEqual(h.ID_FILE.read_text(encoding="utf-8"), before)

    def test_no_playlist_to_verify(self):
        self.sp.delete_playlist(self.pid)
        h.STATE_FILE.unlink()
        code, _ = self.verify()
        self.assertIn("No playlist named", code)


class FindingThePlaylist(ScriptCase):
    """Which playlist gets written: the remembered one, one found by name, or a new one."""

    def setUp(self):
        super().setUp()
        self.sp.like(track("a1", "Opener", "A", "Alpha"))

    def names(self):
        return sorted(p["name"] for p in self.sp.library().values())

    def test_new_playlist_is_private_unless_public_is_asked_for(self):
        self.run_script()
        self.run_script("--name", "Shared Mix", "--public")
        public = {p["name"]: p["public"] for p in self.sp.library().values()}
        self.assertEqual(public, {PLAYLIST: False, "Shared Mix": True})

    def test_existing_playlist_with_that_name_is_reused(self):
        pid = self.sp.add_playlist(PLAYLIST, [uri("old")])
        self.run_script()
        self.assertEqual(list(self.sp.library()), [pid])
        self.assertEqual(self.playlist(), [uri("a1")])

    def test_existing_playlist_that_is_already_right_is_left_alone(self):
        self.sp.add_playlist(PLAYLIST, [uri("a1")])
        self.run_script()
        self.assertEqual(self.sp.writes, [])
        self.sp.calls.clear()
        self.run_script()                                        # and it is remembered from now on
        self.assertLessEqual(len(self.sp.calls), 3)

    def test_playlist_past_the_first_page_of_the_library_is_found(self):
        for n in range(60):
            self.sp.add_playlist(f"Other {n}")
        pid = self.sp.add_playlist(PLAYLIST)
        self.run_script()
        self.assertEqual(len(self.sp.library()), 61)
        self.assertEqual(self.sp.playlists[pid]["uris"], [uri("a1")])

    def test_same_name_owned_by_someone_else_is_not_touched(self):
        theirs = self.sp.add_playlist(PLAYLIST, [uri("theirs")], owner="a-friend")
        self.run_script()
        self.assertEqual(self.sp.playlists[theirs]["uris"], [uri("theirs")])
        self.assertEqual(self.names(), [PLAYLIST, PLAYLIST])

    def test_name_flag_keeps_a_second_playlist(self):
        self.run_script()
        self.run_script("--name", "Road Trip")
        self.assertEqual(self.names(), [PLAYLIST, "Road Trip"])
        self.sp.calls.clear()
        self.run_script()                                        # back to the first: unchanged, so no rewrite
        self.assertEqual(self.sp.writes, [])

    def test_playlist_deleted_in_spotify_is_replaced_by_a_full_run(self):
        self.run_script()
        (old,) = self.sp.library()
        self.sp.delete_playlist(old)
        self.run_script("--full")
        (new,) = self.sp.library()
        self.assertNotEqual(new, old)
        self.assertEqual(self.playlist(), [uri("a1")])

    def test_replacement_that_fails_part_way_is_finished_by_the_next_run(self):
        self.run_script()
        (old,) = self.sp.library()
        self.sp.delete_playlist(old)
        self.sp.fail_next["PUT"] = spotipy.SpotifyException(429, -1, "rate limit")
        with self.assertRaises(spotipy.SpotifyException):
            self.run_script("--full")                    # new playlist created, then the write failed
        self.assertEqual(self.playlist(), [])
        self.run_script()                                # a plain run must not go back to the deleted one
        self.assertEqual(self.playlist(), [uri("a1")])

    def test_playlist_renamed_in_spotify_is_kept_by_a_full_run(self):
        self.run_script()
        (pid,) = self.sp.library()
        self.sp.playlists[pid]["name"] = "Renamed In The App"
        self.sp.like(track("a2", "Closer", "A", "Alpha", number=2))
        self.run_script("--full")
        self.assertEqual(list(self.sp.library()), [pid])
        self.assertEqual(self.playlist(), [uri("a1"), uri("a2")])


# A stand-in for python3. It answers the version check, and "python3 -m venv" builds a
# virtual environment whose pip and python only write down how they were called. python
# also writes down the credentials it was given.
STAND_IN_PYTHON3 = r"""#!/bin/sh
echo "python3 $*" >> calls
case "$1" in
-c) exit "$PYTHON_TOO_OLD" ;;
-m) case " $* " in *" --clear "*) rm -rf .venv ;; esac
    mkdir -p .venv/bin
    echo 'PATH="$PWD/.venv/bin:$PATH"' > .venv/bin/activate
    printf '#!/bin/sh\necho "pip $*" >> calls\n' > .venv/bin/pip
    printf '#!/bin/sh\n{ printf python; for a in "$@"; do printf " <%%s>" "$a"; done\n' > .venv/bin/python
    printf 'echo " [$SPOTIPY_CLIENT_ID $SPOTIPY_REDIRECT_URI]"; } >> calls\n' >> .venv/bin/python
    chmod +x .venv/bin/pip .venv/bin/python ;;
esac
"""
INSTALL = "pip install --quiet -r requirements.txt"
SIGN_IN_ADDRESS = "http://127.0.0.1:8888/callback"


@unittest.skipUnless(shutil.which("bash"), "run.sh needs bash")
class RunScript(unittest.TestCase):
    """run.sh in an empty folder, with the stand-in python3 first on the PATH, so that
    nothing is installed and the playlist script itself never starts."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        shutil.copy(ROOT / "run.sh", self.folder)
        (self.folder / "requirements.txt").write_text("spotipy==2.26.1\n", encoding="utf-8")
        (self.folder / "bin").mkdir()
        python3 = self.folder / "bin" / "python3"
        python3.write_text(STAND_IN_PYTHON3, encoding="utf-8")
        python3.chmod(0o755)

    def run_script(self, *args, typed="", python_too_old=False):
        env = {"PATH": os.pathsep.join([str(self.folder / "bin"), "/usr/bin", "/bin"]),
               "PYTHON_TOO_OLD": "1" if python_too_old else "0"}
        return subprocess.run([shutil.which("bash"), "run.sh", *args], cwd=self.folder, env=env,
                              input=typed, capture_output=True, text=True, timeout=60)

    def calls(self):
        """What python3, pip and python were asked to do since the last look."""
        log = self.folder / "calls"
        if not log.exists():
            return []
        lines = log.read_text(encoding="utf-8").splitlines()
        log.unlink()
        return lines

    def started(self, *args, client_id="my-id"):
        """The line python leaves when run.sh starts the playlist script with these arguments."""
        given = " ".join(f"<{arg}>" for arg in ("heavy_rotation_playlist.py", *args))
        return f"python {given} [{client_id} {SIGN_IN_ADDRESS}]"

    def test_first_run_saves_the_credentials_for_this_user_only_and_sets_up_python(self):
        done = self.run_script("--dry-run", typed="my-id\nmy-secret\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("https://developer.spotify.com/dashboard", done.stdout)
        saved = self.folder / ".env"
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertIn("SPOTIPY_CLIENT_SECRET=my-secret", saved.read_text(encoding="utf-8"))
        self.assertEqual(self.calls()[-3:], ["python3 -m venv --clear .venv", INSTALL, self.started("--dry-run")])

    def test_later_runs_ask_for_nothing_and_install_nothing(self):
        self.run_script(typed="my-id\nmy-secret\n")
        self.calls()
        done = self.run_script("--name", "My Mix", "--public")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.calls(), [self.started("--name", "My Mix", "--public")])

    def test_changed_requirements_are_installed_again(self):
        self.run_script(typed="my-id\nmy-secret\n")
        self.calls()
        later = time.time() + 60
        os.utime(self.folder / "requirements.txt", (later, later))
        self.run_script()
        self.assertEqual(self.calls()[0], INSTALL)

    def test_reset_forgets_the_credentials_and_the_saved_login(self):
        self.run_script(typed="old-id\nold-secret\n")
        (self.folder / ".cache").write_text("saved login", encoding="utf-8")
        self.calls()
        done = self.run_script("--reset", "--dry-run", typed="new-id\nnew-secret\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse((self.folder / ".cache").exists())
        self.assertEqual(self.calls(), [self.started("--dry-run", client_id="new-id")])

    def test_environment_left_unfinished_by_an_interrupted_first_run_is_built_again(self):
        (self.folder / ".venv").mkdir()                # no activate script inside yet
        (self.folder / ".venv" / ".installed").touch()
        done = self.run_script(typed="my-id\nmy-secret\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.calls()[-2:], [INSTALL, self.started()])

    def test_python_older_than_3_9_is_refused_in_one_line(self):
        done = self.run_script(typed="my-id\nmy-secret\n", python_too_old=True)
        self.assertEqual(done.returncode, 1)
        self.assertEqual(len(done.stderr.splitlines()), 1, done.stderr)
        self.assertIn("Python 3.9 or newer", done.stderr)
        self.assertFalse((self.folder / ".venv").exists())



if __name__ == "__main__":
    unittest.main()
