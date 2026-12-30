"""Tests for heavy_rotation_playlist.py. They run the real script against an in-memory
fake of Spotify (tests/fake_spotify.py), so they need no account and no network.

Run them with:  python -m unittest discover -s tests
"""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
    def test_orders_by_tracker_band_then_album_date_then_track_number(self):
        self.sp.like(
            track("g3", "Late", "G", "Gamma", album="Second", date="2005-03-01", number=1),
            track("x1", "Not in the tracker", "X", "Someone Else"),
            track("g2", "Early B", "G", "Gamma", album="First", date="2001-06-01", number=2),
            track("a1", "Opener", "A", "Alpha"),
            track("g1", "Early A", "G", "Gamma", album="First", date="2001-06-01", number=1),
        )
        self.run_script()
        self.assertEqual(self.playlist(), [uri("a1"), uri("g1"), uri("g2"), uri("g3")])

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
        # "edit" inside Meditation, "stereo" inside Stereotype, "mono" inside Monolith.
        titles = ["Ritual", "Ritual (Meditation)", "Signal", "Signal (Stereotype)", "Black Sun", "Black Sun - Monolith"]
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


if __name__ == "__main__":
    unittest.main()
