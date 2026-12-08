"""Offline strict-quality/fallback regressions; all writable state is temporary."""

import contextlib
import io
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import soulseek_dj_sync as sync
from quality_test_support import stub_media


REAL_RUN = subprocess.run
REAL_PROBE = sync.probe


class QualityFallbackTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(patch('playlist_downloads.read_tags', return_value={'duration': 200}))
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(
            prefix="dj-quality-test-"))).resolve()
        self.output = self.root / "output"
        self.output.mkdir()
        self.playlist = {"name": "Offline", "url": "playlist:offline"}
        self.item = {"id": "abcdefghijk", "uri": "https://www.youtube.com/watch?v=abcdefghijk",
                     "artist": "Artist", "title": "Song", "seconds": 200}
        self.cfg = {"output_dir": str(self.output), "keep_lossless_sources": False,
                    "playlists": [self.playlist], "spectrum_cutoff_db": -28}
        for name, value in {"HOME": self.root / "home", "DATA": self.root / "data",
                            "DATABASE": self.root / "data" / "quality.sqlite3",
                            "CONFIG_FILE": self.root / "data" / "config.json",
                            "DEST": self.output, "REVIEW_DIR": self.root / "review",
                            "REPORT_DIR": self.root / "reports"}.items():
            self.stack.enter_context(patch.object(sync, name, value))
        self.stack.enter_context(patch.dict("os.environ", {"HOME": str(sync.HOME)}))
        self.mock("config_load", return_value=self.cfg)
        self.mock("need_tools")
        self.mock("find_sockseek", return_value="offline-sockseek")
        self.mock("pace_search")
        self.probe = self.mock("probe", side_effect=self.metadata)
        self.png = self.mock("spectrogram", return_value=str(sync.REPORT_DIR / "fake.png"))
        self.cutoff, self.hf = stub_media(self.stack)
        self.stack.enter_context(patch.object(sync.subprocess, "run", side_effect=AssertionError(
            "Real subprocess/network access forbidden in offline test")))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        sync.ensure_tables()

    def mock(self, name, **kwargs):
        return self.stack.enter_context(patch.object(sync, name, **kwargs))

    def metadata(self, path):
        codec = {".opus": "opus", ".webm": "opus", ".flac": "flac"}.get(Path(path).suffix, "mp3")
        return {"codec": codec, "kbps": 320, "sample_rate": 48000, "bit_depth": 16,
                "channels": 2, "duration": 200}

    def source(self, name="source.opus"):
        stage = self.root / "stage"
        stage.mkdir(exist_ok=True)
        source = stage / name
        source.write_bytes(b"new staged audio")
        return source

    def candidate(self, number=0):
        name = "Artist - Song.mp3"
        return sync.Candidate(200, f"peer{number}/Music/{name}", name, ".mp3", "Artist - Song")

    @staticmethod
    def encode(cmd, **kwargs):
        if cmd[0] != "ffmpeg":
            raise AssertionError("Unexpected external command: " + repr(cmd))
        Path(cmd[-1]).write_bytes(b"encoded MP3")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def fake_encoding(self):
        self.mock("measured_audio_bitrate", return_value=320)
        return self.stack.enter_context(patch.object(sync.subprocess, "run", side_effect=self.encode))

    def transfer_runner(self, suffix=".mp3", commands=None):
        def runner(cmd, **kwargs):
            if commands is not None:
                commands.append(cmd)
            stage = (Path(cmd[cmd.index("-o") + 1]).parent if cmd[0] == "yt-dlp" else
                     Path(cmd[cmd.index("--output-dir") + 1]))
            name = "youtube.opus" if cmd[0] == "yt-dlp" else "Artist - Song" + suffix
            (stage / name).write_bytes(b"downloaded staged audio")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return runner

    def assert_no_staging(self):
        self.assertEqual(list(sync.DATA.glob("playlist-track-*")), [])
        self.assertEqual(list(self.output.glob(".dj-selected-*")), [])

    def test_filtered_audio_keeps_source_for_review(self):
        self.fake_encoding()
        src = self.source()
        self.cutoff.return_value = 16000
        outcome, output = sync.handle_audio(src, allow_opus=True)
        self.assertEqual(outcome, 'success')
        self.assertTrue(output.is_file())
        self.assertTrue(src.is_file())
        with sync.db() as cx:
            self.assertEqual({r[0] for r in cx.execute("SELECT status FROM events")}, {"REVIEW_SPECTRUM"})

    def test_inconclusive_encoded_spectrum_keeps_mp3_for_review(self):
        self.fake_encoding()
        src = self.source()
        self.cutoff.side_effect = [20000, None]
        status, output = sync.handle_audio(src, allow_opus=True)
        self.assertEqual(status, 'success')
        self.assertTrue(output.is_file())
        self.assertTrue(src.exists())
        with sync.db() as cx:
            row = cx.execute('SELECT status FROM events WHERE output_file=?', (str(output),)).fetchone()
        self.assertEqual(row['status'], 'REVIEW_SPECTRUM')

    def test_opus_success_requires_final_mp3_cutoff_and_codec_check(self):
        src = self.source()
        encoder = self.fake_encoding()
        self.cutoff.side_effect = [19500, 19500]
        result, out = sync.handle_audio(src, allow_opus=True)
        self.assertEqual(result, "success")
        self.assertEqual(out.suffix, ".mp3")
        self.assertEqual(out.read_bytes(), b"encoded MP3")
        self.assertTrue(src.exists())
        self.assertEqual([Path(c.args[0]).suffix for c in self.cutoff.call_args_list], [".opus", ".mp3"])
        self.assertEqual({Path(c.args[0]).suffix for c in self.probe.call_args_list}, {".opus", ".mp3"})
        cmd = encoder.call_args.args[0]
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "libmp3lame")
        self.assertEqual(cmd[cmd.index("-b:a") + 1], "320k")

    def test_youtube_selector_prefers_opus_and_final_published_mp3_is_checked(self):
        commands = []
        self.fake_encoding()
        destination = self.output / "selected.mp3"
        result = sync.download_playlist_track(self.playlist, self.item, self.item["uri"], destination,
                                             provider="youtube", extended_candidate=False,
                                             runner=self.transfer_runner(".opus", commands))
        self.assertEqual(result[:2], (destination, "PASS_BASIC_SCREEN"))
        cmd = commands[0]
        self.assertEqual(cmd[cmd.index("-f") + 1], "bestaudio[acodec=opus]/bestaudio")
        self.assertIn('--no-playlist', cmd)
        self.assertIn("--ignore-config", cmd)
        self.assertIn("--no-playlist", cmd)
        self.assertNotIn('-x', cmd)
        self.assertNotIn('--audio-format', cmd)
        self.assertEqual(Path(cmd[cmd.index('-o') + 1]).name, '%(title)s.%(ext)s')
        self.assertEqual(cmd[-1], self.item["uri"])
        self.assertTrue(any(Path(c.args[0]).name.startswith(".dj-selected-")
                            for c in self.probe.call_args_list))
        self.assertEqual(self.cutoff.call_count, 2)
        self.assert_no_staging()

    def test_soulseek_publishes_filtered_audio_after_retrying_for_a_pass(self):
        self.cutoff.return_value = 18400
        destination = self.output / 'selected.mp3'
        candidates = [self.candidate(i) for i in range(2)]
        transfer = self.transfer_runner()

        def runner(cmd, **kwargs):
            if cmd[1] == sync.get_direct_link(self.item, candidates[1]):
                raise OSError('Second share unavailable')
            return transfer(cmd, **kwargs)

        real_download = sync.download_playlist_track
        def download(*args, **kwargs):
            return real_download(*args, runner=runner, **kwargs)

        self.mock('download_playlist_track', side_effect=download)
        self.mock('search_normal_candidates', return_value=candidates)
        youtube = self.mock('youtube_source_for')
        result, status, *_ = sync.download_with_fallback(self.playlist, self.item, destination)
        self.assertEqual((result, status), (destination, 'REVIEW_SPECTRUM'))
        self.assertTrue(destination.exists())
        self.assertEqual(sync.download_playlist_track.call_count, 2)
        youtube.assert_not_called()
        self.assert_no_staging()

    def test_high_cutoff_with_weak_high_band_publishes_with_review(self):
        self.hf.return_value = -60
        destination = self.output / 'selected.mp3'
        path, status, _ = sync.download_playlist_track(
            self.playlist, self.item, 'slsk://peer/song.mp3', destination,
            candidate=self.candidate(), extended_candidate=False, runner=self.transfer_runner())
        self.assertEqual(status, 'REVIEW_SPECTRUM')
        self.assertIn('Weak high band', sync.published_audio_quality(path)['reason'])

    def test_bounded_attempts_before_youtube_fallback(self):
        candidates = [self.candidate(i) for i in range(7)]
        self.mock("search_normal_candidates", return_value=candidates)
        video = self.mock("youtube_source_for", return_value=self.item)
        destination = self.output / "selected.mp3"
        transfer = self.mock("download_playlist_track", side_effect=[RuntimeError("low cutoff")] * sync.MAX_SOURCE_ATTEMPTS +
                             [(destination, "PASS_BASIC_SCREEN", "")])
        result = sync.download_with_fallback(self.playlist, self.item, destination)
        self.assertEqual(result[:3], (destination, "PASS_BASIC_SCREEN", ""))
        self.assertEqual(transfer.call_count, sync.MAX_SOURCE_ATTEMPTS + 1)
        attempted = transfer.call_args_list[:-1]
        self.assertEqual(len({c.args[2] for c in attempted}), sync.MAX_SOURCE_ATTEMPTS)
        for call, candidate in zip(attempted, candidates):
            self.assertEqual(call.kwargs["candidate"], candidate)
            self.assertIs(call.kwargs["extended_candidate"], False)
        self.assertEqual(transfer.call_args.kwargs["provider"], "youtube")
        video.assert_called_once_with(self.item)

    def test_successful_second_normal_share_stops_before_youtube(self):
        self.mock("search_normal_candidates", return_value=[self.candidate(i) for i in range(3)])
        video = self.mock("youtube_source_for")
        destination = self.output / "selected.mp3"
        transfer = self.mock("download_playlist_track", side_effect=[RuntimeError("bad"),
                             (destination, "PASS_BASIC_SCREEN", "")])
        sync.download_with_fallback(self.playlist, self.item, destination)
        self.assertEqual(transfer.call_count, 2)
        video.assert_not_called()

    def test_same_size_is_skipped_after_audio_rejection_across_peers(self):
        candidates = [self.candidate(index) for index in range(3)]
        for candidate, size in zip(candidates, (100, 100, 101)):
            candidate.size = size
        destination = self.output / 'selected.mp3'

        def download(*args, candidate, **kwargs):
            if candidate is candidates[0]:
                sync.require_soulseek_quality(self.item, candidate, {'status': 'FAIL', 'codes': ['truncation'],
                                                                   'reason': 'Truncated audio'})
            return destination, 'PASS_BASIC_SCREEN', ''

        transfer = self.mock('download_playlist_track', side_effect=download)
        result, _, _ = sync.download_soulseek_candidates(
            self.playlist, self.item, destination, candidates, [], extended_candidate=False,
            existing=None, progress=None, attempted=set())
        self.assertEqual(result[0], destination)
        self.assertEqual([call.kwargs['candidate'] for call in transfer.call_args_list],
                         [candidates[0], candidates[2]])
        self.assertEqual(sync.rejected_soulseek_sizes({**self.item, 'title': 'Different Song'}), {})

    def test_normal_search_deduplicates_shares_without_discarding_results(self):
        rows = [{"User": {"Username": f"peer{i}"},
                 "File": {"Filename": "Music/Artist - Song.mp3", "Length": 200,
                           "Bitrate": 320, "SampleRate": 48000}} for i in range(12)]
        rows.insert(1, rows[0])
        rows.insert(0, {"User": {"Username": "bad"},
                        "File": {"Filename": "Music/Artist - Different Tune.mp3", "Length": 200,
                                 "Bitrate": 320}})
        runner = unittest.mock.Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(rows), ""))
        candidates = sync.search_normal_candidates(self.item, runner=runner)
        self.assertEqual(len(candidates), 12)
        self.assertEqual(len({c.remote_path for c in candidates}), 12)
        self.assertTrue(all(c.filename == "Artist - Song.mp3" for c in candidates))
        cmd = runner.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--print") + 1], "json-all")
        self.assertIn("--length-tol=-1", cmd)

    def test_final_mp3_validation_failure_preserves_existing_and_creates_no_backup(self):
        destination = self.output / "existing.mp3"
        destination.write_bytes(b"keep original")
        existing = {"path": destination, "fingerprint": sync.fingerprint(destination)}

        def metadata(path):
            result = self.metadata(path)
            if Path(path).name.startswith(".dj-selected-"):
                result["kbps"] = 400
            return result

        self.probe.side_effect = metadata
        with self.assertRaisesRegex(RuntimeError, "Final MP3 failed validation"):
            sync.download_playlist_track(self.playlist, self.item, "slsk://peer/song.mp3", destination,
                                         existing=existing, candidate=self.candidate(),
                                         extended_candidate=False, runner=self.transfer_runner())
        self.assertEqual(destination.read_bytes(), b"keep original")
        self.assertFalse((sync.HOME / "Music" / "DJ Sync Backups").exists())
        self.assert_no_staging()

    def test_fatal_sockseek_search_or_transfer_aborts_without_fallback(self):
        video = self.mock("youtube_source_for")
        for during_search in (True, False):
            for code in (-6, 134, 137):
                with self.subTest(search=during_search, code=code):
                    error = sync.SockseekError("aborted", code)
                    with patch.object(sync, "search_normal_candidates", return_value=[self.candidate()],
                                      side_effect=error if during_search else None), patch.object(
                                          sync, "download_playlist_track", side_effect=error) as transfer:
                        with self.assertRaises(sync.SockseekError) as caught:
                            sync.download_with_fallback(self.playlist, self.item, self.output / "song.mp3")
                        self.assertIs(caught.exception, error)
                        self.assertEqual(transfer.call_count, 0 if during_search else 1)
        video.assert_not_called()

    def test_all_failed_sources_preserve_existing_file_and_prior_backups(self):
        destination = self.output / "existing.mp3"
        destination.write_bytes(b"original protected fixture")
        existing = {"path": destination, "fingerprint": sync.fingerprint(destination)}
        backup = sync.HOME / "Music" / "DJ Sync Backups" / "Extended Mixes" / "prior.mp3"
        backup.parent.mkdir(parents=True)
        backup.write_bytes(b"prior backup")
        self.mock("probe", side_effect=ValueError("Undecodable transfer"))
        self.mock("search_normal_candidates", return_value=[self.candidate(i) for i in range(3)])
        self.mock("youtube_source_for", return_value=self.item)
        real_download = sync.download_playlist_track
        calls = []

        def download(*args, **kwargs):
            self.assertEqual(destination.read_bytes(), b"original protected fixture")
            calls.append(kwargs.get("provider", "soulseek"))
            kwargs["runner"] = self.transfer_runner(".opus" if kwargs.get("provider") == "youtube" else ".mp3")
            return real_download(*args, **kwargs)

        self.mock("download_playlist_track", side_effect=download)
        with self.assertRaisesRegex(RuntimeError, "No acceptable source"):
            sync.download_with_fallback(self.playlist, self.item, destination, existing=existing)
        self.assertEqual(calls, ["soulseek"] * 3 + ["youtube"])
        self.assertEqual(destination.read_bytes(), b"original protected fixture")
        self.assertEqual(list(backup.parent.iterdir()), [backup])
        self.assertEqual(backup.read_bytes(), b"prior backup")
        self.assert_no_staging()

    def test_nonqualifying_soulseek_sources_trigger_capped_youtube_fallback(self):
        self.fake_encoding()
        destination = self.output / 'missing.mp3'
        original_probe = self.metadata
        self.probe.side_effect = lambda path: {**original_probe(path), 'kbps': 128} if (
            Path(path).name == 'Artist - Song.mp3') else original_probe(path)
        self.mock("search_normal_candidates", return_value=[self.candidate(1), self.candidate(2)])
        self.mock("youtube_source_for", return_value=self.item)
        real_download = sync.download_playlist_track
        calls = []

        def download(*args, **kwargs):
            calls.append(kwargs.get('provider', 'soulseek'))
            return real_download(*args, runner=self.transfer_runner(), **kwargs)

        self.mock("download_playlist_track", side_effect=download)
        path, _, _, _ = sync.download_with_fallback(self.playlist, self.item, destination)
        self.assertEqual(path, destination)
        self.assertEqual(calls, ['soulseek', 'soulseek', 'youtube'])
        self.assertEqual(sync.published_audio_quality(destination)['provider'], 'youtube_opus_q0')

    def test_youtube_original_url_needs_no_metadata_search(self):
        runner = unittest.mock.Mock(side_effect=AssertionError("Known original audio must be reused"))
        item = {**self.item, 'youtube_title': 'Artist - Song (Official Audio)'}
        self.assertEqual(sync.youtube_source_for(item, runner=runner), item)
        runner.assert_not_called()

    def test_youtube_text_search_rejects_wrong_artist_title_and_remix_before_match(self):
        item = {**self.item, "uri": "song:offline", "seconds": 0}
        wrong = [{**self.item, "artist": "Unrelated Performer"},
                 {**self.item, "title": "Completely Different Tune"},
                 {**self.item, "title": "Song (Other Remix)"}, self.item]
        track = self.mock("playlist_track", side_effect=wrong)
        runner = unittest.mock.Mock(return_value=subprocess.CompletedProcess(
            [], 0, json.dumps({"entries": [{"id": f'{i:011d}'} for i in range(4)]}), ""))
        result = sync.youtube_source_for(item, runner=runner)
        self.assertEqual(result["uri"], self.item["uri"])
        self.assertEqual(track.call_count, 4)
        cmd = runner.call_args.args[0]
        self.assertEqual(cmd[-1], "ytsearch5:Artist - Song")
        self.assertIn("--skip-download", cmd)
        self.assertIn("--ignore-config", cmd)
        self.assertEqual(runner.call_args.kwargs["timeout"], 120)

    def test_youtube_fallback_replaces_explicit_video_with_matching_released_audio(self):
        source = {**self.item, 'title': 'Video Games'}
        uploads = [
            {'id': 'abcdefghijk', 'title': 'Artist - Video Games (Official Video)', 'duration': 200},
            {'id': 'video000002', 'title': 'Artist - Video Games (Music Video Edit)', 'duration': 200},
            {'id': 'video000003', 'title': 'Artist - Video Games (Visualizer)', 'duration': 200},
            {'id': 'video000004', 'title': 'Artist - Video Games (Official Audio)', 'duration': 200},
        ]
        def runner(cmd, **kwargs):
            if cmd[-1].startswith('ytsearch'):
                result = {'entries': uploads}
            else:
                upload = next(entry for entry in uploads if cmd[-1].endswith(entry['id']))
                result = {'artist': 'Artist', 'track': 'Video Games', **upload}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(result), '')

        result = sync.youtube_source_for(source, runner=runner)
        self.assertTrue(result['uri'].endswith('video000004'))
        uploads.pop()
        self.assertTrue(sync.youtube_source_for(source, runner=runner)['uri'].endswith('video000003'))
        uploads.pop()
        with self.assertRaisesRegex(RuntimeError, 'No matching YouTube audio version'):
            sync.youtube_source_for(source, runner=runner)

    def test_youtube_metadata_verification_is_bounded_to_five(self):
        item = {**self.item, "uri": "song:offline"}
        track = self.mock("playlist_track", return_value={**self.item, "title": "Different Tune"})
        runner = unittest.mock.Mock(return_value=subprocess.CompletedProcess(
            [], 0, json.dumps({"entries": [{"id": f'{i:011d}'} for i in range(20)]}), ""))
        with self.assertRaisesRegex(RuntimeError, "No matching YouTube"):
            sync.youtube_source_for(item, runner=runner)
        self.assertEqual(track.call_count, 5)

    def test_single_url_and_text_use_shared_pipeline_without_extended_discovery(self):
        metadata = self.mock("playlist_track", return_value=self.item)
        pipeline = self.mock("extended_first_playlist", return_value=(0, []))
        self.mock("export_report")
        self.mock("print_summary")
        for source in (self.item["uri"], "Artist - Song"):
            with self.subTest(source=source):
                self.assertEqual(sync.single_run(source, output_dir=self.output), 0)
                self.assertIs(pipeline.call_args.kwargs["discover_extended"], False)
                track = pipeline.call_args.kwargs["tracks"][0]
                self.assertEqual((track["artist"], track["title"]), ("Artist", "Song"))
                if source.startswith("https:"):
                    self.assertEqual(track["uri"], source)
                else:
                    self.assertTrue(track["uri"].startswith("song:"))
        metadata.assert_called_once()

    def test_cli_and_menu_pass_original_single_url_unchanged(self):
        source = "https://www.youtube.com/watch?v=abcdefghijk&feature=shared"
        single = self.mock("single_run", return_value=0)
        with patch.object(sync.sys, "argv", ["soulseek_dj_sync.py", "song", source]):
            with self.assertRaises(SystemExit) as caught:
                sync.main()
        self.assertEqual(caught.exception.code, 0)
        single.assert_called_once_with(source)
        single.reset_mock()
        with patch("builtins.input", side_effect=["3", source, "0"]):
            sync.menu()
        single.assert_called_once_with(source)

    def test_low_cutoff_cached_selection_stays_in_library_with_review(self):
        destination = self.output / 'existing.mp3'
        destination.write_bytes(b'old low cutoff')
        self.cutoff.return_value = 16000
        sync.remember_selection(self.playlist, self.item, destination, 'normal', True)
        existing = sync.existing_playlist_track(self.playlist, self.item)
        self.assertEqual(existing['quality'], 'REVIEW_SPECTRUM')
        self.assertTrue(existing['checked_at'])
        fallback = self.mock('download_with_fallback', side_effect=AssertionError('Unexpected replacement'))
        code, rows = sync.extended_first_playlist(self.playlist, tracks=[self.item], discover_extended=False)
        self.assertEqual(code, 0)
        self.assertEqual(len(rows), 1)
        fallback.assert_not_called()
        self.assertEqual(destination.read_bytes(), b'old low cutoff')

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg/FFprobe not installed")
    def test_real_ffmpeg_fullband_noise_opus_to_mp3_checks_both_cutoffs(self):
        # The detector's synthetic spectral accuracy is tested separately; exercise real codecs here.
        src = self.source()
        generated = REAL_RUN(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                              "-f", "lavfi", "-i", "anoisesrc=color=white:sample_rate=48000:seed=7",
                              "-t", "3", "-ac", "2", "-c:a", "libopus", "-b:a", "256k", str(src)],
                             capture_output=True, text=True, timeout=30)
        if generated.returncode and "Unknown encoder" in generated.stderr:
            self.skipTest("FFmpeg lacks libopus")
        self.assertEqual(generated.returncode, 0, generated.stderr)
        with patch.object(sync.subprocess, "run", side_effect=REAL_RUN), patch.object(sync, "probe", side_effect=REAL_PROBE):
            result, out = sync.handle_audio(src, allow_opus=True)
            self.assertEqual(result, "success")
            meta = REAL_PROBE(out)
            measured = sync.measured_audio_bitrate(src)
        self.assertEqual(meta["codec"], "mp3")
        self.assertLessEqual(meta["kbps"], float(measured))
        self.assertTrue(src.exists())
        self.assertEqual([Path(c.args[0]).suffix for c in self.cutoff.call_args_list], [".opus", ".mp3"])


