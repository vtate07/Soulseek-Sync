"""Offline extended-first regressions; no real tools, network, or user state."""

import contextlib
import datetime as dt
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from urllib.parse import unquote_plus
from unittest.mock import patch

import soulseek_dj_sync as sync
from quality_test_support import stub_media


class ExtendedFirstTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(prefix="dj-extended-test-"))).resolve()
        self.output = self.root / "library"
        self.output.mkdir()
        self.playlist = {"name": "Offline", "url": "https://www.youtube.com/playlist?list=offline"}
        self.item = {"id": "abcdefghijk", "uri": "https://www.youtube.com/watch?v=abcdefghijk",
                     "artist": "Artist", "title": "Song", "seconds": 200}
        self.cfg = {"output_dir": str(self.output), "playlists": [self.playlist]}
        self.metadata = {"codec": "mp3", "kbps": 320, "sample_rate": 44100,
                         "bit_depth": 0, "channels": 2, "duration": 300}
        for name, value in {"HOME": self.root, "DATA": self.root / "data",
                            "DATABASE": self.root / "data" / "quality.sqlite3",
                            "CONFIG_FILE": self.root / "data" / "config.json",
                            "DEST": self.output, "REPORT_DIR": self.root / "reports",
                            "REVIEW_DIR": self.root / "review"}.items():
            self.stack.enter_context(patch.object(sync, name, value))
        self.stack.enter_context(patch.object(sync, "config_load", return_value=self.cfg))
        self.stack.enter_context(patch.object(sync, "need_tools"))
        self.stack.enter_context(patch.object(sync, "find_sockseek", return_value="offline-sockseek"))
        self.stack.enter_context(patch.object(sync, "pace_search"))
        self.stack.enter_context(patch.object(sync, "probe", return_value=self.metadata))
        stub_media(self.stack)
        self.stack.enter_context(patch.object(sync.subprocess, "run",
                                             side_effect=AssertionError("Real subprocess forbidden")))
        self.stdout = self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        sync.ensure_tables()

    def candidate(self, name="Artist - Song (Extended Mix).mp3", seconds=300):
        return sync.Candidate(seconds, "user/Artist/" + name, name, Path(name).suffix, "offline query")

    def local(self, name="normal.mp3", content=b"original audio"):
        path = self.output / name
        path.write_bytes(content)
        return path

    def pipeline(self, candidates=(), reason="No safe extended match", download=None, search_error=None):
        self.stack.enter_context(patch.object(sync, "playlist_metadata", return_value=[{"id": self.item["id"]}]))
        self.stack.enter_context(patch.object(sync, "playlist_track", return_value=self.item))
        self.stack.enter_context(patch.object(sync, 'search_normal_candidates', return_value=[]))
        search = self.stack.enter_context(patch.object(sync, "search_extended_candidates",
                                                       return_value=(list(candidates), reason), side_effect=search_error))
        self.stack.enter_context(patch.object(sync, "get_direct_link", side_effect=lambda item, c: "slsk://" + c.remote_path))
        calls = []

        def fake_download(playlist, item, source, destination, **kwargs):
            calls.append((source, kwargs.get("candidate")))
            if download:
                download(source, kwargs)
            destination = Path(destination)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b"selected audio")
            return destination, "PASS_BASIC_SCREEN", ""

        transfer = self.stack.enter_context(patch.object(sync, "download_playlist_track", side_effect=fake_download))
        return search, transfer, calls

    def test_metadata_only_playlist_flags_and_limit(self):
        commands = []

        def runner(cmd, **kwargs):
            commands.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"entries": [None, {"id": "abcdefghijk"}, "bad"]}), "")

        self.assertEqual(sync.playlist_metadata(self.playlist, limit=2, runner=runner), [{"id": "abcdefghijk"}])
        cmd, kwargs = commands[0]
        for flag in ("--ignore-config", "--flat-playlist", "--skip-download", "--dump-single-json", "--ignore-errors"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--playlist-end") + 1], "2")
        self.assertEqual(cmd[-1], self.playlist["url"])
        self.assertTrue(kwargs["capture_output"])
        for limit in (0, -1):
            with self.assertRaises(ValueError):
                sync.playlist_metadata(self.playlist, limit=limit, runner=runner)
        self.assertEqual(len(commands), 1)

    def test_track_metadata_infers_artist_from_title_or_topic_not_generic_uploader(self):
        cases = [({"title": "Artist - Song (Official Audio)"}, "Artist", "Song"),
                 ({"title": "Song", "uploader": "Artist - Topic"}, "Artist", "Song"),
                 ({"title": "Song", "uploader": "Random Music Channel"}, "", "Song")]
        for data, artist, title in cases:
            commands = []

            def runner(cmd, **kwargs):
                commands.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, json.dumps({**data, "duration": 200}), "")

            with self.subTest(data=data):
                item = sync.playlist_track({"id": self.item["id"]}, runner=runner)
                self.assertEqual((item["artist"], item["title"], item["seconds"]), (artist, title, 200))
                self.assertEqual(item["uri"], self.item["uri"])
                for flag in ("--ignore-config", "--no-playlist", "--skip-download", "--dump-single-json"):
                    self.assertIn(flag, commands[0])

    def test_complete_track_metadata_needs_no_runner_and_invalid_id_is_rejected(self):
        def forbidden(*args, **kwargs):
            self.fail("Metadata runner should not be called")

        entry = {"id": self.item["id"], "artist": "Artist", "track": "Song", "duration": 200}
        self.assertEqual(sync.playlist_track(entry, runner=forbidden),
                         {**self.item, 'artists': ['Artist'], 'featured_artists': []})
        with self.assertRaises(ValueError):
            sync.playlist_track({"id": "invalid"}, runner=forbidden)

    def test_search_checks_bad_first_good_later_and_ranks_credible_lossless_first(self):
        names = ["Artist - Different Tune (Extended Mix).mp3", "Artist - Song (Extended Mix).flac",
                 "Artist - Song (Extended Mix).mp3"]
        text = "\n".join(f"[300s/mp3/320k/44.1kHz] user/Artist/{name} (nec:True, prf:True)" for name in names)
        commands = []

        def runner(cmd, **kwargs):
            commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, text, "")

        candidates, _ = sync.search_extended_candidates(self.item, runner=runner)
        self.assertEqual([c.extension for c in candidates], [".flac", ".mp3"])
        self.assertTrue(all(c.confidence == "STRONG" for c in candidates))
        self.assertEqual([cmd[1] for cmd in commands], ["artist song", "artist song extended mix"])
        for flag in ("--concurrent-jobs", "--concurrent-searches", "--concurrent-extractors"):
            self.assertEqual(commands[0][commands[0].index(flag) + 1], "1")
        self.assertIn("flac", commands[0][commands[0].index("--pref-format") + 1].split(','))
        self.assertIn("--length-tol=-1", commands[0])
        self.assertNotIn("-1", commands[0])

    def test_search_continues_past_queued_lossless_to_find_available_peer(self):
        outputs = ["Artist - Song (Extended Mix).flac", "Artist - Song (Extended Mix).mp3"]
        commands = []

        def runner(cmd, **kwargs):
            commands.append(cmd)
            if len(commands) > len(outputs):
                return subprocess.CompletedProcess(cmd, 0, '[]', '')
            name = outputs[len(commands) - 1]
            rows = [{"User": {"Username": f"peer{len(commands)}", "HasFreeUploadSlot": len(commands) > 1},
                     "File": {"Filename": f"Artist/{name}", "Length": 300}}]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(rows), "")

        candidates, _ = sync.search_extended_candidates(self.item, runner=runner)
        self.assertEqual([cmd[1] for cmd in commands],
                         ["artist song", "artist song extended mix", "artist song flac", "song"])
        self.assertEqual(candidates[0].extension, ".mp3")

    def test_structured_results_expose_quality_and_pin_encoded_exact_share(self):
        share = "Music\\100% + Song (Extended Mix).mp3"
        rows = [{"User": {"Username": "DJ+user"}, "File": {"Filename": share, "Length": 300,
                  "Bitrate": 320, "SampleRate": 44100}},
                {"User": {"Username": "other"}, "File": {"Filename": "low.mp3", "Length": 300, "Bitrate": 128}},
                {"User": {"Username": "other"}, "File": {"Filename": "unknown.mp3", "Length": 300}},
                {"User": {"Username": "other"}, "File": {"Filename": "hires.flac", "Length": 300, "SampleRate": 96000}}]
        candidates = sync.parse_results(json.dumps(rows), "query")
        self.assertEqual(len(candidates), 4)
        self.assertEqual([bool(sync.advertised_quality(c)) for c in candidates], [False, False, False, True])
        link = sync.get_direct_link(self.item, candidates[0])
        self.assertEqual(link, 'slsk://DJ%2Buser/Music/100%25%20%2B%20Song%20%28Extended%20Mix%29.mp3')
        self.assertEqual(unquote_plus(link), 'slsk://DJ+user/Music/100% + Song (Extended Mix).mp3')
        candidates[0].username = 'bad/user'
        with self.assertRaises(ValueError):
            sync.get_direct_link(self.item, candidates[0])

    def test_structured_search_chooses_safe_later_mp3_candidate(self):
        rows = [{"User": {"Username": "user"}, "File": {"Filename": "Artist - Wrong Song (Extended Mix).mp3", "Length": 300, "Bitrate": 320}},
                {"User": {"Username": "user"}, "File": {"Filename": "Artist - Song (Extended Mix).mp3", "Length": 300, "Bitrate": 320}}]
        commands = []

        def runner(cmd, **kwargs):
            commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(rows), '')

        candidates, _ = sync.search_extended_candidates(self.item, runner=runner)
        self.assertEqual([c.filename for c in candidates], ['Artist - Song (Extended Mix).mp3'])
        self.assertIn('json-all', commands[0])

    def test_video_title_remix_identity_is_not_lost_to_generic_track_metadata(self):
        entry = {'id': self.item['id'], 'artist': 'Artist', 'track': 'Song',
                 'title': 'Artist - Song (Named Remix)', 'duration': 200}
        item = sync.playlist_track(entry)
        self.assertEqual(item['title'], 'Song (Named Remix)')
        self.assertTrue(sync.assess(item, self.candidate())[0])

    def test_bracketed_youtube_packaging_does_not_block_extended_matching(self):
        entry = {'id': self.item['id'], 'artist': 'Artist', 'track': 'Song [Official Audio]', 'duration': 200}
        item = sync.playlist_track(entry)
        self.assertEqual(item['title'], 'Song')
        self.assertFalse(sync.assess(item, self.candidate())[0])

    def test_unknown_artist_or_duration_cannot_trigger_extended_search(self):
        for fields in ({"artist": ""}, {"seconds": 0}):
            with self.subTest(fields=fields):
                candidates, reason = sync.search_extended_candidates({**self.item, **fields})
                self.assertEqual(candidates, [])
                self.assertIn("unknown", reason.lower())

    def test_extended_selected_before_any_normal_download(self):
        candidate = self.candidate()
        search, transfer, calls = self.pipeline([candidate])
        status, rows = sync.extended_first_playlist(self.playlist)
        self.assertEqual(status, 0)
        self.assertEqual(rows[0]["status"], "EXTENDED_DOWNLOADED")
        self.assertEqual(search.call_args.args, (self.item,))
        self.assertIn("diagnostics", search.call_args.kwargs)
        transfer.assert_called_once()
        self.assertEqual(calls, [("slsk://" + candidate.remote_path, candidate)])
        self.assertEqual(sync.existing_playlist_track(self.playlist, self.item)["selection"], "extended")

    def test_no_safe_candidate_has_explicit_normal_fallback(self):
        _, _, calls = self.pipeline()
        status, rows = sync.extended_first_playlist(self.playlist)
        self.assertEqual(status, 0)
        self.assertEqual(rows[0]["status"], "NORMAL_FALLBACK")
        self.assertIn("No safe extended match", rows[0]["details"])
        self.assertIn("NORMAL FALLBACK:", self.stdout.getvalue())
        self.assertEqual(calls, [(self.item['uri'], None)])

    def test_rejected_candidate_allows_next_candidate_without_normal_download(self):
        first, second = self.candidate(), self.candidate("Artist - Song (Full Length).mp3")

        def reject_first(source, kwargs):
            if kwargs.get("candidate") is first:
                raise RuntimeError("Actual audio rejected")

        _, _, calls = self.pipeline([first, second], download=reject_first)
        status, rows = sync.extended_first_playlist(self.playlist)
        self.assertEqual(status, 0)
        self.assertEqual([c for _, c in calls], [first, second])
        self.assertEqual(rows[0]["status"], "EXTENDED_DOWNLOADED")

    def test_all_rejected_candidates_allow_normal_fallback_and_leave_retry_uncached(self):
        def reject_extended(source, kwargs):
            if kwargs.get("candidate"):
                raise RuntimeError("Requires spectrum review")

        search, _, calls = self.pipeline([self.candidate()], download=reject_extended)
        self.assertEqual(sync.extended_first_playlist(self.playlist)[0], 0)
        self.assertIsNone(calls[-1][1])
        existing = sync.existing_playlist_track(self.playlist, self.item)
        self.assertEqual(existing["checked_at"], "")
        sync.extended_first_playlist(self.playlist)
        self.assertEqual(search.call_count, 2)
        self.assertEqual(len([c for _, c in calls if c is None]), 1)

    def test_existing_normal_upgrades_without_downloading_normal_again(self):
        original = self.local()
        sync.remember_selection(self.playlist, self.item, original, "normal", False)
        _, transfer, calls = self.pipeline([self.candidate()])
        status, rows = sync.extended_first_playlist(self.playlist)
        self.assertEqual(status, 0)
        self.assertEqual(rows[0]["local_file"], str(original))
        self.assertIsNotNone(calls[0][1])
        transfer.assert_called_once()
        self.assertEqual(transfer.call_args.kwargs["existing"]["path"], original)

    def test_repeat_indexed_extended_skips_search_and_download(self):
        path = self.local("selected.mp3")
        sync.remember_selection(self.playlist, self.item, path, "extended", True)
        search, transfer, _ = self.pipeline([self.candidate()])
        status, rows = sync.extended_first_playlist(self.playlist)
        self.assertEqual(status, 0)
        self.assertEqual(rows[0]["status"], "EXTENDED_EXISTING")
        search.assert_not_called()
        transfer.assert_not_called()

    def test_normal_cache_cooldown_force_and_expiry(self):
        path = self.local()
        sync.remember_selection(self.playlist, self.item, path, "normal", True)
        search, transfer, _ = self.pipeline()
        sync.extended_first_playlist(self.playlist)
        search.assert_not_called()
        sync.extended_first_playlist(self.playlist, force=True)
        self.assertEqual(search.call_count, 1)
        expired = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=15)).isoformat()
        with sync.db() as cx:
            cx.execute("UPDATE playlist_selections SET checked_at=?", (expired,))
        sync.extended_first_playlist(self.playlist)
        self.assertEqual(search.call_count, 2)
        transfer.assert_not_called()

    def test_transient_search_failure_is_retried_without_another_normal_download(self):
        search, _, calls = self.pipeline(search_error=RuntimeError("Temporary connection failure"))
        sync.extended_first_playlist(self.playlist)
        self.assertEqual(sync.existing_playlist_track(self.playlist, self.item)["checked_at"], "")
        search.side_effect = None
        sync.extended_first_playlist(self.playlist)
        self.assertEqual(search.call_count, 2)
        self.assertEqual(len(calls), 1)

    def test_fatal_sockseek_search_aborts_without_normal_fallback(self):
        search, transfer, _ = self.pipeline(search_error=sync.SockseekError("aborted", -6))
        self.stack.enter_context(patch.object(sync, "playlist_metadata", return_value=[{}, {}]))
        status, rows = sync.extended_first_playlist(self.playlist)
        self.assertEqual(status, -6)
        self.assertEqual(rows, [])
        search.assert_called_once()
        transfer.assert_not_called()

    def test_fatal_candidate_download_aborts_without_next_candidate_or_normal_fallback(self):
        def abort(source, kwargs):
            raise sync.SockseekError("out of memory", 137)

        _, transfer, _ = self.pipeline([self.candidate(), self.candidate()], download=abort)
        status, rows = sync.extended_first_playlist(self.playlist)
        self.assertEqual(status, 137)
        self.assertEqual(rows, [])
        transfer.assert_called_once()

    def test_unknown_artist_pipeline_safely_uses_normal_fallback(self):
        self.item["artist"] = ""
        search, _, calls = self.pipeline([self.candidate()])
        status, rows = sync.extended_first_playlist(self.playlist)
        self.assertEqual(status, 0)
        self.assertEqual(rows[0]["status"], "NORMAL_FALLBACK")
        search.assert_not_called()
        self.assertEqual(calls, [(self.item['uri'], None)])

    def test_remember_selection_upserts_and_changed_file_invalidates_extended_cache(self):
        path = self.local()
        sync.remember_selection(self.playlist, self.item, path, "normal", False)
        sync.remember_selection(self.playlist, self.item, path, "extended", True)
        self.assertEqual(sync.existing_playlist_track(self.playlist, self.item)["selection"], "extended")
        with sync.db() as cx:
            self.assertEqual(cx.execute("SELECT COUNT(*) FROM playlist_selections").fetchone()[0], 1)
        path.write_bytes(b"different audio with different size")
        existing = sync.existing_playlist_track(self.playlist, self.item)
        self.assertEqual((existing["selection"], existing["checked_at"]), ("normal", ""))
        path.unlink()
        self.assertIsNone(sync.existing_playlist_track(self.playlist, self.item))

    def test_existing_track_adopts_matching_video_history_not_similar_title(self):
        path = self.local()
        sync.record(source_ref="https://youtu.be/otherid1234", source_title="Song",
                    output_file=str(path), status="PASS_BASIC_SCREEN")
        self.assertIsNone(sync.existing_playlist_track(self.playlist, self.item))
        sync.record(source_ref="https://youtu.be/abcdefghijk", output_file=str(path), status="PASS_BASIC_SCREEN")
        existing = sync.existing_playlist_track(self.playlist, self.item)
        self.assertEqual(existing["path"], path)
        self.assertEqual(existing["selection"], "normal")

    def test_existing_track_rejects_outside_library_and_bad_audio(self):
        outside = self.root / "outside.mp3"
        outside.write_bytes(b"outside")
        sync.remember_selection(self.playlist, self.item, outside, "extended", True)
        self.assertIsNone(sync.existing_playlist_track(self.playlist, self.item))
        path = self.local()
        sync.remember_selection(self.playlist, self.item, path, "extended", True)
        with patch.object(sync, "probe", return_value={**self.metadata, "kbps": 400}):
            self.assertIsNone(sync.existing_playlist_track(self.playlist, self.item))

    def staged_runner(self, cmd, **kwargs):
        stage = Path(cmd[cmd.index("--output-dir") + 1])
        (stage / self.candidate().filename).write_bytes(b"verified extended audio")
        self.download_command = cmd
        self.stage = stage
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def verified_handle(self, source, **kwargs):
        sync.record(output_file=str(source), status="PASS_BASIC_SCREEN", reason="Offline verification")
        return "success", source

    def download(self, destination, existing=None, runner=None, progress=None):
        return sync.download_playlist_track(self.playlist, self.item, "slsk://user/assessed.mp3", destination,
                                            candidate=self.candidate(), existing=existing,
                                            runner=runner or self.staged_runner, progress=progress)

    def test_tracker_counts_completed_fallback_pending_failed_and_stopped(self):
        tracker = sync.PlaylistTracker([{'title': f'Song {i}'} for i in range(5)])
        tracker.update(0, 'SEARCHING', label='Artist - Song 0')
        tracker.update(0, 'DOWNLOADING')
        tracker.update(0, 'VALIDATING')
        self.assertNotIn('1/5 completed/kept', self.stdout.getvalue())
        tracker.update(0, 'COMPLETED')
        tracker.update(1, 'FALLBACK')
        tracker.update(2, 'FAILED')
        tracker.stop()
        self.assertEqual(tracker.states, ['COMPLETED', 'FALLBACK', 'FAILED', 'STOPPED', 'STOPPED'])
        text = self.stdout.getvalue()
        self.assertIn('2/5 completed/kept | 0 active | 0 pending | 1 failed | 2 stopped', text)
        self.assertIn('Artist - Song 0', text)
        self.assertIn('PENDING', text)

    def test_tracker_limits_large_queue_output_but_keeps_total_counts(self):
        tracker = sync.PlaylistTracker([{'title': f'Song {i}'} for i in range(100)])
        tracker.update(49, 'FAILED')
        self.assertIn('0/100 completed/kept | 0 active | 99 pending | 1 failed', self.stdout.getvalue())
        self.assertIn('Showing tracks 46-55 of 100', self.stdout.getvalue())

    def test_transfer_progress_remains_live_and_reports_validation_phases(self):
        states, calls = [], []

        def runner(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return self.staged_runner(cmd, **kwargs)

        with patch.object(sync, 'handle_audio', side_effect=self.verified_handle):
            self.download(self.output / 'selected.mp3', runner=runner,
                          progress=lambda state, detail: states.append(state))
        self.assertEqual(states, ['DOWNLOADING', 'VALIDATING', 'ANALYZING', 'SAVING'])
        cmd, kwargs = calls[0]
        self.assertIn('--length-tol=-1', cmd)
        self.assertNotIn('-1', cmd)
        self.assertNotIn('--no-progress', cmd)
        self.assertNotIn('capture_output', kwargs)
        self.assertNotIn('stdout', kwargs)

    def test_all_extended_commands_use_inline_negative_tolerance(self):
        commands = [sync.search_args(self.item, source='Artist - Song Extended')]

        def runner(cmd, **kwargs):
            commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, '', 'Offline failure')

        status, _, _ = sync.auto_upgrade({**self.item, 'path': self.local()}, self.candidate(), runner=runner)
        self.assertEqual(status, 'DOWNLOAD_FAILED')
        self.assertEqual(len(commands), 2)
        for cmd in commands:
            self.assertIn('--length-tol=-1', cmd)
            self.assertNotIn('-1', cmd)

    def test_search_cli_failure_remains_retryable_and_error_is_not_duplicated(self):
        self.pipeline(search_error=sync.SockseekError('Extended search failed: CLI input error', 1))
        _, rows = sync.extended_first_playlist(self.playlist)
        self.assertEqual(rows[0]['status'], 'NORMAL_FALLBACK')
        self.assertNotIn('Extended search failed: Extended search failed:', rows[0]['details'])
        self.assertEqual(sync.existing_playlist_track(self.playlist, self.item)['checked_at'], '')

    def test_atomic_download_success_preserves_original_backup_and_cleans_staging(self):
        destination = self.local()
        with patch.object(sync, "handle_audio", side_effect=self.verified_handle):
            path, status, _ = self.download(destination, existing={"path": destination})
        self.assertEqual(path, destination)
        self.assertEqual(status, "PASS_BASIC_SCREEN")
        self.assertEqual(destination.read_bytes(), b"verified extended audio")
        backups = list((self.root / "Music" / "DJ Sync Backups").rglob("*.mp3"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b"original audio")
        self.assertFalse(self.stage.exists())
        self.assertEqual(list(self.output.glob(".dj-selected-*")), [])
        for flag in ("--concurrent-jobs", "--concurrent-searches", "--concurrent-extractors"):
            self.assertEqual(self.download_command[self.download_command.index(flag) + 1], "1")

    def test_atomic_copy_failure_preserves_original_and_existing_backups(self):
        destination = self.local()
        backup_dir = self.root / "Music" / "DJ Sync Backups" / "Extended Mixes"
        backup_dir.mkdir(parents=True)
        prior = backup_dir / "prior.mp3"
        prior.write_bytes(b"prior backup")
        copy2 = shutil.copy2

        def fail_copy(source, target, *args, **kwargs):
            if Path(target).name.startswith(".dj-selected-"):
                Path(target).write_bytes(b"partial copy")
                raise OSError("Simulated copy failure")
            return copy2(source, target, *args, **kwargs)

        with patch.object(sync, "handle_audio", side_effect=self.verified_handle), \
                patch.object(sync.shutil, "copy2", side_effect=fail_copy), self.assertRaises(OSError):
            self.download(destination, existing={"path": destination})
        self.assertEqual(destination.read_bytes(), b"original audio")
        self.assertEqual(prior.read_bytes(), b"prior backup")
        self.assertFalse(self.stage.exists())
        self.assertEqual(list(self.output.glob(".dj-selected-*")), [])

    def test_atomic_replace_failure_keeps_original_and_new_backup(self):
        destination = self.local()
        replace = Path.replace

        def fail_replace(source, target):
            if source.name.startswith(".dj-selected-"):
                raise OSError("Simulated atomic replace failure")
            return replace(source, target)

        with patch.object(sync, "handle_audio", side_effect=self.verified_handle), \
                patch.object(Path, "replace", fail_replace), self.assertRaises(OSError):
            self.download(destination, existing={"path": destination})
        self.assertEqual(destination.read_bytes(), b"original audio")
        backups = list((self.root / "Music" / "DJ Sync Backups").rglob("*.mp3"))
        self.assertEqual([p.read_bytes() for p in backups], [b"original audio"])
        self.assertEqual(list(self.output.glob(".dj-selected-*")), [])

    def test_download_rejects_untracked_destination_without_running_tool(self):
        destination = self.local()
        with self.assertRaisesRegex(RuntimeError, "Untracked destination"):
            self.download(destination)
        self.assertEqual(destination.read_bytes(), b"original audio")

    def test_new_download_name_has_no_visible_tracking_id(self):
        self.pipeline([self.candidate()])
        code, rows = sync.extended_first_playlist(self.playlist)
        self.assertEqual(code, 0)
        path = Path(rows[0]['local_file'])
        self.assertEqual(path.name, 'Artist - Song.mp3')
        self.assertTrue(path.is_file())
        with sync.db() as cx:
            row = cx.execute('SELECT source_ref,output_file FROM playlist_selections').fetchone()
        self.assertEqual(row['source_ref'], self.item['uri'])
        self.assertEqual(row['output_file'], str(path))

    def test_name_collision_uses_a_readable_counter_without_overwriting(self):
        original = self.output / 'Artist - Song.mp3'
        original.write_bytes(b'protected existing music')
        path = sync.new_download_path(self.output, 'Artist - Song', self.item['uri'])
        self.assertEqual(path.name, 'Artist - Song (2).mp3')
        self.assertEqual(original.read_bytes(), b'protected existing music')

    def test_missing_tracked_name_stays_reserved_for_its_original_song(self):
        original = self.output / 'Artist - Song.mp3'
        original.write_bytes(b'previous download')
        other = {**self.item, 'uri': 'https://www.youtube.com/watch?v=zzzzzzzzzzz'}
        sync.remember_selection(self.playlist, other, original, 'normal', True)
        original.unlink()
        self.assertEqual(sync.new_download_path(self.output, 'Artist - Song', self.item['uri']).name,
                         'Artist - Song (2).mp3')
        self.assertEqual(sync.new_download_path(self.output, 'Artist - Song', other['uri']), original)

    def test_new_download_does_not_follow_an_untracked_dangling_symlink(self):
        link = self.output / 'Artist - Song.mp3'
        target = self.root / 'not-created.mp3'
        link.symlink_to(target)
        self.assertEqual(sync.new_download_path(self.output, 'Artist - Song', self.item['uri']).name,
                         'Artist - Song (2).mp3')
        self.assertTrue(link.is_symlink())
        self.assertFalse(target.exists())

    def test_existing_tracked_id_filename_is_retained_without_redownload_or_rename(self):
        original = self.output / f"Artist - Song [{self.item['id']}].mp3"
        original.write_bytes(b'existing accepted extended version')
        sync.remember_selection(self.playlist, self.item, original, 'extended', True)
        search, transfer, calls = self.pipeline()
        code, rows = sync.extended_first_playlist(self.playlist)
        self.assertEqual(code, 0)
        self.assertEqual(Path(rows[0]['local_file']), original)
        self.assertEqual(original.read_bytes(), b'existing accepted extended version')
        search.assert_not_called()
        transfer.assert_not_called()

    def test_download_rejects_bad_quality_duration_and_failed_audit_before_publication(self):
        destination = self.output / "new.mp3"
        for metadata, event_status in (({**self.metadata, "kbps": 4}, "PASS_BASIC_SCREEN"),
                                       ({**self.metadata, "duration": 205}, "PASS_BASIC_SCREEN"),
                                       (self.metadata, "BAD_QUALITY")):
            def handle(source, **kwargs):
                sync.record(output_file=str(source), status=event_status, reason="Offline verification")
                return "success", source

            with self.subTest(metadata=metadata, event_status=event_status), \
                    patch.object(sync, "probe", return_value=metadata), \
                    patch.object(sync, "handle_audio", side_effect=handle), self.assertRaises(RuntimeError):
                self.download(destination)
            self.assertFalse(destination.exists())
            self.assertFalse(self.stage.exists())


if __name__ == "__main__":
    unittest.main()
