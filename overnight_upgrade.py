"""Persistent, independent Overnight Quality Upgrade transfers."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

import overnight_audio as audio
from overnight_backend import SockseekDaemon
import soulseek_dj_sync as sync


@dataclass
class Settings:
    hours: float = 8
    queued: int = 20
    active: int = 5
    per_peer: int = 2
    tolerance: float = 3
    monitor: float = 120
    reevaluate: float = 900
    retry: float = 1800
    inactivity: float = 300
    switch_fraction: float = .30
    switch_seconds: float = 900
    finish_active: bool = True
    automatic: bool = False

    def __post_init__(self):
        for field in ('queued', 'active', 'per_peer'):
            value = getattr(self, field)
            if type(value) is not int or not 1 <= value <= 100:
                raise ValueError(f'{field} must be a whole number from 1 to 100')
        for field in ('hours', 'monitor', 'reevaluate', 'retry', 'inactivity', 'switch_seconds'):
            value = getattr(self, field)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f'{field} must be positive')
        if not math.isfinite(self.tolerance) or self.tolerance < 0 or not 0 < self.switch_fraction < 1:
            raise ValueError('Use a nonnegative duration tolerance and a switch fraction between 0 and 1')


class Store:
    def __init__(self, root=None):
        self.root = Path(root or (sync.DATA / 'Overnight Quality Upgrade')).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / 'sessions.sqlite3'
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, updated REAL, state TEXT)')

    def connect(self):
        from contextlib import closing
        # The caller's transaction uses one statement, so autocommit is sufficient.
        return closing(sqlite3.connect(self.path, isolation_level=None))

    def save(self, state):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO sessions VALUES (?,?,?)',
                       (state['id'], time.time(), json.dumps(state, allow_nan=False)))

    def latest(self):
        with self.connect() as db:
            row = db.execute('SELECT state FROM sessions ORDER BY updated DESC LIMIT 1').fetchone()
        if row is None:
            return None
        try:
            state = json.loads(row[0])
            if state['version'] != 1 or not isinstance(state['tracks'], list):
                raise ValueError('Unsupported checkpoint')
            Settings(**state['settings'])
            return state
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError('The saved overnight session could not be read; staged files are preserved') from exc


def create_session(tracks, scope, settings, endpoint, now):
    if not tracks:
        raise ValueError('Select at least one eligible track')
    return {'version': 1, 'id': str(uuid4()), 'scope': list(scope), 'settings': asdict(settings),
            'endpoint': endpoint, 'started': now, 'window_start': now, 'ends': now + settings.hours * 3600,
            'mode': 'running', 'tracks': [
                {**track, 'id': str(uuid4()), 'status': 'pending', 'reason': '', 'candidates': {},
                 'attempts': [], 'diagnostics': [], 'next_search': now, 'queries_done': 0}
                for track in tracks]}


def candidate_key(candidate):
    return sync.candidate_username(candidate).casefold() + '/' + sync.candidate_share(candidate)


class Scheduler:
    def __init__(self, store, state, cfg, *, backend=None, clock=time.time, verifier=audio.verify):
        self.store, self.state, self.cfg = store, state, cfg
        self.settings = Settings(**state['settings'])
        self.backend = backend if backend is not None else SockseekDaemon(state['endpoint'])
        self.clock, self.verifier = clock, verifier
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='overnight-verification')
        self.verifying = {}
        self.poll_at = {}
        self.next_submit = 0
        self.backend_identity = None
        self.store.save(self.state)

    def save(self):
        self.store.save(self.state)

    def folder(self, track):
        return self.store.root / self.state['id'] / track['id']

    def resume(self):
        now = self.clock()
        if self.state['ends'] <= now or self.state['mode'] in ('ended', 'stopping', 'draining'):
            self.state.update(window_start=now, ends=now + self.settings.hours * 3600)
        self.state['mode'] = 'running'
        for track in self.state['tracks']:
            if track['status'] == 'paused' and not track.get('transfer'):
                track.update(status='pending', reason='')
        self.save()

    def pause(self):
        if self.state['mode'] == 'running':
            self.state['mode'] = 'paused'
            self.save()

    def stop(self):
        if self.state['mode'] != 'ended':
            self.state['mode'] = 'stopping'
            self.save()

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)

    def _job(self, operation, kind, now):
        if operation['backend'] != self.backend_identity:
            return {}
        if operation.get('job'):
            job = self.backend.job(operation['job'])
            if job is not None:
                return job
        # POST may have succeeded just before a crash or response timeout.
        jobs = self.backend.jobs(operation['workflow']) or []
        match = next((job for job in jobs if job['kind'] == kind and
                      job.get('sourceJobId') == operation.get('source_job') and
                      job['jobId'] not in operation.get('prior_jobs', ())), None)
        if match:
            operation['job'] = match['jobId']
            self.save()
            return self.backend.job(match['jobId'])
        return {} if now - operation['submitted'] >= 45 else None

    def _search(self, track, now):
        track['last_search'] = now
        queries = sync.artist_searches(track['item'])
        if not queries:
            track.update(status='failed', reason='No usable artist and song title')
            return
        query = queries[track['queries_done'] % len(queries)]
        operation = {'workflow': str(uuid4()), 'submitted': now, 'query': query, 'backend': self.backend_identity}
        track.update(search=operation, status='searching', reason=f'Searching Soulseek for {query}')
        self.save()
        reply = self.backend.search(query, operation['workflow'])
        if reply:
            operation['job'] = reply['jobId']
        self.next_submit = now + 2

    def _finish_search(self, track, now, cancel=False):
        operation = track['search']
        job = self._job(operation, 'search', now)
        if job is None:
            return
        if job and job['summary']['lifecycleState'] != 'Terminal':
            if cancel or now - operation['submitted'] >= 90:
                self.backend.cancel(operation['job'])
            return
        reason = 'Search interrupted or unavailable'
        if job and not cancel:
            summary = job['summary']
            if summary['terminalOutcome'] == 'Succeeded':
                total = accepted = 0
                for candidate in self.backend.results(operation['job'], operation['query']):
                    total += 1
                    issue = audio.assess(track['item'], candidate, self.settings.tolerance)
                    if issue:
                        if len(track['diagnostics']) < 100:
                            track['diagnostics'].append({'share': candidate.remote_path, 'reason': issue})
                        continue
                    accepted += 1
                    track['candidates'][candidate_key(candidate)] = {
                        'candidate': asdict(candidate), 'found': now, 'source_job': operation['job'],
                        'workflow': operation['workflow'], 'backend': self.backend_identity}
                reason = (f'{accepted} suitable shares found' if accepted else
                          'Search returned shares but none met identity or quality requirements' if total else
                          'No matching Soulseek candidates')
            else:
                reason = summary.get('failureMessage') or summary['terminalOutcome']
        track.pop('search')
        track['queries_done'] += 1
        queries = sync.artist_searches(track['item'])
        next_search = now + self.settings.retry if track['queries_done'] % max(1, len(queries)) == 0 else now
        track.update(next_search=next_search, reason=reason)
        if not track.get('transfer'):
            track['status'] = 'paused' if cancel else 'pending'

    def _choices(self, track, now):
        for key, entry in track['candidates'].items():
            if entry['backend'] != self.backend_identity:
                continue
            if any(a['key'] == key and a.get('result') in ('rejected', 'failed') for a in track['attempts']):
                continue
            yield key, entry, sync.Candidate(**entry['candidate'])

    def _submit(self, track, key, entry, candidate, now):
        operation = {'key': key, 'workflow': entry['workflow'], 'source_job': entry['source_job'],
                     'peer': sync.candidate_username(candidate), 'backend': self.backend_identity,
                     'submitted': now, 'bytes': 0, 'last_progress': now, 'candidate': asdict(candidate),
                     'prior_jobs': [a['job'] for a in track['attempts'] if a.get('job')]}
        stage = self.folder(track) / str(uuid4())
        stage.mkdir(parents=True, exist_ok=True)
        operation['stage'] = str(stage)
        track['attempts'].append(operation)
        track.update(transfer=operation, status='connecting', reason='Requesting exact Soulseek share')
        self.save()
        reply = self.backend.download(entry['source_job'], candidate, stage)
        if reply:
            operation['job'] = reply['jobId']
        else:
            operation.update(result='failed', reason='Search job is no longer available')
            track.pop('transfer')
            track.update(status='pending', reason=operation['reason'])

    def _observe(self, track, now, stop=False, drain=False):
        op = track['transfer']
        # JSON checkpoints deserialize each occurrence independently.
        track['attempts'][-1] = op
        job = self._job(op, 'song', now)
        if job is None:
            return
        if not job:
            self._transfer_failed(track, 'Soulseek no longer has this transfer', now)
            return
        summary, payload = job['summary'], job.get('payload') or {}
        received = int(payload.get('bytesTransferred') or 0)
        if received > op['bytes']:
            op.setdefault('began', now)
            op.update(bytes=received, last_progress=now)
        outcome = summary['terminalOutcome']
        if summary['lifecycleState'] == 'Terminal':
            op['ended'] = now
            if outcome == 'Succeeded' and not stop and not op.get('cancel_reason'):
                candidate = sync.Candidate(**op['candidate'])
                if (payload.get('downloadSource') != 'Soulseek' or payload.get('resolvedUsername') != op['peer']
                        or str(payload.get('resolvedFilename') or '').replace('\\', '/') != sync.candidate_share(candidate)
                        or not payload.get('downloadPath')):
                    self._transfer_failed(track, 'Sockseek completion did not identify the requested Soulseek share', now)
                    return
                track.update(status='verifying', reason='Verifying audio integrity and quality',
                             incoming=payload['downloadPath'])
                op['result'] = 'downloaded'
                return
            reason = (op.get('cancel_reason') or summary.get('failureDetail') or summary.get('failureMessage') or outcome)
            self._transfer_failed(track, reason, now, paused=stop or drain)
            return
        transfer_state = str(payload.get('transferState') or '')
        if ('queued' in transfer_state.casefold()
                and 'locally' not in transfer_state.casefold() and 'local ' not in transfer_state.casefold()):
            op['queued_at'] = op.get('queued_at', now)
        op['transfer_state'] = transfer_state
        if stop or (drain and not op.get('began')):
            self._cancel_transfer(track, 'Session stopped' if stop else 'Session expired with transfer waiting', now)
        elif op.get('began') is not None and now - op['last_progress'] >= self.settings.inactivity:
            self._cancel_transfer(track, 'Active download inactivity timeout', now)
        elif not op.get('queued_at') and not op.get('began') and now - op['submitted'] >= 180:
            self._cancel_transfer(track, 'Transfer request was not acknowledged within three minutes', now)
        elif not op.get('cancel_reason'):
            state = 'downloading' if op.get('began') else 'queued' if op.get('queued_at') else 'connecting'
            track.update(status=state, reason=transfer_state or ('Receiving audio' if state == 'downloading' else
                                                                 'Waiting for transfer acknowledgement'))

    def _cancel_transfer(self, track, reason, now):
        op = track['transfer']
        op.setdefault('cancel_reason', reason)
        track['reason'] = op['cancel_reason']
        self.save()
        if op.get('job'):
            self.backend.cancel(op['job'])
        self.poll_at[track['id']] = now + 2

    def _transfer_failed(self, track, reason, now, paused=False):
        op = track.pop('transfer')
        op.update(result='paused' if paused else 'failed', reason=reason, ended=now)
        track['attempts'][-1] = op
        track.update(status='paused' if paused else 'pending', reason=reason)

    def _verify(self, track, now):
        future = self.verifying.get(track['id'])
        op = track['transfer']
        track['attempts'][-1] = op
        if future is None:
            if self.verifying:
                return
            stage = Path(op['stage'])
            self.verifying[track['id']] = self.pool.submit(
                self.verifier, track, sync.Candidate(**op['candidate']), track['incoming'], stage,
                stage / 'verified', self.cfg, self.settings.tolerance)
        elif future.done():
            self.verifying.pop(track['id'])
            try:
                verified = future.result()
            except Exception as exc:
                op.update(result='rejected', reason=str(exc))
                track.update(status='pending', reason='Verification rejected: ' + str(exc))
            else:
                op.update(result='verified', reason=verified['quality'])
                track.update(status='review', reason=verified['quality'], verified=verified)
            track.pop('transfer')
            track.pop('incoming')

    def tick(self):
        now = self.clock()
        tracks = self.state['tracks']
        if self.state['mode'] in ('running', 'paused') and now >= self.state['ends']:
            self.state.update(mode='draining' if self.settings.finish_active else 'stopping',
                              queued_at_end=sum(t['status'] in ('queued', 'connecting') for t in tracks))
        mode = self.state['mode']
        # Resume verification even if the daemon is unavailable after a restart.
        for track in tracks:
            if track['status'] == 'verifying':
                self._verify(track, now)
        if mode != 'ended':
            try:
                self.backend_identity = self.backend.identity()
                self.state.pop('backend_error', None)
                self._tick_jobs(tracks, mode, now)
            except (OSError, TimeoutError, ValueError) as exc:
                self.state['backend_error'] = str(exc)
        self.save()

    def _tick_jobs(self, tracks, mode, now):
        stop, drain = mode == 'stopping', mode == 'draining'
        for track in tracks:
            if track.get('search'):
                try:
                    self._finish_search(track, now, stop or drain)
                except ValueError as exc:
                    track.pop('search', None)
                    track.update(status='pending', reason=str(exc), next_search=now + self.settings.retry)
            if track.get('transfer') and track['status'] != 'verifying' and now >= self.poll_at.get(track['id'], 0):
                self.poll_at[track['id']] = now + (min(5, self.settings.inactivity / 3)
                                                  if track['status'] in ('downloading', 'connecting')
                                                  else self.settings.monitor)
                self._observe(track, now, stop, drain)

        if all(t['status'] in ('review', 'upgraded', 'failed', 'cancelled') for t in tracks) or (
                (stop or drain) and not any(t.get('search') or t.get('transfer') for t in tracks)):
            self.state.update(mode='ended', ended=now)
            for track in tracks:
                if track['status'] == 'pending':
                    track['status'] = 'paused'
            return
        if mode != 'running':
            return
        occupied = sum(bool(t.get('transfer')) and t['status'] != 'verifying' for t in tracks)
        search_busy = any(t.get('search') for t in tracks)
        pending = sorted((t for t in tracks if t['status'] == 'pending'),
                         key=lambda t: t.get('last_search', 0))
        for track in pending:
            choices = list(self._choices(track, now))
            if choices and occupied < self.settings.queued:
                key, entry, candidate = min(choices, key=lambda row: sync.candidate_rank(row[2]))
                try:
                    self._submit(track, key, entry, candidate, now)
                except ValueError as exc:
                    self._transfer_failed(track, str(exc), now)
                occupied += 1
            elif not choices and not search_busy and now >= max(self.next_submit, track['next_search']):
                try:
                    metadata = audio.check_original(track)
                except (ValueError, RuntimeError, OSError) as exc:
                    track.update(status='failed', reason=str(exc))
                    continue
                track['item']['seconds'] = metadata['duration']
                track['original'] = metadata
                try:
                    self._search(track, now)
                except ValueError as exc:
                    track.pop('search', None)
                    track.update(status='pending', reason=str(exc), next_search=now + self.settings.retry)
                search_busy = True
