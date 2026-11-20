import errno
import io
import os
from pathlib import Path
import shlex
import socket
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from uuid import uuid4
import wave

import overnight_backend as backend
import soulseek_dj_sync as sync


class DaemonTests(unittest.TestCase):
    @patch.object(backend.subprocess, 'Popen')
    def test_reuses_compatible_daemon_without_owning_it(self, popen):
        api = Mock()
        api.identity.return_value = 'existing'
        daemon = backend.DaemonProcess(api)
        self.assertEqual(daemon.poll(launch=True), 'existing')
        daemon.close()
        popen.assert_not_called()
        api.cancel.assert_not_called()

    @patch.object(backend.subprocess, 'Popen')
    def test_incompatible_api_and_port_conflict_do_not_launch(self, popen):
        api = backend.SockseekDaemon()
        daemon = backend.DaemonProcess(api)
        for response in (None, {'startedAtUtc': 'existing', 'version': '4.0.0.0'}):
            with self.subTest(response=response), patch.object(api, 'request', return_value=response):
                with self.assertRaisesRegex(backend.DaemonError, '3.0.6'):
                    daemon.poll(launch=True)
        with patch.object(api, 'request', side_effect=URLError(TimeoutError('port not responding'))):
            with self.assertRaises(URLError):
                daemon.poll(launch=True)
        popen.assert_not_called()

    @patch.object(sync, 'find_sockseek', side_effect=RuntimeError('Missing tool: sockseek'))
    def test_missing_executable_has_actionable_error(self, _):
        api = Mock()
        api.identity.side_effect = URLError(ConnectionRefusedError(errno.ECONNREFUSED, 'refused'))
        with self.assertRaisesRegex(backend.DaemonError, 'Missing tool'):
            backend.DaemonProcess(api).poll(launch=True)

    def test_version_and_authentication_errors_are_sanitized(self):
        api = backend.SockseekDaemon()
        api.request = Mock(return_value={'startedAtUtc': 'generation', 'version': '3.0.6.0'})
        self.assertEqual(api.identity(), 'generation')
        api = backend.SockseekDaemon()
        payload = io.BytesIO(b'Configure username/password, password secret-value')
        failure = HTTPError(api.endpoint, 400, '', {}, payload)
        with patch.object(api.opener, 'open', side_effect=failure):
            with self.assertRaisesRegex(backend.AuthenticationError, '^Configure your account in Sockseek before resuming.$'):
                api.search('song', str(uuid4()))
        daemon = backend.DaemonProcess(api)
        daemon._read_diagnostics(io.BytesIO(b'Login rejected for secret-value\n'))
        self.assertEqual(daemon.problem, 'Soulseek rejected the account login. Check your Sockseek credentials.')

    def test_windows_start_and_stop_target_the_owned_child(self):
        api = backend.SockseekDaemon()
        daemon = backend.DaemonProcess(api)
        process = Mock()
        process.stdout = io.BytesIO()
        process.poll.return_value = None
        with (patch.object(backend.os, 'name', 'nt'),
              patch.object(backend.subprocess, 'CREATE_NEW_PROCESS_GROUP', 512, create=True),
              patch.object(backend.signal, 'CTRL_BREAK_EVENT', 1, create=True),
              patch.object(sync, 'find_sockseek', return_value='C:/Sockseek/sockseek.exe'),
              patch.object(backend.subprocess, 'Popen', return_value=process) as popen):
            daemon._start()
            daemon.close()
        self.assertEqual(popen.call_args.kwargs['creationflags'], 512)
        self.assertEqual(popen.call_args.args[0][:5],
                         ['C:/Sockseek/sockseek.exe', 'daemon', '--server-ip', '127.0.0.1', '--server-port'])
        process.send_signal.assert_called_once_with(1)
        process.wait.assert_called_once_with(timeout=3)

    def test_startup_timeout_stops_only_the_launched_child(self):
        api = Mock()
        refused = URLError(ConnectionRefusedError(errno.ECONNREFUSED, 'refused'))
        api.identity.side_effect = refused
        daemon = backend.DaemonProcess(api, clock=lambda: backend.STARTUP_TIMEOUT)
        daemon.process = Mock()
        daemon.process.poll.return_value = None
        daemon.started = 0
        with patch.object(daemon, 'close') as close:
            with self.assertRaisesRegex(backend.DaemonError, 'API port'):
                daemon.poll(launch=True)
        close.assert_called_once_with()

    def test_port_race_reuses_the_daemon_that_won_the_bind(self):
        api = Mock()
        api.identity.return_value = 'external'
        daemon = backend.DaemonProcess(api)
        child = Mock()
        child.poll.return_value = 1
        daemon.process = child
        self.assertEqual(daemon.poll(launch=True), 'external')
        self.assertIsNone(daemon.process)
        self.assertIsNone(daemon.lost_identity)
        child.terminate.assert_not_called()

    @unittest.skipUnless(os.name == 'posix', 'Offline real-daemon wrapper requires a POSIX shell')
    def test_real_daemon_start_exact_share_cancel_reuse_and_exit_offline(self):
        try:
            executable = sync.runtime.find_executable('sockseek')
        except RuntimeError:
            self.skipTest('Sockseek executable unavailable')
        # The mock-file client and --config none keep the test offline and isolated.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            share = root / 'share'
            share.mkdir()
            for title in ('Artist - First.wav', 'Artist - Second.wav'):
                with wave.open(str(share / title), 'wb') as wav:
                    wav.setparams((1, 2, 44100, 0, 'NONE', ''))
                    wav.writeframes(bytes(2 * 44100))
            wrapper = root / 'sockseek-offline'
            wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(executable)} "$@" --config none '
                               f'--mock-files-dir {shlex.quote(str(share))} --mock-files-slow\n')
            wrapper.chmod(0o700)
            try:
                with socket.socket() as port:
                    port.bind(('127.0.0.1', 0))
                    address = f'http://127.0.0.1:{port.getsockname()[1]}'
            except PermissionError:
                self.skipTest('Sandbox forbids loopback socket tests')
            api = backend.SockseekDaemon(address)
            daemon = backend.DaemonProcess(api)
            try:
                with patch.object(sync, 'find_sockseek', return_value=str(wrapper)):
                    self.assertIsNone(daemon.poll(launch=True))
                    generation = self.poll_until(lambda: daemon.poll(launch=True))

                other = backend.DaemonProcess(backend.SockseekDaemon(address))
                self.assertEqual(other.poll(launch=True), generation)
                other.close()
                self.assertEqual(api.identity(), generation)

                search = api.search('artist', str(uuid4()))
                search_id = search['jobId']
                result = self.poll_until(lambda: self.terminal(api, search_id))
                self.assertEqual(result['summary']['terminalOutcome'], 'Succeeded')
                first, second = sorted(api.results(search_id, 'artist'), key=lambda song: song.filename)
                self.assertTrue(api.client_ready())
                song = api.download(search_id, first, root / 'stage')
                result = self.poll_until(lambda: self.terminal(api, song['jobId']))
                self.assertEqual(result['summary']['terminalOutcome'], 'Succeeded')
                payload = result['payload']
                self.assertEqual(payload['downloadSource'], 'Soulseek')
                self.assertEqual(payload['resolvedUsername'], first.username)
                self.assertEqual(payload['bytesTransferred'], first.size)
                downloaded = Path(payload['downloadPath'])
                self.assertTrue(downloaded.is_relative_to(root / 'stage'))
                self.assertEqual(downloaded.read_bytes(), (share / first.filename).read_bytes())

                song = api.download(search_id, second, root / 'canceled')
                api.cancel(song['jobId'])
                result = self.poll_until(lambda: self.terminal(api, song['jobId']))
                self.assertEqual(result['summary']['terminalOutcome'], 'Cancelled')
                self.assertFalse((root / 'canceled' / second.filename).exists())

                daemon.process.kill()
                daemon.process.wait(timeout=3)
                with self.assertRaisesRegex(backend.DaemonError, 'exited unexpectedly'):
                    daemon.poll(launch=True)
                self.assertEqual(daemon.lost_identity, generation)
            finally:
                daemon.close()

    @staticmethod
    def poll_until(probe):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = probe()
            if result:
                return result
            time.sleep(.05)
        raise AssertionError('Timed out waiting for the offline Sockseek daemon')

    @staticmethod
    def terminal(api, job):
        status = api.job(job)
        return status if status and status['summary']['lifecycleState'] == 'Terminal' else None


if __name__ == '__main__':
    unittest.main()
