"""Checkpointed overnight jobs. The controller thread owns session state."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import csv
from dataclasses import asdict, dataclass
from datetime import datetime
import json
import math
import os
from pathlib import Path
from subprocess import TimeoutExpired
import shutil
import sqlite3
import time
from uuid import uuid4

import overnight_audio as audio
from overnight_backend import AuthenticationError, DaemonError, DaemonProcess, RequestRejected, SockseekDaemon
import overnight_library as library
from overnight_selection import MANUAL_REQUEST
from overnight_quality import DEFAULT_TARGET_KBPS
import soulseek_dj_sync as sync


SETTINGS_KEY = 'overnight_upgrade'
QUEUE_AUTO = 'Worst actual quality first'
QUEUE_INFLATED = 'Suspected inflated bitrate first'
QUEUE_IMPROVEMENT = 'Largest likely improvement'
QUEUE_SHORTEST = 'Shortest queue first'
QUEUE_FASTEST = 'Fastest transfer first'
QUEUE_NAME = 'Track name'
QUEUE_RECENT = 'Recently added'
QUEUE_MANUAL = 'Manual priority'
QUEUE_MANUAL_FIRST = 'Manual requests first'
QUEUE_MANUAL_ONLY = 'Manual requests only'
QUEUE_ORDERS = (QUEUE_AUTO, QUEUE_INFLATED, QUEUE_IMPROVEMENT, QUEUE_SHORTEST, QUEUE_FASTEST, QUEUE_NAME,
                QUEUE_RECENT, QUEUE_MANUAL, QUEUE_MANUAL_FIRST, QUEUE_MANUAL_ONLY)
QUICK_WAIT = 6
DEFERRED_QUEUE = 'Deferred to queue pass before first bytes'
PEER_LIMIT = 2
SEARCH_TIMEOUT = 90
RECONCILE_SECONDS = 45
FINISHED = {'review', 'upgraded', 'deferred', 'failed', 'canceled', 'rolled back'}


@dataclass(frozen=True)
class Settings:
    candidate_wait: float = 120
    concurrent_songs: int = 20
    hours: float = 8
    inactivity: float = 300
    effective_quality_kbps: int = DEFAULT_TARGET_KBPS

    def __post_init__(self):
        if type(self.concurrent_songs) is not int or not 1 <= self.concurrent_songs <= 100:
            raise ValueError('Concurrent songs must be a whole number from 1 to 100.')
        if type(self.effective_quality_kbps) is not int or not 32 <= self.effective_quality_kbps <= 320:
            raise ValueError('Effective quality target must be a whole number from 32 to 320 kbps.')
        for value, label, minimum, maximum in (
                (self.candidate_wait, 'Maximum candidate wait', 1, 86400),
                (self.hours, 'Session duration', 1 / 3600, 168),
                (self.inactivity, 'Transfer inactivity timeout', 1, 86400)):
            if type(value) not in (int, float) or not minimum <= value <= maximum or not math.isfinite(value):
                limit = '168 hours' if label == 'Session duration' else '24 hours'
                raise ValueError(f'{label} must be between one second and {limit}.')


def migrate(state):
    """Read version 1 checkpoints without changing the database or its legacy tables."""
    if not isinstance(state['tracks'], list):
        raise ValueError('Invalid track list')
    if state['version'] == 1:
        old = state['settings']
        settings = Settings()
        # Carry forward individually valid values while dropping obsolete settings.
        values = asdict(settings)
        for name, key in (('concurrent_songs', 'queued'), ('hours', 'hours'), ('inactivity', 'inactivity')):
            try:
                Settings(**{name: old[key]})
            except (KeyError, TypeError, ValueError):
                continue
            values[name] = old[key]
        state.update(version=2, settings=values, automatic=bool(old.get('automatic')),
                     tolerance=old.get('tolerance', 3), ends=state['window_start'] + values['hours'] * 3600)
        state.pop('peers', None)
        state.pop('queued_at_end', None)
        for track in state['tracks']:
            status = track['status']
            transfer = track.get('transfer') or {}
            if status in ('queued', 'connecting', 'interrupted'):
                track['status'] = 'waiting'
            elif status == 'cancelled':
                track['status'] = 'canceled'
            if transfer.get('cancel_result') == 'switched':
                transfer.pop('cancel_result')
                transfer.pop('cancel_reason', None)
                track['reason'] = 'Waiting for the first download bytes'
            operations = (transfer, track.get('search') or {}, *track['candidates'].values(), *track['attempts'])
            generation = next((op['backend'] for op in operations if op.get('backend')), None)
            if generation:
                track['candidate_backend'] = generation
            for key in ('preferred_candidate', 'manual_candidate', 'ready_since', 'next_search', 'last_search'):
                track.pop(key, None)
            for op in (*track['attempts'], transfer):
                for key in ('position', 'position_at', 'position_anchor', 'position_anchor_at',
                            'position_samples', 'seconds_per_position', 'reevaluate_at', 'immediate',
                            'queued_at', 'initial_bytes', 'selection', 'retry_at', 'found'):
                    op.pop(key, None)
                if 'sample_bytes' in op:
                    op['bytes'] = op.pop('sample_bytes')
            for entry in track['candidates'].values():
                entry.pop('found', None)
    if state['version'] != 2:
        raise ValueError('Unsupported checkpoint version')
    state['settings'] = asdict(Settings(**state['settings']))
    state['automatic'] = False
    if state.get('order') == 'Automatic priority order':
        state['order'] = QUEUE_AUTO
    for track in state['tracks']:
        action = track.get('action')
        if action and action.get('kind') == 'rollback':
            track.pop('action')
        elif action and action.get('kind') == 'apply':
            if action.get('automatic'):
                track.pop('action')
                track['reason'] = 'Previous automatic action canceled. Review and approve any replacement manually.'
            else:
                action['error'] = 'Previous approval was interrupted. Apply Upgrade again to continue.'
    return state


class Store:
    def __init__(self, root=None):
        self.root = Path(root or (sync.DATA / 'Overnight Quality Upgrade')).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / 'sessions.sqlite3'
        self.last_checkpoint = None
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, updated REAL, state TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS manual_requests (path TEXT PRIMARY KEY, track TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS draft_exclusions (path TEXT PRIMARY KEY)')

    def draft_exclusions(self):
        with self.connect() as db:
            return {path for (path,) in db.execute('SELECT path FROM draft_exclusions')}

    def set_draft_exclusions(self, paths, excluded):
        query = ('INSERT OR IGNORE INTO draft_exclusions VALUES (?)' if excluded
                 else 'DELETE FROM draft_exclusions WHERE path=?')
        with self.connect() as db, db:
            db.executemany(query, ((path,) for path in paths))

    def connect(self):
        return closing(sqlite3.connect(self.path))

    @contextmanager
    def exclusive(self):
        with (self.root / 'scheduler.lock').open('a+b') as stream:
            stream.seek(0)
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise ValueError('An overnight window is already managing these sessions') from exc
            yield

    def save(self, state, *, consume_requests=False):
        serialized = json.dumps(state, allow_nan=False)
        checkpoint = (state['id'], serialized)
        if checkpoint != self.last_checkpoint:
            with self.connect() as db, db:
                db.execute('INSERT OR REPLACE INTO sessions VALUES (?,?,?)',
                           (state['id'], time.time(), serialized))
                if consume_requests:
                    db.executemany('DELETE FROM manual_requests WHERE path=?',
                                   ((t['path'],) for t in state['tracks'] if t.get('manual_request')))
            self.last_checkpoint = checkpoint

    def manual_requests(self):
        with self.connect() as db:
            return [json.loads(track) for (track,) in db.execute('SELECT track FROM manual_requests ORDER BY rowid DESC')]

    def add_manual_requests(self, tracks):
        batch = {t['path']: json.dumps({**t, 'manual_request': True}, allow_nan=False) for t in tracks}
        with self.connect() as db, db:
            db.executemany('INSERT OR REPLACE INTO manual_requests VALUES (?,?)', reversed(batch.items()))

    def remove_manual_requests(self, paths):
        with self.connect() as db, db:
            db.executemany('DELETE FROM manual_requests WHERE path=?', ((path,) for path in paths))

    def list_sessions(self):
        with self.connect() as db:
            rows = db.execute('SELECT id,state FROM sessions ORDER BY updated DESC').fetchall()
        for session_id, raw in rows:
            try:
                state = json.loads(raw)
                yield session_id, state['started'], state['mode']
            except (KeyError, TypeError, ValueError):
                continue

    def latest(self, session_id=None):
        with self.connect() as db:
            if session_id:
                row = db.execute('SELECT state FROM sessions WHERE id=?', (session_id,)).fetchone()
            else:
                row = db.execute('SELECT state FROM sessions ORDER BY updated DESC LIMIT 1').fetchone()
        if row is None:
            return None
        try:
            return migrate(json.loads(row[0]))
        except (KeyError, AttributeError, TypeError, ValueError) as exc:
            raise ValueError('The saved overnight session could not be read. Staged files are preserved.') from exc


def merge_requests(tracks):
    by_path = {}
    for track in tracks:
        path = track['path']
        previous = by_path.get(path)
        if previous is None:
            by_path[path] = track
        elif bool(previous.get('manual_request')) != bool(track.get('manual_request')):
            automatic, manual = (track, previous) if previous.get('manual_request') else (previous, track)
            item = manual['item']
            audited = automatic['item']
            if not (item['artist'] and item['title']):
                item = audited
            elif all(sync.nrm(item[key]) == sync.nrm(audited[key]) for key in ('artist', 'title')):
                item = {**audited, **item, 'uri': audited['uri']}
            by_path[path] = {**manual, **automatic, 'item': item, 'manual_request': True,
                             'automatic_request': automatic.get('automatic_eligible', True),
                             'playlists': sorted(set(automatic['playlists']) | set(manual['playlists']))}
        else:
            by_path[path] = track
    return list(by_path.values())


def quality_order(track):
    codec = ((track.get('analysis') or {}).get('metadata') or {}).get('codec') or ''
    kbps = track.get('estimated_source_kbps') or (
        None if track.get('suspected_inflation') or sync.is_lossless_codec(codec)
        else track.get('encoded_audio_kbps') or track.get('current_kbps'))
    return (-track.get('priority', 0), not track.get('suspected_inflation'), kbps or math.inf,
            -track.get('priority_bandwidth', 0), -track.get('priority_coverage', 0))


def scheduling_order(track, order):
    automatic = quality_order(track)
    if order == QUEUE_INFLATED:
        return (not track.get('suspected_inflation'), *automatic[2:])
    if order == QUEUE_IMPROVEMENT:
        kbps = track.get('estimated_source_kbps') or track.get('current_kbps') or 0
        return (kbps or math.inf, *automatic)
    if order == QUEUE_NAME:
        return (sync.soulseek_title(track['item']).casefold(), track['item'].get('artist', '').casefold())
    if order == QUEUE_RECENT:
        return (-track.get('added', 0),)
    if order == QUEUE_MANUAL:
        return (track.get('manual_priority', 0), *automatic)
    if order in (QUEUE_SHORTEST, QUEUE_FASTEST):
        choices = [entry['candidate'] for entry in track.get('candidates', {}).values()]
        if order == QUEUE_SHORTEST:
            estimates = [item['queue_length'] for item in choices if item.get('queue_length') is not None]
            return (min(estimates, default=math.inf), *automatic)
        return (-max((item.get('upload_speed') or 0 for item in choices), default=0), *automatic)
    return automatic


def order_requests(tracks, order):
    if order not in QUEUE_ORDERS:
        raise ValueError('Choose an overnight queue order')
    tracks = merge_requests(tracks)
    if order == QUEUE_MANUAL_ONLY:
        return [t for t in tracks if t.get('manual_request')]
    if order == QUEUE_MANUAL_FIRST:
        return sorted(tracks, key=lambda track: (0,) if track.get('manual_request') else (1, *quality_order(track)))
    return sorted(tracks, key=lambda track: scheduling_order(track, order))


def create_session(tracks, scope, settings, endpoint, now, *, eligible_count=None, automatic=False, tolerance=3,
                   order=QUEUE_AUTO):
    tracks = order_requests(tracks, order)
    if not tracks:
        raise ValueError('Select at least one eligible track')
    return {'version': 2, 'id': str(uuid4()), 'scope': list(scope), 'settings': asdict(settings),
            'automatic': False, 'tolerance': tolerance, 'order': order, 'schedule_pass': 1,
            'endpoint': endpoint, 'started': now, 'window_start': now, 'ends': now + settings.hours * 3600,
            'mode': 'running', 'eligible_count': len(tracks) if eligible_count is None else eligible_count,
            'tracks': [
                {**track, 'id': str(uuid4()), 'status': 'pending', 'reason': '', 'candidates': {},
                 'attempts': [], 'diagnostics': [], 'queries_done': 0}
                for track in tracks]}


def candidate_key(candidate):
    return '/'.join(sync.soulseek_share_key(candidate))


def song_key(track):
    item = track['item']
    return item.get('media_id') or item.get('uri') or (sync.nrm(item['artist']), sync.nrm(item['title']))


def review_priority(verified):
    level = verified.get('quality_comparison', {}).get('assessment')
    grade = {'Strong improvement': 3, 'Likely improvement': 2, 'Uncertain': 1,
             'Worse candidate': -1}.get(level, 0)
    codec = verified.get('candidate', {}).get('codec', '')
    lossless = sync.audio_quality.is_lossless_codec(codec) and grade >= 2
    return (bool(verified), bool(verified.get('applicable')), lossless, grade,
            bool(verified.get('aligned')))


class Scheduler:
    """Admit songs into a bounded set of independent daemon jobs."""

    def __init__(self, store, state, cfg, *, backend=None, clock=time.time, verifier=audio.verify):
        self.store, self.state, self.cfg = store, migrate(state), cfg
        self.settings = Settings(**state['settings'])
        self.backend = backend if backend is not None else SockseekDaemon(state['endpoint'])
        self.daemon = DaemonProcess(self.backend) if backend is None else None
        self.clock, self.verifier = clock, verifier
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='overnight-verification')
        self.verifying = None
        self.backend_identity = None
        self.awaiting_resume = False
        self.save()

    def save(self):
        self.store.save(self.state)

    def configure(self, settings):
        self.settings = settings
        self.state.update(settings=asdict(settings), ends=self.state['window_start'] + settings.hours * 3600)
        if self.state['mode'] == 'draining' and self.clock() < self.state['ends']:
            self.state['mode'] = self.state.pop('before_drain', 'running')
            if self.state['mode'] == 'running':
                for track in self.state['tracks']:
                    if track['status'] == 'paused':
                        track.update(status='pending')
        self.save()

    def restore(self):
        """Keep saved jobs intact until the operator reconnects or stops them."""
        if self.state['mode'] != 'ended':
            self.awaiting_resume = True
            self.state['mode'] = 'paused'
            self.state.pop('before_drain', None)
        for track in self.state['tracks']:
            action = track.get('action') or {}
            if track['status'] == 'review' and not action.get('after_hash'):
                if not Path(track['verified']['staged']).is_file():
                    reason = 'Verified staging file is missing'
                    track.update(status='paused' if self.awaiting_resume else 'deferred', reason=reason)
                    track.pop('action', None)
                    track.pop('verified')
                    if self.awaiting_resume:
                        if track['attempts'] and track['attempts'][-1].get('result') == 'verified':
                            track['attempts'][-1].update(result='staging missing', reason=reason)
                        track.update(candidates={}, queries_done=0, query_history={}, search_shares={}, search_summary={})
        self.save()

    def resume(self):
        now = self.clock()
        if self.state['mode'] in ('stopping', 'draining'):
            raise ValueError('Wait for the current session to finish.')
        if self.state['ends'] <= now or self.state['mode'] == 'ended':
            self.state.update(window_start=now, ends=now + self.settings.hours * 3600)
        self.awaiting_resume = False
        self.state['mode'] = 'running'
        self.state.pop('backend_error', None)
        for track in self.state['tracks']:
            if track['status'] == 'paused':
                track.update(status='pending', reason='')
        self.state.pop('ended', None)
        self.state.pop('report', None)
        self.save()

    def pause(self):
        if self.state['mode'] == 'running':
            self.state['mode'] = 'paused'
            self.save()

    def stop(self):
        if self.state['mode'] != 'ended':
            self.awaiting_resume = False
            self.state['mode'] = 'stopping'
            self.save()

    def close(self, *, finalize=False):
        try:
            if self.daemon:
                self.daemon.close()
                if finalize and self.state['mode'] == 'stopping':
                    now = self.clock()
                    tracks = self.state['tracks']
                    self._reconcile_closed_daemon(tracks, 'stopping', now)
                    if not self._outstanding(tracks):
                        self._end(now)
                        self.report()
        finally:
            self.pool.shutdown(wait=True, cancel_futures=True)

    def command(self, name, track_id, destination=None):
        track = next((t for t in self.state['tracks'] if t['id'] == track_id), None)
        if track is None:
            raise ValueError('This track is no longer in the loaded session.')
        if name == 'apply':
            action = track.get('action')
            if track['status'] != 'review' or (action and not action.get('error')):
                raise ValueError('Select a track in Review.')
            if action:
                action.pop('error', None)
                action['manual_approval'] = True
            else:
                self._prepare_action(track, name)
        elif name == 'save_alternate':
            if track['status'] != 'review':
                raise ValueError('Select a reviewed alternate')
            with sync.runtime.use_tools(self.cfg.get('tools', {})):
                target = library.save_alternate(track, destination)
            track.update(alternate_path=str(target), reason=f'Alternate saved to {target.name}. Existing file retained.')
            self.state.pop('report', None)
        elif name == 'search_again':
            if track['status'] not in ('review', 'deferred') or track.get('action'):
                raise ValueError('Select a completed review')
            if track.get('verified'):
                track['compared'] = track.pop('verified')
            track.pop('quick_done', None)
            track.update(status='pending', retry_start=len(track['attempts']), query_history={}, queries_done=0,
                         reason='Looking for additional shares')
            track.pop('cancel_requested', None)
            if self.state['mode'] == 'ended':
                self.resume()
        elif name == 'retain':
            if track['status'] != 'review' or track.get('action'):
                raise ValueError('Select a verified comparison in Review')
            track.update(status='deferred', reason='Existing file retained by request')
            self.state.pop('report', None)
        elif name == 'cancel':
            if track['status'] not in ('pending', 'searching', 'waiting', 'downloading', 'paused'):
                raise ValueError('Select a pending or transferring track')
            track['cancel_requested'] = True
        else:
            raise ValueError('Unknown overnight action')
        self.save()

    def _prepare_action(self, track, name):
        track['action'] = {'kind': name, 'token': str(uuid4()), 'manual_approval': True,
                           'previous': track['fingerprint']}

    def _run_action(self, track):
        action = track['action']
        self.state.pop('report', None)
        try:
            with sync.runtime.use_tools(self.cfg.get('tools', {})):
                library.apply(track, self.save)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            track['reason'] = action['error'] = str(exc)
            self.save()

    def _job(self, op, kind, now):
        if op['backend'] != self.backend_identity:
            return {}
        if op.get('job'):
            job = self.backend.job(op['job'])
            if job is not None:
                return job
        # Reconcile a lost POST reply or a crash before the reply was saved.
        jobs = self.backend.jobs(op['workflow']) or []
        match = next((job for job in jobs if job['kind'] == kind and
                      job.get('sourceJobId') == op.get('source_job') and
                      job['jobId'] not in op.get('prior_jobs', ())), None)
        if match:
            op['job'] = match['jobId']
            self.save()
            return self.backend.job(match['jobId'])
        if now - op['submitted'] >= RECONCILE_SECONDS and (not self.daemon or self.backend.client_ready()):
            return {}
        return None

    def _search(self, track, query, now):
        op = {'workflow': str(uuid4()), 'submitted': now, 'query': query, 'backend': self.backend_identity}
        track.update(search=op, status='searching', reason=f'Searching Soulseek for {query}')
        self.save()
        try:
            reply = self.backend.search(query, op['workflow'])
        except AuthenticationError:
            track.pop('search')
            track.update(status='pending', reason='Waiting for Sockseek authentication')
            raise
        except RequestRejected as exc:
            track.pop('search')
            self._record_search(track, query, str(exc))
            track.update(status='pending', reason=str(exc))
        else:
            if reply:
                op['job'] = reply['jobId']

    def _finish_search(self, track, now, stopping):
        op = track['search']
        if stopping:
            op['cancel_reason'] = 'Session or track paused'
        job = self._job(op, 'search', now)
        if job is None:
            if self.daemon and now - op['submitted'] >= SEARCH_TIMEOUT and not self.backend.client_ready():
                raise DaemonError('Sockseek could not log in within 90 seconds. Check the account and network.')
            return
        if job and job['summary']['lifecycleState'] != 'Terminal':
            if now - op['submitted'] >= SEARCH_TIMEOUT:
                op.setdefault('cancel_reason', 'Soulseek search timed out')
                if self.daemon and not self.backend.client_ready():
                    raise DaemonError('Sockseek could not log in within 90 seconds. Check the account and network.')
            if op.get('cancel_reason'):
                self._cancel_job(op, now)
            return
        reason = op.get('cancel_reason', 'Soulseek search is no longer available')
        if job and not op.get('cancel_reason'):
            summary = job['summary']
            if summary['terminalOutcome'] == 'Succeeded':
                try:
                    reason = self._collect_results(track, op)
                except RequestRejected as exc:
                    reason = str(exc)
            else:
                reason = summary.get('failureReason') or summary['terminalOutcome']
        track.pop('search')
        if op['backend'] == self.backend_identity and not stopping:
            self._record_search(track, op['query'], reason)
        if not track.get('transfer') and track['status'] == 'searching':
            track.update(status='paused' if stopping else 'pending', reason=reason)

    def _record_search(self, track, query, reason):
        track['queries_done'] += 1
        report = track.setdefault('query_history', {}).setdefault(query, {})
        report['outcome'] = reason

    def _collect_results(self, track, op):
        count = total = 0
        rejected = sync.rejected_soulseek_sizes(track['item'])
        shares = track.setdefault('search_shares', {})
        for candidate in self.backend.results(op['job'], op['query']):
            candidate.query = op['query']
            total += 1
            key = candidate_key(candidate)
            issue = audio.assess(track['item'], candidate, self.state['tolerance'])
            if not issue and candidate.size in rejected:
                issue = f'{candidate.size} bytes matches rejected audio. {rejected[candidate.size]}'
            observed = shares.setdefault(key, {'queries': [], 'version_rejected': False})
            if op['query'] not in observed['queries']:
                observed['queries'].append(op['query'])
            if issue:
                observed['version_rejected'] |= sync.soulseek_version_rejection(issue)
                if len(track['diagnostics']) < 100:
                    track['diagnostics'].append({'share': candidate.remote_path, 'query': op['query'], 'reason': issue})
                continue
            count += 1
            previous = track['candidates'].get(key)
            prior = sync.Candidate(**previous['candidate']) if previous else None
            best = sync.merge_soulseek_candidate(prior, candidate)
            best.queries = tuple(observed['queries'])
            entry = {'source_job': op['job'], 'workflow': op['workflow'], 'backend': self.backend_identity}
            if previous and best.query == prior.query:
                entry = previous
            track['candidates'][key] = {**entry, 'candidate': asdict(best)}
        track.setdefault('query_history', {})[op['query']] = {'returned': total, 'eligible': count}
        track['search_summary'] = {
            'unique_shares': len(shares),
            'version_rejected': sum(e['version_rejected'] for key, e in shares.items()
                                    if key not in track['candidates']),
            'eligible_flac': sum(e['candidate']['extension'] == '.flac' for e in track['candidates'].values())}
        return f'{count} suitable shares found' if count else 'No Soulseek shares met the match and quality requirements'

    def _submit(self, track, key, entry, candidate, now):
        stage = self.store.root / self.state['id'] / track['id'] / str(uuid4())
        stage.mkdir(parents=True)
        op = {'key': key, 'workflow': entry['workflow'], 'source_job': entry['source_job'],
              'peer': sync.candidate_username(candidate), 'backend': self.backend_identity,
              'submitted': now, 'bytes': 0, 'last_progress': now, 'candidate': asdict(candidate),
              'prior_jobs': [a['job'] for a in track['attempts'] if a.get('job')],
              'number': len(track['attempts']) + 1, 'candidate_count': len(track['candidates']),
              'schedule_pass': self.state.get('schedule_pass', 2),
              'stage': str(stage), 'selection_reason': sync.soulseek_selection_reason(candidate)}
        track['attempts'].append(op)
        track.update(transfer=op, status='waiting', reason='Waiting for the first download bytes')
        self.save()
        try:
            reply = self.backend.download(entry['source_job'], candidate, stage)
        except AuthenticationError:
            self._transfer_failed(track, 'Waiting for Sockseek authentication', now, paused=True, result='paused')
            raise
        except RequestRejected as exc:
            self._transfer_failed(track, str(exc), now)
        else:
            if reply:
                op['job'] = reply['jobId']
            else:
                self._transfer_failed(track, 'Search job is no longer available', now)

    def _stage(self, track, op):
        root = self.store.root / self.state['id'] / track['id']
        stage = Path(op['stage'])
        if stage.parent != root or stage.resolve() != stage:
            raise ValueError('Transfer staging path has changed')
        return stage

    def _recovered_file(self, track, op):
        candidate = sync.Candidate(**op['candidate'])
        if not candidate.size or Path(candidate.filename).name != candidate.filename:
            return None
        final = self._stage(track, op) / candidate.filename
        if final.is_file() and not final.is_symlink() and final.stat().st_size == candidate.size:
            return final
        return None

    def _observe(self, track, now, mode):
        op = track['transfer']
        # JSON checkpoints deserialize the active attempt and its history entry separately.
        track['attempts'][-1] = op
        canceled = track.get('cancel_requested')
        stopping = mode == 'stopping'
        if canceled or stopping:
            op['cancel_reason'] = 'Canceled by user' if canceled else 'Session stopped'
        job = self._job(op, 'song', now)
        if job is None:
            return
        if not job:
            try:
                recovered = None if op.get('cancel_reason') else self._recovered_file(track, op)
            except (OSError, ValueError):
                recovered = None
            if recovered:
                op.update(result='downloaded', ended=now, bytes=recovered.stat().st_size)
                track.update(status='verifying', reason='Verifying recovered audio', incoming=str(recovered))
            else:
                self._transfer_failed(track, op.get('cancel_reason', 'Soulseek no longer has this transfer'), now,
                                      paused=stopping or mode == 'draining')
            return
        summary, payload = job['summary'], job.get('payload') or {}
        received = payload.get('bytesTransferred')
        if type(received) is int and received > op['bytes']:
            elapsed = now - op['last_progress']
            op['speed'] = (received - op['bytes']) / elapsed if 'began' in op and elapsed > 0 else 0
            op.setdefault('began', now)
            op.setdefault('first_sample_bytes', received)
            op.update(bytes=received, last_progress=now)

        if summary['lifecycleState'] == 'Terminal':
            outcome = summary['terminalOutcome']
            if outcome == 'Succeeded' and not (canceled or stopping):
                candidate = sync.Candidate(**op['candidate'])
                share = str(payload.get('resolvedFilename') or '').replace('\\', '/')
                if (payload.get('downloadSource') == 'Soulseek' and payload.get('resolvedUsername') == op['peer']
                        and share == sync.candidate_share(candidate) and payload.get('downloadPath')):
                    measured = {'download_started_at': datetime.fromtimestamp(op['submitted']).astimezone().isoformat(),
                                'download_completed_at': datetime.fromtimestamp(now).astimezone().isoformat(),
                                'download_elapsed_seconds': now - op['submitted']}
                    if 'began' in op:
                        measured['queue_seconds'] = op['began'] - op['submitted']
                    later_bytes = op['bytes'] - op.get('first_sample_bytes', op['bytes'])
                    if 'began' in op and now > op['began'] and later_bytes > 0:
                        spread = now - op['began']
                        measured.update(transfer_seconds=spread, avg_transfer_bytes_per_second=later_bytes / spread)
                    op.update(result='downloaded', ended=now, timing=measured)
                    track.update(status='verifying', reason='Verifying audio integrity and quality',
                                 incoming=payload['downloadPath'])
                    return
                outcome = 'Sockseek completion did not identify the requested Soulseek share'
            reason = op.get('cancel_reason') or summary.get('failureReason') or outcome
            self._transfer_failed(track, reason, now, paused=stopping or mode == 'draining')
            return

        if not op.get('cancel_reason'):
            if 'began' in op and now - op['last_progress'] >= self.settings.inactivity:
                op['cancel_reason'] = 'Active download inactivity timeout'
            elif 'began' not in op:
                if mode == 'draining':
                    op['cancel_reason'] = 'Session expired before the download started'
                elif now - op['submitted'] >= self._candidate_wait(op):
                    op['cancel_reason'] = (DEFERRED_QUEUE if op.get('schedule_pass') == 1 else
                                           'Candidate wait expired before the first download bytes')
        track.update(status='downloading' if 'began' in op else 'waiting',
                     reason=op.get('cancel_reason') or ('Receiving audio' if 'began' in op else 'Waiting for the first download bytes'))
        if op.get('cancel_reason'):
            self._cancel_job(op, now)

    def _cancel_job(self, op, now):
        if op.get('job') and ('cancel_sent' not in op or now >= op['cancel_sent'] + 3):
            self.save()
            self.backend.cancel(op['job'])
            op['cancel_sent'] = now

    def _candidate_wait(self, op):
        limit = sync.candidate_wait(sync.Candidate(**op['candidate']), self.settings.candidate_wait)
        return min(QUICK_WAIT, limit) if op.get('schedule_pass') == 1 else limit

    def _remove_stage(self, track, op):
        stage = self._stage(track, op)
        if stage.exists():
            shutil.rmtree(stage)

    def _transfer_failed(self, track, reason, now, *, paused=False, result='failed'):
        op = track['transfer']
        canceled = bool(track.get('cancel_requested'))
        if canceled:
            result = 'canceled'
        elif reason == DEFERRED_QUEUE:
            result = 'queued for second pass'
        elif paused and reason in ('Session stopped', 'Session expired before the download started'):
            result = 'paused'
        status = 'canceled' if canceled else 'paused' if paused else 'pending'
        try:
            self._remove_stage(track, op)
        except (OSError, ValueError) as exc:
            status = 'failed'
            reason = f'{reason}. Could not clean up transfer staging: {exc}'
        op.update(result=result, ended=now, reason=reason)
        reason = f"Candidate {op.get('number', len(track['attempts']))} — {reason}"
        track['attempts'][-1] = op
        track.pop('transfer')
        track.pop('incoming', None)
        track.update(status=status, reason=reason)
        self.save()

    def _verify_audio(self, *args):
        with sync.runtime.use_tools(self.cfg.get('tools', {})):
            return self.verifier(*args)

    def _verify(self, tracks, now):
        if self.verifying is None:
            track = next((t for t in tracks if t['status'] == 'verifying'), None)
            if track is None:
                return
            op = track['transfer']
            try:
                stage = self._stage(track, op)
            except (OSError, ValueError) as exc:
                self._transfer_failed(track, str(exc), now, result='rejected')
                return
            self.verifying = track, self.pool.submit(
                self._verify_audio, track, sync.Candidate(**op['candidate']), track['incoming'], stage,
                stage / 'verified', self.cfg, self.state['tolerance'])
            return
        track, future = self.verifying
        if not future.done():
            return
        self.verifying = None
        try:
            verified = future.result()
        except Exception as exc:
            if isinstance(exc, sync.AudioIntegrityFailure):
                reason = f'Candidate failed integrity verification. {exc}'
            elif isinstance(exc, (TimeoutError, TimeoutExpired)):
                reason = f'Candidate verification timed out. {exc}'
            else:
                reason = f'Candidate verification rejected. {exc}'
            self._transfer_failed(track, reason, now, result='rejected')
            return
        op = track.pop('transfer')
        verified['schedule_pass'] = op.get('schedule_pass', 2)
        if op.get('timing'):
            verified['timing'] = op['timing']
        incoming = Path(track.pop('incoming'))
        measured_quality = verified.get('quality_comparison', {}).get('original', {}).get('status')
        if measured_quality and not track.get('quality_confidence'):
            track['current_quality'] = measured_quality
        op.update(result='verified' if verified.get('applicable') else 'compared',
                  reason=verified.get('alignment', verified['quality']), ended=now,
                  verification={key: value for key, value in verified.items()
                                if key not in ('original_hash', 'staged_hash')})
        track['attempts'][-1] = op
        previous = track.get('compared', {})
        if review_priority(verified) > review_priority(previous):
            track['compared'] = verified
        number = op.get('number', len(track['attempts']))
        total = max(number, op.get('candidate_count', 0))
        track.update(status='pending', reason=f"Candidate {number}/{total} — {op['reason']}")
        codec = verified.get('candidate', {}).get('codec', '')
        if verified.get('applicable') and (verified['schedule_pass'] == 1 or sync.audio_quality.is_lossless_codec(codec)):
            self._finish_candidates(track, True, len(track['attempts']))
        self.save()
        try:
            stage = self._stage(track, op)
            if incoming.resolve().is_relative_to(stage):
                incoming.unlink(missing_ok=True)
        except (OSError, ValueError) as exc:
            track['reason'] += f'. Could not remove the temporary download: {exc}'

    def tick(self):
        now = self.clock()
        tracks = self.state['tracks']
        mode = self.state['mode']
        if not self.awaiting_resume:
            if mode in ('running', 'paused') and now >= self.state['ends']:
                self.state.update(mode='draining', before_drain=mode)
                mode = 'draining'
            self._verify(tracks, now)
        for track in tracks:
            if track.get('action') and not track['action'].get('error'):
                self._run_action(track)
        if self.awaiting_resume:
            return
        if mode != 'ended':
            pending = mode == 'running' and any(t['status'] == 'pending' and not t.get('cancel_requested')
                                                for t in tracks)
            if pending or self._outstanding(tracks):
                self._poll_backend(tracks, mode, now)
            for track in tracks:
                if track.get('cancel_requested') and not (track.get('search') or track.get('transfer')):
                    track.update(status='canceled', reason='Canceled by user')
            if not self._outstanding(tracks) and (mode in ('stopping', 'draining') or
                                                  all(t['status'] in FINISHED for t in tracks)):
                self._end(now)
        self.save()
        if self.state['mode'] == 'ended' and not self.state.get('report'):
            self.report()

    @staticmethod
    def _outstanding(tracks):
        return any(t.get('search') or t.get('transfer') for t in tracks)

    def _poll_backend(self, tracks, mode, now):
        try:
            identity = self.daemon.poll(launch=mode == 'running') if self.daemon else self.backend.identity()
            if identity is None:
                self.state['backend_error'] = 'Starting Sockseek…'
                return
            self.backend_identity = identity
            self.state.pop('backend_error', None)
            if self.daemon and self.daemon.problem and not self.backend.client_ready():
                self._tick_jobs(tracks, 'paused' if mode == 'running' else mode, now)
                raise DaemonError(self.daemon.problem)
            self._tick_jobs(tracks, mode, now)
        except DaemonError as exc:
            # A refused authentication may be recoverable after the account is corrected.
            self.state['backend_error'] = str(exc)
            if mode == 'running':
                self.pause()
            if self.daemon and self.daemon.process and not any(t.get('transfer') for t in tracks):
                self.daemon.close()
            self._reconcile_closed_daemon(tracks, mode, now)
        except (OSError, ValueError) as exc:
            self.state['backend_error'] = f'Sockseek API unavailable: {exc}'

    def _reconcile_closed_daemon(self, tracks, mode, now):
        if not self.daemon or not self.daemon.lost_identity:
            return
        self.backend_identity = None
        for track in tracks:
            search = track.get('search')
            transfer = track.get('transfer')
            if search and search['backend'] == self.daemon.lost_identity:
                self._finish_search(track, now, stopping=False)
            if transfer and transfer['backend'] == self.daemon.lost_identity and track['status'] != 'verifying':
                self._observe(track, now, mode)

    def _end(self, now):
        self.state.update(mode='ended', ended=now)
        for key in ('report', 'backend_error', 'before_drain'):
            self.state.pop(key, None)
        for track in self.state['tracks']:
            if track['status'] in ('pending', 'paused') and track.get('compared'):
                comparison = track.pop('compared')
                track.update(status='review', reason=comparison['alignment'], verified=comparison)
            elif track['status'] == 'pending':
                track.update(status='paused', reason=track['reason'] or 'Saved for a future session')
        self.save()
        if self.daemon:
            self.daemon.close()

    def _tick_jobs(self, tracks, mode, now):
        for track in tracks:
            if track.get('transfer') and track['status'] != 'verifying':
                self._observe(track, now, mode)
        for track in tracks:
            if track.get('search'):
                self._finish_search(track, now, mode in ('stopping', 'draining') or
                                    track.get('cancel_requested') or bool(track.get('transfer')))
        if mode != 'running' or self.clock() >= self.state['ends']:
            return

        admitted = {song_key(t) for t in tracks if t.get('search') or t.get('transfer')}
        active = sum(bool(t.get('search') or t.get('transfer')) for t in tracks)
        peers = Counter(t['transfer']['peer'].casefold() for t in tracks
                        if t.get('transfer') and t['status'] != 'verifying')
        shares = {t['transfer']['key'] for t in tracks if t.get('transfer') and t['status'] != 'verifying'}
        slow_peers = {a['peer'].casefold() for t in tracks for a in t['attempts']
                      if a.get('reason') == 'Candidate wait expired before the first download bytes'}
        searching = any(t.get('search') for t in tracks)
        quick = self.state.get('schedule_pass', 2) == 1
        if quick and not any(
            t.get('search') or (t.get('transfer') and 'began' not in t['transfer']) or
            (t['status'] == 'pending' and not t.get('quick_done') and not t.get('cancel_requested'))
            for t in tracks
        ):
            self.state['schedule_pass'] = 2
            quick = False
        order = self.state.get('order', QUEUE_AUTO)
        ordered = (sorted(tracks, key=lambda t: scheduling_order(t, order))
                   if order in (QUEUE_SHORTEST, QUEUE_FASTEST) else tracks)
        searching_during_transfer = quick and any('began' in (t.get('transfer') or {}) for t in tracks)
        for track in ordered:
            transfer_slot = active < self.settings.concurrent_songs
            if (not transfer_slot and not searching_during_transfer) or self.clock() >= self.state['ends']:
                break
            if (track['status'] != 'pending' or track.get('cancel_requested') or song_key(track) in admitted
                    or quick and track.get('quick_done')):
                continue
            if track.get('candidate_backend') != self.backend_identity:
                if track.get('candidate_backend') is not None:
                    track.update(candidates={}, queries_done=0, query_history={}, search_shares={}, search_summary={})
                track['candidate_backend'] = self.backend_identity
            retry_start = track.get('retry_start', 0)
            retryable = {'paused', 'staging missing', 'queued for second pass'}
            active_attempts = [a for a in track['attempts'][retry_start:] if a.get('result') not in retryable]
            tried = {a['key'] for a in track['attempts'] if a.get('result') not in retryable}
            if quick:
                tried.update(a['key'] for a in track['attempts'] if a.get('result') == 'queued for second pass')
            choices = [(key, entry, sync.Candidate(**entry['candidate']))
                       for key, entry in track['candidates'].items()
                       if key not in tried and entry['backend'] == self.backend_identity]
            choices = [choice for choice in choices if not sync.advertised_quality(choice[2])]
            available = [choice for choice in choices if choice[0] not in shares and
                         peers[sync.candidate_username(choice[2]).casefold()] < PEER_LIMIT]
            if available:
                rejected = sync.rejected_soulseek_sizes(track['item'])
                for key, _, candidate in available:
                    if candidate.size in rejected:
                        track['candidates'].pop(key)
                        if len(track['diagnostics']) < 100:
                            track['diagnostics'].append({'share': candidate.remote_path,
                                                         'reason': f'{candidate.size} bytes matches rejected audio'})
                available = [choice for choice in available if choice[0] in track['candidates']]
                choices = [choice for choice in choices if choice[0] in track['candidates']]
            plan = sync.soulseek_search_plan(track['item'])
            history = track.get('query_history')
            if history is None:
                old_query = sync.soulseek_query(track['item'])
                history = {old_query: {'outcome': 'Earlier checkpoint'}} if track['queries_done'] else {}
                track['query_history'] = history
            if quick:
                available = [row for row in available if row[2].free_slot is not False and
                             (row[2].free_slot is True or not row[2].queue_length)]
            track['available_now'] = any(c.free_slot is True for _, _, c in available)
            query = plan.next_query(history, (choice[2] for choice in (available if quick else choices)))
            if query and len(active_attempts) < sync.MAX_SOURCE_ATTEMPTS and (not active_attempts or query in plan.core or not available):
                if not searching:
                    self._start_search(track, query)
                    searching = bool(track.get('search'))
            elif available and len(active_attempts) < sync.MAX_SOURCE_ATTEMPTS:
                if not transfer_slot:
                    continue
                key, entry, candidate = min(available, key=lambda row: (
                    sync.candidate_username(row[2]).casefold() in slow_peers,
                    row[2].queue_length if order == QUEUE_SHORTEST and row[2].queue_length is not None else
                    -(row[2].upload_speed or 0) if order == QUEUE_FASTEST else 0,
                    sync.candidate_rank(row[2])))
                self._submit(track, key, entry, candidate, self.clock())
                if track.get('transfer'):
                    peers[sync.candidate_username(candidate).casefold()] += 1
                    shares.add(key)
            elif quick:
                track.update(quick_done=True, quick_deferred=bool(choices),
                             reason='Deferred queue' if choices else 'No immediate source found')
            elif not choices or len(active_attempts) >= sync.MAX_SOURCE_ATTEMPTS:
                self._finish_candidates(track, bool(plan.core), len(active_attempts))
            if track.get('search') or track.get('transfer'):
                active += 1
                admitted.add(song_key(track))

    def _finish_candidates(self, track, has_query, attempts):
        if not has_query:
            track.update(status='failed', reason='No usable artist and song title')
        elif track.get('compared'):
            comparison = track.pop('compared')
            track.update(status='review', reason=comparison['alignment'], verified=comparison)
            self.save()
        else:
            last_attempt = track['attempts'][-1].get('reason', track['reason']) if track['attempts'] else track['reason']
            reason = ('Candidate attempt limit reached.' if attempts >= sync.MAX_SOURCE_ATTEMPTS else
                      'Search exhausted — no improvement found.' if attempts else 'No eligible Soulseek source.')
            summary = track.get('search_summary', {})
            if not attempts and summary.get('version_rejected'):
                count = summary['version_rejected']
                reason += f' {count} share(s) rejected for release or version mismatch.'
            track.update(status='deferred', reason=f'{reason} {last_attempt}'.strip())

    def _start_search(self, track, query):
        if not track.get('original'):
            try:
                with sync.runtime.use_tools(self.cfg.get('tools', {})):
                    track['original'] = audio.check_original(track)
            except (OSError, RuntimeError, ValueError) as exc:
                track.update(status='failed', reason=str(exc))
                return
            track['item']['seconds'] = track['original']['duration']
        now = self.clock()
        if now < self.state['ends']:
            self._search(track, query, now)

    def snapshot(self):
        state = {k: v for k, v in self.state.items() if k != 'tracks'}
        state['awaiting_resume'] = self.awaiting_resume
        state['queue_progress'] = self.queue_progress()
        tracks = []
        for track in self.state['tracks']:
            row = {k: track[k] for k in ('id', 'item', 'path', 'status', 'reason', 'verified', 'action',
                                        'manual_request', 'automatic_request', 'current_format', 'current_kbps',
                                        'current_quality', 'current_duration', 'estimated_source_kbps', 'quality_confidence',
                                        'priority', 'priority_name', 'priority_evidence', 'original', 'alternate_path',
                                        'bitrate_method', 'quick_deferred', 'available_now') if k in track}
            if track.get('compared'):
                row['compared'] = track['compared']
            row['attempt_count'] = len(track['attempts'])
            if track.get('transfer'):
                op = track['transfer']
                row['transfer'] = {k: op[k] for k in ('peer', 'submitted', 'began', 'last_progress', 'bytes', 'speed')
                                   if k in op}
                row['transfer']['size'] = op['candidate'].get('size')
                row['transfer']['wait_limit'] = self._candidate_wait(op)
            tracks.append(row)
        return json.loads(json.dumps({**state, 'tracks': tracks}))

    def queue_progress(self):
        tracks = self.state['tracks']
        return {
            'searched': sum(bool(t.get('queries_done') or t.get('query_history')) for t in tracks),
            'immediate': sum((t.get('verified') or {}).get('schedule_pass') == 1 and
                             t['status'] in ('review', 'upgraded') for t in tracks),
            'waiting': sum(t['status'] == 'waiting' or (t['status'] == 'pending' and bool(t.get('quick_deferred')))
                           for t in tracks),
            'ready': sum(t['status'] == 'review' and bool(t['verified'].get('applicable')) for t in tracks),
            'no_upgrade': sum(t['status'] in ('deferred', 'failed') or
                              (t['status'] == 'review' and not t['verified'].get('applicable')) for t in tracks),
        }

    def report(self):
        tracks = self.state['tracks']
        counts = Counter(t['status'] for t in tracks)
        verified_passes = Counter(t['verified'].get('schedule_pass') for t in tracks
                                  if t['status'] in ('review', 'upgraded') and t['verified'].get('applicable'))
        report = {
            'session': self.state['id'], 'scope': self.state['scope'], 'configuration': self.state['settings'],
            'queue_order': self.state.get('order', QUEUE_AUTO),
            'replacement_approval': 'manual only',
            'immediate_upgrades': verified_passes[1],
            'queue_pass_upgrades': verified_passes[2],
            'eligible': self.state.get('eligible_count', len(tracks)), 'selected': len(tracks),
            'counts': dict(counts), 'total_bytes': sum(a['bytes'] for t in tracks for a in t['attempts']),
            'duration_seconds': self.state.get('ended', self.clock()) - self.state['window_start'],
            'remaining_for_future_session': [t['path'] for t in tracks if t['status'] not in ('upgraded', 'review', 'canceled')],
            'tracks': tracks,
        }
        sync.REPORT_DIR.mkdir(parents=True, exist_ok=True)
        path = sync.REPORT_DIR / f'overnight_{self.state["id"]}.json'
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
        tmp.replace(path)
        csv_path = path.with_suffix('.csv')
        tmp = csv_path.with_suffix('.csv.tmp')
        with tmp.open('w', newline='', encoding='utf-8-sig') as stream:
            writer = csv.writer(stream)
            writer.writerow(('Artist', 'Title', 'Playlists', 'State', 'Reason', 'Original quality',
                             'Replacement quality', 'Quality assessment', 'Alignment status',
                             'Comparison decision', 'Candidate history', 'Duration difference (ms)', 'Audio offset (ms)', 'Attempts', 'Local file', 'Request type', 'Current quality',
                             'Source', *sync.DOWNLOAD_TIMING,
                             'Playlist elapsed seconds'))
            for track in tracks:
                verified = track.get('verified') or track.get('compared') or {}
                timing = verified.get('timing', {})
                initial = verified.get('initial_timing', {})
                def milliseconds(field):
                    value = initial.get(field)
                    return round(value*1000, 3) if value is not None else ''
                writer.writerow((track['item']['artist'], track['item']['title'], ', '.join(track['playlists']),
                                 track['status'], track['reason'], verified.get('original', track.get('original', '')),
                                 verified.get('replacement', ''),
                                 verified.get('quality_comparison', {}).get('assessment', ''),
                                 verified.get('timing_alignment', {}).get('status', ''),
                                 verified.get('decision', ''),
                                 json.dumps(track['attempts'], ensure_ascii=False), milliseconds('duration_delta'),
                                 milliseconds('offset'), len(track['attempts']), track['path'],
                                 MANUAL_REQUEST if track.get('manual_request') else 'Automatic',
                                 track.get('current_quality', ''), 'Soulseek' if timing else '',
                                 *(timing.get(key) for key in sync.DOWNLOAD_TIMING),
                                 report['duration_seconds']))
        tmp.replace(csv_path)
        self.state['report'] = str(path)
        self.save()
        return path
