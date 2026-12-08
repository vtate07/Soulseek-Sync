"""Offline engine/GUI protocol tests, including owned Python worker cleanup."""

import contextlib
import io
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import dj_sync_runtime as runtime
import soulseek_dj_gui as gui
import soulseek_dj_sync as engine


class EngineProtocolTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(
            prefix="dj-gui-engine-"))).resolve()
        for name, value in {
            "HOME": self.root / "home", "DATA": self.root / "data",
            "CONFIG_FILE": self.root / "data" / "config.json",
            "DATABASE": self.root / "data" / "quality.sqlite3",
            "REPORT_DIR": self.root / "reports", "DEST": self.root / "library",
            "REVIEW_DIR": self.root / "review", "EVENT_FILE": None,
            "EVENT_TRACKER": None, "UNRESPONSIVE_USERS": set(),
        }.items():
            self.stack.enter_context(patch.object(engine, name, value))
        for directory in (engine.HOME, engine.DATA, engine.REPORT_DIR, engine.DEST):
            directory.mkdir()
        self.stack.enter_context(patch.dict(os.environ, {
            "HOME": str(engine.HOME), "USERPROFILE": str(engine.HOME),
            "XDG_DATA_HOME": str(engine.DATA), "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
        }))
        self.cfg = {"output_dir": str(engine.DEST), "playlists": [], "tools": {}}
        engine.CONFIG_FILE.write_text(json.dumps(self.cfg), encoding="utf-8")
        self.stack.enter_context(patch.object(socket.socket, "connect",
            side_effect=AssertionError("Network forbidden")))
        self.stack.enter_context(patch.object(socket.socket, "connect_ex",
            side_effect=AssertionError("Network forbidden")))
        self.stack.enter_context(patch.object(socket, "create_connection",
            side_effect=AssertionError("Network forbidden")))
        self.external = self.stack.enter_context(patch.object(subprocess, "run",
            side_effect=AssertionError("External command forbidden")))
        self.spawn = self.stack.enter_context(patch.object(subprocess, "Popen",
            side_effect=AssertionError("External process forbidden")))
        self.stdout, self.stderr = io.StringIO(), io.StringIO()
        self.stack.enter_context(contextlib.redirect_stdout(self.stdout))
        self.stack.enter_context(contextlib.redirect_stderr(self.stderr))
        self.events = self.root / "events.jsonl"
        self.cancel = self.root / "cancel"
        runtime.configure()
        self.addCleanup(runtime.configure)

    def capture_events(self):
        engine.EVENT_FILE = self.events

    def read_events(self):
        if not self.events.exists():
            return []
        return [json.loads(line) for line in self.events.read_text(encoding="utf-8").splitlines()]

    def main(self, args, action=None):
        with patch.object(sys, "argv", ["engine", *args]), \
                patch.object(engine, "single_run", side_effect=action, return_value=0) as single:
            with self.assertRaises(SystemExit) as result:
                engine.main()
            return result.exception.code, single

    def worker_args(self):
        return ["--events-file", str(self.events), "--cancel-file", str(self.cancel),
                "song", "Artist - Song", "--output-dir", str(engine.DEST)]

    def test_hidden_global_flags_and_legacy_parser(self):
        with patch.object(sys, "argv", ["engine", *self.worker_args()]):
            args = engine.parse_args()
        self.assertEqual((args.events_file, args.cancel_file), (str(self.events), str(self.cancel)))
        self.assertEqual(args.output_dir, str(engine.DEST))
        with patch.object(sys, "argv", ["engine", "song", "Artist - Song"]):
            args = engine.parse_args()
        self.assertIsNone(args.events_file)
        self.assertIsNone(args.cancel_file)
        self.assertIsNone(args.excluded_users_file)
        with patch.object(sys, "argv", ["engine", "--help"]), self.assertRaises(SystemExit):
            engine.parse_args()
        for flag in ("--events-file", "--cancel-file", "--excluded-users-file"):
            self.assertNotIn(flag, self.stdout.getvalue())

    def test_jsonl_is_separate_from_human_logs(self):
        self.capture_events()
        print("human message")
        engine.emit_event("track", index=0, title="caf\u00e9\nSong", state="SEARCHING", detail='a "quote"')
        engine.emit_event("progress", completed=0, total=1)
        payload = self.events.read_text(encoding="utf-8")
        self.assertEqual(len(payload.splitlines()), 2)
        self.assertEqual(self.read_events()[0]["title"], "caf\u00e9\nSong")
        self.assertNotIn("human message", payload)
        self.assertNotIn('"event"', self.stdout.getvalue())

    def test_events_disabled_and_write_failure_do_not_break_cli(self):
        engine.emit_event("track", index=0)
        self.assertFalse(self.events.exists())
        engine.EVENT_FILE = self.root / "missing" / "events"
        engine.emit_event("track", index=0)
        self.assertIn("Progress event could not be written", self.stderr.getvalue())

    def test_queue_batches_are_bounded_complete_and_model_compatible(self):
        self.capture_events()
        engine.PlaylistTracker([{"title": f"Song {i}"} for i in range(405)])
        queues = [event for event in self.read_events() if event["event"] == "queue"]
        self.assertEqual([len(event["tracks"]) for event in queues], [200, 200, 5])
        self.assertTrue(all(event["total"] == 405 for event in queues))
        tracks = [track for event in queues for track in event["tracks"]]
        self.assertEqual([track["index"] for track in tracks], list(range(405)))
        self.assertTrue(all(track["state"] == "PENDING" for track in tracks))
        model = gui.JobModel()
        for event in self.read_events():
            model.apply(event)
        self.assertEqual(len(model.tracks), 405)
        self.assertEqual(model.tracks[404]["title"], "Song 404")

    def test_empty_queue_is_explicit(self):
        self.capture_events()
        engine.PlaylistTracker([])
        self.assertEqual(self.read_events()[0], {"event": "queue", "tracks": [], "total": 0})
        self.assertEqual(self.read_events()[-1]["total"], 0)

    def test_track_progress_review_and_summary_counts(self):
        self.capture_events()
        tracker = engine.PlaylistTracker([{"title": str(i)} for i in range(7)])
        states = ("COMPLETED", "EXISTING", "FALLBACK", "REVIEW", "FAILED", "STOPPED", "DOWNLOADING")
        for i, state in enumerate(states):
            tracker.update(i, state, "offline detail", label=f"Track {i}")
        engine.print_summary([], [0], engine.REPORT_DIR / "report.csv")
        events = self.read_events()
        tracks = [event for event in events if event["event"] == "track"]
        self.assertEqual(tracks[-1], {"event": "track", "index": 6, "title": "Track 6",
                                     "state": "DOWNLOADING", "detail": "offline detail"})
        progress = [event for event in events if event["event"] == "progress"][-1]
        self.assertEqual(progress, {"event": "progress", "completed": 4, "active": 1,
                                   "pending": 0, "failed": 1, "unavailable": 0, "stopped": 1, "total": 7})
        summary = events[-1].copy()
        self.assertGreaterEqual(summary.pop("playlist_elapsed_seconds"), 0)
        self.assertEqual(summary, {"event": "summary", "accepted": 3, "review": 1, "downloads_avoided": 1,
                                   "failed": 1, "stopped": 1,
                                   "report_path": str(engine.REPORT_DIR / "report.csv")})

    def test_download_helper_emits_actual_provider_and_current_index(self):
        self.capture_events()
        tracker = engine.PlaylistTracker([{"title": "one"}, {"title": "two"}])
        tracker.update(1, "SEARCHING")
        source = "https://www.youtube.com/watch?v=abcdefghijk"
        for provider, label in (("soulseek", "Soulseek"), ("youtube", "YouTube")):
            with self.subTest(provider=provider), \
                    patch.object(engine, "find_sockseek", return_value="offline-sockseek"):
                def runner(*args, **kwargs):
                    raise RuntimeError("offline transfer boundary")
                with self.assertRaisesRegex(RuntimeError, "offline transfer boundary"):
                    engine.download_playlist_track({"name": "offline"}, {"title": "Song"}, source,
                        engine.DEST / "song.mp3", provider=provider, runner=runner,
                        progress=lambda state, detail: tracker.update(1, state, detail))
                self.assertEqual(self.read_events()[-1],
                                 {"event": "source", "source": label, "index": 1})

    def test_main_configures_tool_mapping_and_ignores_blank_paths(self):
        fake = self.root / "custom ffmpeg"
        fake.write_text("offline executable placeholder", encoding="utf-8")
        fake.chmod(0o700)
        self.cfg["tools"] = {"ffmpeg": str(fake), "ffprobe": "  ", "yt-dlp": ""}
        engine.CONFIG_FILE.write_text(json.dumps(self.cfg), encoding="utf-8")
        self.external.side_effect = None
        self.external.return_value = subprocess.CompletedProcess([], 0)
        def action(*args, **kwargs):
            runtime.run_command(["ffmpeg", "-version"], capture_output=True)
            runtime.run_command(["ffprobe", "-version"], capture_output=True)
            runtime.run_command(["yt-dlp", "--version"], capture_output=True)
            return 0
        code, _ = self.main(["song", "Song"], action)
        self.assertEqual(code, 0)
        self.assertEqual([call.args[0][0] for call in self.external.call_args_list],
                         [str(fake), "ffprobe", "yt-dlp"])
        self.assertEqual(runtime._tools, {})

    def test_main_restores_worker_globals_runtime_and_signal_handlers(self):
        signals = [getattr(signal, name) for name in ("SIGTERM", "SIGBREAK") if hasattr(signal, name)]
        before = {sig: signal.getsignal(sig) for sig in signals}
        def action(*args, **kwargs):
            self.assertEqual(runtime._cancel_file, self.cancel)
            self.assertEqual(engine.EVENT_FILE, self.events)
            engine.PlaylistTracker([{"title": "Song"}])
            for sig in signals:
                self.assertIsNot(signal.getsignal(sig), before[sig])
            return 0
        code, _ = self.main(self.worker_args(), action)
        self.assertEqual(code, 0)
        self.assertIsNone(runtime._cancel_file)
        self.assertIsNone(engine.EVENT_FILE)
        self.assertIsNone(engine.EVENT_TRACKER)
        self.assertEqual({sig: signal.getsignal(sig) for sig in signals}, before)

    def test_main_error_emits_event_and_resets_runtime(self):
        code, _ = self.main(self.worker_args(), lambda *a, **kw: (_ for _ in ()).throw(ValueError("offline error")))
        self.assertEqual(code, 1)
        self.assertEqual(self.read_events(), [{"event": "error", "message": "offline error"}])
        self.assertIsNone(runtime._cancel_file)
        self.assertIsNone(engine.EVENT_FILE)

    def test_preexisting_cancel_preserves_completed_files_and_exits_130(self):
        completed = engine.DEST / "completed.mp3"
        completed.write_bytes(b"already completed fixture")
        self.cancel.touch()
        code, single = self.main(self.worker_args())
        self.assertEqual(code, 130)
        single.assert_not_called()
        self.assertEqual(completed.read_bytes(), b"already completed fixture")
        self.assertEqual(self.read_events()[-1]["event"], "cancelled")
        self.assertIsNone(runtime._cancel_file)
        self.assertIsNone(engine.EVENT_FILE)

    def test_exclusion_preload_merges_cli_set_and_attributed_log_emits_once(self):
        engine.UNRESPONSIVE_USERS.add("existing-cli-peer")
        excluded = self.root / "excluded.json"
        excluded.write_text(json.dumps(["PriorPeer", "PRIORPEER", ""]), encoding="utf-8")
        candidate = SimpleNamespace(username="NewPeer", remote_path="NewPeer/Music/Song.mp3",
                                    share_path="Music/Song.mp3")
        log = self.root / "transfer.log"
        def runner(*args, **kwargs):
            log.write_text("Download attempt became stale after 30000ms without peer transfer activity: "
                           "NewPeer\\Music\\Song.mp3\n", encoding="utf-8")
            return subprocess.CompletedProcess([], 1)
        def action(*args, **kwargs):
            self.assertEqual(engine.UNRESPONSIVE_USERS, {"existing-cli-peer", "priorpeer"})
            engine.run_peer_transfer(["offline-sockseek"], candidate, log, runner=runner)
            with self.assertRaises(engine.SockseekError):
                engine.run_peer_transfer(["offline-sockseek"], candidate, log, runner=runner)
            return 0
        args = ["--excluded-users-file", str(excluded), *self.worker_args()]
        code, _ = self.main(args, action)
        self.assertEqual(code, 0)
        self.assertEqual(engine.UNRESPONSIVE_USERS, {"existing-cli-peer", "priorpeer", "newpeer"})
        self.assertEqual(self.read_events(), [{"event": "peer_excluded", "username": "NewPeer"}])

    def test_cli_without_worker_flags_creates_no_control_file(self):
        code, single = self.main(["song", "Artist - Song"])
        self.assertEqual(code, 0)
        single.assert_called_once_with("Artist - Song")
        self.assertFalse(self.events.exists())
        self.assertFalse(self.cancel.exists())
        self.assertIsNone(engine.EVENT_FILE)


