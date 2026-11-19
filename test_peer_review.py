"""Offline regressions for session peer exclusion and non-destructive cutoff review."""

import contextlib
import inspect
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


class PeerReviewTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(
            prefix="dj-peer-review-"))).resolve()
        self.output = self.root / "library"
        self.output.mkdir()
        self.playlist = {"name": "Offline", "url": "playlist:offline"}
        self.item = {"id": "abcdefghijk", "uri": "https://www.youtube.com/watch?v=abcdefghijk",
                     "artist": "Artist", "title": "Song", "seconds": 200}
        self.cfg = {"output_dir": str(self.output), "keep_lossless_sources": False,
                    "playlists": [self.playlist]}
        for name, value in {"HOME": self.root / "home", "DATA": self.root / "data",
                            "DATABASE": self.root / "data" / "quality.sqlite3",
                            "CONFIG_FILE": self.root / "data" / "config.json",
                            "DEST": self.output, "REVIEW_DIR": self.root / "review",
                            "REPORT_DIR": self.root / "reports"}.items():
            self.stack.enter_context(patch.object(sync, name, value))
        sync.HOME.mkdir()
        self.stack.enter_context(patch.dict(os.environ, {
            "HOME": str(sync.HOME), "XDG_CONFIG_HOME": str(sync.HOME / "config"),
            "XDG_CACHE_HOME": str(sync.HOME / "cache"), "TMPDIR": str(self.root)}))
        self.stack.enter_context(patch.object(sync, "UNRESPONSIVE_USERS", set(), create=True))
        self.mock("config_load", return_value=self.cfg)
        self.mock("find_sockseek", return_value="offline-sockseek")
        self.mock("need_tools")
        self.mock("pace_search")
        self.probe = self.mock("probe", side_effect=self.metadata)
        self.cutoff = self.mock("estimate_cutoff", return_value=18000)
        self.mock("spectrum_estimate", return_value=-10)
        self.picture = self.mock("check_spectrogram", return_value=True)
        self.external = self.stack.enter_context(patch.object(subprocess, "run",
            side_effect=AssertionError("Real subprocess forbidden")))
        self.stack.enter_context(patch.object(socket.socket, "connect",
            side_effect=AssertionError("Network forbidden")))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        sync.ensure_tables()

    def mock(self, name, **kwargs):
        return self.stack.enter_context(patch.object(sync, name, **kwargs))

    @staticmethod
    def metadata(path):
        return {"codec": "opus" if Path(path).suffix == ".opus" else "mp3", "kbps": 320,
                "sample_rate": 48000, "bit_depth": 16, "channels": 2, "duration": 200}

    def candidate(self, user="Peer", name="Artist - Song.mp3", extended=False):
        if extended:
            name = "Artist - Song (Extended Mix).mp3"
        share = "Music\\" + name
        return sync.Candidate(300 if extended else 200, user + "/" + share, name,
                              ".mp3", "offline", username=user, share_path=share)

    @staticmethod
    def stale(user="Peer"):
        return ("Download attempt became stale after 30000ms without peer transfer activity: "
                + user + "\\Music\\Artist - Song.mp3\n")

    def run_peer(self, text=None, error=None, returncode=1, candidate=None):
        candidate = candidate or self.candidate()
        log = self.root / "transfer.log"
        log.unlink(missing_ok=True)

        def runner(cmd, **kwargs):
            if text is not None:
                log.write_text(text, encoding="utf-8")
            if error:
                raise error
            return subprocess.CompletedProcess(cmd, returncode)

        return sync.run_peer_transfer(["offline-sockseek", "slsk://Peer/song.mp3"],
                                      candidate, log, runner=runner)

    def staged_runner(self, cmd, **kwargs):
        if cmd[0] == "yt-dlp":
            stage = Path(cmd[cmd.index("-o") + 1]).parent
            (stage / "youtube.opus").write_bytes(b"retained opus")
            (stage / "youtube.mp3").write_bytes(b"quality zero mp3")
        else:
            stage = Path(cmd[cmd.index("--output-dir") + 1])
            (stage / self.candidate().filename).write_bytes(b"peer audio")
        return subprocess.CompletedProcess(cmd, 0)

    def latest(self, path):
        with sync.db() as cx:
            return cx.execute("SELECT * FROM events WHERE output_file=? ORDER BY id DESC LIMIT 1",
                              (str(path),)).fetchone()

    def test_username_is_raw_and_blocking_is_case_insensitive(self):
        candidate = self.candidate("DJ+100% Name")
        self.assertEqual(sync.candidate_username(candidate), "DJ+100% Name")
        self.assertIn("DJ%2B100%25%20Name", sync.get_direct_link(self.item, candidate))
        sync.UNRESPONSIVE_USERS.add("dj+100% name")
        self.assertTrue(sync.user_unavailable(candidate))
        candidate.username = ""
        self.assertEqual(sync.candidate_username(candidate), "DJ+100% Name")
        self.assertTrue(sync.user_unavailable(candidate))
        self.assertFalse(sync.user_unavailable(self.candidate("Different")))

    def test_transfer_flags_enable_backend_progress_and_local_transfer(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0))
        log = self.root / "diagnostics.log"
        sync.run_peer_transfer(["offline-sockseek", "slsk://Peer/song.mp3"], self.candidate(),
                               log, runner=runner)
        cmd = runner.call_args.args[0]
        for flag, value in (("--max-stale-time", "2147483647"), ("--max-retries", "1"),
                            ("--unknown-error-retries", "1"), ("--log-file", str(log))):
            self.assertEqual(cmd[cmd.index(flag) + 1], value)
        self.assertIn("--progress-json", cmd)
        self.assertEqual(cmd[cmd.index("--remote") + 1], "")
        for key in ("capture_output", "stdout", "stderr"):
            self.assertNotIn(key, runner.call_args.kwargs)
        self.assertNotIn("timeout", runner.call_args.kwargs)

    def test_exact_stale_evidence_bans_only_candidate_peer(self):
        self.run_peer(self.stale("pEeR"))
        self.assertTrue(sync.user_unavailable(self.candidate("PEER")))
        self.assertFalse(sync.user_unavailable(self.candidate("Other")))

    def test_attributed_stale_signal_accepts_numeric_duration(self):
        self.run_peer(self.stale().replace('30000ms', '3000ms'))
        self.assertTrue(sync.user_unavailable(self.candidate()))

    def test_attributed_transfer_timeout_and_offline_failures_ban(self):
        for message in ("Inactivity timeout of 30000 milliseconds was reached", "Transfer timed out",
                        "User Peer appears to be offline"):
            with self.subTest(message=message):
                sync.UNRESPONSIVE_USERS.clear()
                self.run_peer("Download attempt 1 failed for 'Peer\\Music\\Artist - Song.mp3' "
                              "to '/tmp/staged.mp3': "
                              + message + "\n")
                self.assertTrue(sync.user_unavailable(self.candidate()))

    def test_generic_local_cancel_server_and_login_errors_never_ban(self):
        attributed = "Download attempt 1 failed for 'Peer\\Music\\Artist - Song.mp3' to '/tmp/staged.mp3': "
        messages = [None, "Local file permission denied", "Download canceled",
                    "Server connection timeout", "Login timed out", "Transfer timed out",
                    "Download attempt 1 failed for 'Other\\Music\\Song.mp3' to '/tmp/a.mp3': Transfer timed out",
                    "Download attempt 1 failed for 'Peer\\Other Song.mp3' to '/tmp/a.mp3': Transfer timed out",
                    self.stale("PeerOther"), self.stale().replace("30000ms", "unknownms")]
        messages += [attributed + reason for reason in
                     ("Local file permission denied", "Download canceled", "Server connection timeout", "Login timed out")]
        for message in messages:
            with self.subTest(message=message):
                sync.UNRESPONSIVE_USERS.clear()
                self.run_peer(message)
                self.assertEqual(sync.UNRESPONSIVE_USERS, set())

    def test_outer_timeout_requires_attributed_log_and_finally_inspects_it(self):
        for text, banned in ((None, False), (self.stale("Other"), False), (self.stale(), True)):
            with self.subTest(text=text):
                sync.UNRESPONSIVE_USERS.clear()
                with self.assertRaises(subprocess.TimeoutExpired):
                    self.run_peer(text, error=subprocess.TimeoutExpired("offline", 900))
                self.assertEqual(sync.user_unavailable(self.candidate()), banned)

    def test_only_bounded_diagnostic_tail_can_establish_ban(self):
        self.run_peer(self.stale() + "x" * 70000 + "\n")
        self.assertEqual(sync.UNRESPONSIVE_USERS, set())
        self.run_peer("x" * 70000 + "\n" + self.stale())
        self.assertTrue(sync.user_unavailable(self.candidate()))

    def test_session_ban_filters_both_searches_on_later_track(self):
        self.run_peer(self.stale())
        later = {**self.item, "id": "laterid1234", "title": "Later Song"}
        for extended in (False, True):
            name = "Artist - Later Song" + (" (Extended Mix)" if extended else "") + ".mp3"
            rows = [{"User": {"Username": user}, "File": {"Filename": "Music\\" + name,
                     "Length": 300 if extended else 200, "Bitrate": 320}} for user in ("pEeR", "Healthy")]
            runner = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(rows), ""))
            with self.subTest(extended=extended):
                result = (sync.search_extended_candidates(later, runner=runner)[0] if extended else
                          sync.search_normal_candidates(later, runner=runner))
                self.assertEqual([sync.candidate_username(c) for c in result], ["Healthy"])

    def test_normal_search_keeps_all_distinct_nonblocked_candidates(self):
        sync.UNRESPONSIVE_USERS.add("blocked")
        rows = [{"User": {"Username": user}, "File": {"Filename": "Music\\Artist - Song.mp3",
                 "Length": 200, "Bitrate": 320}} for user in ["Blocked"] + [f"peer{i}" for i in range(15)]]
        rows.insert(2, rows[1])
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(rows), ""))
        candidates = sync.search_normal_candidates(self.item, runner=runner)
        self.assertEqual(len(candidates), 15)
        self.assertEqual(len({c.remote_path for c in candidates}), 15)
        self.assertTrue(all(not sync.user_unavailable(c) for c in candidates))

    def test_transfer_guard_prevents_blocked_normal_and_extended_downloads(self):
        sync.UNRESPONSIVE_USERS.add("peer")
        for extended in (False, True):
            runner = Mock(side_effect=AssertionError("Blocked peer must not run"))
            with self.subTest(extended=extended), self.assertRaises(RuntimeError):
                sync.download_playlist_track(self.playlist, self.item, "slsk://Peer/song.mp3",
                    self.output / "blocked.mp3", candidate=self.candidate(),
                    extended_candidate=extended, runner=runner)
            runner.assert_not_called()
        original = self.output / "original.mp3"
        original.write_bytes(b"original audio")
        runner = Mock(side_effect=AssertionError("Blocked auto-upgrade peer must not run"))
        result = sync.auto_upgrade({**self.item, "path": original},
                                   self.candidate(extended=True), runner=runner)
        self.assertNotEqual(result[0], "UPGRADED")
        runner.assert_not_called()

    def test_normal_attempt_budget_skips_blocked_and_failed_peer_duplicates(self):
        candidates = [self.candidate(user) for user in
                      ("Blocked", "Failed", "FAILED", "failed", "Second", "Third", "Fourth")]
        sync.UNRESPONSIVE_USERS.add("blocked")
        self.mock("search_normal_candidates", return_value=candidates)
        self.mock("youtube_source_for", return_value=self.item)
        calls = []

        def download(*args, **kwargs):
            candidate = kwargs.get("candidate")
            calls.append(sync.candidate_username(candidate) if candidate else "youtube")
            if candidate:
                sync.UNRESPONSIVE_USERS.add(sync.candidate_username(candidate).casefold())
                raise RuntimeError("confirmed unavailable peer")
            return self.output / "selected.mp3", "PASS_BASIC_SCREEN", ""

        self.mock("download_playlist_track", side_effect=download)
        sync.download_with_fallback(self.playlist, self.item, self.output / "selected.mp3")
        self.assertEqual(calls, ["Failed", "Second", "Third", "youtube"])

    def test_extended_attempt_budget_skips_banned_duplicates_and_finds_remaining_peer(self):
        candidates = [self.candidate(user, extended=True) for user in
                      ("Blocked", "Failed", "FAILED", "failed", "Healthy")]
        sync.UNRESPONSIVE_USERS.add("blocked")
        self.mock("search_extended_candidates", return_value=(candidates, ""))
        fallback = self.mock("download_with_fallback", side_effect=AssertionError("Healthy extended remains"))
        calls = []

        def download(playlist, item, source, destination, **kwargs):
            user = sync.candidate_username(kwargs["candidate"])
            calls.append(user)
            if user == "Failed":
                sync.UNRESPONSIVE_USERS.add("failed")
                raise RuntimeError("peer stale")
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b"healthy extended")
            return destination, "PASS_BASIC_SCREEN", ""

        self.mock("download_playlist_track", side_effect=download)
        code, rows = sync.extended_first_playlist(self.playlist, tracks=[self.item])
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["Failed", "Healthy"])
        self.assertEqual(rows[0]["status"], "EXTENDED_DOWNLOADED")
        fallback.assert_not_called()
        self.mock("existing_playlist_track", return_value=None)
        self.mock("search_extended_candidates", return_value=(
            [self.candidate(f"new{i}", extended=True) for i in range(6)], ""))
        transfer = self.mock("download_playlist_track", side_effect=RuntimeError("rejected"))
        destination = self.output / "fallback.mp3"
        destination.write_bytes(b"fallback audio")
        fallback.side_effect = None
        fallback.return_value = (destination, "PASS_BASIC_SCREEN", "", "fallback")
        self.assertEqual(sync.extended_first_playlist(self.playlist, tracks=[self.item])[0], 0)
        self.assertEqual(transfer.call_count, 3)
        fallback.assert_called_once()

    def test_cutoff_decision_boundaries_and_unknown_review(self):
        self.assertEqual(sync.MIN_CUTOFF_HZ, 18000)
        for cutoff, status in ((17900, "SPECTRUM_REJECTED"), (18000, "PASS_BASIC_SCREEN"),
                               (18500, "PASS_BASIC_SCREEN"), (None, "REVIEW_SPECTRUM"),
                               (float("nan"), "REVIEW_SPECTRUM"),
                               (float("inf"), "REVIEW_SPECTRUM"),
                               (-float("inf"), "REVIEW_SPECTRUM")):
            with self.subTest(cutoff=cutoff):
                decision, reason = sync.cutoff_decision(cutoff)
                self.assertEqual(decision, status)
                self.assertTrue(reason)

    def test_strict_unknown_audio_is_kept_with_review_flag(self):
        for index, cutoff in enumerate((None, float("nan"), float("inf"))):
            with self.subTest(cutoff=cutoff):
                source = self.root / f"unknown-{index}.mp3"
                source.write_bytes(b"valid unknown cutoff")
                self.cutoff.return_value = cutoff
                self.assertEqual(sync.handle_audio(source, strict_cutoff=True), ("success", source))
                self.assertTrue(source.exists())
                self.assertEqual(self.latest(source)["status"], "REVIEW_SPECTRUM")

    def test_strict_17900_rejects_but_18000_and_above_pass(self):
        for cutoff in (17900, 18000, 18500):
            with self.subTest(cutoff=cutoff):
                source = self.root / f"boundary-{cutoff}.mp3"
                source.write_bytes(b"valid codec")
                self.cutoff.return_value = cutoff
                status, out = sync.handle_audio(source, strict_cutoff=True)
                self.assertEqual(status, "failed" if cutoff < 18000 else "success")
                self.assertEqual(source.exists(), cutoff >= 18000)
                self.assertEqual(out, source if cutoff >= 18000 else None)

    def test_unknown_cutoff_does_not_excuse_operational_render_failure(self):
        self.cutoff.return_value = None
        self.picture.return_value = False
        source = self.root / "render-failed.mp3"
        source.write_bytes(b"audio")
        self.assertEqual(sync.handle_audio(source, strict_cutoff=True), ("failed", None))
        self.assertFalse(source.exists())

    def test_helper_publishes_review_flag_for_normal_and_youtube(self):
        cases = (("soulseek", False, [None]), ("soulseek", True, [None]),
                 ("youtube", False, [None, 18000]), ("youtube", False, [18000, None]))
        for index, (provider, extended, cutoffs) in enumerate(cases):
            with self.subTest(provider=provider, extended=extended, cutoffs=cutoffs):
                self.cutoff.side_effect = cutoffs
                if extended:
                    self.probe.side_effect = lambda path: {**self.metadata(path), "duration": 300}
                else:
                    self.probe.side_effect = self.metadata
                destination = self.output / f"{provider}-{index}.mp3"

                def runner(cmd, **kwargs):
                    result = self.staged_runner(cmd, **kwargs)
                    if extended:
                        stage = Path(cmd[cmd.index("--output-dir") + 1])
                        (stage / self.candidate().filename).rename(stage / self.candidate(extended=True).filename)
                    return result

                result = sync.download_playlist_track(self.playlist, self.item,
                    self.item["uri"] if provider == "youtube" else "slsk://Peer/song.mp3",
                    destination, candidate=None if provider == "youtube" else self.candidate(extended=extended),
                    provider=provider, extended_candidate=extended, runner=runner)
                self.assertEqual(result[:2], (destination, "REVIEW_SPECTRUM"))
                self.assertTrue(destination.exists())
                self.assertEqual(self.latest(destination)["status"], "REVIEW_SPECTRUM")
        self.assertEqual(sync.UNRESPONSIVE_USERS, set())
        self.external.assert_not_called()

    def test_youtube_timeout_never_bans_even_with_peer_shaped_stderr(self):
        runner = Mock(side_effect=subprocess.TimeoutExpired("yt-dlp", 900,
            stderr=self.stale().encode()))
        with self.assertRaises(subprocess.TimeoutExpired):
            sync.download_playlist_track(self.playlist, self.item, self.item["uri"],
                self.output / "youtube.mp3", provider="youtube", runner=runner)
        self.assertEqual(sync.UNRESPONSIVE_USERS, set())
        self.assertNotIn("--max-stale-time", runner.call_args.args[0])

    def test_unknown_cached_audio_is_review_not_forced_replacement(self):
        destination = self.output / "cached.mp3"
        destination.write_bytes(b"existing quality audio")
        sync.record(source_ref=self.item["uri"], output_file=str(destination),
                    status="PASS_BASIC_SCREEN", cutoff_hz=None)
        sync.remember_selection(self.playlist, self.item, destination, "normal", True)
        self.cutoff.return_value = None
        existing = sync.existing_playlist_track(self.playlist, self.item)
        self.assertFalse(existing["needs_replacement"])
        self.assertEqual(existing["quality"], "REVIEW_SPECTRUM")
        self.assertEqual(destination.read_bytes(), b"existing quality audio")

    def test_review_selection_preserves_youtube_vbr_provenance_on_repeat_sync(self):
        self.cutoff.return_value = None
        self.probe.side_effect = lambda path: {**self.metadata(path), 'kbps': 240}

        def fallback(playlist, item, destination, **kwargs):
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b'accepted VBR with uncertain spectrum')
            sync.record(source_ref=item['uri'], output_file=str(destination), status='REVIEW_SPECTRUM',
                        cutoff_hz=None, audio_source='youtube_opus_q0', reason='Inconclusive source; retained for review')
            return destination, 'REVIEW_SPECTRUM', '', 'YouTube fallback retained with review'

        transfer = self.mock('download_with_fallback', side_effect=fallback)
        for _ in range(2):
            code, rows = sync.extended_first_playlist(self.playlist, tracks=[self.item], discover_extended=False)
            self.assertEqual(code, 0)
        transfer.assert_called_once()
        path = Path(rows[0]['local_file'])
        self.assertTrue(path.is_file())
        self.assertEqual(self.latest(path)['audio_source'], 'youtube_opus_q0')
        self.assertIn('inconclusive', self.latest(path)['reason'].lower())

    def test_active_policy_messages_do_not_claim_old_19khz_threshold(self):
        functions = (sync.handle_audio, sync.download_playlist_track, sync.download_with_fallback)
        for function in functions:
            with self.subTest(function=function.__name__):
                source = inspect.getsource(function)
                self.assertNotRegex(source, r"19\s*kHz|19000\s*Hz")


if __name__ == "__main__":
    unittest.main()