class RealCutoffIntegrationTests(unittest.TestCase):
    def test_existing_database_migration_preserves_history(self):
        with tempfile.TemporaryDirectory(prefix='dj-migration-') as work:
            root = Path(work)
            path = root / 'quality.sqlite3'
            cx = sqlite3.connect(path)
            try:
                cx.execute('''CREATE TABLE events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
                    source_ref TEXT, item_name TEXT, source_artist TEXT, source_title TEXT,
                    source_file TEXT, output_file TEXT, input_codec TEXT, input_bitrate INTEGER,
                    sample_rate INTEGER, input_bitdepth INTEGER, spectrum_db REAL,
                    spectrum_png TEXT, status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '')''')
                cx.execute("INSERT INTO events(created_at,source_ref,status) VALUES ('before','video','PASS_BASIC_SCREEN')")
                cx.commit()
            finally:
                cx.close()
            with patch.object(sync, 'DATA', root), patch.object(sync, 'DATABASE', path):
                with sync.db() as db:
                    row = db.execute('SELECT * FROM events').fetchone()
                    self.assertEqual(row['source_ref'], 'video')
                    self.assertIsNone(row['cutoff_hz'])
                sync.record(source_ref='after', status='PASS_BASIC_SCREEN', cutoff_hz=20000)
                with sync.db() as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM events').fetchone()[0], 2)
                    self.assertEqual(db.execute("SELECT cutoff_hz FROM events WHERE source_ref='after'").fetchone()[0], 20000)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg tools unavailable')
    def test_real_opus_cutoff_and_converted_mp3_are_screened_end_to_end(self):
        with tempfile.TemporaryDirectory(prefix='dj-real-cutoff-') as work, contextlib.ExitStack() as stack:
            root = Path(work).resolve()
            for name, value in {'DATA': root / 'data', 'DATABASE': root / 'data' / 'quality.sqlite3',
                                'REPORT_DIR': root / 'reports', 'REVIEW_DIR': root / 'review'}.items():
                stack.enter_context(patch.object(sync, name, value))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            for cutoff in (16000, 20000):
                with self.subTest(source_cutoff=cutoff):
                    source = root / f'noise-{cutoff}.opus'
                    graph = ('anoisesrc=r=48000:d=6:seed=412:amplitude=0.5[n];'
                             f'sinc=r=48000:lp={cutoff}:lptaps=2047[ir];'
                             '[n][ir]afir=gtype=none,pan=stereo|c0=c0|c1=-1*c0[a]')
                    result = REAL_RUN(['ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error', '-y',
                                       '-filter_complex_threads', '1', '-filter_complex', graph,
                                       '-map', '[a]', '-t', '6', '-c:a', 'libopus', '-b:a', '256k', str(source)],
                                      capture_output=True, text=True, timeout=30)
                    if result.returncode and 'Unknown encoder' in result.stderr:
                        self.skipTest('FFmpeg lacks libopus')
                    self.assertEqual(result.returncode, 0, result.stderr)
                    status, output = sync.handle_audio(source, cfg={'output_dir': str(root),
                        'keep_lossless_sources': False}, allow_opus=True)
                    self.assertTrue(source.exists())
                    with sync.db() as db:
                        audit = db.execute('SELECT * FROM events ORDER BY id DESC LIMIT 1').fetchone()
                    self.assertIsNone(audit['spectrum_png'])
                    self.assertEqual(list(sync.REPORT_DIR.rglob('*.png')), [])
                    if cutoff < sync.MIN_CUTOFF_HZ:
                        # Opus can smear a sharp edge enough to make it uncertain.
                        # Such audio must be review-only, never falsely certified.
                        self.assertEqual(status, 'success')
                        self.assertEqual(audit['status'], 'REVIEW_SPECTRUM')
                        self.assertTrue(output.is_file())
                    else:
                        self.assertEqual(status, 'success')
                        self.assertGreaterEqual(audit['cutoff_hz'], sync.MIN_CUTOFF_HZ)
                        self.assertEqual(sync.probe(output)['codec'], 'mp3')
                        self.assertIsNone(sync.validate_input(output, sync.probe(output)))


if __name__ == "__main__":
    unittest.main()
