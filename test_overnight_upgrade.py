import copy
import csv
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import overnight_audio as audio
import overnight_gui as gui
import overnight_upgrade as overnight
import soulseek_dj_sync as sync


def candidate(peer='peer', share='Artist - Title.flac', seconds=240, **kwargs):
    return sync.Candidate(seconds, peer + '/' + share, share.replace('\\', '/').split('/')[-1],
                          Path(share).suffix, 'artist title', username=peer, share_path=share, **kwargs)


class Daemon:
    def __init__(self):
        self.generation = 'daemon-1'
        self.snapshots = {}
        self.result = [candidate()]
        self.submissions = 0
        self.cancellations = []
        self.lose_reply = False
        self.delay_cancel = False

    def identity(self):
        return self.generation

    def jobs(self, workflow):
        return [v['summary'] for v in self.snapshots.values() if v['summary']['workflowId'] == workflow]

    def job(self, job_id):
        return self.snapshots.get(job_id)

    def _add(self, kind, workflow, source=None):
        self.submissions += 1
        summary = {'jobId': str(self.submissions), 'kind': kind, 'workflowId': workflow, 'sourceJobId': source,
                   'terminalOutcome': 'None', 'lifecycleState': 'Running'}
        self.snapshots[summary['jobId']] = {'summary': summary, 'payload': {}}
        return summary

    def search(self, query, workflow):
        reply = self._add('search', workflow)
        self.terminal(reply['jobId'])
        return reply

    def results(self, job_id, query):
        return copy.deepcopy(self.result(query) if callable(self.result) else self.result)

    def download(self, source_job, share, folder):
        reply = self._add('song', self.snapshots[source_job]['summary']['workflowId'], source_job)
        self.snapshots[reply['jobId']]['payload'].update(transferState='Queued, Remotely')
        if self.lose_reply:
            self.lose_reply = False
            raise TimeoutError('response lost')
        return reply

    def cancel(self, job_id):
        self.cancellations.append(job_id)
        if not self.delay_cancel:
            self.terminal(job_id, 'Cancelled')

    def terminal(self, job_id, outcome='Succeeded', **payload):
        self.snapshots[job_id]['summary'].update(terminalOutcome=outcome, lifecycleState='Terminal')
        self.snapshots[job_id]['payload'].update(payload)


class OvernightTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        settings = patch.multiple(sync, DATA=self.root, DATABASE=self.root / 'audit.sqlite3',
                                  CONFIG_FILE=self.root / 'config.json', REPORT_DIR=self.root / 'reports')
        settings.start()
        self.addCleanup(settings.stop)
        self.original = self.root / 'song.mp3'
        self.original.write_bytes(b'original')
        self.cfg = {**sync.default_config(), 'output_dir': str(self.root),
                    'playlists': [{'name': 'Playlist', 'url': 'playlist-url'}]}
        self.track = {'path': str(self.original), 'fingerprint': sync.fingerprint(self.original),
                      'item': {'artist': 'Artist', 'title': 'Title', 'uri': 'song:1', 'seconds': 240},
                      'playlists': ['Playlist'], 'source': audio.YOUTUBE}
        self.now = 10000
        self.daemon = Daemon()
        self.store = overnight.Store(self.root / 'overnight')

    def start(self, tracks=None, verifier=audio.verify, schedule_pass=2, **settings):
        state = overnight.create_session(tracks or [self.track], ['Playlist'], overnight.Settings(**settings),
                                         'http://127.0.0.1:5030', self.now)
        state['schedule_pass'] = schedule_pass
        return self.open(state, verifier)

    def open(self, state, verifier=audio.verify):
        instance = overnight.Scheduler(self.store, state, self.cfg, backend=self.daemon, clock=lambda: self.now,
                                       verifier=verifier)
        self.addCleanup(instance.close)
        return instance

    def tick(self, scheduler, increment=5):
        self.now += increment
        scheduler.tick()
        return scheduler.state['tracks'][0]

    def test_quality_selection_prefers_current_measurements_to_provenance(self):
        import overnight_quality as quality
        clean = self.root / 'Clean - High Bitrate.mp3'
        low = self.root / 'Artist - Needs Better Source.m4a'
        clean.write_bytes(b'high')
        low.write_bytes(b'low')
        sync.record(source_ref='https://youtu.be/abcdefghijk', item_name='Playlist',
                    source_artist='Clean', source_title='High Bitrate', output_file=str(clean),
                    status='PASS_BASIC_SCREEN', audio_source=audio.YOUTUBE)
        def measure(path):
            bitrate = 128 if path == low else 269
            return {'metadata': {'kbps': bitrate, 'codec': 'aac' if path == low else 'mp3', 'duration': 233},
                    'tags': {}, 'issues': [], 'spectrum': {}, 'status': 'Decoded successfully'}
        with patch.object(quality, 'analyze', side_effect=measure):
            eligible = audio.eligible_tracks(self.cfg)
        self.assertEqual([row['path'] for row in eligible], [str(low)])
        self.assertEqual(eligible[0]['current_kbps'], 128)

    def test_shared_matching_with_missing_mix_label_and_shorter_rejection(self):
        item = {**self.track['item'], 'title': 'Title (Extended Mix)'}
        share = r'Artist\15 - Title [Example Records] 124 BPM.flac'
        self.assertEqual(audio.assess(item, candidate(share=share, seconds=238), 3), '')
        self.assertIn('shorter', audio.assess(item, candidate(seconds=236), 3))
        self.assertIn('identity differs', audio.assess(item, candidate(share='Artist - Title (DJ Remix).flac'), 3))
        self.assertIn('longer', audio.assess(item, candidate(seconds=340), 3))

    def transfer(self, scheduler):
        for _ in range(4):
            track = self.tick(scheduler)
            if 'transfer' in track:
                break
        return track, track['transfer']['job']

    def progress(self, job, received):
        self.daemon.snapshots[job]['payload'].update(transferState='InProgress', bytesTransferred=received)

    def completed(self, track, filename='/staged'):
        operation = track['transfer']
        self.daemon.terminal(operation['job'], downloadSource='Soulseek', resolvedUsername=operation['peer'],
                             resolvedFilename=operation['candidate']['share_path'], downloadPath=filename)

    @patch.object(audio, 'check_original', return_value={'duration': 249})
    def test_aggregates_core_queries_before_submitting_exact_selected_share(self, _):
        from test_soulseek_multi_query import BADMAN, BADMAN_QUERIES, PREFERRED
        self.track['item'] = BADMAN.copy()
        first, full, broad = BADMAN_QUERIES
        calls = []

        def results(query):
            calls.append(query)
            if query == first:
                return [candidate(peer='preferred', share=PREFERRED, seconds=249, free_slot=True, upload_speed=11)]
            if query == full:
                return [candidate(peer='preferred', share=PREFERRED, seconds=249, free_slot=True, upload_speed=9),
                        candidate(peer='alternate', share=PREFERRED, seconds=249, free_slot=True)]
            return [candidate(peer='wrong', share='Ragga Twins - Badman (Frisk Remix).flac', seconds=249),
                    candidate(peer='direct', share='Ragga Twins - Badman (Skrillex Remix).mp3', seconds=249)]

        self.daemon.result = results
        scheduler = self.start()
        for _ in range(3):
            track = self.tick(scheduler)
            self.assertNotIn('transfer', track)
        track = self.tick(scheduler)
        self.assertEqual(calls, [first, full, broad])
        self.assertEqual(track['transfer']['peer'], 'preferred')
        self.assertEqual(track['transfer']['source_job'], '1')
        self.assertEqual(tuple(track['transfer']['candidate']['queries']), (first, full))
        self.assertEqual(track['search_summary'], {'unique_shares': 4, 'version_rejected': 1, 'eligible_flac': 2})

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_reconcile_lost_submission_and_preserve_waiting_job(self, _):
        scheduler = self.start(candidate_wait=1800)
        self.tick(scheduler)
        self.daemon.lose_reply = True
        track = self.tick(scheduler)
        self.assertNotIn('job', track['transfer'])
        scheduler = self.open(self.store.latest())
        track = self.tick(scheduler)
        job = track['transfer']['job']
        self.tick(scheduler, 1700)
        self.assertEqual(track['status'], 'waiting')
        self.assertEqual(track['transfer']['job'], job)
        self.assertEqual(self.daemon.submissions, 2)

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_wait_measures_first_bytes_and_fallback_waits_for_cancellation(self, _):
        self.daemon.result.append(candidate(peer='spare'))
        self.daemon.delay_cancel = True
        scheduler = self.start(candidate_wait=30)
        track, job = self.transfer(scheduler)
        self.daemon.snapshots[job]['payload'].update(transferState='InProgress', bytesTransferred=0)
        self.tick(scheduler, 29)
        self.assertEqual(track['status'], 'waiting')
        self.assertFalse(self.daemon.cancellations)
        self.tick(scheduler, 1)
        self.assertEqual(self.daemon.cancellations, [job])
        self.assertEqual(track['transfer']['job'], job)
        self.tick(scheduler, 2)
        self.assertEqual(len(track['attempts']), 1)
        self.daemon.terminal(job, 'Cancelled')
        self.tick(scheduler, 1)
        self.assertEqual(track['transfer']['peer'], 'spare')
        self.assertIn('first download bytes', track['attempts'][0]['reason'])
        self.assertFalse(Path(track['attempts'][0]['stage']).exists())

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_permanent_failure_falls_back_immediately_and_exhaustion_defers(self, _):
        self.daemon.result.append(candidate(peer='spare'))
        scheduler = self.start()
        track, job = self.transfer(scheduler)
        self.daemon.snapshots[job]['summary']['failureReason'] = 'AllDownloadsFailed'
        self.daemon.terminal(job, 'Failed')
        self.tick(scheduler, 1)
        self.assertEqual(track['transfer']['peer'], 'spare')
        self.daemon.terminal(track['transfer']['job'], 'Failed')
        for _ in range(10):
            self.tick(scheduler)
        self.assertEqual(track['status'], 'deferred')
        self.assertEqual([a['peer'] for a in track['attempts']], ['peer', 'spare'])
        self.assertFalse(self.daemon.cancellations)

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_active_download_protected_by_new_bytes_and_drain(self, _):
        scheduler = self.start(hours=.1, candidate_wait=60)
        track, job = self.transfer(scheduler)
        for size in (1, 2, 3):
            self.progress(job, size)
            self.tick(scheduler, 200 if size > 1 else 30)
            self.assertEqual(track['status'], 'downloading')
        self.assertEqual(scheduler.state['mode'], 'draining')
        self.assertFalse(self.daemon.cancellations)
        self.progress(job, 2)  # A regressed byte count cannot extend the inactivity deadline.
        self.tick(scheduler, 100)
        self.progress(job, 3)
        self.tick(scheduler, 200)
        self.assertEqual(self.daemon.cancellations, [job])
        self.tick(scheduler)
        self.assertIn('inactivity', track['reason'])
        self.assertEqual(scheduler.state['mode'], 'ended')

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_candidate_quality_rejection_can_try_another(self, _):
        self.daemon.result = [candidate(peer='peer', size=100), candidate(peer='repeat', size=100),
                              candidate(peer='spare', size=101)]

        def verifier(track, share, *args):
            if share.username == 'peer':
                sync.require_soulseek_quality(track['item'], share, {'status': 'FAIL', 'codes': ['truncation'],
                                                                  'reason': 'Truncated audio'})
            return {'quality': 'Passed', 'staged': str(self.root / 'verified.mp3'), 'applicable': True,
                    'aligned': True, 'candidate': {'codec': 'flac'},
                    'alignment': 'Better quality found — ready for approval'}

        scheduler = self.start(verifier=verifier)
        track, _ = self.transfer(scheduler)
        for peer in ('peer', 'spare'):
            self.assertEqual(track['transfer']['peer'], peer)
            self.completed(track)
            self.tick(scheduler)
            self.assertEqual(track['status'], 'verifying')
            self.tick(scheduler)
            _, future = scheduler.verifying
            if peer == 'peer':
                with self.assertRaisesRegex(sync.AudioIntegrityFailure, 'Truncated audio'):
                    future.result(timeout=1)
            else:
                future.result(timeout=1)
            self.tick(scheduler)
        self.assertEqual(track['status'], 'review')
        self.assertEqual([a['result'] for a in track['attempts']], ['rejected', 'verified'])
        self.assertEqual(self.original.read_bytes(), b'original')

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_ready_peer_has_shorter_wait_and_active_bytes_extend_it(self, _):
        self.daemon.result = [candidate(free_slot=True), candidate(peer='queued', free_slot=False)]
        scheduler = self.start()
        track, job = self.transfer(scheduler)
        self.tick(scheduler, 19)
        self.assertEqual(track['status'], 'waiting')
        self.progress(job, 40)
        self.tick(scheduler, 1)
        self.tick(scheduler, 25)
        self.assertEqual(track['status'], 'downloading')
        self.assertEqual(self.daemon.cancellations, [])

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_playable_suspicious_mp3_does_not_end_candidate_evaluation(self, _):
        self.daemon.result = [candidate(peer='ready', share='Artist - Title.mp3', bitrate=320, free_slot=True),
                              candidate(peer='lossless', free_slot=False, upload_speed=0.03)]

        def verifier(track, share, incoming, stage, work, cfg, tolerance):
            lossless = share.extension == '.flac'
            return {'quality': 'Measured audio', 'staged': str(incoming), 'applicable': lossless,
                    'aligned': lossless, 'candidate': {'codec': 'flac' if lossless else 'mp3'},
                    'quality_comparison': {'assessment': 'Likely improvement' if lossless else 'Uncertain'},
                    'alignment': 'Compatible' if lossless else 'Suspected low-bitrate source'}

        scheduler = self.start(verifier=verifier)
        track, _ = self.transfer(scheduler)
        source_job = track['transfer']['source_job']
        for peer in ('ready', 'lossless'):
            self.assertEqual(track['transfer']['peer'], peer)
            self.assertEqual(track['transfer']['source_job'], source_job)
            self.completed(track)
            self.tick(scheduler)
            self.tick(scheduler)
            scheduler.verifying[1].result(timeout=1)
            self.tick(scheduler)
        self.assertEqual(track['status'], 'review')
        self.assertEqual(track['verified']['candidate']['codec'], 'flac')
        self.assertEqual([a['result'] for a in track['attempts']], ['compared', 'verified'])
        self.assertNotIn('action', track)
        self.assertEqual(self.original.read_bytes(), b'original')

    def test_ranking_uses_match_quality_slot_and_speed(self):
        shares = [candidate(peer='weak', score=.86, free_slot=True, upload_speed=10),
                  candidate(peer='waiting', score=1, free_slot=False, upload_speed=5),
                  candidate(peer='mp3', share='Artist - Title.mp3', score=1, free_slot=True),
                  candidate(peer='slow', score=1, free_slot=True, upload_speed=1),
                  candidate(peer='fast', score=1, free_slot=True, upload_speed=2)]
        ordered = sorted(shares, key=sync.candidate_rank)
        self.assertEqual([share.username for share in ordered], ['fast', 'slow', 'mp3', 'weak', 'waiting'])

    def distinct_songs(self, *peers):
        tracks, candidates = [], {}
        for index, peer in enumerate(peers):
            title = f'Title {index}'
            path = self.root / f'{index}.mp3'
            path.write_bytes(b'original')
            tracks.append({**self.track, 'path': str(path), 'fingerprint': sync.fingerprint(path),
                           'item': {**self.track['item'], 'title': title, 'uri': f'song:{index}'}})
            candidates[title.casefold()] = [candidate(peer=peer, share=f'Artist - {title}.flac')]
        self.daemon.result = lambda query: next((shares for title, shares in candidates.items() if title in query), [])
        return tracks

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_first_pass_searches_later_tracks_before_admitting_queued_peer(self, _):
        tracks = self.distinct_songs('queued', 'ready')
        results = self.daemon.result
        def shares(query):
            candidates = results(query)
            for share in candidates:
                share.free_slot = share.username == 'ready'
                share.queue_length = 0 if share.free_slot else 20
            return candidates
        self.daemon.result = shares
        runner = self.start(tracks=tracks, schedule_pass=1, concurrent_songs=2)
        first, second = runner.state['tracks']
        for _ in range(20):
            self.tick(runner, 1)
            if second.get('transfer'):
                self.progress(second['transfer']['job'], 150)
                break
        self.assertNotIn('transfer', first)
        self.assertEqual(second['transfer']['schedule_pass'], 1)
        self.assertTrue(first['quick_done'])
        for _ in range(8):
            self.tick(runner, 1)
            if first.get('transfer'):
                break
        self.assertEqual(runner.state['schedule_pass'], 2)
        self.assertEqual(first['transfer']['schedule_pass'], 2)
        self.assertEqual(second['status'], 'downloading')
        self.assertFalse(self.daemon.cancellations)

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_first_pass_searches_while_the_only_transfer_slot_is_busy(self, _):
        tracks = self.distinct_songs('first', 'later')
        runner = self.start(tracks=tracks, schedule_pass=1, concurrent_songs=1)
        first, later = runner.state['tracks']
        for _ in range(12):
            self.tick(runner, 1)
            if first.get('transfer'):
                break
        self.progress(first['transfer']['job'], 123)
        for _ in range(12):
            self.tick(runner, 1)
            if later.get('candidates'):
                break
        self.assertTrue(later['candidates'])
        self.assertNotIn('transfer', later)
        self.assertEqual(first['status'], 'downloading')
        self.assertFalse(self.daemon.cancellations)
        self.assertEqual(runner.queue_progress()['searched'], 2)

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_peer_cap_does_not_block_independent_songs(self, _):
        scheduler = self.start(tracks=self.distinct_songs('same', 'Same', 'SAME', 'other'), concurrent_songs=4)
        tracks = scheduler.state['tracks']
        for _ in range(13):
            self.tick(scheduler)
        self.assertEqual([t.get('transfer', {}).get('peer') for t in tracks], ['same', 'Same', None, 'other'])
        job = tracks[0]['transfer']['job']
        self.progress(job, 42)
        self.tick(scheduler)
        self.assertEqual(tracks[0]['status'], 'downloading')
        self.assertEqual(tracks[3]['status'], 'waiting')
        self.daemon.terminal(job, 'Failed')
        self.tick(scheduler)
        self.assertEqual(tracks[2]['transfer']['peer'], 'SAME')

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_one_outstanding_attempt_for_duplicate_song(self, _):
        tracks = self.distinct_songs('same', 'other')
        tracks[1]['item']['uri'] = tracks[0]['item']['uri']
        scheduler = self.start(tracks=tracks)
        for _ in range(6):
            self.tick(scheduler)
        self.assertEqual(self.daemon.submissions, 2)

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_live_concurrency_changes_only_gate_admission(self, _):
        scheduler = self.start(tracks=self.distinct_songs('one', 'two', 'three', 'four'), concurrent_songs=1)
        tracks = scheduler.state['tracks']
        self.transfer(scheduler)
        for _ in range(3):
            self.tick(scheduler)
        self.assertEqual([t['status'] for t in tracks], ['waiting', 'pending', 'pending', 'pending'])
        scheduler.configure(overnight.Settings(concurrent_songs=3))
        for _ in range(7):
            self.tick(scheduler)
        jobs = [t['transfer']['job'] for t in tracks[:3]]
        scheduler.configure(overnight.Settings(concurrent_songs=1))
        self.tick(scheduler)
        self.assertEqual([t['transfer']['job'] for t in tracks[:3]], jobs)
        self.assertFalse(self.daemon.cancellations)
        self.daemon.terminal(jobs[1], 'Failed')
        self.tick(scheduler)
        self.assertEqual(tracks[3]['status'], 'pending')
        self.assertEqual(self.store.latest()['settings']['concurrent_songs'], 1)

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_live_wait_and_inactivity_use_original_timestamps(self, _):
        self.daemon.result.append(candidate(peer='spare'))
        scheduler = self.start(candidate_wait=60, inactivity=60)
        track, job = self.transfer(scheduler)
        submitted = track['transfer']['submitted']
        self.tick(scheduler, 40)
        scheduler.configure(overnight.Settings(candidate_wait=120, inactivity=60))
        self.tick(scheduler, 30)
        self.assertEqual(track['transfer']['submitted'], submitted)
        self.assertFalse(self.daemon.cancellations)
        scheduler.configure(overnight.Settings(candidate_wait=69, inactivity=60))
        self.tick(scheduler, 0)
        self.assertEqual(self.daemon.cancellations, [job])
        self.tick(scheduler)
        next_job = track['transfer']['job']
        self.progress(next_job, 1)
        self.tick(scheduler)
        last = track['transfer']['last_progress']
        self.tick(scheduler, 40)
        scheduler.configure(overnight.Settings(candidate_wait=69, inactivity=120))
        self.tick(scheduler, 30)
        self.assertEqual(track['transfer']['last_progress'], last)
        self.assertEqual(self.daemon.cancellations, [job])
        scheduler.configure(overnight.Settings(candidate_wait=69, inactivity=69))
        self.tick(scheduler, 0)
        self.assertEqual(self.daemon.cancellations, [job, next_job])

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_live_duration_expires_waiting_jobs_and_drains_active(self, _):
        scheduler = self.start(tracks=self.distinct_songs('one', 'two'), hours=1)
        tracks = scheduler.state['tracks']
        self.transfer(scheduler)
        for _ in range(3):
            self.tick(scheduler)
        jobs = [t['transfer']['job'] for t in tracks]
        self.progress(jobs[0], 1)
        self.tick(scheduler)
        started = scheduler.state['started']
        scheduler.configure(overnight.Settings(hours=15 / 3600))
        self.assertEqual(scheduler.state['ends'], started + 15)
        self.tick(scheduler)
        self.assertEqual(scheduler.state['mode'], 'draining')
        self.assertEqual(self.daemon.cancellations, [jobs[1]])
        self.assertEqual(tracks[0]['status'], 'downloading')
        self.tick(scheduler)
        self.assertEqual(tracks[1]['status'], 'paused')
        scheduler.configure(overnight.Settings(hours=2))
        self.tick(scheduler)
        self.assertEqual(scheduler.state['mode'], 'running')
        self.assertEqual(scheduler.state['ends'], started + 7200)
        self.assertEqual(tracks[0]['transfer']['job'], jobs[0])

    def test_validation_and_gui_settings_persistence(self):
        for settings in ({'candidate_wait': 0}, {'candidate_wait': float('nan')}, {'hours': 200},
                         {'hours': True}, {'inactivity': -5}, {'inactivity': float('inf')},
                         {'concurrent_songs': 1.5}, {'concurrent_songs': False}, {'concurrent_songs': 101}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                overnight.Settings(**settings)
        settings = overnight.Settings(candidate_wait=600, concurrent_songs=33, hours=9, inactivity=600)
        sync.config_save(self.cfg)
        gui.OvernightWindow.persist_settings(None, settings)
        saved = sync.config_load()
        self.assertEqual(gui.saved_settings(saved), settings)
        self.assertEqual(saved['playlists'], self.cfg['playlists'])
        self.assertEqual(gui.saved_settings({overnight.SETTINGS_KEY: {'hours': -1}}), overnight.Settings())

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_pause_resume_stop_preserve_existing_job_and_report(self, _):
        scheduler = self.start(tracks=self.distinct_songs('one', 'two'), concurrent_songs=1, candidate_wait=600)
        track, job = self.transfer(scheduler)
        scheduler.pause()
        self.tick(scheduler, 300)
        self.assertEqual(track['status'], 'waiting')
        self.assertEqual(scheduler.state['mode'], 'paused')
        restarted = self.open(self.store.latest())
        restarted.resume()
        track = self.tick(restarted)
        self.assertEqual(track['transfer']['job'], job)
        restarted.stop()
        self.tick(restarted)
        self.tick(restarted)
        self.assertEqual(restarted.state['mode'], 'ended')
        self.assertEqual(track['status'], 'paused')
        self.assertTrue(Path(restarted.state['report']).is_file())

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_restart_recovers_only_published_complete_file(self, _):
        self.daemon.result = [candidate(size=8)]
        scheduler = self.start()
        track, _ = self.transfer(scheduler)
        stage = Path(track['transfer']['stage'])
        final = stage / 'Artist - Title.flac'
        (stage / 'Artist - Title.flac.incomplete').write_bytes(b'incomple')
        final.write_bytes(b'complete')
        self.daemon.generation = 'daemon-2'
        self.daemon.snapshots.clear()
        restarted = self.open(self.store.latest())
        recovered = self.tick(restarted)
        self.assertEqual(recovered['status'], 'verifying')
        self.assertEqual(Path(recovered['incoming']), final)

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_partial_file_is_not_recovered_after_daemon_restart(self, _):
        self.daemon.result = [candidate(size=8)]
        scheduler = self.start()
        track, _ = self.transfer(scheduler)
        stage = Path(track['transfer']['stage'])
        (stage / 'Artist - Title.flac.incomplete').write_bytes(b'incomple')
        (stage / 'Artist - Title.flac').write_bytes(b'truncated')
        self.daemon.generation = 'daemon-2'
        self.daemon.snapshots.clear()
        restarted = self.open(self.store.latest())
        recovered = self.tick(restarted)
        self.assertNotEqual(recovered['status'], 'verifying')
        self.assertFalse(stage.exists())
        self.assertEqual(recovered['attempts'][0]['result'], 'failed')
        self.assertEqual(self.original.read_bytes(), b'original')

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_saved_session_waits_for_explicit_resume_after_app_restart(self, _):
        scheduler = self.start(hours=.1)
        _, job = self.transfer(scheduler)
        scheduler.stop()
        restarted = self.open(self.store.latest())
        restarted.restore()
        self.tick(restarted, 400)
        self.assertEqual(restarted.state['mode'], 'paused')
        self.assertTrue(restarted.snapshot()['awaiting_resume'])
        self.assertFalse(self.daemon.cancellations)
        restarted.resume()
        self.tick(restarted, 0)
        self.assertEqual(restarted.state['ends'], self.now + 360)
        self.assertEqual(restarted.state['tracks'][0]['transfer']['job'], job)

    def test_missing_verified_stage_returns_unfinished_song_to_work(self):
        scheduler = self.start()
        track = scheduler.state['tracks'][0]
        track.update(status='review', verified={'staged': str(self.root / 'missing.mp3')},
                     attempts=[{'key': 'peer/file', 'result': 'verified'}])
        scheduler.restore()
        self.assertEqual(track['status'], 'paused')
        self.assertNotIn('verified', track)
        self.assertEqual(track['attempts'][0]['result'], 'staging missing')
        scheduler.resume()
        self.assertEqual(track['status'], 'pending')
        self.assertEqual(self.original.read_bytes(), b'original')

    def test_legacy_checkpoints_keep_jobs_and_review_artifacts(self):
        scheduler = self.start()
        legacy = copy.deepcopy(scheduler.state)
        legacy.update(version=1, settings={'queued': 17, 'inactivity': 99, 'hours': 10, 'automatic': True,
                                          'switch_fraction': .3, 'active': 5, 'tolerance': 4})
        track = legacy['tracks'][0]
        attempt = {'key': 'peer/file', 'job': 'job-id', 'sample_bytes': 12, 'position': 30,
                   'backend': 'daemon-1', 'cancel_result': 'switched', 'cancel_reason': 'Predicted improvement'}
        track.update(status='queued', transfer=attempt, attempts=[attempt])
        review = copy.deepcopy(track)
        review.update(status='review', verified={'staged': '/example/verified.mp3'})
        legacy['tracks'].append(review)
        with self.store.connect() as db, db:
            db.execute('CREATE TABLE peers(name TEXT, metrics TEXT)')
            db.execute("INSERT INTO peers VALUES ('peer','saved history')")
        self.store.save(legacy)
        restored = self.store.latest()
        self.assertEqual(restored['settings'], {'candidate_wait': 120, 'concurrent_songs': 17,
                                                'hours': 10, 'inactivity': 99, 'effective_quality_kbps': 224})
        self.assertFalse(restored['automatic'])
        self.assertEqual(restored['tolerance'], 4)
        self.assertEqual(restored['tracks'][0]['status'], 'waiting')
        self.assertEqual(restored['tracks'][0]['transfer']['job'], 'job-id')
        self.assertEqual(restored['tracks'][0]['transfer']['bytes'], 12)
        self.assertNotIn('position', restored['tracks'][0]['transfer'])
        self.assertNotIn('cancel_reason', restored['tracks'][0]['transfer'])
        self.assertEqual(restored['tracks'][0]['candidate_backend'], 'daemon-1')
        self.assertEqual(restored['tracks'][1]['verified'], review['verified'])
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT metrics FROM peers').fetchone(), ('saved history',))

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_individual_cancellation_keeps_other_tracks(self, _):
        scheduler = self.start(tracks=self.distinct_songs('one', 'two'))
        track, _ = self.transfer(scheduler)
        scheduler.command('cancel', track['id'])
        for _ in range(3):
            self.tick(scheduler)
        self.assertEqual(track['status'], 'canceled')
        self.assertEqual(scheduler.state['tracks'][1]['status'], 'waiting')
        self.assertEqual(len(self.daemon.cancellations), 1)

    def test_dashboard_displays_observed_progress_and_wait(self):
        track = {**self.track, 'status': 'waiting', 'reason': 'Waiting for bytes', 'attempt_count': 1,
                 'transfer': {'peer': 'peer', 'submitted': self.now - 24, 'bytes': 0, 'size': 500}}
        settings = {'candidate_wait': 60}
        values = gui.track_values(track, self.now, settings)
        self.assertEqual(values[2:7], ('Queued', 'peer', '0m 24s', '0m 36s', 1))
        track['status'] = 'downloading'
        track['transfer'].update(bytes=100, last_progress=self.now - 1, speed=1024)
        values = gui.track_values(track, self.now, settings)
        self.assertEqual(values[4:9], ('', '', 1, '1.0 KiB/s', '20%'))

    @patch('overnight_quality.analyze', return_value={
        'metadata': {'kbps': 128, 'codec': 'mp3'}, 'tags': {}, 'issues': [], 'spectrum': {},
        'status': 'Decoded successfully'})
    def test_mark_manually_replaced_persists_for_the_current_files(self, _):
        other = self.root / 'second.mp3'
        other.write_bytes(b'second manual replacement')
        for path in (self.original, other):
            sync.record(status='PASS_BASIC_SCREEN', output_file=str(path), audio_source=audio.YOUTUBE,
                        source_artist='Artist', source_title=path.stem)
        controller = gui.Controller(self.cfg, store=self.store)
        try:
            while True:
                name, result = controller.events.get(timeout=4)
                if name != 'catalog_progress':
                    break
            self.assertEqual(name, 'catalog')
            tracks, _ = result
            self.assertCountEqual([track['path'] for track in tracks], [str(self.original), str(other)])
            self.original.write_bytes(b'manual replacement after the list opened')
            controller.send('mark_replaced', (str(self.original), str(other)))
            while True:
                name, result = controller.events.get(timeout=4)
                if name != 'catalog_progress':
                    break
            self.assertEqual((name, result), ('marked_replaced', ([], [])))
        finally:
            controller.send('shutdown')
            controller.thread.join(2)
        self.assertEqual(audio.eligible_tracks(self.cfg), [])
        self.assertEqual(self.original.read_bytes(), b'manual replacement after the list opened')
        self.assertEqual(other.read_bytes(), b'second manual replacement')
        self.original.write_bytes(b'a different file at the same path')
        self.assertEqual([t['path'] for t in audio.eligible_tracks(self.cfg)], [str(self.original)])

    def test_controller_discovery_is_background_and_can_shut_down(self):
        running = threading.Event()
        release = threading.Event()

        def discover(_):
            running.set()
            release.wait(2)
            return [self.track]

        controller = gui.Controller(self.cfg, store=self.store, discover=discover)
        try:
            self.assertTrue(running.wait(1))
            self.assertTrue(controller.events.empty())
            controller.send('shutdown')
            release.set()
            self.assertEqual(controller.events.get(timeout=2)[0], 'catalog')
            self.assertEqual(controller.events.get(timeout=2)[0], 'closed')
        finally:
            release.set()
            controller.send('shutdown')
            controller.thread.join(2)


if __name__ == '__main__':
    unittest.main()
