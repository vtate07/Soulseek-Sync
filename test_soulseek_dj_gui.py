"""Offline frontend tests: no Tk root, downloads, credentials, or user config."""
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import soulseek_dj_gui as gui


class ConfigAndCommandTests(unittest.TestCase):
    def test_playlist_add_preserves_unknown_keys(self):
        cfg = {"future": {"flag": [1, 2]}, "tools": {"extra": "keep"}, "playlists": []}
        gui.add_playlist(cfg, " Set ", " https://youtube.com/playlist?list=123 ", lambda _: True)
        self.assertEqual(cfg["future"], {"flag": [1, 2]})
        self.assertEqual(cfg["tools"], {"extra": "keep"})
        self.assertEqual(cfg["playlists"][0]["name"], "Set")
        self.assertEqual(cfg["playlists"][0]["url"], "https://youtube.com/playlist?list=123")

    def test_names_casefold_and_invalid_url(self):
        cfg = {"playlists": [{"name": "Stra\u00dfe", "url": "original", "unknown": True}]}
        before = copy.deepcopy(cfg)
        for name, valid in (("STRASSE", True), ("new", False), (" ", True)):
            with self.subTest(name=name), self.assertRaises(ValueError):
                gui.add_playlist(cfg, name, "url", lambda _: valid)
        self.assertEqual(cfg, before)

    def test_playlist_command(self):
        command = gui.build_command("/engine path.py", "Saved Playlist", "url", "/library", "events", "cancel", "3")
        self.assertEqual(command, [sys.executable, "-u", "/engine path.py", "--events-file", "events",
                                    "--cancel-file", "cancel", "playlist", "url", "--limit", "3"])

    def test_last_n_playlist_command(self):
        command = gui.build_command("engine", "Saved Playlist", "url", "/library",
                                    "events", "cancel", "3", limit_from_end=True)
        self.assertEqual(command[-3:], ["--limit", "3", "--last"])

    def test_explicit_playlist_destination_is_forwarded_without_nesting(self):
        command = gui.build_command('engine', 'Saved Playlist', 'https://soundcloud.com/a/sets/b',
                                    '/library', 'e', 'c', '2', playlist_output_dir='/exact target')
        self.assertEqual(command[-6:], ['playlist', 'https://soundcloud.com/a/sets/b',
                                       '--output-dir', '/exact target', '--limit', '2'])
        self.assertNotIn('--into-playlist', command)

    def test_playlist_validation_accepts_both_providers_and_rejects_tracks(self):
        urls = ('https://youtube.com/playlist?list=123', 'https://soundcloud.com/a/sets/b')
        validator = Mock(side_effect=lambda url: url in urls)
        cfg = {'playlists': [], 'credentials': {'keep': True}}
        for index, url in enumerate(urls):
            gui.add_playlist(cfg, str(index), url, validator)
            validator.assert_called_with(url)
        for url in ('https://soundcloud.com/a/track', 'https://example.com/sets/b'):
            with self.assertRaisesRegex(ValueError, 'YouTube.*SoundCloud'):
                gui.add_playlist(cfg, 'invalid', url, validator)
        self.assertEqual(cfg['credentials'], {'keep': True})

    def test_single_command_exact_folder_ignores_playlist_limit(self):
        command = gui.build_command("engine", "Single Song", "Artist - Song", "/exact folder", "e", "c", "bad")
        self.assertEqual(command[-4:], ["song", "Artist - Song", "--output-dir", "/exact folder"])
        self.assertNotIn("--limit", command)

    def test_input_validation(self):
        for limit in ("0", "-1", "1.5", "abc"):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                gui.build_command("e", "Saved Playlist", "url", "/folder", "e", "c", limit)
        for mode, source, folder in (("bad", "song", "/folder"), ("Single Song", " ", "/folder"),
                                     ("Single Song", "song", " ")):
            with self.assertRaises(ValueError):
                gui.build_command("e", mode, source, folder, "e", "c")

    def test_import_does_not_import_tk_or_engine(self):
        result = subprocess.run([sys.executable, "-B", "-c",
                                 "import sys, soulseek_dj_gui; "
                                 "assert 'tkinter' not in sys.modules; "
                                 "assert 'soulseek_dj_sync' not in sys.modules"],
                                cwd=Path(gui.__file__).parent, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class ModelTests(unittest.TestCase):
    def test_queue_track_source_and_counters(self):
        model = gui.JobModel()
        model.apply({"event": "queue", "tracks": [{"index": i, "title": str(i)} for i in range(6)], "total": 6})
        for index, state in enumerate(("COMPLETED", "EXISTING", "REVIEW", "FAILED", "SEARCHING")):
            model.apply({"event": "track", "index": index, "title": str(index), "state": state, "detail": "detail"})
        model.apply({"event": "source", "index": 4, "source": "Soulseek"})
        self.assertEqual(model.counters(), {"completed": 2, "review": 1, "failed": 1, "active": 1, "pending": 1,
                                            "unavailable": 0, "already present": 1, "fallback sources": 0})
        self.assertEqual(model.tracks[4]["state"], "SEARCHING")
        self.assertEqual(model.tracks[4]["source"], "Soulseek")

    def test_progress_and_summary_are_authoritative(self):
        model = gui.JobModel()
        model.apply({"event": "progress", "completed": 4, "active": 1, "pending": 5, "failed": 2, "stopped": 3})
        self.assertEqual(model.counters()["completed"], 4)
        model.apply({"event": "summary", "accepted": 8, "review": 2, "failed": 3, "report_path": "report.csv"})
        self.assertEqual(model.counters()["completed"], 8)
        self.assertEqual(model.counters()["review"], 2)
        self.assertEqual(model.counters()["failed"], 3)

    def test_source_before_queue_preserved(self):
        model = gui.JobModel()
        model.apply({"event": "source", "index": 0, "source": "YouTube"})
        model.apply({"event": "queue", "tracks": [{"index": 0, "title": "song"}]})
        self.assertEqual(model.tracks[0]["source"], "YouTube")

    def test_soundcloud_state_and_generic_source_event(self):
        model = gui.JobModel()
        model.apply({'event': 'track', 'index': 0, 'state': 'SOUNDCLOUD'})
        model.apply({'event': 'source', 'index': 0, 'source': 'SoundCloud'})
        self.assertEqual(model.tracks[0]['source'], 'SoundCloud')
        self.assertEqual(gui.STATE_LABELS[model.tracks[0]['state']], 'SoundCloud fallback')

    def test_fallback_and_review_are_not_active_or_double_counted(self):
        model = gui.JobModel()
        for i, state in enumerate(('COMPLETED', 'FALLBACK', 'REVIEW')):
            model.apply({'event': 'track', 'index': i, 'state': state})
        model.apply({'event': 'progress', 'completed': 3, 'active': 0, 'pending': 0, 'failed': 0})
        self.assertEqual(model.counters()['completed'], 2)
        self.assertEqual(model.counters()['review'], 1)
        self.assertEqual(model.counters()['active'], 0)

    def test_cancelled_event_marks_only_unfinished_tracks_stopped(self):
        model = gui.JobModel()
        for i, state in enumerate(('COMPLETED', 'FALLBACK', 'DOWNLOADING', 'PENDING')):
            model.apply({'event': 'track', 'index': i, 'state': state})
        model.apply({'event': 'cancelled'})
        self.assertEqual([row['state'] for row in model.tracks.values()],
                         ['COMPLETED', 'FALLBACK', 'STOPPED', 'STOPPED'])
        self.assertEqual(model.counters()['active'], 0)


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.controller = gui.WorkerController()
        self.process = Mock(stdout=io.BytesIO(b"human log\n"))
        self.process.poll.return_value = None
        self.popen = patch.object(gui.subprocess, "Popen", return_value=self.process)
        self.factory = self.popen.start()
        self.addCleanup(self.popen.stop)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        if self.controller.reader:
            self.controller.reader.join(timeout=1)
        if self.controller.control_dir:
            self.controller.control_dir.cleanup()

    def start(self):
        self.controller.start("engine", "Single Song", "source", "/folder")
        self.controller.reader.join(timeout=1)
        self.assertFalse(self.controller.reader.is_alive())

    def test_process_flags_and_merged_logs(self):
        self.start()
        kwargs = self.factory.call_args.kwargs
        self.assertIs(kwargs["stderr"], subprocess.STDOUT)
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        if os.name == "nt":
            self.assertIn("creationflags", kwargs)
        else:
            self.assertTrue(kwargs["start_new_session"])
        events, logs, code = self.controller.poll()
        self.assertEqual(events, [])
        self.assertEqual(logs, ["human log\n"])
        self.assertIsNone(code)

    def test_playlist_exact_output_is_forwarded_by_controller(self):
        self.controller.start('engine', 'Saved Playlist', 'playlist-url', '/library',
                              playlist_output_dir='/exact target')
        self.controller.reader.join(timeout=1)
        command = self.factory.call_args.args[0]
        self.assertEqual(command[command.index('--output-dir') + 1], '/exact target')
        self.assertEqual(command[command.index('playlist') + 1], 'playlist-url')

    def test_windows_uses_new_hidden_process_group(self):
        with patch.object(gui, "os", SimpleNamespace(name="nt", environ=os.environ)), \
                patch.object(gui.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True), \
                patch.object(gui.subprocess, "CREATE_NO_WINDOW", 1024, create=True):
            self.start()
        self.assertEqual(self.factory.call_args.kwargs["creationflags"], 1536)
        self.assertNotIn("start_new_session", self.factory.call_args.kwargs)
        self.assertEqual(self.factory.call_args.kwargs['env']['PYTHONIOENCODING'], 'utf-8')

    def test_only_one_job(self):
        self.start()
        with self.assertRaises(RuntimeError):
            self.controller.start("e", "Single Song", "s", "/folder")
        self.assertEqual(self.factory.call_count, 1)

    def test_peer_exclusions_are_carried_to_the_next_gui_job(self):
        self.start()
        self.controller.events_path.write_text('{"event":"peer_excluded","username":"PeerOne"}\n', encoding='utf-8')
        self.process.poll.return_value = 0
        self.controller.poll()
        self.assertEqual(self.controller.excluded_users, {'peerone'})
        self.process.stdout = io.BytesIO(b'next job\n')
        self.process.poll.return_value = None
        self.start()
        command = self.factory.call_args.args[0]
        path = Path(command[command.index('--excluded-users-file') + 1])
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), ['peerone'])

    def test_cancel_marker_and_temp_cleanup_after_normal_exit(self):
        self.start()
        directory = Path(self.controller.control_dir.name)
        self.controller.cancel()
        self.assertTrue(self.controller.cancel_path.exists())
        self.controller.events_path.write_text('{"event":"summary","accepted":1}', encoding="utf-8")
        self.process.poll.return_value = 0
        events, _, code = self.controller.poll()
        self.assertEqual(events, [{"event": "summary", "accepted": 1}])
        self.assertEqual(code, 0)
        self.assertFalse(self.controller.busy)
        self.assertFalse(directory.exists())

    def test_partial_json_utf8_and_separate_human_logs(self):
        self.process.stdout = io.BytesIO(b'{"event":"error","message":"NOT CONTROL"}\n')
        self.start()
        payload = json.dumps({"event": "track", "index": 0, "title": "caf\u00e9", "state": "SEARCHING"},
                             ensure_ascii=False).encode()
        split = payload.index(b"\xc3") + 1
        self.controller.events_path.write_bytes(payload[:split])
        events, logs, _ = self.controller.poll()
        self.assertEqual(events, [])
        self.assertIn("NOT CONTROL", logs[0])
        with self.controller.events_path.open("ab") as stream:
            stream.write(payload[split:] + b"\n")
        events, _, _ = self.controller.poll()
        self.assertEqual(events[0]["title"], "caf\u00e9")

    def test_invalid_event_lines_ignored(self):
        self.start()
        self.controller.events_path.write_bytes(b'bad\n[]\n{"event":1}\n{"event":"cancelled","message":"done"}\n')
        events, _, _ = self.controller.poll()
        self.assertEqual(events, [{"event": "cancelled", "message": "done"}])

    def test_event_backlog_drains_before_cleanup(self):
        self.start()
        payload = b'{"event":"track","index":0,"detail":"' + b"x" * 300000 + b'"}\n'
        self.controller.events_path.write_bytes(payload)
        self.process.poll.return_value = 0
        self.assertEqual(self.controller.poll()[0], [])
        self.assertTrue(self.controller.busy)
        events, _, code = self.controller.poll()
        self.assertEqual(len(events[0]["detail"]), 300000)
        self.assertEqual(code, 0)
        self.assertFalse(self.controller.busy)

    def test_no_cleanup_before_reader_eof(self):
        self.start()
        self.process.poll.return_value = 0
        with patch.object(self.controller.reader, "is_alive", return_value=True):
            self.assertIsNone(self.controller.poll()[2])
            self.assertTrue(self.controller.busy)
            self.assertTrue(Path(self.controller.control_dir.name).exists())
        self.assertEqual(self.controller.poll()[2], 0)

    def test_log_queue_bounded_and_long_lines_chunked(self):
        controller = gui.WorkerController()
        controller._read_logs(io.BytesIO(b"line\n" * 2500))
        self.assertEqual(controller.logs.qsize(), 2000)
        controller = gui.WorkerController()
        controller._read_logs(io.BytesIO(b"a" * 20000))
        chunks = [controller.logs.get_nowait() for _ in range(controller.logs.qsize())]
        self.assertLessEqual(max(map(len, chunks)), 8192)

    def test_failed_spawn_cleans_control_directory(self):
        self.factory.side_effect = OSError("cannot spawn")
        with self.assertRaises(OSError):
            self.controller.start("engine", "Single Song", "source", "/folder")
        self.assertIsNone(self.controller.control_dir)
        self.assertFalse(self.controller.busy)

    def test_force_is_off_main_thread(self):
        self.start()
        self.process.wait.side_effect = subprocess.TimeoutExpired('worker', 5)
        called = threading.Event()
        threads = []
        def stop(process):
            threads.append(threading.current_thread())
            self.assertIs(process, self.process)
            called.set()
        self.controller.force(SimpleNamespace(stop_process_tree=stop))
        self.assertTrue(called.wait(1))
        self.assertIsNot(threads[0], threading.current_thread())


