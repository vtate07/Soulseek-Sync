"""The Sockseek 3.0.6 loopback daemon contract used by Overnight Quality Upgrade."""
import errno
import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import soulseek_dj_sync as sync


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


DEFAULT_ENDPOINT = 'http://127.0.0.1:5030'
STARTUP_TIMEOUT = 20


class DaemonError(RuntimeError):
    """Sockseek needs the user's attention before more work can be submitted."""


class RequestRejected(ValueError):
    """The daemon explicitly rejected a request before submitting a job."""


class AuthenticationError(DaemonError):
    """The daemon definitively rejected a request for authentication reasons."""


class SockseekDaemon:
    def __init__(self, endpoint=DEFAULT_ENDPOINT):
        url = urlsplit(endpoint)
        if (url.scheme != 'http' or url.hostname not in {'127.0.0.1', '::1', 'localhost'}
                or url.path not in ('', '/') or url.query or url.fragment or url.username is not None):
            raise ValueError('Enter the HTTP address of a local Sockseek daemon')
        self.endpoint = endpoint.rstrip('/')
        self.host, self.port = url.hostname, url.port or 80
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, path, body=None):
        payload = json.dumps(body).encode() if body is not None else None
        request = Request(self.endpoint + '/api/' + path, data=payload,
                          headers={'Content-Type': 'application/json'})
        try:
            with self.opener.open(request, timeout=4) as response:
                data = response.read()
                try:
                    return json.loads(data) if data else None
                except ValueError:
                    raise DaemonError('The local port returned an invalid Sockseek API response.') from None
        except HTTPError as exc:
            with exc:
                if exc.code == 404:
                    return None
                if exc.code == 400:
                    detail = exc.read(4096).decode(errors='replace').casefold()
                    if 'username' in detail and 'password' in detail:
                        raise AuthenticationError('Configure your account in Sockseek before resuming.') from None
                    raise RequestRejected('Sockseek rejected the job request.') from None
                if exc.code in (401, 403):
                    raise AuthenticationError('Sockseek refused API access. Check the local daemon configuration.') from None
                raise

    def identity(self):
        info = self.request('server/info')
        if (not isinstance(info, dict) or not info.get('startedAtUtc')
                or str(info.get('version')).split('.')[:3] != ['3', '0', '6']):
            raise DaemonError('This port must serve the Sockseek 3.0.6 daemon API.')
        return info['startedAtUtc']

    def client_ready(self):
        status = self.request('server/status')
        client = status.get('soulseekClient') if isinstance(status, dict) else None
        if not isinstance(client, dict) or type(client.get('isReady')) is not bool:
            raise DaemonError('Sockseek did not return its connection status.')
        return client['isReady']

    def jobs(self, workflow):
        return self.request('jobs?' + urlencode({'workflowId': workflow, 'includeAll': 'true'}))

    def job(self, job_id):
        return self.request('jobs/' + job_id)

    def search(self, query, workflow):
        conditions = {'lengthTolerance': -1, 'minBitrate': 0, 'maxBitrate': 2147483647,
                      'minSampleRate': 0, 'maxSampleRate': 2147483647,
                      'minBitDepth': 0, 'maxBitDepth': 2147483647,
                      'strictTitle': False, 'strictArtist': False, 'strictAlbum': False,
                      'acceptNoLength': True, 'acceptMissingProps': True,
                      'formats': {'replace': sync.SOULSEEK_FORMATS.split(',')}}
        return self.request('jobs/search', {'queryText': query, 'options': {
            'workflowId': workflow, 'downloadSettings': {
                'output': {'writePlaylist': False, 'writeIndex': False, 'onComplete': {'replace': []}},
                'skip': {'skipExisting': False, 'skipNotFound': False},
                'search': {'searchTimeout': 12000, 'fastSearch': False, 'necessaryCond': conditions,
                           'preferredCond': conditions}}}})

    def results(self, job_id, query):
        result = self.request(f'jobs/{job_id}/results/files/project', {'includeFullResults': True})
        if result is None:
            raise RequestRejected('Sockseek search results are no longer available')
        for row in result['items']:
            share, username = row['ref']['filename'], row['ref']['username']
            filename = share.replace('\\', '/').rsplit('/', 1)[-1]
            peer = row['peer']
            attributes = {a['type']: int(a['value']) for a in row.get('attributes') or ()}
            # Daemon speed is raw bytes/s, unlike the CLI JSON field in MiB/s.
            yield sync.Candidate(int(row.get('length') or 0) or None, username + '/' + share,
                                 filename, Path(filename).suffix.lower(), query,
                                 username=username, share_path=share, bitrate=int(row.get('bitRate') or 0) or None,
                                 sample_rate=int(row.get('sampleRate') or 0) or None,
                                 bit_depth=attributes.get('BitDepth'), free_slot=peer.get('hasFreeUploadSlot'),
                                 upload_speed=int(peer.get('uploadSpeed') or 0) / 1048576 or None,
                                 size=int(row.get('size') or 0) or None, tagged_artist=row.get('artist') or '',
                                 codec=row.get('codec') or '')

    def download(self, source_job, candidate, folder):
        jobs = self.request(f'jobs/{source_job}/downloads/files', {
            'files': [{'username': sync.candidate_username(candidate), 'filename': candidate.share_path}],
            'options': {'outputParentDir': str(folder), 'downloadSettings': {
                'output': {'parentDir': str(folder), 'nameFormat': '{slsk-filename}',
                           'writePlaylist': False, 'writeIndex': False, 'onComplete': {'replace': []}},
                'skip': {'skipExisting': False, 'skipNotFound': False},
                # 3.0.6 uses this for both queued and connected transfers.
                # Its transport also uses an int.MaxValue inactivity timeout.
                'search': {'maxStaleTime': 2147483647},
                'transfer': {'maxDownloadRetries': 1, 'unknownErrorRetries': 1, 'noIncompleteExt': False},
                'ytDlp': {'useYtdlp': False}}}})
        return jobs[0] if jobs else None

    def cancel(self, job_id):
        self.request(f'jobs/{job_id}/cancel', {})


