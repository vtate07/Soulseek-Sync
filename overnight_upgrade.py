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
from overnight_ranking import estimate, observe, observe_position, switch_worthwhile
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
        self.peers = state.setdefault('peers', {})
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
            self.poll_at.clear()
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
        track['search'] = operation
        if not track.get('transfer'):
            track.update(status='searching', reason=f'Searching Soulseek for {query}')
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
        track.update(next_search=next_search, search_result=reason)
        if not track.get('transfer') and track['status'] == 'searching':
            track.update(status='paused' if cancel else 'pending', reason=reason)

    def _choices(self, track, now):
        for key, entry in track['candidates'].items():
            if entry['backend'] != self.backend_identity:
                continue
            previous = next((a for a in reversed(track['attempts']) if a['key'] == key), {})
            if previous.get('result') == 'rejected' or previous.get('retry_at', 0) > now:
                continue
            if track.get('transfer') and track['transfer']['key'] == key:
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
        operation['found'] = entry['found']
        operation['immediate'] = candidate.free_slot is not False or now - entry['found'] > self.settings.reevaluate
        operation['reevaluate_at'] = now + self.settings.reevaluate
        operation['selection'] = self._estimate(entry, candidate, now).reason
        track.pop('preferred_candidate', None)
        track['attempts'].append(operation)
        track.update(transfer=operation, status='connecting', reason='Requesting exact Soulseek share')
        self.save()
        reply = self.backend.download(entry['source_job'], candidate, stage)
        if reply:
            operation['job'] = reply['jobId']
        else:
            self._transfer_failed(track, 'Search job is no longer available', now)

    def _observe(self, track, now, stop=False, drain=False):
        op = track['transfer']
        # JSON checkpoints deserialize each occurrence independently.
        track['attempts'][-1] = op
        job = self._job(op, 'song', now)
        if job is None:
            return
        if not job:
            self._transfer_failed(track, 'Soulseek no longer has this transfer', now, paused=stop or drain)
            return
        summary, payload = job['summary'], job.get('payload') or {}
        received = int(payload.get('bytesTransferred') or 0)
        if received > op['bytes']:
            elapsed = now - op.get('began', now)
            op.setdefault('began', now)
            if elapsed > 0:
                op['speed'] = received / elapsed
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
                peer = self._peer(op['peer'])
                observe(peer, 'success', 1, now)
                observe(peer, 'timeout', 0, now)
                observe(peer, 'disconnect', 0, now)
                if 'began' in op:
                    observe(peer, 'wait', op['began'] - op['submitted'], now)
                if op.get('speed'):
                    observe(peer, 'speed', op['speed'], now)
                return
            reason = (op.get('cancel_reason') or summary.get('failureDetail') or summary.get('failureMessage') or outcome)
            self._transfer_failed(track, reason, now, paused=stop or drain)
            return
        transfer_state = str(payload.get('transferState') or '')
        flags = {flag.strip().casefold() for flag in transfer_state.split(',')}
        remote_queued = 'queued' in flags and 'locally' not in flags
        if remote_queued:
            op.setdefault('queued_at', now)
        # Sockseek 3.0.6 omits positions. An adapter can supply an observed
        # integer when its backend explicitly reports the current position.
        position = payload.get('queuePosition')
        if remote_queued and type(position) is int and position > 0:
            observe_position(op, position, self._peer(op['peer']), now)
        op['transfer_state'] = transfer_state
        if op.get('cancel_reason'):
            self._cancel_transfer(track, op['cancel_reason'], now)
        elif stop or (drain and 'began' not in op):
            self._cancel_transfer(track, 'Session stopped' if stop else 'Session expired with transfer waiting', now)
        elif 'began' in op and now - op['last_progress'] >= self.settings.inactivity:
            self._cancel_transfer(track, 'Active download inactivity timeout', now)
        elif not ('queued_at' in op or 'began' in op or 'locally' in flags) and now - op['submitted'] >= 180:
            self._cancel_transfer(track, 'Transfer request was not acknowledged within three minutes', now)
        else:
            state = ('downloading' if 'began' in op else 'queued' if remote_queued else
                     'interrupted' if 'queued_at' in op else 'connecting')
            track.update(status=state, reason=transfer_state or ('Receiving audio' if state == 'downloading' else
                                                                 'Waiting for transfer acknowledgement'))

    def _peer(self, name):
        return self.peers.setdefault(name.casefold(), {})

    def _estimate(self, entry, candidate, now, current=None):
        return estimate(candidate, entry['found'], self._peer(sync.candidate_username(candidate)), now,
                        current=current, fresh_for=self.settings.reevaluate)

    def _loads(self, tracks):
        active = immediate = queued = 0
        peers = {}
        for track in tracks:
            op = track.get('transfer')
            if not op or track['status'] == 'verifying':
                continue
            peer = op['peer'].casefold()
            peers[peer] = peers.get(peer, 0) + 1
            if 'began' in op:
                active += 1
            else:
                queued += 1
                immediate += (track['status'] == 'connecting' and op.get('immediate', op['candidate'].get('free_slot') is not False))
        return active, immediate, queued, peers

    def _ranked(self, track, now, peers):
        result = []
        for key, entry, candidate in self._choices(track, now):
            if peers.get(sync.candidate_username(candidate).casefold(), 0) >= self.settings.per_peer:
                continue
            rating = self._estimate(entry, candidate, now)
            result.append((key, entry, candidate, rating))
        preferred = track.get('preferred_candidate')
        return sorted(result, key=lambda row: (row[0] != preferred, row[3].adjusted, row[0]))

    def _reevaluate(self, track, now, peers):
        op = track['transfer']
        if (track['status'] != 'queued' or op.get('cancel_reason') or now < op.get('reevaluate_at', 0)):
            return
        op['reevaluate_at'] = now + self.settings.reevaluate
        self._observe(track, now)
        if track['status'] != 'queued' or op.get('cancel_reason'):
            return
        latest = track['candidates'].get(op['key'], op)
        old = self._estimate(latest, sync.Candidate(**latest['candidate']), now, current=op)
        for key, entry, candidate, alternative in self._ranked(track, now, peers):
            if switch_worthwhile(old, alternative, self.settings):
                track['preferred_candidate'] = key
                detail = (f'Switching to {candidate.username}: estimated completion improves '
                          f'from {old.adjusted / 60:.0f} to {alternative.adjusted / 60:.0f} minutes')
                self._cancel_transfer(track, detail, now, result='switched')
                return

    def _cancel_transfer(self, track, reason, now, result=None):
        op = track['transfer']
        op.setdefault('cancel_reason', reason)
        if result:
            op['cancel_result'] = result
        track['reason'] = op['cancel_reason']
        self.save()
        if op.get('job'):
            self.backend.cancel(op['job'])
        self.poll_at[track['id']] = now + 2

    def _transfer_failed(self, track, reason, now, paused=False):
        op = track.pop('transfer')
        result = op.get('cancel_result') or ('paused' if paused else 'failed')
        failures = sum(a['key'] == op['key'] and a.get('result') == 'failed' for a in track['attempts'])
        cooldown = 0 if paused else min(4, 2 ** min(2, failures)) * self.settings.retry
        op.update(result=result, reason=reason, ended=now, retry_at=now + cooldown)
        if result == 'failed':
            peer = self._peer(op['peer'])
            observe(peer, 'success', 0, now)
            detail = reason.casefold()
            observe(peer, 'timeout', int('timeout' in detail or 'timed out' in detail), now)
            observe(peer, 'disconnect', int(any(word in detail for word in ('offline', 'disconnect', 'unavailable'))), now)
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
                observe(self._peer(op['peer']), 'quality', 0, now)
                op.update(result='rejected', reason=str(exc))
                track.update(status='pending', reason='Verification rejected: ' + str(exc))
            else:
                observe(self._peer(op['peer']), 'quality', 1, now)
                op.update(result='verified', reason=verified['quality'])
                track.update(status='review', reason=verified['quality'], verified=verified)
            track.pop('transfer')
            track.pop('incoming')

    def tick(self):
        now = self.clock()
        tracks = self.state['tracks']
        if self.state['mode'] in ('running', 'paused') and now >= self.state['ends']:
            self.poll_at.clear()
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
                    self._finish_search(track, now, stop or drain or track['status'] in ('review', 'verifying'))
                except ValueError as exc:
                    track.pop('search', None)
                    track['next_search'] = now + self.settings.retry
                    if not track.get('transfer'):
                        track.update(status='pending', reason=str(exc))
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
        active, immediate, queued, peers = self._loads(tracks)
        for track in tracks:
            if track.get('transfer') and track['status'] != 'verifying':
                self._reevaluate(track, now, peers)
        search_busy = any(t.get('search') for t in tracks)
        pending = [t for t in tracks if t['status'] == 'pending' and not t.get('search')]
        pending.sort(key=lambda t: t.get('last_search', 0))
        # Bounded ETA priority lets old work move ahead of new easy downloads.
        def download_priority(track):
            ranked = self._ranked(track, now, peers)
            age = now - track.get('ready_since', now)
            return ranked[0][3].adjusted - age if ranked else math.inf

        for track in pending:
            if track['candidates']:
                track.setdefault('ready_since', now)
        admission = sorted(pending, key=download_priority)
        for track in admission:
            ranked = self._ranked(track, now, peers)
            preferred = track.get('preferred_candidate')
            if preferred and any(row[0] == preferred for row in ranked):
                ranked = [row for row in ranked if row[0] == preferred]
            if ranked and queued < self.settings.queued and active < self.settings.active:
                for key, entry, candidate, rating in ranked:
                    immediate_candidate = (candidate.free_slot is not False or
                                           now - entry['found'] > self.settings.reevaluate)
                    if immediate_candidate and active + immediate >= self.settings.active:
                        continue
                    try:
                        self._submit(track, key, entry, candidate, now)
                    except ValueError as exc:
                        self._transfer_failed(track, str(exc), now)
                    else:
                        active, immediate, queued, peers = self._loads(tracks)
                    break
                continue
        for track in pending:
            if (not track.get('transfer') and not self._ranked(track, now, peers) and not search_busy
                    and now >= max(self.next_submit, track['next_search'])):
                search_busy = self._start_search(track, now)
        if not search_busy and now >= self.next_submit:
            # Replenishment and first attempts take priority over refreshing queues.
            refresh = sorted((t for t in tracks if t['status'] == 'queued' and not t.get('search')
                              and now >= max(t['next_search'], t.get('last_search', 0) + self.settings.reevaluate)),
                             key=lambda t: t.get('last_search', 0))
            if refresh:
                self._start_search(refresh[0], now)

    def _start_search(self, track, now):
        if not track.get('original'):
            try:
                metadata = audio.check_original(track)
            except (ValueError, RuntimeError, OSError) as exc:
                track.update(status='failed', reason=str(exc))
                return False
            track['item']['seconds'] = metadata['duration']
            track['original'] = metadata
        try:
            self._search(track, now)
        except ValueError as exc:
            track.pop('search', None)
            track['next_search'] = now + self.settings.retry
            if not track.get('transfer'):
                track.update(status='pending', reason=str(exc))
        return True
