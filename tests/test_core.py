"""Unit tests for core musicsync, lrclib, and webui invariants (stdlib only)."""
from __future__ import annotations

import base64
import datetime as dt
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import lrclib  # noqa: E402
import musicsync as ms  # noqa: E402
import webui  # noqa: E402


class TestYouTubeCandidatePicker(unittest.TestCase):
    def setUp(self):
        self.track = {
            "artist": "Queen",
            "title": "Bohemian Rhapsody",
            "album": "A Night at the Opera",
            "duration_s": 354.0,
        }

    def test_rejects_live_even_if_exact_duration(self):
        entries = [
            {"id": "live1", "title": "Queen - Bohemian Rhapsody (Live at Wembley 1986)", "duration": 354.0, "channel": "RandomFan"},
            {"id": "off1", "title": "Queen - Bohemian Rhapsody", "duration": 355.5, "channel": "Queen - Topic"},
        ]
        best, diff, err = ms.pick_youtube_candidate(entries, self.track, max_diff_s=8.0)
        self.assertEqual(err, "")
        self.assertIsNotNone(best)
        self.assertEqual(best["id"], "off1")
        self.assertAlmostEqual(diff, 1.5)

    def test_rejects_unrelated_title(self):
        entries = [
            {"id": "bad1", "title": "Completely Different Track", "duration": 354.0, "channel": "Queen - Topic"},
        ]
        best, _diff, err = ms.pick_youtube_candidate(entries, self.track, max_diff_s=8.0)
        self.assertIsNone(best)
        self.assertTrue(err)

    def test_prefers_topic_channel_over_closer_random_upload(self):
        entries = [
            {"id": "rand1", "title": "Queen - Bohemian Rhapsody", "duration": 354.1, "channel": "MusicFan123"},
            {"id": "topic1", "title": "Bohemian Rhapsody", "duration": 355.8, "channel": "Queen - Topic"},
        ]
        best, _diff, err = ms.pick_youtube_candidate(entries, self.track, max_diff_s=8.0)
        self.assertEqual(err, "")
        self.assertEqual(best["id"], "topic1")


