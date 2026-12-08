"""Offline SoundCloud/source-destination contracts, including pending integration.

Only synthetic bytes are used. No GUI, network, installed tools, user config or
live library is consulted. Missing planned APIs deliberately fail, not skip.
"""

import contextlib
import copy
import csv
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import soulseek_dj_sync as sync
from quality_test_support import fake_mp3_encoder, stub_media


class SoundCloudWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(
            prefix="dj-soundcloud-workflows-"))).resolve()
        self.library = self.root / "library"
        self.library.mkdir()
        self.target_b = self.root / "B's destination"
        self.target_c = self.root / 'C "destination"'
        self.target_b.mkdir()
        self.target_c.mkdir()
        self.playlist = {"name": "Source A", "url": "https://soundcloud.com/artist/sets/source-a"}
        self.youtube = {"name": "YouTube", "url": "https://www.youtube.com/playlist?list=offline"}
        self.original_url = "https://soundcloud.com/artist/song?si=original-token"
        self.item = {"id": "12345678901", "provider": "soundcloud",
                     "uri": self.original_url, "source_url": self.original_url,
                     "artist": "Artist", "title": "Song", "seconds": 200,
                     "artists": ["Artist"], "featured_artists": []}
        self.yt_item = {**self.item, "provider": "youtube",
                        "uri": "https://www.youtube.com/watch?v=12345678901"}
        self.yt_item.pop("source_url")
        self.cfg = {"output_dir": str(self.library), "keep_lossless_sources": False,
                    "playlists": [self.playlist, {"name": "Target B", "url": self.youtube["url"]}]}
        self.original_cfg = copy.deepcopy(self.cfg)
        for name, value in {"HOME": self.root / "home", "DATA": self.root / "data",
                            "DATABASE": self.root / "data" / "quality.sqlite3",
                            "CONFIG_FILE": self.root / "data" / "config.json",
                            "DEST": self.library, "REVIEW_DIR": self.root / "review",
                            "REPORT_DIR": self.root / "reports"}.items():
            self.stack.enter_context(patch.object(sync, name, value))
        sync.HOME.mkdir()
        self.stack.enter_context(patch.dict(os.environ, {
            "HOME": str(sync.HOME), "XDG_CONFIG_HOME": str(sync.HOME / "config"),
            "XDG_CACHE_HOME": str(sync.HOME / "cache"), "TMPDIR": str(self.root)}))
        self.stdout = self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.mock("config_load", return_value=self.cfg)
        self.save = self.mock("config_save")
        self.mock("need_tools")
        self.mock("find_sockseek", return_value="offline-sockseek")
        self.mock("pace_search")
        self.mock("select_download_folder", side_effect=AssertionError("GUI/picker forbidden"))
        self.probe = self.mock("probe", side_effect=self.metadata)
        self.cutoff, self.hf = stub_media(self.stack)
        self.png = self.mock("spectrogram", side_effect=self.image_writer)
        self.stack.enter_context(patch('playlist_downloads.read_tags',
                                       return_value={'artist': 'Artist', 'title': 'Song', 'duration': 200}))
        self.external = self.stack.enter_context(patch.object(subprocess, "run",
            side_effect=AssertionError("Unexpected subprocess or second encoding")))
        self.mock("run_command", side_effect=AssertionError("Expected explicit fake runner"))
        self.stack.enter_context(patch("builtins.input", side_effect=AssertionError("Input forbidden")))
        for name in ("create_connection", "getaddrinfo"):
            self.stack.enter_context(patch.object(socket, name, side_effect=AssertionError("Network forbidden")))
        for name in ("connect", "connect_ex"):
            self.stack.enter_context(patch.object(socket.socket, name,
                side_effect=AssertionError("Network forbidden")))
        self.commands = []
        self.images = []
        self.audio_bytes = b"synthetic prepared MP3"
        self.encoder = self.mock("encode_mp3", side_effect=fake_mp3_encoder(
            self.audio_bytes, source_kbps=240, output_kbps=224))
        sync.ensure_tables()

    def mock(self, name, **kwargs):
        return self.stack.enter_context(patch.object(sync, name, **kwargs))

    @staticmethod
    def metadata(path):
        codec = {".opus": "opus", ".ogg": "opus", ".m4a": "aac", ".aac": "aac",
                 ".flac": "flac", ".wav": "pcm_s16le"}.get(Path(path).suffix.lower(), "mp3")
        return {"codec": codec, "kbps": 240, "container": "mov,mp4,m4a", "sample_rate": 48000,
                "bit_depth": 16, "channels": 2, "duration": 200}

    def image_writer(self, path, label, *, output_dir=None):
        self.assertIsNotNone(output_dir, "Runtime PNG must use disposable staging")
        output_dir = Path(output_dir)
        self.assertNotEqual(output_dir, sync.REPORT_DIR)
        output_dir.mkdir(parents=True, exist_ok=True)
        image = output_dir / "synthetic.png"
        image.write_bytes(b"synthetic PNG")
        (output_dir / "partial.png").write_bytes(b"partial PNG")
        self.images.append((Path(path), image))
        return str(image)

    def runner(self, cmd, **kwargs):
        self.commands.append(cmd)
        self.assertEqual(cmd[0], "yt-dlp")
        self.assertEqual(cmd[-1], self.original_url)
        self.assertEqual(kwargs["timeout"], 900)
        self.assertEqual(kwargs["stderr"], subprocess.STDOUT)
        kwargs["stdout"].write(b"DJ_SYNC_TRANSFER\tfinished\t2.5\t1000000\n")
        for flag in ("--ignore-config", "--no-playlist", "--progress-template"):
            self.assertIn(flag, cmd)
        self.assertNotIn("-x", cmd)
        self.assertNotIn("--audio-format", cmd)
        self.assertEqual(cmd[cmd.index("-f") + 1], sync.SOUNDCLOUD_AUDIO_FORMAT)
        self.assertNotIn("bestaudio[acodec=opus]", cmd)
        stage = Path(cmd[cmd.index("-o") + 1]).parent
        self.assertEqual(stage.parent, sync.DATA)
        (stage / "Offline.m4a").write_bytes(b"retained AAC input")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def download(self, *, runner=None, destination=None):
        return sync.download_playlist_track(self.playlist, self.item, self.original_url,
            destination or self.target_b / "selected.mp3", provider="soundcloud",
            extended_candidate=False, runner=runner or self.runner)

    def assert_clean(self):
        self.assertEqual(list(sync.DATA.glob("playlist-track-*")), [])
        self.assertEqual(list(self.root.rglob(".dj-selected-*")), [])
        self.assertEqual(list(sync.REPORT_DIR.rglob("*.png")), [])
        for _, image in self.images:
            self.assertFalse(image.exists())
            self.assertFalse(image.parent.exists())

    def verified_file(self, playlist, item=None, name="accepted.mp3", provenance="soundcloud_best_q0"):
        item = item or self.item
        folder = Path(playlist.get("output_dir") or self.library / sync.slug(playlist["name"]))
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_bytes(self.audio_bytes)
        sync.record(source_ref=sync.selection_ref(item), media_id=sync.source_media_id(item),
                    output_file=str(path), source_artist=item["artist"], source_title=item["title"],
                    status="PASS_BASIC_SCREEN", cutoff_hz=20000, audio_source=provenance)
        return path

    def fake_pipeline_download(self, playlist, item, destination, **kwargs):
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.audio_bytes)
        sync.record(source_ref=sync.selection_ref(item), media_id=sync.source_media_id(item),
                    output_file=str(destination), status="PASS_BASIC_SCREEN", cutoff_hz=20000,
                    audio_source="soundcloud_best_q0")
        return destination, "PASS_BASIC_SCREEN", "", "offline SoundCloud source"

    def test_supported_playlist_urls_include_soundcloud_sets_and_short_links(self):
        for url in (self.playlist["url"], "https://on.soundcloud.com/OfflineToken",
                    self.youtube["url"]):
            with self.subTest(url=url):
                self.assertTrue(sync.is_supported_playlist(url))
        for url in (self.original_url, "https://soundcloud.com.evil.test/a/sets/b", "not a URL"):
            with self.subTest(url=url):
                self.assertFalse(sync.is_supported_playlist(url))

    def test_soundcloud_playlist_metadata_dispatches_without_youtube_id_assumption(self):
        commands = []

        def runner(cmd, **kwargs):
            commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"_type": "playlist",
                "extractor": "soundcloud:set", "entries": [
                {"id": "12345678901", "url": self.original_url, "title": "Artist - Song",
                 "extractor_key": "Soundcloud", "duration": 200}, None]}), "")

        entries = sync.playlist_metadata(self.playlist, limit=1, runner=runner)
        self.assertEqual(len(entries), 1)
        self.assertEqual(str(entries[0]["id"]), self.item["id"])
        self.assertEqual(commands[0][-1], self.playlist["url"])
        self.assertIn("--skip-download", commands[0])
        self.assertEqual(commands[0][commands[0].index("--playlist-end") + 1], "1")
        self.assertTrue(entries[0].get("provider") == "soundcloud" or
                        "soundcloud" in str(entries[0].get("extractor_key", "")).lower())

    def test_track_dispatch_by_provider_extractor_or_url_preserves_requested_version(self):
        for marker in ({"provider": "soundcloud"}, {"extractor_key": "Soundcloud"}, {"ie_key": "Soundcloud"},
                       {"url": self.original_url}):
            with self.subTest(marker=marker):
                data = {"id": self.item["id"], "webpage_url": self.original_url,
                        "artist": "Artist", "track": "Song (Extended Mix)",
                        "title": "Artist - Song (Extended Mix)", "duration": 200}
                runner = Mock(return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps({**data, "extractor": "soundcloud"}), ""))
                item = sync.playlist_track({**data, **marker}, runner=runner)
                self.assertEqual(item["provider"], "soundcloud")
                self.assertEqual(item["title"], "Song (Extended Mix)")
                self.assertEqual(sync.source_media_id(item), "soundcloud:12345678901")
                self.assertNotIn("youtube.com", item["uri"])

    def test_media_ids_and_selection_refs_keep_provider_identity_and_legacy_youtube(self):
        self.assertEqual(sync.source_media_id(self.item), "soundcloud:12345678901")
        self.assertEqual(sync.source_media_id(self.yt_item), "youtube:12345678901")
        self.assertEqual(sync.selection_ref(self.item), "soundcloud:12345678901")
        self.assertEqual(sync.selection_ref(self.yt_item), self.yt_item["uri"])
        moved = {**self.item, "uri": "https://soundcloud.com/renamed/new-slug"}
        self.assertEqual(sync.selection_ref(moved), sync.selection_ref(self.item))
        query = {"id": "abcdef01234", "uri": "song:abcdef01234", "artist": "Artist", "title": "Song"}
        self.assertTrue(sync.source_media_id(query).startswith("query:"))
        self.assertEqual(sync.source_media_id(query), sync.source_media_id(dict(query)))

    def test_destination_copy_scopes_source_and_folder_without_rewriting_metadata(self):
        before = copy.deepcopy(self.playlist)
        b = sync.destination_playlist(self.playlist, self.target_b)
        c = sync.destination_playlist(self.playlist, self.target_c)
        self.assertIsNot(b, self.playlist)
        self.assertEqual(self.playlist, before)
        self.assertEqual((b["name"], b["url"]), (before["name"], before["url"]))
        self.assertEqual(b["output_dir"], str(self.target_b.resolve()))
        self.assertNotEqual(b["_selection_key"], c["_selection_key"])
        self.assertEqual(b["_selection_key"], sync.destination_playlist(
            self.playlist, self.target_b / ".")["_selection_key"])
        other = sync.destination_playlist({**self.playlist, "url": self.youtube["url"]}, self.target_b)
        self.assertNotEqual(b["_selection_key"], other["_selection_key"])

    def test_soundcloud_checks_aac_and_prepares_mp3_with_one_encode(self):
        events = self.mock("emit_event")
        destination, status, png = self.download()
        self.assertEqual(status, "PASS_BASIC_SCREEN")
        self.assertEqual(destination.read_bytes(), self.audio_bytes)
        self.assertFalse(png)
        self.assertEqual(len(self.commands), 1)
        self.assertFalse(self.images)
        self.assertEqual([Path(c.args[0]).suffix for c in self.cutoff.call_args_list], [".m4a", ".mp3"])
        self.external.assert_not_called()
        self.assertTrue(any(c.args == ("source",) and c.kwargs.get("source") == "SoundCloud"
                            for c in events.call_args_list))
        with sync.db() as cx:
            event = cx.execute("SELECT * FROM events WHERE output_file=? ORDER BY id DESC LIMIT 1",
                               (str(destination),)).fetchone()
        self.assertEqual(event["audio_source"], "soundcloud_best_q0")
        self.assertEqual(event["media_id"], "soundcloud:12345678901")
        self.assert_clean()

    def test_native_soundcloud_mp3_needs_no_fabricated_retained_second_file(self):
        def runner(cmd, **kwargs):
            stage = Path(cmd[cmd.index("-o") + 1]).parent
            (stage / "Native.mp3").write_bytes(self.audio_bytes)
            return subprocess.CompletedProcess(cmd, 0)

        destination, status, _ = self.download(runner=runner)
        self.assertEqual(status, "PASS_BASIC_SCREEN")
        self.assertEqual(destination.read_bytes(), self.audio_bytes)
        self.external.assert_not_called()
        self.assertFalse(self.images)
        self.assert_clean()

    def test_soundcloud_retained_source_accepts_common_non_opus_audio_containers(self):
        for suffix in (".aac", ".opus", ".flac", ".wav"):
            with self.subTest(suffix=suffix):
                def runner(cmd, **kwargs):
                    stage = Path(cmd[cmd.index("-o") + 1]).parent
                    (stage / ("Original" + suffix)).write_bytes(b"retained source")
                    return subprocess.CompletedProcess(cmd, 0)

                destination, status, _ = self.download(runner=runner)
                self.assertEqual(status, "PASS_BASIC_SCREEN")
                self.assertEqual(destination.read_bytes(), self.audio_bytes)
                destination.unlink()
                self.assert_clean()
        self.external.assert_not_called()

    def test_below_target_input_or_mp3_publishes_with_review(self):
        for suffix in (".m4a", ".mp3"):
            with self.subTest(suffix=suffix):
                self.cutoff.side_effect = lambda p, d: 19499 if Path(p).suffix == suffix else 20000
                destination, status, _ = self.download()
                self.assertEqual(status, 'REVIEW_SPECTRUM')
                destination.unlink()
                self.assert_clean()

    def test_unknown_input_or_output_cutoff_keeps_review_and_target_passes(self):
        for suffix in (".m4a", ".mp3"):
            with self.subTest(suffix=suffix):
                self.cutoff.side_effect = lambda p, d: None if Path(p).suffix == suffix else 20000
                destination, status, png = self.download()
                self.assertEqual(status, "REVIEW_SPECTRUM")
                self.assertEqual(destination.read_bytes(), self.audio_bytes)
                self.assertFalse(png)
                destination.unlink()
                self.assert_clean()
        self.cutoff.side_effect = None
        self.cutoff.return_value = 19500
        self.assertEqual(self.download()[1], "PASS_BASIC_SCREEN")

    def test_invalid_channels_or_duration_cannot_publish(self):
        for bad in ("channels", "duration"):
            with self.subTest(bad=bad):
                self.png.side_effect = self.image_writer
                self.probe.side_effect = self.metadata
                self.probe.side_effect = lambda p: {**self.metadata(p), bad: 0}
                with self.assertRaises(RuntimeError):
                    self.download()
                self.assertEqual(list(self.target_b.iterdir()), [])
                self.assert_clean()

    def test_native_mp3_without_fallback_provenance_is_preserved(self):
        for provenance in (None, "soundcloud_best_q0"):
            with self.subTest(provenance=provenance):
                src = self.root / "vbr.mp3"
                src.write_bytes(self.audio_bytes)
                status, output = sync.handle_audio(src, fallback_source=provenance)
                self.assertEqual(status, "success")
                self.assertEqual(output.read_bytes(), self.audio_bytes)
                with sync.db() as cx:
                    event = cx.execute("SELECT audio_source FROM events ORDER BY id DESC LIMIT 1").fetchone()
                self.assertEqual(event[0], provenance)
        self.external.assert_not_called()

    def test_valid_cached_mp3_is_reused_without_fallback_provenance(self):
        playlist = sync.destination_playlist(self.playlist, self.target_b)
        path = self.verified_file(playlist)
        sync.remember_selection(playlist, self.item, path, "normal", True)
        for provenance in ("soundcloud_best_q0", "youtube_opus_q0", None, "socket320"):
            with self.subTest(provenance=provenance):
                with sync.db() as cx:
                    cx.execute("UPDATE events SET audio_source=?", (provenance,))
                found = sync.existing_playlist_track(playlist, self.item)
                if provenance in ("soundcloud_best_q0", "youtube_opus_q0"):
                    self.assertIsNotNone(found)
                    self.assertEqual(found["path"], path)
                    self.assertEqual(found["quality"], "PASS_BASIC_SCREEN")
                else:
                    self.assertEqual(found["path"], path)
                    self.assertEqual(found["quality"], "REVIEW_SPECTRUM")

    def test_history_matches_media_id_and_exact_destination_not_youtube_collision(self):
        playlist = sync.destination_playlist(self.playlist, self.target_b)
        right = self.verified_file(playlist)
        self.verified_file(sync.destination_playlist(self.playlist, self.target_c), name="wrong-folder.mp3")
        self.verified_file({**playlist, "output_dir": str(self.target_b / "nested")}, name="nested.mp3")
        collision = self.verified_file(playlist, self.yt_item, name="youtube-collision.mp3",
                                       provenance="youtube_opus_q0")
        with sync.db() as cx:
            cx.execute("UPDATE events SET source_ref='unusable legacy ref' WHERE output_file=?", (str(right),))
        found = sync.existing_playlist_track(playlist, self.item)
        self.assertIsNotNone(found)
        self.assertEqual(found["path"], right)
        right.unlink()
        self.assertIsNone(sync.existing_playlist_track(playlist, self.item))
        self.assertTrue(collision.is_file())

    def test_selection_index_scopes_append_and_keeps_original_six_column_cache(self):
        original = self.verified_file(self.playlist, name="original.mp3")
        sync.remember_selection(self.playlist, self.item, original, "normal", True)
        for folder in (self.target_b, self.target_c):
            playlist = sync.destination_playlist(self.playlist, folder)
            path = self.verified_file(playlist)
            sync.remember_selection(playlist, self.item, path, "normal", True)
            self.assertEqual(sync.existing_playlist_track(playlist, self.item)["path"], path)
        self.assertEqual(sync.existing_playlist_track(self.playlist, self.item)["path"], original)
        with sync.db() as cx:
            columns = cx.execute("PRAGMA table_info(playlist_selections)").fetchall()
            selections = cx.execute("SELECT * FROM playlist_selections").fetchall()
        self.assertEqual(len(columns), 6)
        self.assertEqual(len(selections), 3)
        self.assertEqual(len({row["playlist_url"] for row in selections}), 3)
        self.assertEqual({row["source_ref"] for row in selections}, {"soundcloud:12345678901"})

    def test_soundcloud_requests_normal_only_and_keeps_one_copy_across_destinations(self):
        search = self.mock("search_extended_candidates", side_effect=AssertionError("SC extended search forbidden"))
        transfer = self.mock("download_with_fallback", side_effect=self.fake_pipeline_download)
        for folder in (self.target_b, self.target_c, self.target_b, self.target_c):
            playlist = sync.destination_playlist(self.playlist, folder)
            code, rows = sync.extended_first_playlist(playlist, tracks=[self.item])
            self.assertEqual(code, 0)
            self.assertIn(rows[0]["status"], ("SOURCE_DOWNLOADED", "ALREADY_IN_LIBRARY"))
            self.assertEqual(Path(rows[0]['local_file']).parent, self.target_b)
        self.assertEqual(transfer.call_count, 1)
        self.assertEqual(len(list(self.target_b.glob("*.mp3"))), 1)
        self.assertEqual(len(list(self.target_c.glob("*.mp3"))), 0)
        search.assert_not_called()
        self.assertEqual(self.cfg, self.original_cfg)
        self.save.assert_not_called()

    def test_soundcloud_explicit_extended_title_keeps_version_without_auto_extended_status(self):
        self.mock("search_extended_candidates", side_effect=AssertionError("SC extended search forbidden"))
        transfer = self.mock("download_with_fallback", side_effect=self.fake_pipeline_download)
        item = {**self.item, "title": "Song (Extended Mix)"}
        playlist = sync.destination_playlist(self.playlist, self.target_b)
        for _ in range(2):
            code, rows = sync.extended_first_playlist(playlist, tracks=[item])
            self.assertEqual(code, 0)
            self.assertIn(rows[0]["status"], ("SOURCE_DOWNLOADED", "ALREADY_IN_LIBRARY"))
            self.assertIn("Extended Mix", rows[0]["track"])
        transfer.assert_called_once()
        self.assertEqual(transfer.call_args.args[1]["title"], item["title"])

    def test_bounded_shares_then_exact_original_soundcloud_url(self):
        candidates = [sync.Candidate(200, f"peer{i}/Artist - Song.mp3", "Artist - Song.mp3",
                                     ".mp3", "offline query") for i in range(sync.MAX_SOURCE_ATTEMPTS + 1)]
        normal = self.mock("search_normal_candidates", return_value=candidates)
        self.mock("user_unavailable", return_value=False)
        self.mock("get_direct_link", side_effect=lambda item, candidate: "slsk://" + candidate.remote_path)
        youtube = self.mock("youtube_source_for", side_effect=AssertionError("SC must not search YouTube"))
        self.mock("search_extended_candidates", side_effect=AssertionError("No extended discovery"))
        destination = self.target_b / "fallback.mp3"
        calls = []

        def transfer(playlist, item, source, path, **kwargs):
            calls.append((item, source, kwargs))
            if kwargs.get("provider") != "soundcloud":
                raise RuntimeError("rejected normal share")
            return destination, "PASS_BASIC_SCREEN", ""

        self.mock("download_playlist_track", side_effect=transfer)
        progress = Mock()
        result = sync.download_with_fallback(self.playlist, self.item, destination, progress=progress)
        self.assertEqual(result[0], destination)
        self.assertEqual(len(calls), sync.MAX_SOURCE_ATTEMPTS + 1)
        self.assertTrue(all(not call[2].get("extended_candidate", True) for call in calls[:-1]))
        self.assertEqual(calls[-1][1], self.original_url)
        self.assertEqual(calls[-1][2]["provider"], "soundcloud")
        self.assertTrue(any(c.args[0] == "SOUNDCLOUD" for c in progress.call_args_list))
        normal.assert_called_once()
        self.assertEqual(normal.call_args.args, (self.item,))
        self.assertIn("diagnostics", normal.call_args.kwargs)
        youtube.assert_not_called()

    def test_soundcloud_single_url_uses_metadata_and_shared_pipeline_no_picker(self):
        self.mock("export_report")
        self.mock("print_summary")
        self.mock("search_extended_candidates", side_effect=AssertionError("No extended discovery"))
        metadata = self.stack.enter_context(patch.object(sync.soundcloud, "track_metadata", return_value=self.item))
        transfer = self.mock("download_with_fallback", side_effect=self.fake_pipeline_download)
        self.assertEqual(sync.single_run(self.original_url, output_dir=self.target_b), 0)
        metadata.assert_called_once()
        self.assertEqual(metadata.call_args.args[0], self.original_url)
        self.assertEqual(transfer.call_args.args[2].parent, self.target_b)
        self.assertEqual(self.cfg, self.original_cfg)
        self.save.assert_not_called()

    def test_unavailable_soundcloud_entry_does_not_abort_remaining_playlist_tracks(self):
        entries = [{'id': '1', 'url': 'https://soundcloud.com/artist/unavailable'},
                   {'id': self.item['id'], 'url': self.original_url}]
        self.mock('playlist_metadata', return_value=entries)
        self.mock('playlist_track', side_effect=[subprocess.CalledProcessError(1, 'yt-dlp'), self.item])
        self.mock('search_extended_candidates', side_effect=AssertionError('No extended discovery'))
        transfer = self.mock('download_with_fallback', side_effect=self.fake_pipeline_download)
        code, rows = sync.extended_first_playlist(sync.destination_playlist(self.playlist, self.target_b))
        self.assertEqual(code, 0)
        self.assertEqual(len(rows), 2)
        self.assertEqual([row['status'] for row in rows], ['UNAVAILABLE', 'SOURCE_DOWNLOADED'])
        transfer.assert_called_once()
        with sync.db() as cx:
            failure = cx.execute("SELECT media_id FROM events WHERE status='DOWNLOAD_FAILED'").fetchone()
        self.assertEqual(failure['media_id'], 'soundcloud:1')

    def cli(self, *args):
        with patch.object(sync.sys, "argv", ["soulseek_dj_sync.py", *map(str, args)]):
            with self.assertRaises(SystemExit) as caught:
                sync.main()
        return caught.exception.code

    def test_cli_output_override_keeps_source_url_name_and_config_unchanged(self):
        for flag in ("-o", "--output-dir"):
            with self.subTest(flag=flag), patch.object(sync, "smart_run", return_value=0) as smart:
                self.assertEqual(self.cli("playlist", self.playlist["url"], flag, self.target_b), 0)
                selected = smart.call_args.kwargs["playlists"][0]
                self.assertEqual(selected["url"], self.playlist["url"])
                self.assertEqual(selected["name"], self.playlist["name"])
                self.assertEqual(selected["output_dir"], str(self.target_b))
                self.assertIn("_selection_key", selected)
        self.assertEqual(self.cfg, self.original_cfg)
        self.save.assert_not_called()

    def test_cli_into_playlist_targets_folder_not_target_source_and_flags_exclusive(self):
        with patch.object(sync, "smart_run", return_value=0) as smart:
            self.assertEqual(self.cli("playlist", self.playlist["url"], "--into-playlist", "Target B"), 0)
            selected = smart.call_args.kwargs["playlists"][0]
            self.assertEqual(selected["url"], self.playlist["url"])
            self.assertEqual(selected["name"], self.playlist["name"])
            self.assertEqual(Path(selected["output_dir"]), self.library / sync.slug("Target B"))
        with patch.object(sync, "smart_run") as smart:
            self.assertEqual(self.cli("playlist", self.playlist["url"], "-o", self.target_b,
                                      "--into-playlist", "Target B"), 2)
            smart.assert_not_called()
        self.assertEqual(self.cfg, self.original_cfg)
        self.save.assert_not_called()

    def test_default_youtube_cli_retains_legacy_playlist_behavior(self):
        with patch.object(sync, "smart_run", return_value=0) as smart:
            self.assertEqual(self.cli("playlist", self.youtube["url"]), 0)
            selected = smart.call_args.kwargs["playlists"][0]
            self.assertEqual(selected, self.cfg["playlists"][1])
            self.assertNotIn("_selection_key", selected)
        self.save.assert_not_called()

    def test_coverage_reports_generic_soundcloud_media_id_not_youtube_collision(self):
        playlist = sync.destination_playlist(self.playlist, self.target_b)
        right = self.verified_file(playlist)
        self.verified_file(playlist, self.yt_item, name="youtube.mp3", provenance="youtube_opus_q0")
        entry = {"id": self.item["id"], "title": "Artist - Song", "url": self.original_url,
                 "provider": "soundcloud", "extractor_key": "Soundcloud"}
        with patch.object(sync, "playlist_metadata", return_value=[entry]), patch.object(
                sync, "playlist_track", return_value=self.item), patch.object(
                sync.shutil, "which", return_value="offline-yt-dlp"), patch.object(
                sync, "run_command", return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps({"entries": [entry]}), "")):
            report = sync.coverage_report(self.playlist["url"])
        self.assertIsNotNone(report)
        with Path(report).open(newline="", encoding="utf-8-sig") as stream:
            reader = csv.DictReader(stream)
            rows = list(reader)
        self.assertIn("media_id", reader.fieldnames)
        self.assertNotIn("youtube_id", reader.fieldnames)
        self.assertEqual(rows[0]["media_id"], "soundcloud:12345678901")
        self.assertEqual(rows[0]["local_file"], str(right))
        self.assertEqual(rows[0]["status"], "PASS_BASIC_SCREEN")


if __name__ == "__main__":
    unittest.main()
