import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import overnight_audio as audio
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
        return copy.deepcopy(self.result)

    def download(self, source_job, share, folder):
        reply = self._add('song', self.snapshots[source_job]['summary']['workflowId'], source_job)
        self.snapshots[reply['jobId']]['payload'].update(transferState='Queued, Remotely')
        if self.lose_reply:
            self.lose_reply = False
            raise TimeoutError('response lost')
        return reply

    def cancel(self, job_id):
        self.cancellations.append(job_id)
        self.terminal(job_id, 'Cancelled')

    def terminal(self, job_id, outcome='Succeeded', **payload):
        self.snapshots[job_id]['summary'].update(terminalOutcome=outcome, lifecycleState='Terminal')
        self.snapshots[job_id]['payload'].update(payload)


class OvernightTests(unittest.TestCase):
    def setUp(self):
        base = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(base).resolve()
        self.enterContext(patch.multiple(sync, DATA=self.root, DATABASE=self.root / 'audit.sqlite3',
                                         REPORT_DIR=self.root / 'reports'))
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

    def start(self, tracks=None, verifier=audio.verify, **settings):
        state = overnight.create_session(tracks or [self.track], ['Playlist'], overnight.Settings(**settings),
                                         'http://127.0.0.1:5030', self.now)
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

    def test_provenance_and_successful_upgrade_exclusion(self):
        def audit(source, path=self.original, **kwargs):
            sync.record(source_ref='https://youtu.be/abcdefghijk', item_name='Playlist',
                        source_artist='Artist', source_title='Title', output_file=str(path),
                        status='PASS_BASIC_SCREEN', audio_source=source, **kwargs)
        other = self.root / 'soulseek.mp3'
        other.write_bytes(b'other')
        audit(None, other, source_file='soulseek-transfer')
        audit(audio.YOUTUBE)
        audit(None)  # A summary recheck must retain recorded provenance.
        self.assertEqual([row['path'] for row in audio.eligible_tracks(self.cfg)], [str(self.original)])
        audit(audio.UPGRADE, source_file='overnight staging')
        self.assertEqual(audio.eligible_tracks(self.cfg), [])

    def test_shared_matching_with_missing_mix_label_and_shorter_rejection(self):
        item = {**self.track['item'], 'title': 'Title (Extended Mix)'}
        share = r'Artist\15 - Title [Example Records] 124 BPM.flac'
        self.assertEqual(audio.assess(item, candidate(share=share, seconds=238), 3), '')
        self.assertIn('shorter', audio.assess(item, candidate(seconds=236), 3))
        self.assertIn('identity differs', audio.assess(item, candidate(share='Artist - Title (DJ Remix).flac'), 3))
        self.assertIn('longer', audio.assess(item, candidate(seconds=340), 3))

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_reconcile_lost_submission_and_preserve_long_queue(self, _):
        scheduler = self.start()
        self.tick(scheduler)
        self.daemon.lose_reply = True
        track = self.tick(scheduler)
        self.assertNotIn('job', track['transfer'])
        scheduler = self.open(self.store.latest())
        track = self.tick(scheduler)
        self.assertEqual(track['status'], 'queued')
        track = self.tick(scheduler, 3600)
        self.assertEqual(track['status'], 'queued')
        self.assertEqual(self.daemon.submissions, 2)

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_active_download_protected_by_byte_progress_and_drain(self, _):
        scheduler = self.start(hours=.1)
        self.tick(scheduler)
        track = self.tick(scheduler)
        job = track['transfer']['job']
        for size in (1, 2, 3):
            self.daemon.snapshots[job]['payload'].update(transferState='InProgress', bytesTransferred=size)
            track = self.tick(scheduler, 200)
            self.assertEqual(track['status'], 'downloading')
        self.assertEqual(scheduler.state['mode'], 'draining')
        self.assertEqual(self.daemon.cancellations, [])
        self.tick(scheduler, 300)
        self.assertEqual(self.daemon.cancellations, [job])
        self.tick(scheduler)
        self.assertIn('inactivity', track['reason'])
        self.assertEqual(scheduler.state['mode'], 'ended')

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_candidate_quality_rejection_can_try_another(self, _):
        self.daemon.result.append(candidate(peer='spare'))
        def verifier(track, share, *args):
            if share.username == 'peer':
                raise ValueError('Spectral cutoff')
            return {'quality': 'Passed', 'staged': str(self.root / 'verified.mp3')}
        scheduler = self.start(verifier=verifier)
        self.tick(scheduler)
        track = self.tick(scheduler)
        for peer in ('peer', 'spare'):
            op = track['transfer']
            self.assertEqual(op['peer'], peer)
            self.daemon.terminal(op['job'], downloadSource='Soulseek', resolvedUsername=peer,
                                 resolvedFilename=op['candidate']['share_path'], downloadPath='/staged')
            self.tick(scheduler)
            self.tick(scheduler)
            scheduler.verifying[track['id']].result(timeout=1) if peer == 'spare' else None
            if peer == 'peer':
                with self.assertRaisesRegex(ValueError, 'Spectral cutoff'):
                    scheduler.verifying[track['id']].result(timeout=1)
            self.tick(scheduler)
        self.assertEqual(track['status'], 'review')
        self.assertEqual([a['result'] for a in track['attempts']], ['rejected', 'verified'])
        self.assertEqual(self.original.read_bytes(), b'original')


if __name__ == '__main__':
    unittest.main()