class TestHiResPolicy(unittest.TestCase):
    def test_defaults_safe_against_upsamples(self):
        self.assertFalse(ms.DEFAULTS["hires_upgrade"]["enabled"])
        self.assertNotIn("--pref-min-bitdepth", ms.DEFAULTS["soulseek"]["extra_args"])
        self.assertNotIn("--pref-max-samplerate", ms.DEFAULTS["soulseek"]["extra_args"])

    def test_install_backup_preserves_replaced_file(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUSICSYNC__PATHS__STATE_DIR", None)
            td = Path(tmp)
            lib = td / "music" / "Playlist"
            state = td / "data"
            lib.mkdir(parents=True)
            state.mkdir(parents=True)
            cfg_path = td / "config.toml"
            cfg_path.write_text(f'[paths]\nlibrary = "{lib.as_posix()}"\nstate_dir = "{state.as_posix()}"\n')
            cfg = ms.load_config(str(cfg_path))
            db = ms.open_db(cfg)
            now = time.time()
            old_file = lib / "Artist" / "Album" / "Artist - Song.flac"
            old_file.parent.mkdir(parents=True)
            old_file.write_bytes(b"OLD16BIT")
            with db:
                db.execute(
                    """INSERT INTO tracks(id,position,in_playlist,title,artist,artists,album,duration_s,status,file_path,added_at)
                       VALUES('TRK1234567',1,1,'Song','Artist','Artist','Album',200,'COMPLETE_FLAC',?,?)""",
                    (str(old_file), now),
                )
            t = db.execute("SELECT * FROM tracks WHERE id='TRK1234567'").fetchone()
            staged = td / "new.flac"
            staged.write_bytes(b"NEW24BIT")
            v = ms.Verdict(ok=True, codec="flac", lossless=True, sample_rate=96000, bit_depth=24, bitrate_kbps=2500, delta=0.0)
            ms.install(cfg, db, t, staged, v, "soulseek", now, backup_replaced=True)
            self.assertEqual(old_file.read_bytes(), b"NEW24BIT")
            bak = lib / "_replaced" / "TRK1234567__Artist - Song.flac"
            self.assertTrue(bak.exists())
            self.assertEqual(bak.read_bytes(), b"OLD16BIT")
            self.assertTrue((lib / "_replaced" / ".ndignore").exists())
            db.close()


class TestLrclib(unittest.TestCase):
    def test_user_agent_has_contact_url(self):
        self.assertIn("github.com/satyamchanana/aaluchan-music", lrclib.USER_AGENT)

    def test_validate_lrc(self):
        ok, _ = lrclib.validate_lrc("[00:01.00] one\n[00:02.00] two\n[00:03.00] three\n", 60)
        self.assertTrue(ok)
        bad_order, _ = lrclib.validate_lrc("[00:05.00] one\n[00:02.00] two\n[00:03.00] three\n", 60)
        self.assertFalse(bad_order)
        plain, _ = lrclib.validate_lrc("just plain lyrics\nno timestamps", 60)
        self.assertFalse(plain)

    def test_relaxed_album_match(self):
        track = {"artist": "Coldplay", "title": "Viva La Vida", "album": "Viva La Vida (Deluxe)", "duration_s": 242}
        res = {"artistName": "Coldplay", "trackName": "Viva La Vida", "albumName": "Viva La Vida", "duration": 242}
        self.assertFalse(lrclib.strict_match(track, res, require_album=True)[0])
        self.assertTrue(lrclib.strict_match(track, res, require_album=False)[0])

    def test_not_found_and_no_synced_schedule_30d_recheck(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUSICSYNC__PATHS__STATE_DIR", None)
            td = Path(tmp)
            cfg_path = td / "config.toml"
            cfg_path.write_text(f'[paths]\nlibrary = "{(td / "m").as_posix()}"\nstate_dir = "{td.as_posix()}"\n')
            cfg = ms.load_config(str(cfg_path))
            db = ms.open_db(cfg)
            for tid, reason in (("T1", "NOT_FOUND: missing"), ("T2", "NO_SYNCED: plain")):
                lrclib.record_failure(db, tid, reason)
                row = db.execute("SELECT status, next_attempt_at FROM track_lyrics WHERE track_id=?", (tid,)).fetchone()
                self.assertIsNotNone(row["next_attempt_at"])
                nxt = dt.datetime.fromisoformat(row["next_attempt_at"])
                days = (nxt - dt.datetime.now(dt.timezone.utc)).total_seconds() / 86400
                self.assertGreater(days, 28)
                self.assertLess(days, 31)
            db.close()

    def test_search_fallback_used_on_404(self):
        track = {"id": "X1", "artist": "Coldplay", "title": "Viva La Vida", "album": "Deluxe Edition", "duration_s": 242}
        r404 = mock.Mock(status_code=404, text="not found", headers={})
        r200 = mock.Mock(status_code=200, headers={})
        r200.json.return_value = [{
            "id": 999,
            "artistName": "Coldplay",
            "trackName": "Viva La Vida",
            "albumName": "Viva La Vida",
            "duration": 242,
            "syncedLyrics": "[00:01.00] one\n[00:02.00] two\n[00:03.00] three\n",
        }]
        with mock.patch.object(lrclib.requests, "get", side_effect=[r404, r200]):
            out = lrclib.fetch_lyrics(track, throttle_s=0)
        self.assertTrue(out["ok"])
        self.assertEqual(out["provider_id"], "999")


class TestWebuiSecurity(unittest.TestCase):
    def test_extract_playlist_id(self):
        self.assertEqual(
            webui._extract_playlist_id("https://open.spotify.com/playlist/49jJ1VwiEx7RWahT3z1zik?si=abc"),
            "49jJ1VwiEx7RWahT3z1zik",
        )
        self.assertEqual(
            webui._extract_playlist_id("spotify:playlist:37i9dQZF1DXcBWIGoYBM5M"),
            "37i9dQZF1DXcBWIGoYBM5M",
        )
        self.assertEqual(webui._extract_playlist_id("not a playlist"), "")

    def test_safe_music_path_blocks_traversal(self):
        root = Path("/music").resolve(strict=False)
        self.assertEqual(webui._safe_music_path("Playlist", root), str(root / "Playlist"))
        with self.assertRaises(ValueError):
            webui._safe_music_path("/etc/passwd", root)
        with self.assertRaises(ValueError):
            webui._safe_music_path("../../etc/passwd", root)

    def test_get_hires_reset_rejected_and_post_works(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUSICSYNC__PATHS__STATE_DIR", None)
            os.environ.pop("MUSICSYNC__WEB__PASSWORD", None)
            td = Path(tmp)
            state = td / "state"
            lib = td / "music" / "Playlist"
            state.mkdir(parents=True)
            lib.mkdir(parents=True)
            cfg_path = td / "config.toml"
            cfg_path.write_text(
                f'[paths]\nlibrary = "{lib.as_posix()}"\nstate_dir = "{state.as_posix()}"\n'
                f'[web]\npassword = "secret"\n'
            )
            old_cfg, old_path = webui.CFG, webui.CONFIG_PATH
            webui.CONFIG_PATH = str(cfg_path)
            webui.CFG = ms.load_config(str(cfg_path))
            db = ms.open_db(webui.CFG)
            with db:
                db.execute(
                    """INSERT INTO tracks(id,position,in_playlist,title,artist,artists,album,duration_s,status,bit_depth,hires_attempts,hires_done,added_at)
                       VALUES('TRK1234567',1,1,'Song','Artist','Artist','Album',200,'COMPLETE_FLAC',16,3,1,?)""",
                    (time.time(),),
                )
            db.close()
            srv = webui.ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            auth = "Basic " + base64.b64encode(b"u:secret").decode()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/api/hires-reset", headers={"Authorization": auth})
                r_get = conn.getresponse()
                r_get.read()
                self.assertEqual(r_get.status, 404)
                conn.close()

                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("POST", "/api/hires-reset", body=b"{}", headers={"Authorization": auth})
                r_nocsrf = conn.getresponse()
                r_nocsrf.read()
                self.assertEqual(r_nocsrf.status, 403)
                self.assertEqual(r_nocsrf.getheader("Connection"), None)  # server closes socket
                conn.close()

                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("POST", "/api/hires-reset", body=b"{}",
                             headers={"Authorization": auth, "X-Requested-With": "musicsync"})
                r_post = conn.getresponse()
                data = json.loads(r_post.read())
                self.assertEqual(r_post.status, 200)
                self.assertEqual(data["reopened"], 1)
                conn.close()
            finally:
                srv.shutdown()
                srv.server_close()
                webui.CFG, webui.CONFIG_PATH = old_cfg, old_path


class TestFirstFailFallback(unittest.TestCase):
    def _make_env(self, td: Path, after_slsk: int = 1):
        cfg_path = td / "config.toml"
        cfg_path.write_text(
            f'[paths]\nlibrary = "{(td / "m").as_posix()}"\nstate_dir = "{td.as_posix()}"\n'
            f'[fallback]\nafter_slsk_attempts = {after_slsk}\n'
        )
        cfg = ms.load_config(str(cfg_path))
        db = ms.open_db(cfg)
        return cfg, db

    def test_fallback_after_first_slsk_miss_keeps_3_slsk_checks(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUSICSYNC__PATHS__STATE_DIR", None)
            cfg, db = self._make_env(Path(tmp), after_slsk=1)
            now = 1_700_000_000.0
            with db:
                db.execute(
                    """INSERT INTO tracks(id,position,in_playlist,title,artist,artists,album,duration_s,status,slsk_attempts,next_attempt_at,added_at)
                       VALUES('TFF1',1,1,'Song','Artist','Artist','Album',200,'PENDING',1,?,?)""",
                    (now + 20 * 3600, now),
                )
            # Immediately after 1st Soulseek miss: Soulseek waits 20h, but fallback runs right away.
            slsk, fb, yt, _hr = ms.select_due(cfg, db, now)
            self.assertEqual([r["id"] for r in slsk], [])
            self.assertEqual([r["id"] for r in fb], ["TFF1"])
            self.assertEqual([r["id"] for r in yt], [])

            # Installing a lossy fallback copy keeps the 20h Soulseek retry cadence (not 14 days).
            v_lossy = ms.Verdict(ok=True, codec="aac", lossless=False, bitrate_kbps=160, delta=0.1)
            ms.mark_complete(db, cfg, "TFF1", Path(tmp) / "m" / "s.m4a", v_lossy, "spotdl", now)
            row = db.execute("SELECT status, next_attempt_at FROM tracks WHERE id='TFF1'").fetchone()
            self.assertEqual(row["status"], "COMPLETE_LOSSY")
            self.assertAlmostEqual(row["next_attempt_at"], now + 20 * 3600, delta=1.0)

            # After 20h, Soulseek picks it up again for attempt 2 even though it already has a lossy copy.
            slsk2, fb2, _yt2, _hr2 = ms.select_due(cfg, db, now + 20 * 3600 + 1)
            self.assertEqual([r["id"] for r in slsk2], ["TFF1"])
            self.assertEqual(fb2, [])

            # After all 3 initial Soulseek attempts are exhausted, lossy tracks switch to the 14-day upgrade cadence.
            with db:
                db.execute("UPDATE tracks SET slsk_attempts=3 WHERE id='TFF1'")
            ms.mark_complete(db, cfg, "TFF1", Path(tmp) / "m" / "s.m4a", v_lossy, "spotdl", now)
            row3 = db.execute("SELECT next_attempt_at FROM tracks WHERE id='TFF1'").fetchone()
            self.assertAlmostEqual(row3["next_attempt_at"], now + 14 * 86400, delta=1.0)
            db.close()

    def test_legacy_after_three_misses_waits(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUSICSYNC__PATHS__STATE_DIR", None)
            cfg, db = self._make_env(Path(tmp), after_slsk=3)
            now = 1_700_000_000.0
            with db:
                db.execute(
                    """INSERT INTO tracks(id,position,in_playlist,title,artist,artists,album,duration_s,status,slsk_attempts,next_attempt_at,added_at)
                       VALUES('TFF3',1,1,'Song','Artist','Artist','Album',200,'PENDING',1,?,?)""",
                    (now + 20 * 3600, now),
                )
            _slsk, fb, _yt, _hr = ms.select_due(cfg, db, now)
            self.assertEqual(fb, [])
            db.close()


class TestTitleMismatch(unittest.TestCase):
    def test_catches_nf_wrong_song(self):
        self.assertIsNotNone(ms.title_mismatch("The Search", "When I Grow Up", "NF - The Search"))
        self.assertIsNotNone(ms.title_mismatch("The Search", "The Box", "NF - The Search"))
        self.assertIsNotNone(ms.title_mismatch("The Search", "", "NF - When I Grow Up"))

    def test_accepts_valid_variations_and_unicode(self):
        self.assertIsNone(ms.title_mismatch("The Search", "The Search", "01 - NF - The Search"))
        self.assertIsNone(ms.title_mismatch("The Search", "", "01 - NF - The Search"))
        self.assertIsNone(ms.title_mismatch('"Heroes" - 2017 Remaster', "Heroes", "Heroes"))
        self.assertIsNone(ms.title_mismatch('Yeh Raaten Yeh Mausam (From "Dilli Ka Thug")', "Yeh Raaten Yeh Mausam", ""))
        self.assertIsNone(ms.title_mismatch("...Baby One More Time", "Baby One More Time", ""))
        self.assertIsNone(ms.title_mismatch("悲しみがとまらない　I CAN'T STOP THE LONELINESS", "I Can't Stop the Loneliness", ""))
        self.assertIsNone(ms.title_mismatch("Мой мармеладный (Я не права)", "Мой мармеладный", ""))
        self.assertIsNone(ms.title_mismatch("Sweet", "", "01"))


class TestListenBrainzDiscovery(unittest.TestCase):
    def test_matches_and_parses_jspf_playlist(self):
        pl_obj = {
            "title": "Weekly Exploration for satyam.chanana, week of 2026-12-21",
            "extension": {
                "https://listenbrainz.org/doc/jspf#playlist": {
                    "extension": {"tag": ["weekly-exploration"]}
                }
            },
            "track": [
                {
                    "title": "New Song",
                    "creator": "Cool Band",
                    "duration": 210000,
                    "identifier": ["https://musicbrainz.org/recording/11111111-2222-3333-4444-555555555555"],
                },
                {"title": "No Duration", "creator": "Skip Me"},
            ],
        }
        self.assertTrue(ms._lb_playlist_matches(pl_obj, {"weekly-exploration"}))
        self.assertFalse(ms._lb_playlist_matches(pl_obj, {"daily-jams"}))
        parsed = ms._lb_parse_tracks(pl_obj, max_tracks=10)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["id"], "lb_11111111-2222-3333-4444-555555555555")
        self.assertAlmostEqual(parsed[0]["duration_s"], 210.0)

    def test_discovery_isolated_from_main_and_dedupes(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUSICSYNC__PATHS__STATE_DIR", None)
            td = Path(tmp)
            lib = td / "music" / "Playlist"
            state = td / "data"
            lib.mkdir(parents=True)
            state.mkdir(parents=True)
            cfg_path = td / "config.toml"
            cfg_path.write_text(
                f'[paths]\nlibrary = "{lib.as_posix()}"\nstate_dir = "{state.as_posix()}"\n'
                '[discovery]\nenabled = true\nusername = "satyam.chanana"\n'
            )
            cfg = ms.load_config(str(cfg_path))
            db = ms.open_db(cfg)
            now = 1_700_000_000.0
            ms.sync_tracks(db, [
                {"id": "SP1", "title": "Already Owned", "artist": "Artist A", "artists": "Artist A", "album": "Alb", "duration_s": 200.0}
            ], now)
            n = ms.sync_discovery_tracks(db, [
                {"id": "lb_dup", "title": "Already Owned", "artist": "Artist A", "artists": "Artist A", "album": "Alb", "duration_s": 200.0},
                {"id": "lb_new", "title": "Fresh Pick", "artist": "Artist B", "artists": "Artist B", "album": "Discover", "duration_s": 180.0},
            ], now)
            self.assertEqual(n, 1)
            # Re-syncing main must not deactivate discovery.
            ms.sync_tracks(db, [
                {"id": "SP1", "title": "Already Owned", "artist": "Artist A", "artists": "Artist A", "album": "Alb", "duration_s": 200.0}
            ], now)
            row = db.execute("SELECT * FROM tracks WHERE id='lb_new'").fetchone()
            self.assertEqual(row["in_playlist"], 1)
            self.assertEqual(row["origin"], "discovery")
            # final_path routes discovery tracks to Discover/ instead of Playlist/
            dest = ms.final_path(cfg, db, row, ".flac")
            self.assertIn("Discover", dest.parts)
            # write_outputs writes both Playlist.m3u8 and Discover.m3u8
            ms.write_outputs(cfg, db)
            self.assertTrue(cfg.paths.playlist_file.exists())
            self.assertTrue(cfg.discovery.playlist_file.exists())
            db.close()

    def test_webui_saves_discovery_settings_and_blocks_traversal(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUSICSYNC__PATHS__STATE_DIR", None)
            td = Path(tmp)
            music = td / "music"
            lib = music / "Playlist"
            state = td / "data"
            lib.mkdir(parents=True)
            state.mkdir(parents=True)
            root = Path("/music") if Path("/music").exists() else music
            cfg_path = td / "config.toml"
            cfg_path.write_text(f'[paths]\nlibrary = "{(root / "Playlist").as_posix()}"\nstate_dir = "{state.as_posix()}"\n')
            orig_cfg, orig_path = webui.CFG, webui.CONFIG_PATH
            try:
                webui.CONFIG_PATH = str(cfg_path)
                webui.CFG = ms.load_config(str(cfg_path))
                out = webui.save_ui_settings({"discovery": {
                    "enabled": True,
                    "username": "satyam.chanana",
                    "playlists": ["weekly-exploration", "daily-jams", "bogus"],
                    "max_tracks": 25,
                    "library": str(root / "Discover"),
                    "playlist_file": str(root / "Discover" / "Discover.m3u8"),
                }})
                self.assertTrue(out["discovery"]["enabled"])
                self.assertEqual(out["discovery"]["username"], "satyam.chanana")
                self.assertEqual(out["discovery"]["playlists"], ["weekly-exploration", "daily-jams"])
                self.assertEqual(out["discovery"]["max_tracks"], 25)
                # Confirm reload picks up UI overrides in musicsync.load_config
                reloaded = ms.load_config(str(cfg_path))
                self.assertTrue(reloaded.discovery.enabled)
                self.assertEqual(reloaded.discovery.username, "satyam.chanana")
                with self.assertRaises(ValueError):
                    webui.save_ui_settings({"discovery": {"library": str(td / "outside")}})
            finally:
                webui.CFG, webui.CONFIG_PATH = orig_cfg, orig_path


if __name__ == "__main__":
    unittest.main()