class DaemonProcess:
    """Start a local daemon when the port is free and own only our Popen child."""

    def __init__(self, backend, *, clock=time.monotonic):
        self.backend = backend
        self.clock = clock
        self.process = None
        self.reader = None
        self.started = None
        self.listening = False
        self.identity = None
        self.lost_identity = None
        self.problem = None

    def poll(self, *, launch):
        if self.process and self.process.poll() is not None:
            code = self.process.returncode
            started = self.identity is None
            self.close()
            if started:
                # Another daemon may have won the race to bind this port.
                try:
                    return self.backend.identity()
                except (OSError, DaemonError):
                    pass
            label = 'failed to start' if started else 'exited unexpectedly'
            raise DaemonError(self.problem or f'Sockseek {label} (exit code {code}). Check Tool Paths and the local port.')
        if self.process and self.identity is None and self.clock() - self.started >= STARTUP_TIMEOUT:
            self.close()
            raise DaemonError('Sockseek did not open its API port within 20 seconds.')
        try:
            identity = self.backend.identity()
        except URLError as exc:
            reason = exc.reason
            if not isinstance(reason, OSError) or reason.errno not in {errno.ECONNREFUSED, 10061}:
                raise
            if self.process:
                return None
            if not launch:
                raise
            self._start()
            return None
        if self.process and self.identity is None:
            if not self.listening:
                return None
            self.identity = identity
        return identity

    def _start(self):
        try:
            executable = sync.find_sockseek()
        except RuntimeError as exc:
            raise DaemonError(str(exc)) from exc
        host = '127.0.0.1' if self.backend.host == 'localhost' else self.backend.host
        command = [executable, 'daemon', '--server-ip', host, '--server-port', str(self.backend.port),
                   '--concurrent-jobs', '100', '--concurrent-searches', '1',
                   '--max-stale-time', '2147483647', '--max-retries', '1',
                   '--unknown-error-retries', '1', '--random-login', 'false']
        options = ({'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt'
                   else {'start_new_session': True})
        self.problem = None
        self.listening = False
        try:
            self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                            stderr=subprocess.STDOUT,
                                            env={**os.environ, 'Logging__LogLevel__Microsoft.Hosting.Lifetime': 'Information'},
                                            **options)
        except OSError as exc:
            raise DaemonError(f'Could not launch Sockseek. Check Tool Paths ({exc.strerror}).') from exc
        self.started = self.clock()
        self.reader = threading.Thread(target=self._read_diagnostics, args=(self.process.stdout,),
                                       name='sockseek-diagnostics', daemon=True)
        self.reader.start()

    def _read_diagnostics(self, stream):
        # Sockseek may log account names and error details. Keep only fixed messages.
        with stream:
            for raw in iter(lambda: stream.readline(4096), b''):
                line = raw.lower()
                if b'now listening on:' in line:
                    self.listening = True
                elif b'missing soulseek username' in line or b'missing soulseek password' in line:
                    self.problem = 'Configure your account in Sockseek before resuming.'
                elif any(marker in line for marker in (b'loginrejected', b'login rejected',
                                                        b'invalid password', b'invalid username')):
                    self.problem = 'Soulseek rejected the account login. Check your Sockseek credentials.'
                elif b'cannot start sockseek daemon on' in line or b'address already in use' in line:
                    self.problem = 'Sockseek could not bind its local API port.'
                elif b'engine instance failed' in line and not self.problem:
                    self.problem = 'The Sockseek engine failed. Check its account and network configuration.'

    def close(self):
        process = self.process
        if process is None:
            return
        if process.poll() is None:
            try:
                if os.name == 'nt':
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    process.terminate()
                process.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                sync.runtime.stop_process_tree(process)
        if self.reader:
            self.reader.join(timeout=1)
        if self.identity:
            self.lost_identity = self.identity
        self.process = self.reader = self.started = self.identity = None