class ApplicationWithoutDisplayTests(unittest.TestCase):
    def application(self, mode):
        app = gui.Application.__new__(gui.Application)
        self.cfg = {"output_dir": "/old library", "playlists": [{"name": "Set", "url": "playlist-url"}],
                    "unknown": {"preserve": True}, "tools": {"ffmpeg": "/custom ffmpeg"}}
        app.engine = SimpleNamespace(config_load=lambda: copy.deepcopy(self.cfg), config_save=Mock(),
                                     __file__="engine", find_sockseek=Mock(return_value="sockseek"), slug=lambda name: name)
        app.worker = Mock(busy=False)
        app.mode = Mock(get=lambda: mode)
        app.playlist = Mock(get=lambda: "Set")
        app.source = Mock(get=lambda: "song source")
        app.folder = Mock(get=lambda: "/exact folder")
        app.saved_target = Mock(get=lambda: 'Own playlist folder')
        app.library_root = '/old library'
        app.folders = {'Saved Playlist': '/old library', 'Single Song': '/old library'}
        app.limit = Mock(get=lambda: "2")
        app.limit_side = Mock(get=lambda: "First")
        app.status, app.tree = Mock(), Mock()
        app.status.get.side_effect = lambda: app.status.set.call_args.args[0]
        app.tree.get_children.return_value = ()
        app.check_tools = Mock(return_value=True)
        app._states = Mock()
        return app

    def test_playlist_intentionally_updates_library_root_preserving_config(self):
        app = self.application("Saved Playlist")
        app._start()
        saved = app.engine.config_save.call_args.args[0]
        self.assertEqual(saved["output_dir"], "/exact folder")
        self.assertEqual(saved["unknown"], self.cfg["unknown"])
        self.assertEqual(saved["tools"], self.cfg["tools"])
        self.assertEqual(app.worker.start.call_args.args[2], "playlist-url")

    def test_single_does_not_write_global_config(self):
        app = self.application("Single Song")
        app._start()
        app.engine.config_save.assert_not_called()
        self.assertEqual(app.worker.start.call_args.args[2:4], ("song source", "/exact folder"))

    def test_duplicate_existing_names_cannot_start_the_wrong_playlist(self):
        app = self.application('Saved Playlist')
        self.cfg['playlists'].append({'name': 'Set', 'url': 'different-playlist'})
        with self.assertRaisesRegex(ValueError, 'uniquely named'):
            app._start()
        app.worker.start.assert_not_called()
        app.engine.config_save.assert_not_called()

    def test_busy_or_missing_tools_does_not_start(self):
        app = self.application("Single Song")
        app.worker.busy = True
        app._start()
        app.worker.start.assert_not_called()
        app.worker.busy = False
        app.check_tools.return_value = False
        app._start()
        app.worker.start.assert_not_called()

    def test_all_four_dependencies_checked_with_explicit_paths(self):
        app = self.application("Single Song")
        del app.check_tools
        app.runtime = SimpleNamespace(find_executable=Mock(side_effect=["ffmpeg", RuntimeError("missing"), "yt-dlp"]))
        self.assertFalse(app.check_tools())
        app.engine.find_sockseek.assert_called_once()
        self.assertEqual(app.runtime.find_executable.call_count, 3)
        self.assertEqual(app.runtime.find_executable.call_args_list[0].kwargs, {"explicit": "/custom ffmpeg"})
        self.assertIn("ffprobe", app.status.set.call_args.args[0])

    def test_close_busy_requests_cooperative_cancel_then_schedules_force_offer(self):
        app = self.application("Single Song")
        app.worker.busy = True
        app.root, app.messagebox, app.cancel_button = Mock(), Mock(), Mock()
        app.messagebox.askyesno.return_value = True
        app.closing = False
        app.close()
        self.assertTrue(app.closing)
        app.worker.cancel.assert_called_once()
        app.root.destroy.assert_not_called()
        self.assertEqual(app.root.after.call_args.args, (5000, app._offer_force))

    def test_close_idle_destroys_immediately(self):
        app = self.application("Single Song")
        app.root = Mock()
        app.close()
        app.root.destroy.assert_called_once()

    def test_cancelled_message_and_summary_remain_visible(self):
        app = self.application("Single Song")
        app.root, app.log = Mock(), Mock()
        app.notice, app.closing = "", False
        app.model = gui.JobModel()
        app.worker.poll.return_value = ([{"event": "cancelled", "message": "Stopped safely"},
                                        {"event": "summary", "accepted": 2, "review": 1,
                                         "failed": 0, "report_path": "report.csv"}], [], 0)
        app.poll()
        status = app.status.set.call_args.args[0]
        self.assertIn("Report: report.csv", status)
        first = app.status.set.call_args_list[0].args[0]
        self.assertIn("Stopped safely", first)
        self.assertIn("Review: 1", first)

    def test_main_tk_missing_prints_install_instructions(self):
        with patch.dict(sys.modules, {"tkinter": None}), patch("sys.stderr", new_callable=io.StringIO) as output:
            self.assertEqual(gui.main(), 1)
        self.assertIn("python3-tk", output.getvalue())

    def test_main_no_display_prints_cli_alternative(self):
        class TclError(Exception):
            pass
        tk = SimpleNamespace(Tk=Mock(side_effect=TclError("no display")), TclError=TclError,
                             ttk=Mock(), filedialog=Mock(), messagebox=Mock())
        with patch.dict(sys.modules, {"tkinter": tk}), patch("sys.stderr", new_callable=io.StringIO) as output:
            self.assertEqual(gui.main(), 1)
        self.assertIn("without a display", output.getvalue())

    def test_runtime_api_is_present(self):
        import dj_sync_runtime as runtime
        for name in ("find_executable", "open_folder", "stop_process_tree"):
            self.assertTrue(callable(getattr(runtime, name)))


