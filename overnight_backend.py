"""The Sockseek 3.0.6 loopback daemon contract used by Overnight Quality Upgrade."""
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import soulseek_dj_sync as sync


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SockseekDaemon:
    def __init__(self, endpoint='http://127.0.0.1:5030'):
        url = urlsplit(endpoint)
        if (url.scheme != 'http' or url.hostname not in {'127.0.0.1', '::1', 'localhost'}
                or url.path not in ('', '/') or url.query or url.fragment or url.username is not None):
            raise ValueError('Enter the HTTP address of a local Sockseek daemon')
        self.endpoint = endpoint.rstrip('/')
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, path, body=None):
        payload = json.dumps(body).encode() if body is not None else None
        request = Request(self.endpoint + '/api/' + path, data=payload,
                          headers={'Content-Type': 'application/json'})
        try:
            with self.opener.open(request, timeout=4) as response:
                data = response.read()
                return json.loads(data) if data else None
        except HTTPError as exc:
            with exc:
                if exc.code == 404:
                    return None
                if exc.code == 400:
                    raise ValueError(f'Sockseek rejected the request: {exc.read(1000).decode(errors="replace")}') from exc
                raise

    def identity(self):
        info = self.request('server/info')
        if not info or not info.get('startedAtUtc'):
            raise ValueError('A compatible Sockseek daemon is required')
        return info['startedAtUtc']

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
            raise ValueError('Sockseek search results are no longer available')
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
                                 size=int(row.get('size') or 0) or None)

    def download(self, source_job, candidate, folder):
        jobs = self.request(f'jobs/{source_job}/downloads/files', {
            'files': [{'username': sync.candidate_username(candidate), 'filename': candidate.share_path}],
            'options': {'outputParentDir': str(folder), 'downloadSettings': {
                'output': {'parentDir': str(folder), 'nameFormat': '{slsk-filename}',
                           'writePlaylist': False, 'writeIndex': False, 'onComplete': {'replace': []}},
                'skip': {'skipExisting': False, 'skipNotFound': False},
                'search': {'maxStaleTime': 2147483647},
                'transfer': {'maxDownloadRetries': 1, 'unknownErrorRetries': 1, 'noIncompleteExt': False},
                'ytDlp': {'useYtdlp': False}}}})
        return jobs[0] if jobs else None

    def cancel(self, job_id):
        self.request(f'jobs/{job_id}/cancel', {})