class OwnedWorkerTests(unittest.TestCase):
    """Run only the real engine, real controller, and an owned finite Python tool."""

    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(
            prefix="dj-owned-worker-"))).resolve()
        self.controller = gui.WorkerController()
        self.addCleanup(self.cleanup_worker)
        self.pid_file = self.root / "tool.pid"
        self.completed = self.root / "completed.mp3"
        wrapper = self.root / "worker.py"
        wrapper.write_text(textwrap.dedent(f"""
            import os, pathlib, socket, sys
            sys.path.insert(0, {str(Path(engine.__file__).parent)!r})
            os.environ['HOME'] = {str(self.root / 'home')!r}
            os.environ['USERPROFILE'] = os.environ['HOME']
            os.environ['XDG_DATA_HOME'] = {str(self.root / 'data')!r}
            os.environ['XDG_CONFIG_HOME'] = {str(self.root / 'config')!r}
            def no_network(*args, **kwargs):
                raise AssertionError('Network forbidden in owned worker')
            socket.socket.connect = no_network
            socket.socket.connect_ex = no_network
            socket.create_connection = no_network
            import soulseek_dj_sync as engine
            engine.HOME = pathlib.Path({str(self.root / 'home')!r})
            engine.DATA = pathlib.Path({str(self.root / 'data')!r})
            engine.CONFIG_FILE = engine.DATA / 'config.json'
            engine.DATABASE = engine.DATA / 'quality.sqlite3'
            engine.REPORT_DIR = pathlib.Path({str(self.root / 'reports')!r})
            engine.DEST = pathlib.Path({str(self.root / 'library')!r})
            engine.REVIEW_DIR = pathlib.Path({str(self.root / 'review')!r})
            engine.config_load = lambda: {{'output_dir': str(engine.DEST), 'tools': {{}}, 'playlists': []}}
            def single_run(*args, **kwargs):
                pathlib.Path({str(self.completed)!r}).write_bytes(b'completed fixture')
                assert 'priorpeer' in engine.UNRESPONSIVE_USERS
                tracker = engine.PlaylistTracker([{{'title': 'Owned Python tool'}}])
                tracker.update(0, 'DOWNLOADING', 'finite offline Python child')
                child = "import os,pathlib,time; pathlib.Path({str(self.pid_file)!r}).write_text(str(os.getpid())); time.sleep(10)"
                engine.runtime.run_command([sys.executable, '-c', child], capture_output=True)
                return 0
            engine.single_run = single_run
            engine.main()
        """), encoding="utf-8")
        self.controller.excluded_users.add("priorpeer")
        self.controller.start(str(wrapper), "Single Song", "Artist - Song", str(self.root / "library"))
        self.process = self.controller.process
        self.events, self.logs = [], []

    def cleanup_worker(self):
        process = getattr(self, "process", self.controller.process)
        if process is not None and process.poll() is None:
            self.controller.cancel()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                runtime.stop_process_tree(process)
        if self.controller.reader:
            self.controller.reader.join(timeout=2)
        if self.pid_file.exists():
            pid = int(self.pid_file.read_text())
            try:
                if os.name == "posix":
                    os.killpg(pid, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        if self.controller.control_dir:
            self.controller.control_dir.cleanup()

    def poll_until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            events, logs, code = self.controller.poll()
            self.events.extend(events)
            self.logs.extend(logs)
            if predicate(code):
                return code
            if code is not None:
                self.fail(f"Worker exited early: {code}; {''.join(self.logs)}")
            time.sleep(0.02)
        self.fail(f"Owned worker timed out; {''.join(self.logs)}")

    def cancel_and_assert(self, terminate=False):
        self.poll_until(lambda code: self.pid_file.exists() and any(
            event.get("state") == "DOWNLOADING" for event in self.events))
        child_pid = int(self.pid_file.read_text())
        control_dir = Path(self.controller.control_dir.name)
        if os.name == "posix":
            self.assertEqual(os.getpgid(child_pid), child_pid)
            self.assertNotEqual(child_pid, self.process.pid)
        started = time.monotonic()
        if terminate:
            self.process.send_signal(signal.SIGTERM)
        else:
            self.controller.cancel()
        code = self.poll_until(lambda code: code is not None)
        self.assertEqual(code, 130, "".join(self.logs))
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("cancelled", [event["event"] for event in self.events])
        self.assertEqual(self.completed.read_bytes(), b"completed fixture")
        self.assertFalse(control_dir.exists())
        self.assertFalse(self.controller.busy)
        if os.name == "posix":
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)
            with self.assertRaises(ProcessLookupError):
                os.killpg(child_pid, 0)

    def test_real_controller_cancel_reaps_owned_tool(self):
        self.cancel_and_assert()

    @unittest.skipUnless(os.name == "posix", "POSIX SIGTERM cleanup contract")
    def test_real_sigterm_raises_interrupt_and_reaps_owned_tool(self):
        self.cancel_and_assert(terminate=True)


if __name__ == "__main__":
    unittest.main()