class ConversionDialogTests(unittest.TestCase):
    def setUp(self):
        self.app = gui.Application.__new__(gui.Application)
        self.app.root, self.app.tk, self.app.ttk = Mock(), Mock(), Mock()
        self.app.library_root = '/library'
        self.app.filedialog = Mock()
        self.app.filedialog.askdirectory.return_value = self.app.library_root
        self.app.runtime = SimpleNamespace(use_tools=nullcontext, use_cancellation=nullcontext)
        self.app.engine = Mock()
        self.app.engine.config_load.return_value = {}
        self.app.tk.BooleanVar.return_value.get.return_value = False
        self.window = self.app.tk.Toplevel.return_value
        self.tree = self.app.ttk.Treeview.return_value
        self.status = self.app.tk.StringVar.return_value
        self.progress = self.app.ttk.Progressbar.return_value
        self.worker = self.enterContext(patch.object(gui.threading, 'Thread'))

    def poll(self):
        self.window.after.call_args.args[1]()

    def run_conversion(self, convert):
        self.app.engine.convert_library_mp3.side_effect = convert
        self.app.convert_all_flac()
        self.app.ttk.Button.call_args.kwargs['command']()
        self.progress.start.assert_called_once()
        thread = self.worker.call_args.kwargs
        thread['target'](*thread['args'])
        self.poll()
        self.progress.stop.assert_called_once()

    def test_only_conversion_results_appear_live_and_errors_expand(self):
        error = 'Could not decode audio: ' + 'invalid frames ' * 12 + '\nAdditional diagnostic output.'
        self.tree.insert.side_effect = ['converted', 'failed']

        def convert(_folder, **_options):
            yield Path('/library/existing.mp3'), 'Skipped', 'Already native MP3.'
            yield Path('/library/duplicate.wav'), 'Skipped', 'An MP3 already exists beside this source.'
            yield Path('/library/sub/track.flac'), 'Converted', '320 kbps'
            self.poll()
            self.tree.insert.assert_called_once_with(
                '', 'end', values=('track.flac', 'Converted'), tags=('Converted',))
            self.progress.stop.assert_not_called()
            yield Path('/library/broken.wav'), 'Failed', error

        self.run_conversion(convert)
        self.assertEqual(self.app.ttk.Treeview.call_args.kwargs['columns'], ('file', 'status'))
        self.assertEqual(self.tree.insert.call_count, 2)
        failed_row = self.tree.insert.call_args.kwargs
        self.assertEqual(failed_row['tags'], ('Failed',))
        self.assertEqual(failed_row['values'], ('broken.wav', f'Error: {error[:59].rstrip()}…'))
        self.status.set.assert_called_with('1 converted · 1 error')
        self.tree.selection.return_value = ('failed',)
        self.tree.bind.call_args.args[1](None)
        self.app.tk.Text.return_value.insert.assert_called_once_with('1.0', error)

    def test_skipped_only_run_shows_empty_message(self):
        self.run_conversion(lambda *_args, **_options: [
            (Path('/library/existing.mp3'), 'Skipped', 'Already native MP3.')])
        self.tree.insert.assert_not_called()
        self.status.set.assert_called_with('No files need conversion.')

    def test_scan_failure_does_not_appear_as_a_file_result(self):
        def convert(_folder, *, delete_sources, on_scan_error):
            on_scan_error(PermissionError('Unable to read subfolder'))
            return []

        self.run_conversion(convert)
        self.tree.insert.assert_not_called()
        self.status.set.assert_called_with('0 converted · 0 errors\nFolder scan incomplete: Unable to read subfolder')


