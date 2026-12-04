import contextlib
import io
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import soulseek_dj_sync as sync


class LibraryDuplicateTests(unittest.TestCase):
    def test_groups_differently_named_files_and_versions_across_folders(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            first = root / 'Playlist 1' / 'Café - Night Drive.mp3'
            second = root / 'Playlist 2' / 'Archive' / '02 - Cafe - Night Drive.flac'
            remix = first.with_name('Cafe - Night Drive (Nova Remix).mp3')
            remaster = first.with_name('Cafe - Night Drive (2024 Remaster).mp3')
            radio = first.with_name('Cafe - Night Drive (Radio Edit).mp3')
            extended = second.with_name('Different filename.wav')
            other_artist = first.with_name('Other - Night Drive.mp3')
            no_artist = first.with_name('Night Drive.ogg')
            typo = second.with_name('Night Drvie.flac')
            unrelated = first.with_name('Cafe - Afternoon Walk.mp3')
            matches = (first, second, remix, remaster, radio, extended, other_artist, no_artist, typo)
            files = (*matches, unrelated)
            for path in files:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'fixture')

            def metadata(path, **kwargs):
                if path == first:
                    return {'artist': 'Café feat. Guest', 'title': 'Night Drive (Original Mix) 128 BPM'}
                if path == extended:
                    return {'artist': 'CAFE', 'title': 'Night Drive (Extended Mix)'}
                return {}

            with patch.object(sync, 'tags', side_effect=metadata), patch.object(sync, 'db') as db:
                groups, scanned, missing, unreadable = sync.library_duplicates(root)
                db.assert_not_called()
            self.assertEqual(len(groups), 1)
            self.assertCountEqual([entry[2] for entry in groups[0]], matches)
            self.assertEqual((scanned, missing, unreadable), (len(files), 0, []))
            self.assertEqual({path for path in root.rglob('*') if path.is_file()}, set(files))
            self.assertTrue(all(path.read_bytes() == b'fixture' for path in files))

    def test_numbered_filename_matches_artist_title_even_with_wrong_tags(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            numbered = root / '08 - MOLLY TALK.flac'
            artist = root / 'ISOxo - MOLLY TALK.mp3'
            undelimited = root / 'ISOxo_MOLLY_TALK.wav'
            for path in (numbered, artist, undelimited):
                path.touch()
            metadata = {numbered: {'title': 'Incorrect Tag'}}
            with patch.object(sync, 'tags', side_effect=lambda path, **_: metadata.get(path, {})):
                groups, scanned, missing, unreadable = sync.library_duplicates(root)
            self.assertEqual((scanned, missing, unreadable), (3, 0, []))
            self.assertEqual([[entry[2] for entry in group] for group in groups], [[numbered, artist, undelimited]])


class BulkFlacConversionTests(unittest.TestCase):
    def test_converts_nested_flac_and_skips_existing_mp3_while_reporting_errors(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            subfolder = root / 'Playlist'
            subfolder.mkdir()
            first = subfolder / 'Track.FLAC'
            conflict = root / 'Existing.flac'
            existing_mp3 = conflict.with_suffix('.MP3')
            bad = root / 'Broken.flac'
            for path in (first, conflict, existing_mp3, bad):
                path.write_bytes(b'original')

            def probe(path):
                if path in (first, bad):
                    return {'codec': 'flac', 'sample_rate': 96000, 'duration': 10, 'kbps': 900, 'channels': 2}
                return {'codec': 'mp3', 'kbps': 320, 'duration': 10.05, 'sample_rate': 48000, 'channels': 2}

            def encode(source, destination):
                if source == bad:
                    destination.write_bytes(b'incomplete')
                    raise RuntimeError('Encoding failed')
                self.assertEqual(source, first)
                destination.write_bytes(b'converted')

            def analyze(source):
                return dict(status='PASS', decoded_duration=10, metadata=probe(source))

            with patch.object(sync, 'need_tools'), patch.object(sync, 'probe', side_effect=probe), \
                    patch.object(sync, 'encode_mp3', side_effect=encode), patch.object(sync, 'record'), \
                    patch.object(sync, 'analyze_audio', side_effect=analyze), \
                    patch.object(sync.audio_quality, 'decode', return_value={
                        'decode_completed': True, 'decode_error': '', 'decoded_duration': 10}):
                outcomes = {path: state for path, state, _ in sync.convert_library_flac(root)}
            self.assertEqual(outcomes, {bad: 'Failed', conflict: 'Skipped', first: 'Converted'})
            self.assertEqual(first.with_suffix('.mp3').read_bytes(), b'converted')
            self.assertFalse(bad.with_suffix('.mp3').exists())
            self.assertTrue(all(path.read_bytes() == b'original' for path in (first, conflict, existing_mp3, bad)))
            self.assertEqual(list(root.rglob('.dj-convert-*')), [])

    def test_deletes_only_sources_with_new_verified_mp3(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            valid = root / 'Valid.flac'
            corrupt = root / 'Corrupt.flac'
            existing = root / 'Existing.flac'
            changed = root / 'Changed.flac'
            for path in (valid, corrupt, existing, existing.with_suffix('.mp3'), changed):
                path.write_bytes(b'original')

            def probe(path):
                if path.suffix == '.flac':
                    return {'codec': 'flac', 'sample_rate': 44100, 'duration': 10, 'kbps': 900, 'channels': 2}
                return {'codec': 'mp3', 'kbps': 320, 'duration': 10.05, 'sample_rate': 48000, 'channels': 2}

            def encode(source, destination, **_):
                destination.write_bytes(source.stem.encode())
                if source == changed:
                    source.write_bytes(b'edited audio')

            def decode(path, _):
                failed = path.read_bytes() == b'Corrupt'
                return {'decode_completed': not failed, 'decode_error': 'Corrupt' if failed else '',
                        'decoded_duration': 10}

            def analyze(source):
                return dict(status='PASS', decoded_duration=10, metadata=probe(source))

            with patch.object(sync, 'need_tools'), patch.object(sync, 'probe', side_effect=probe), \
                    patch.object(sync, 'encode_mp3', side_effect=encode), patch.object(sync, 'record'), \
                    patch.object(sync, 'analyze_audio', side_effect=analyze), \
                    patch.object(sync.audio_quality, 'decode', side_effect=decode):
                outcomes = {path: (state, detail) for path, state, detail in
                            sync.convert_library_flac(root, delete_sources=True)}
            self.assertEqual(outcomes[valid][0], 'Converted')
            self.assertFalse(valid.exists())
            self.assertEqual(valid.with_suffix('.mp3').read_bytes(), b'Valid')
            self.assertEqual(outcomes[corrupt][0], 'Failed')
            self.assertTrue(corrupt.exists())
            self.assertFalse(corrupt.with_suffix('.mp3').exists())
            self.assertEqual(outcomes[existing][0], 'Skipped')
            self.assertTrue(existing.exists())
            self.assertEqual(existing.with_suffix('.mp3').read_bytes(), b'original')
            self.assertIn('source changed', outcomes[changed][1])
            self.assertEqual(changed.read_bytes(), b'edited audio')


class MemorySafetyTests(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory(prefix="dj-sync-test-")
        self.addCleanup(self.work.cleanup)
        self.root = Path(self.work.name)

    def test_playlist_limits_all_worker_pools(self):
        with patch.object(sync, "need_tools"), patch.object(sync, "find_sockseek", return_value="sockseek"), \
                patch.object(sync, "config_load", return_value={"output_dir": str(self.root)}), \
                patch.object(sync, "run_command", return_value=subprocess.CompletedProcess([], 0)) as run, \
                contextlib.redirect_stdout(io.StringIO()):
            sync.sockseek_run("Artist - Title", single=True, defer_reports=True)
        cmd = run.call_args.args[0]
        for flag in ("--concurrent-jobs", "--concurrent-searches", "--concurrent-extractors"):
            self.assertEqual(cmd[cmd.index(flag) + 1], "1")

    def test_extended_search_uses_same_limits(self):
        with patch.object(sync, "find_sockseek", return_value="sockseek"):
            cmd = sync.search_args({}, source="Artist - Title Extended")
        self.assertEqual(cmd[-len(sync.SOCKSEEK_LIMITS):], sync.SOCKSEEK_LIMITS)

    def test_spectrum_decode_is_bounded_and_temporary_panels_are_cleaned(self):
        commands = []

        def run(cmd, **kwargs):
            commands.append(cmd)
            Path(cmd[-1]).touch()
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(sync, "REPORT_DIR", self.root), \
                patch.object(sync, "probe", return_value={"duration": 125}), \
                patch.object(sync.subprocess, "run", side_effect=run), \
                contextlib.redirect_stderr(io.StringIO()):
            result = sync.spectrogram(self.root / "song.flac", "Song")
        self.assertTrue(Path(result).is_file())
        self.assertEqual(len(commands), 4)
        self.assertEqual([float(cmd[cmd.index("-ss") + 1]) for cmd in commands[:-1]], [0, 60, 120])
        self.assertEqual([float(cmd[cmd.index("-t") + 1]) for cmd in commands[:-1]], [60, 60, 5])
        self.assertIn("tile=3x1:nb_frames=3", commands[-1])
        self.assertFalse(Path(commands[0][-1]).parent.exists())

    def test_invalid_or_excessive_duration_does_not_decode(self):
        for duration in (0, -1, 7201, float("inf"), float("nan")):
            with self.subTest(duration=duration), patch.object(sync, "probe", return_value={"duration": duration}), \
                    patch.object(sync.subprocess, "run") as run, contextlib.redirect_stderr(io.StringIO()):
                self.assertIsNone(sync.spectrogram(self.root / "song.flac", "Song"))
                run.assert_not_called()

    def test_failed_panel_returns_inconclusive_without_touching_source(self):
        source = self.root / "song.flac"
        source.write_bytes(b"unchanged source")
        with patch.object(sync, "REPORT_DIR", self.root), \
                patch.object(sync, "probe", return_value={"duration": 120}), \
                patch.object(sync.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "out of memory")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(sync.spectrogram(source, "Song"))
        self.assertEqual(source.read_bytes(), b"unchanged source")

    def test_fatal_downloader_exit_stops_network_phases_and_writes_report(self):
        playlists = [{"name": "First", "url": "first"}, {"name": "Second", "url": "second"}]
        with contextlib.ExitStack() as stack:
            for name in ("need_tools", "find_sockseek", "ensure_tables", "export_report", "print_summary"):
                stack.enter_context(patch.object(sync, name))
            stack.enter_context(patch.object(sync, "config_load", return_value={"output_dir": str(self.root), "playlists": playlists}))
            stack.enter_context(patch.object(sync, "snapshot_event_id", return_value=0))
            stack.enter_context(patch.object(sync, "events_since", return_value=[]))
            stack.enter_context(patch.object(sync, "event_report", return_value=[]))
            run = stack.enter_context(patch.object(sync, "extended_first_playlist", return_value=(-6, [])))
            audit = stack.enter_context(patch.object(sync, "audit_extended"))
            coverage = stack.enter_context(patch.object(sync, "report_coverage"))
            report = stack.enter_context(patch.object(sync, "write_csv", return_value=("report.csv", None)))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            self.assertEqual(sync.smart_run(playlists=[playlists[0]]), 1)
        run.assert_called_once()
        audit.assert_not_called()
        coverage.assert_not_called()
        self.assertEqual(report.call_args.args[0][0]["status"], "DOWNLOAD_FAILED")

    def test_hook_stdout_keeps_sockseek_index_protocol(self):
        output = io.StringIO()
        args = SimpleNamespace(action="success", path="source.flac", item="item", artist="artist",
                               title="title", uri="uri")
        with patch.object(sync, "handle_audio", return_value=("success", self.root / "track.mp3")), \
                patch.object(sync, "analyze_audio", return_value={"status": "PASS"}), \
                contextlib.redirect_stdout(output):
            sync.hook(args)
        self.assertEqual(output.getvalue(), f"success;{self.root / 'track.mp3'}\n")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools unavailable")
    def test_real_lossless_conversion_remains_valid(self):
        source = self.root / "conversion.flac"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                        "-i", "sine=frequency=1000:duration=2", "-ac", "2", str(source)],
                       check=True, capture_output=True)
        with patch.object(sync, "REPORT_DIR", self.root / "reports"), \
                patch.object(sync, "DATA", self.root / "data"), \
                patch.object(sync, "DATABASE", self.root / "data" / "quality.sqlite3"), \
                contextlib.redirect_stderr(io.StringIO()):
            result, output = sync.handle_audio(source, cfg={"output_dir": str(self.root), "keep_lossless_sources": False})
            self.assertEqual(result, "success")
            self.assertIsNone(sync.validate_input(output, sync.probe(output)))
            with sync.db() as cx:
                self.assertEqual(cx.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
        self.assertTrue(source.exists())  # Keep lossless input when the spectrum goes to review.

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools unavailable")
    def test_real_ffmpeg_creates_short_and_multi_panel_pngs(self):
        for seconds in (2, 65):
            with self.subTest(seconds=seconds):
                source = self.root / f"source-{seconds}.flac"
                subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                                "-f", "lavfi", "-i", f"sine=frequency=1000:duration={seconds}",
                                "-ac", "2", str(source)], check=True, capture_output=True)
                with patch.object(sync, "REPORT_DIR", self.root / "reports"), \
                        contextlib.redirect_stderr(io.StringIO()):
                    result = sync.spectrogram(source, source.stem)
                self.assertIsNotNone(result)
                header = Path(result).read_bytes()[:24]
                self.assertEqual(header[:8], b"\x89PNG\r\n\x1a\n")
                width, height = struct.unpack(">II", header[16:24])
                self.assertGreater(width, 400)
                self.assertGreater(height, 384)
                self.assertTrue(source.is_file())


class PlaylistWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory(prefix="dj-workflow-test-")
        self.addCleanup(self.work.cleanup)
        self.root = Path(self.work.name)
        self.playlists = [{"name": "First", "url": "https://www.youtube.com/playlist?list=first"},
                          {"name": "Second", "url": "https://www.youtube.com/playlist?list=second"}]
        self.cfg = {"output_dir": str(self.root), "playlists": self.playlists}

    def test_menu_sync_selects_only_one_playlist_and_has_sequential_options(self):
        output = io.StringIO()
        with patch.object(sync, "config_load", return_value=self.cfg), patch.object(sync, "config_save"), \
                patch("builtins.input", side_effect=["1", "2", "3", "0"]), \
                patch.object(sync, "smart_run") as run, contextlib.redirect_stdout(output):
            sync.menu()
        run.assert_called_once_with(playlists=[self.playlists[1]], limit=3)
        text = output.getvalue()
        self.assertNotIn("Sync ALL", text)
        self.assertNotIn("Toggle", text)
        self.assertNotIn("Basic sync", text)
        first_menu = text.split("0. Quit")[0]
        numbers = [int(line.split(".", 1)[0]) for line in first_menu.splitlines()
                   if line.split(".", 1)[0].isdigit()]
        self.assertEqual(numbers, list(range(1, 10)))

    def test_preview_does_not_trigger_download_or_extended_upgrade(self):
        with patch.object(sync, "config_load", return_value=self.cfg), patch.object(sync, "config_save"), \
                patch("builtins.input", side_effect=["6", "1", "", "0"]), \
                patch.object(sync, "sockseek_run") as download, patch.object(sync, "smart_run") as smart, \
                contextlib.redirect_stdout(io.StringIO()):
            sync.menu()
        download.assert_called_once_with(self.playlists[0]["url"], limit=None, name="First", dry_run=True)
        smart.assert_not_called()

    def test_cli_playlist_runs_integrated_workflow(self):
        args = ["dj-sync", "playlist", self.playlists[1]["url"], "--limit", "3"]
        with patch.object(sync.sys, "argv", args), patch.object(sync, "config_load", return_value=self.cfg), \
                patch.object(sync, "smart_run", return_value=0) as run, self.assertRaises(SystemExit) as exited:
            sync.main()
        self.assertEqual(exited.exception.code, 0)
        run.assert_called_once_with(playlists=[self.playlists[1]], limit=3)

    def test_default_smart_selects_one_and_uses_extended_first_instead_of_bulk_download(self):
        with contextlib.ExitStack() as stack:
            for name in ("need_tools", "find_sockseek", "ensure_tables", "export_report", "print_summary"):
                stack.enter_context(patch.object(sync, name))
            stack.enter_context(patch.object(sync, "config_load", return_value=self.cfg))
            stack.enter_context(patch("builtins.input", return_value="2"))
            stack.enter_context(patch.object(sync, "snapshot_event_id", return_value=0))
            stack.enter_context(patch.object(sync, "events_since", return_value=[]))
            stack.enter_context(patch.object(sync, "event_report", return_value=[]))
            download = stack.enter_context(patch.object(sync, "sockseek_run"))
            first = stack.enter_context(patch.object(sync, "extended_first_playlist", return_value=(0, [])))
            audit = stack.enter_context(patch.object(sync, "audit_extended"))
            stack.enter_context(patch.object(sync, "write_csv", return_value=("report.csv", None)))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            self.assertEqual(sync.smart_run(limit=3, include_coverage=False), 0)
        first.assert_called_once_with(self.playlists[1], limit=3, auto=True, max_checks=0, force=False)
        download.assert_not_called()
        audit.assert_not_called()

    def test_sync_all_is_disabled(self):
        with patch.object(sync, "config_load", return_value=self.cfg), \
                patch.object(sync, "find_sockseek") as executable, self.assertRaisesRegex(ValueError, "one playlist"):
            sync.smart_run(playlists=self.playlists)
        executable.assert_not_called()

    def test_empty_or_invalid_selection_does_not_sync(self):
        for playlists, response in (([], "1"), (self.playlists, "0"), (self.playlists, "3")):
            with self.subTest(response=response, playlists=playlists), patch("builtins.input", return_value=response), \
                    contextlib.redirect_stdout(io.StringIO()):
                if not playlists:
                    self.assertIsNone(sync.select_playlist(playlists))
                else:
                    with self.assertRaises(ValueError):
                        sync.select_playlist(playlists)

    def test_legacy_download_and_shared_search_use_separate_format_filters(self):
        with patch.object(sync, "need_tools"), patch.object(sync, "find_sockseek", return_value="sockseek"), \
                patch.object(sync, "config_load", return_value=self.cfg), \
                patch.object(sync, "run_command", return_value=subprocess.CompletedProcess([], 0)) as run, \
                contextlib.redirect_stdout(io.StringIO()):
            sync.sockseek_run("Artist - Title", single=True, defer_reports=True)
            search = sync.search_args({}, source="Artist - Title Extended")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--pref-format") + 1], "flac,mp3,m4a")
        self.assertEqual(search[search.index("--pref-format") + 1], sync.SOULSEEK_FORMATS)
        self.assertEqual(cmd[cmd.index("--format") + 1], sync.SOULSEEK_FORMATS)
        self.assertEqual(cmd[cmd.index("--min-bitrate") + 1], "0")
        self.assertEqual(search[search.index("--format") + 1], sync.SOULSEEK_FORMATS)
        self.assertEqual(search[search.index("--min-bitrate") + 1], "0")

    def test_preview_and_transient_failures_do_not_block_real_upgrade(self):
        path = self.root / "song.mp3"
        path.touch()
        item = {"path": path, "artist": "Artist", "title": "Song", "seconds": 450}
        with patch.object(sync, "DATA", self.root / "data"), \
                patch.object(sync, "DATABASE", self.root / "data" / "quality.sqlite3"):
            sync.ensure_tables()
            self.assertTrue(sync.should_search(item))  # Long originals must still be considered.
            for status in ("EXTENDED_FOR_REVIEW", "EXTENDED_CHECK_FAILED", "DOWNLOAD_FAILED", "FAILED", "SKIPPED"):
                sync.update_check(item, "First", status)
                self.assertTrue(sync.should_search(item), status)
            sync.update_check(item, "First", "UPGRADED")
            self.assertFalse(sync.should_search(item))
            self.assertTrue(sync.should_search(item, force=True))
            sync.update_check(item, "First", "NO_SAFE_EXTENDED_MATCH")
            self.assertFalse(sync.should_search(item))

    def test_playlist_audit_downloads_strong_match_and_records_upgrade(self):
        path = self.root / "song.mp3"
        path.touch()
        item = {"path": path, "artist": "Artist", "title": "Song", "seconds": 200}
        candidate = sync.Candidate(300, "user/Artist - Song (Extended Mix).mp3",
                                   "Artist - Song (Extended Mix).mp3", ".mp3", "query")
        with patch.object(sync, "DATA", self.root / "data"), \
                patch.object(sync, "DATABASE", self.root / "data" / "quality.sqlite3"), \
                patch.object(sync, "search_extended", return_value=(candidate, "")) as search, \
                patch.object(sync, "auto_upgrade", return_value=("UPGRADED", "verified", "backup.mp3")) as upgrade, \
                contextlib.redirect_stdout(io.StringIO()):
            sync.ensure_tables()
            rows = sync.audit_extended(self.playlists[0], [item])
            with sync.db() as cx:
                cached = cx.execute("SELECT status FROM extended_smart_checks").fetchone()[0]
        search.assert_called_once_with(item)
        upgrade.assert_called_once_with(item, candidate)
        self.assertEqual(cached, "UPGRADED")
        self.assertEqual(rows[0]["status"], "UPGRADED")

    def test_generic_original_mix_matches_but_wrong_remix_does_not(self):
        item = {"artist": "Artist", "title": "Song (Original Mix)", "seconds": 200}
        candidate = sync.Candidate(300, "Artist/Artist - Song (Extended Mix).mp3",
                                   "Artist - Song (Extended Mix).mp3", ".mp3", "query")
        issue, score = sync.assess(item, candidate)
        self.assertEqual(issue, "")
        self.assertGreaterEqual(score, 0.83)
        candidate.filename = "Artist - Song (Other Remix Extended Mix).mp3"
        self.assertTrue(sync.assess(item, candidate)[0])

    def test_search_process_failure_is_not_reported_as_no_matches(self):
        item = {"artist": "Artist", "title": "Song (Original Mix)", "seconds": 200}
        commands = []

        def runner(cmd, **kwargs):
            commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, "", "connection failed")

        with patch.object(sync, "find_sockseek", return_value="sockseek"), patch.object(sync, "pace_search"), \
                self.assertRaisesRegex(RuntimeError, "connection failed"):
            sync.search_extended(item, runner=runner)
        self.assertEqual([cmd[1] for cmd in commands],
                         ["artist song", "artist song extended mix", "artist song flac", "song"])

    def test_result_parsing_and_direct_link_pin_same_user_and_share_without_research(self):
        output = "[300s/mp3/320k/44.1kHz] (1.5MB/s) djuser\\Artist\\Song (Extended Mix).mp3 (nec:True, prf:True)"
        candidate = sync.parse_results(output, "query")[0]
        self.assertEqual(candidate.remote_path, "djuser\\Artist\\Song (Extended Mix).mp3")
        self.assertEqual(candidate.filename, "Song (Extended Mix).mp3")
        with patch.object(sync.subprocess, 'run') as runner:
            self.assertEqual(sync.get_direct_link({}, candidate),
                             'slsk://djuser/Artist/Song%20%28Extended%20Mix%29.mp3')
        runner.assert_not_called()
        candidate.filename = 'different.mp3'
        with self.assertRaisesRegex(ValueError, 'filename'):
            sync.get_direct_link({}, candidate)

    def test_extended_mp3_download_saves_candidate_separately(self):
        original = self.root / "Artist - Song.mp3"
        original.write_bytes(b"original audio")
        item = {"path": original, "artist": "Artist", "title": "Song", "seconds": 200}
        candidate = sync.Candidate(300, "Artist/Artist - Song (Extended Mix).mp3",
                                   "Artist - Song (Extended Mix).mp3", ".mp3", "query")
        metadata = {"codec": "mp3", "kbps": 320, "sample_rate": 44100, "bit_depth": 0,
                    "channels": 2, "duration": 300}
        commands = []

        def runner(cmd, **kwargs):
            commands.append(cmd)
            stage = Path(cmd[cmd.index("--output-dir") + 1])
            (stage / candidate.filename).write_bytes(b"extended audio")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def handle(source, **kwargs):
            sync.record(output_file=str(source), status="PASS_BASIC_SCREEN", reason="mock audio verified")
            return "success", source

        with patch.object(sync, "HOME", self.root), patch.object(sync, "DATA", self.root / "data"), \
                patch.object(sync, "DATABASE", self.root / "data" / "quality.sqlite3"), \
                patch.object(sync, "config_load", return_value=self.cfg), \
                patch.object(sync, "get_direct_link", return_value="slsk://user/Artist - Song (Extended Mix).mp3"), \
                patch.object(sync, "find_sockseek", return_value="sockseek"), \
                patch.object(sync, "probe", return_value=metadata), \
                patch.object(sync, "handle_audio", side_effect=handle), \
                patch.object(sync.audio_quality, "measure", return_value={"decoded_duration": 300, "cutoff_hz": 20000}):
            status, notes, backup = sync.auto_upgrade(item, candidate, runner=runner)
        self.assertEqual(status, "REVIEW", notes)
        self.assertEqual(original.read_bytes(), b"original audio")
        alternate, = (set(self.root.glob('*.mp3')) - {original})
        self.assertEqual(alternate.read_bytes(), b"extended audio")
        self.assertEqual(backup, '')
        cmd = commands[0]
        self.assertEqual(cmd[cmd.index("--pref-format") + 1], "mp3")
        self.assertFalse(Path(cmd[cmd.index("--output-dir") + 1]).exists())

    def test_link_failure_leaves_original_intact_and_returns_failure(self):
        original = self.root / "song.mp3"
        original.write_bytes(b"original audio")
        with patch.object(sync, "get_direct_link", side_effect=RuntimeError("search changed")):
            status, notes, backup = sync.auto_upgrade({"path": original}, None)
        self.assertEqual(status, "FAILED")
        self.assertIn("search changed", notes)
        self.assertEqual(original.read_bytes(), b"original audio")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools unavailable")
    def test_native_320_mp3_is_preserved_without_reencoding(self):
        source = self.root / "native.mp3"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                        "-i", "sine=frequency=1000:duration=2", "-c:a", "libmp3lame", "-b:a", "320k", str(source)],
                       check=True, capture_output=True)
        before = source.read_bytes()
        with patch.object(sync, "DATA", self.root / "data"), \
                patch.object(sync, "DATABASE", self.root / "data" / "quality.sqlite3"), \
                patch.object(sync, "spectrogram", return_value="spectrum.png"), \
                contextlib.redirect_stderr(io.StringIO()):
            result, output = sync.handle_audio(source, cfg={"output_dir": str(self.root)})
        self.assertEqual(result, "success")
        self.assertEqual(output, source.resolve())
        self.assertEqual(source.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
