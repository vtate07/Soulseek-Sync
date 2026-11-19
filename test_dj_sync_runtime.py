"""Offline runtime tests; all created files are confined to temporary folders."""

import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import dj_sync_runtime as runtime


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="dj-runtime-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        runtime.configure()
        self.addCleanup(runtime.configure)

    def executable(self, relative):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test executable")
        path.chmod(0o700)
        return path

    def test_platform_data_paths_are_pure(self):
        home = self.root / "unused-home"
        cases = [("darwin", {}, home / "Library/Application Support/Soulseek DJ Sync"),
                 ("win32", {}, home / "AppData/Local/Soulseek DJ Sync"),
                 ("win32", {"APPDATA": str(self.root / "roaming")},
                  self.root / "roaming/Soulseek DJ Sync"),
                 ("win32", {"APPDATA": "ignored", "LOCALAPPDATA": str(self.root / "local")},
                  self.root / "local/Soulseek DJ Sync"),
                 ("linux", {}, home / ".local/share/soulseek-dj-sync"),
                 ("linux", {"XDG_DATA_HOME": "relative"}, home / ".local/share/soulseek-dj-sync"),
                 ("linux", {"XDG_DATA_HOME": str(self.root / "xdg")},
                  self.root / "xdg/soulseek-dj-sync")]
        for platform, env, expected in cases:
            with self.subTest(platform=platform, env=env):
                self.assertEqual(runtime.app_data_dir(home, platform, env), expected)
        self.assertFalse(home.exists())

    def test_reports_keep_legacy_only_when_existing_and_writable(self):
        project = self.root / "project"
        legacy = project / "DJ Sync Reports"
        legacy.mkdir(parents=True)
        data = self.root / "data"
        self.assertEqual(runtime.reports_dir(project, data), legacy)
        self.assertFalse(data.exists())
        self.assertEqual(list(legacy.iterdir()), [])
        legacy.rmdir()
        self.assertEqual(runtime.reports_dir(project, data), data / "Reports")
        self.assertFalse(legacy.exists())
        self.assertFalse(data.exists())

    def test_unwritable_legacy_falls_back_without_touching_data(self):
        legacy = self.root / "DJ Sync Reports"
        legacy.mkdir()
        data = self.root / "data"
        with mock.patch.object(runtime.os, 'access', return_value=False):
            self.assertEqual(runtime.reports_dir(self.root, data), data / "Reports")
        self.assertFalse(data.exists())

    def test_explicit_tools_are_validated_without_fallback(self):
        executable = self.executable("ffmpeg")
        with mock.patch.object(runtime.shutil, "which") as which:
            self.assertEqual(runtime.find_executable("ffmpeg", explicit=executable,
                                                     platform="linux"), str(executable))
            with self.assertRaisesRegex(RuntimeError, "Invalid ffmpeg"):
                runtime.find_executable("ffmpeg", explicit=self.root)
            executable.chmod(0o600)
            with self.assertRaises(RuntimeError):
                runtime.find_executable("ffmpeg", explicit=executable, platform="linux")
            which.assert_not_called()
        windows = self.executable("ffmpeg.exe")
        windows.chmod(0o600)
        self.assertEqual(runtime.find_executable("ffmpeg", explicit=windows, platform="win32"), str(windows))
        with self.assertRaises(RuntimeError):
            runtime.find_executable("ffmpeg", explicit=executable, platform="win32")

    def test_discovered_tool_outside_path_is_used_for_execution(self):
        with mock.patch.object(runtime.shutil, 'which', return_value=None), \
                mock.patch.object(runtime, 'find_executable', return_value='/portable/ffmpeg') as find, \
                mock.patch.object(runtime.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            runtime.run_command(['ffmpeg', '-version'])
        find.assert_called_once_with('ffmpeg')
        self.assertEqual(run.call_args.args[0], ['/portable/ffmpeg', '-version'])

    def test_path_wins_over_legacy_mac_fallback(self):
        legacy = self.executable("Downloads/sockseek_3.0.6_osx-arm64/sockseek")
        preferred = self.executable("path/sockseek")
        with mock.patch.object(runtime.shutil, "which", return_value=str(preferred)):
            self.assertEqual(runtime.find_executable("sockseek", home=self.root, platform="darwin"), str(preferred))
        with mock.patch.object(runtime.shutil, "which", return_value=None):
            self.assertEqual(runtime.find_executable("sockseek", home=self.root, platform="darwin"), str(legacy))

    def test_bounded_downloads_fallback_windows_and_linux(self):
        with mock.patch.object(runtime.shutil, "which", return_value=None):
            for platform, filename in [("win32", "sockseek.exe"), ("linux", "sockseek")]:
                path = self.executable("Downloads/sockseek_test/" + filename)
                self.assertEqual(runtime.find_executable("sockseek", home=self.root, platform=platform), str(path))
        with self.assertRaises(ValueError):
            runtime.find_executable("not-supported")

    def test_program_bin_and_clear_missing_tool_error(self):
        executable = self.executable("program/bin/yt-dlp")
        with mock.patch.object(runtime.shutil, "which", return_value=None), \
                mock.patch.object(runtime, "__file__", str(self.root / "program/dj_sync_runtime.py")):
            self.assertEqual(runtime.find_executable("yt-dlp", home=self.root, platform="linux"), str(executable))
        with mock.patch.object(runtime.shutil, "which", return_value=None), \
                mock.patch.object(Path, "is_file", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "Missing tool: ffprobe"):
                runtime.find_executable("ffprobe", home=self.root)

    def test_no_cancel_delegates_exact_arguments_and_result(self):
        args = ["ffmpeg", "a file"]
        sentinel = object()
        with mock.patch.object(runtime.subprocess, "run", return_value=sentinel) as run:
            self.assertIs(runtime.run_command(args, capture_output=True, text=True, timeout=2), sentinel)
            self.assertIs(run.call_args.args[0], args)
            run.assert_called_once_with(args, capture_output=True, text=True, timeout=2)

    def test_only_explicit_mapping_changes_argv(self):
        runtime.configure(tools={"ffmpeg": self.root / "custom ffmpeg"})
        args = ["ffmpeg", "ffmpeg"]
        with mock.patch.object(runtime.subprocess, "run") as run:
            runtime.run_command(args, check=False)
            run.assert_called_once_with([str(self.root / "custom ffmpeg"), "ffmpeg"], check=False)
        self.assertEqual(args, ["ffmpeg", "ffmpeg"])
        runtime.configure()
        with mock.patch.object(runtime.subprocess, "run") as run:
            runtime.run_command(args)
            run.assert_called_once_with(args)

    def worker(self):
        marker = self.root / "cancel"
        runtime.configure(cancel_file=marker)
        return marker

    def test_preexisting_marker_prevents_launch_and_sleep(self):
        self.worker().touch()
        with mock.patch.object(runtime.subprocess, "Popen") as popen:
            with self.assertRaises(KeyboardInterrupt):
                runtime.run_command([sys.executable, "-c", "pass"])
            popen.assert_not_called()
        with self.assertRaises(KeyboardInterrupt):
            runtime.check_cancelled()
        with self.assertRaises(KeyboardInterrupt):
            runtime.cancellable_sleep(10)

    def test_sleep_normal_delegation_and_worker_cancellation(self):
        with mock.patch.object(runtime.time, "sleep") as sleep:
            runtime.cancellable_sleep(2)
            sleep.assert_called_once_with(2)
        marker = self.worker()
        timer = threading.Timer(0.15, marker.touch)
        timer.start()
        self.addCleanup(timer.join)
        start = time.monotonic()
        with self.assertRaises(KeyboardInterrupt):
            runtime.cancellable_sleep(5)
        self.assertLess(time.monotonic() - start, 2)

    def test_real_command_input_text_bytes_and_return_code(self):
        self.worker()
        code = "import sys,time; time.sleep(.2); sys.stdout.write(sys.stdin.read()); sys.stderr.write('err')"
        result = runtime.run_command([sys.executable, "-c", code], input="hello", capture_output=True, text=True, check=True)
        self.assertIsInstance(result, subprocess.CompletedProcess)
        self.assertEqual((result.stdout, result.stderr, result.returncode), ("hello", "err", 0))
        result = runtime.run_command([sys.executable, "-c", "print('bytes')"], capture_output=True)
        self.assertEqual(result.stdout, b"bytes\n")
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            runtime.run_command([sys.executable, "-c", "import sys; print('bad'); sys.exit(7)"],
                                check=True, capture_output=True, text=True)
        self.assertEqual((caught.exception.returncode, caught.exception.stdout), (7, "bad\n"))

    def test_stream_redirection_and_conflicting_options(self):
        self.worker()
        with tempfile.TemporaryFile() as output:
            result = runtime.run_command([sys.executable, "-c", "print('redirected')"], stdout=output)
            self.assertIsNone(result.stdout)
            output.seek(0)
            self.assertEqual(output.read(), b"redirected\n")
        for kwargs in ({"input": b"x", "stdin": subprocess.PIPE},
                       {"capture_output": True, "stdout": subprocess.PIPE}):
            with self.assertRaises(ValueError):
                runtime.run_command([sys.executable, "-c", "pass"], **kwargs)

    def test_timeout_has_partial_bytes_even_in_text_mode(self):
        self.worker()
        args = [sys.executable, "-c", "import time,sys; print('ready',flush=True); print('error',file=sys.stderr,flush=True); time.sleep(10)"]
        start = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            runtime.run_command(args, capture_output=True, text=True, timeout=0.5)
        self.assertEqual(caught.exception.output, b"ready\n")
        self.assertEqual(caught.exception.stderr, b"error\n")
        self.assertEqual(caught.exception.timeout, 0.5)
        self.assertLess(time.monotonic() - start, 3)

    def test_windows_timeout_collects_final_output_like_subprocess_run(self):
        self.worker()
        process = mock.MagicMock(pid=12345)
        process.__enter__.return_value = process
        process.communicate.side_effect = [subprocess.TimeoutExpired("tool", 0.1),
                                           ("final stdout", "final stderr")]
        with mock.patch.object(runtime.sys, "platform", "win32"), \
                mock.patch.object(runtime.subprocess, "Popen", return_value=process), \
                mock.patch.object(runtime, "stop_process_tree") as stop, \
                mock.patch.object(runtime.time, "monotonic", side_effect=[0, 0, 1]):
            with self.assertRaises(subprocess.TimeoutExpired) as caught:
                runtime.run_command(["tool"], capture_output=True, text=True, timeout=0.5)
        stop.assert_called_once_with(process)
        self.assertEqual((caught.exception.stdout, caught.exception.stderr),
                         ("final stdout", "final stderr"))

    def test_real_child_cancellation_reaps_process(self):
        marker = self.worker()
        real_popen = subprocess.Popen
        processes = []

        def popen(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process

        timer = threading.Timer(0.3, marker.touch)
        timer.start()
        self.addCleanup(timer.join)
        with mock.patch.object(runtime.subprocess, "Popen", side_effect=popen):
            with self.assertRaises(KeyboardInterrupt):
                runtime.run_command([sys.executable, "-c", "import time; time.sleep(10)"], capture_output=True)
        self.assertIsNotNone(processes[0].poll())

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    def test_stops_owned_group_even_after_leader_exits(self):
        code = ("import subprocess,sys; "
                "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(10)']); "
                "print(p.pid,flush=True)")
        process = subprocess.Popen([sys.executable, "-c", code], start_new_session=True,
                                   stdout=subprocess.PIPE, text=True)
        self.addCleanup(runtime.stop_process_tree, process)
        child_pid = int(process.stdout.readline())
        process.wait(timeout=3)
        process._dj_sync_process_group = process.pid
        with mock.patch.object(runtime.os, "killpg", wraps=os.killpg) as killpg:
            runtime.stop_process_tree(process)
            self.assertIsNone(process._dj_sync_process_group)
            runtime.stop_process_tree(process)
            killpg.assert_called_once_with(process.pid, signal.SIGKILL)
        process.stdout.close()
        # The grandchild may remain a zombie briefly, but its group was killed.
        self.assertGreater(child_pid, 0)

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    def test_never_kills_callers_process_group(self):
        process = mock.Mock(pid=os.getpid() + 100000)
        process.poll.return_value = None
        process._dj_sync_process_group = None
        with mock.patch.object(runtime.os, "getpgid", return_value=os.getpgrp()), \
                mock.patch.object(runtime.os, "killpg") as killpg:
            runtime.stop_process_tree(process)
            killpg.assert_not_called()
            process.kill.assert_called_once()

    def test_windows_tree_stop_is_bounded_no_shell(self):
        process = mock.Mock(pid=12345)
        process.poll.side_effect = [None, 0]
        with mock.patch.object(runtime.sys, "platform", "win32"), \
                mock.patch.object(runtime.subprocess, "run") as run:
            runtime.stop_process_tree(process)
            run.assert_called_once_with(["taskkill", "/PID", "12345", "/T", "/F"],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        timeout=3, check=False)

    def test_folder_open_uses_argument_arrays(self):
        path = self.root / "folder with 'quotes'; other"
        with mock.patch.object(runtime.subprocess, "run") as run:
            for platform, command in [("darwin", "open"), ("linux", "xdg-open")]:
                with mock.patch.object(runtime.sys, "platform", platform):
                    runtime.open_folder(path)
                run.assert_called_with([command, str(path)], check=True, timeout=10)
        with mock.patch.object(runtime.sys, "platform", "win32"), \
                mock.patch.object(runtime.os, "startfile", create=True) as startfile:
            runtime.open_folder(path)
            startfile.assert_called_once_with(str(path))


if __name__ == "__main__":
    unittest.main()