class RealWorkerTests(unittest.TestCase):
    def test_local_python_worker_drains_events_logs_and_cleans_up(self):
        controller = gui.WorkerController()
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / "fake worker.py"
            script.write_text("import pathlib, sys\n"
                              "pathlib.Path(sys.argv[2]).write_text('{\"event\":\"summary\",\"accepted\":1}\\n')\n"
                              "print('human output')\n", encoding="utf-8")
            events, logs, code = [], [], None
            try:
                controller.start(script, "Single Song", "song", folder)
                control_dir = Path(controller.control_dir.name)
                deadline = time.monotonic() + 5
                while controller.busy and time.monotonic() < deadline:
                    batch, output, code = controller.poll()
                    events.extend(batch)
                    logs.extend(output)
                    if controller.busy:
                        time.sleep(0.01)
                self.assertFalse(controller.busy)
                self.assertEqual(code, 0)
                self.assertEqual(events, [{"event": "summary", "accepted": 1}])
                self.assertIn("human output", "".join(logs))
                self.assertFalse(control_dir.exists())
            finally:
                if controller.busy:
                    controller.process.kill()
                    controller.process.wait(timeout=2)
                    controller.reader.join(timeout=2)
                    controller.control_dir.cleanup()


if __name__ == "__main__":
    unittest.main()
