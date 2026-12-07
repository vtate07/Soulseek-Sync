"""Offline overnight verification and library publication integration tests."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import overnight_audio as audio
import overnight_library as library
import overnight_upgrade as overnight
import soulseek_dj_sync as sync
from test_overnight_upgrade import Daemon, candidate


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg and FFprobe are required')
class OvernightLibraryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cls.original = root / 'reference.mp3'
        cls.good = root / 'Artist - Title.flac'
        cls.transcode = root / 'transcode.flac'
        cover = root / 'cover.ppm'
        cover.write_bytes(b'P6\n8 8\n255\n' + b'\xff\x00\x00' * 64)
        for cutoff, path in ((16000, cls.original), (21000, cls.good)):
            graph = ('anoisesrc=r=48000:d=6:seed=412:amplitude=0.5[noise];'
                     f'sinc=r=48000:lp={cutoff}:lptaps=2047[ir];'
                     '[noise][ir]afir=gtype=none,pan=stereo|c0=c0|c1=-0.8*c0[out]')
            args = (['-c:a', 'libmp3lame', '-b:a', '320k', '-metadata', 'artist=Original Artist',
                     '-metadata', 'title=Original Title', '-metadata', 'album=Original Album',
                     '-metadata', 'DJNotes=Keep these custom tags', '-map', '0:v:0', '-c:v', 'mjpeg',
                     '-disposition:v', 'attached_pic'] if cutoff == 16000 else ['-c:a', 'flac'])
            inputs = ['-i', str(cover)] if cutoff == 16000 else []
            subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-filter_complex_threads', '1',
                            *inputs, '-filter_complex', graph, '-map', '[out]', '-t', '6', *args, str(path)],
                           check=True, timeout=20)
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', str(cls.original),
                        '-map_metadata', '-1', '-c:a', 'flac', str(cls.transcode)], check=True, timeout=20)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        settings = patch.multiple(sync, DATA=root, DATABASE=root / 'audit.sqlite3',
                                  CONFIG_FILE=root / 'config.json', REPORT_DIR=root / 'reports')
        settings.start()
        self.addCleanup(settings.stop)
        self.path = root / 'library.mp3'
        shutil.copy2(self.original, self.path)
        self.stage = root / 'stage'
        self.stage.mkdir()
        self.track = {'path': str(self.path), 'fingerprint': sync.fingerprint(self.path), 'status': 'review',
                      'item': {'artist': 'Artist', 'title': 'Title', 'uri': 'song:1', 'seconds': 6},
                      'playlists': [], 'source': audio.YOUTUBE}
        self.cfg = {**sync.default_config(), 'output_dir': str(root)}

    def verify(self, source):
        incoming = self.stage / self.good.name
        shutil.copy2(source, incoming)
        cand = candidate(seconds=6, size=incoming.stat().st_size)
        return audio.verify(self.track, cand, incoming, self.stage, self.stage / 'verified', self.cfg, 3)

    def test_manual_apply_cannot_bypass_quality_version_and_timing_checks(self):
        verified = self.verify(self.transcode)
        self.assertFalse(verified['safe'])
        self.assertFalse(verified['applicable'])
        self.assertEqual(verified['quality_comparison']['assessment'], 'No demonstrated improvement')
        self.assertTrue(Path(verified['staged']).is_file())
        verified.update(aligned=False, version_issue='Different mix', approval_blocker='Waveforms differ')
        self.track['verified'] = verified
        self.track['action'] = {'kind': 'apply', 'manual_approval': True, 'token': 'uncertain', 'previous': self.track['fingerprint']}
        with self.assertRaisesRegex(ValueError, 'compatible cue timing'):
            library.apply(self.track, lambda: None)
        self.assertEqual(self.track['status'], 'review')
        self.assertTrue(Path(verified['staged']).exists())
        self.assertEqual(library.digest(self.path), library.digest(self.original))

    def test_known_duplicate_decoded_audio_is_rejected_before_reencoding(self):
        digest = sync.pcm_sha256(self.good, 24)
        self.assertTrue(digest)
        self.track['attempts'] = [{'verification': {'source_pcm': digest}}]
        with patch.object(sync, 'handle_audio') as convert:
            with self.assertRaisesRegex(ValueError, 'Duplicate audio'):
                self.verify(self.good)
            convert.assert_not_called()
        self.assertEqual(library.digest(self.path), library.digest(self.original))

    def test_corrected_candidate_can_be_applied_at_the_same_path(self):
        source = self.stage / 'with-silent-intro.flac'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(self.good),
                        '-af', 'adelay=155:all=1', str(source)], check=True, timeout=20)
        verified = self.verify(source)
        self.assertTrue(verified['safe'], verified['alignment'])
        self.assertEqual(verified['timing_alignment']['status'], 'Compatible after verified timing correction')
        self.assertAlmostEqual(verified['initial_timing']['offset'], .155, delta=.001)
        self.assertLessEqual(abs(verified['timing_alignment']['waveform_duration_delta']), .010)
        self.assertEqual(library.digest(self.path), library.digest(self.original))
        self.track.update(verified=verified, manual_request=True,
                          action={'kind': 'apply', 'manual_approval': True, 'token': 'timing-apply', 'previous': self.track['fingerprint']})
        library.apply(self.track, lambda: None)
        self.assertEqual(self.track['status'], 'upgraded')
        self.assertTrue(self.path.is_file())
        self.assertFalse(list(self.stage.rglob('original-backup.mp3')))

    def test_verified_upgrade_preserves_tags_and_recovers_after_interruption(self):
        from mutagen.id3 import GEOB, ID3

        tags = ID3(self.path)
        tags.add(GEOB(encoding=0, mime='application/octet-stream', filename='',
                      desc='Serato Markers2', data=b'existing DJ markers'))
        tags.save(self.path)
        self.track['fingerprint'] = sync.fingerprint(self.path)
        original_hash = library.digest(self.path)
        verified = self.verify(self.good)
        self.assertTrue(verified['safe'], verified['alignment'])
        self.assertGreater(verified['replacement']['cutoff_hz'], verified['original']['cutoff_hz'])
        self.assertEqual(library.digest(self.path), original_hash)
        self.track['verified'] = verified
        self.track['action'] = {'kind': 'apply', 'manual_approval': True, 'token': 'apply-1', 'previous': self.track['fingerprint']}
        start, _ = library.tag_bounds(self.path)
        original_tags = self.path.read_bytes()[:start]
        self.assertIn(b'APIC', original_tags)
        playlist = {'name': 'Saved', 'url': 'playlist-id'}
        sync.ensure_tables()
        sync.remember_selection(playlist, self.track['item'], self.path, 'normal', True)
        # Simulate an interruption after publishing and before committing history.
        with patch.object(library, '_record', side_effect=RuntimeError('interrupted')):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                library.apply(self.track, lambda: None)
        self.assertEqual(library.digest(self.path), original_hash)
        library.apply(self.track, lambda: None)
        self.assertEqual(self.path.read_bytes()[:start], original_tags)
        self.assertEqual(library.digest(Path(self.track['publication']['backup'])), original_hash)
        self.assertEqual(ID3(self.path).getall('GEOB')[0].data, b'existing DJ markers')
        self.assertFalse(list(self.stage.rglob('original-backup.mp3')))
        self.assertEqual(self.track['status'], 'upgraded')
        with sync.db() as db:
            self.assertEqual(db.execute('SELECT fingerprint FROM playlist_selections').fetchone()[0],
                             sync.fingerprint(self.path))
        self.assertEqual(audio.eligible_tracks(self.cfg), [])

    def test_cross_format_publication_checks_references_and_rolls_back_before_retry(self):
        verified = self.verify(self.good)
        self.assertTrue(verified['applicable'])
        source = self.path.with_name('library-lossless.wav')
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(self.path), '-map', '0:a:0',
                        '-c:a', 'pcm_s16le', '-metadata', 'artist=Verified Artist', str(source)],
                       check=True, timeout=20)
        original_hash = library.digest(source)
        verified['original_hash'] = original_hash
        self.track.update(path=str(source), fingerprint=sync.fingerprint(source), verified=verified)
        self.track['action'] = {'kind': 'apply', 'manual_approval': True, 'token': 'cross-format',
                                'previous': self.track['fingerprint']}
        target = source.with_suffix('.mp3')
        with patch('duplicate_references.find_references', return_value=(['Mixxx'], [])):
            with self.assertRaisesRegex(ValueError, 'DJ library references'):
                library.apply(self.track, lambda: None)
        self.assertFalse(target.exists())
        with patch('duplicate_references.find_references', return_value=([], [])):
            with patch.object(library, '_record', side_effect=RuntimeError('history write failed')):
                with self.assertRaisesRegex(RuntimeError, 'history write failed'):
                    library.apply(self.track, lambda: None)
            self.assertEqual(library.digest(source), original_hash)
            self.assertFalse(target.exists())
            library.apply(self.track, lambda: None)
        self.assertEqual(self.track['status'], 'upgraded')
        self.assertEqual(Path(self.track['path']), target)
        self.assertFalse(source.exists())
        self.assertEqual(sync.tags(target)['artist'], 'Verified Artist')
        self.assertEqual(library.digest(Path(self.track['publication']['backup'])), original_hash)

    def test_changed_original_refuses_publication(self):
        verified = self.verify(self.good)
        self.track['verified'] = verified
        self.track['action'] = {'kind': 'apply', 'manual_approval': True, 'token': 'apply-2', 'previous': self.track['fingerprint']}
        self.path.write_bytes(b'edited by DJ')
        with self.assertRaisesRegex(RuntimeError, 'changed'):
            library.apply(self.track, lambda: None)
        self.assertEqual(self.path.read_bytes(), b'edited by DJ')

    def test_verified_session_waits_for_explicit_manual_approval(self):
        candidate_file = candidate(seconds=6, size=self.good.stat().st_size)
        daemon = Daemon()
        daemon.result = [candidate_file]
        store = overnight.Store(self.stage)
        state = overnight.create_session([self.track], ['Library'], overnight.Settings(),
                                         'http://127.0.0.1:5030', 1000, automatic=True)
        scheduler = overnight.Scheduler(store, state, self.cfg, backend=daemon, clock=lambda: 1005)
        self.addCleanup(scheduler.close)
        for _ in range(4):
            scheduler.tick()
        track = state['tracks'][0]
        operation = track['transfer']
        incoming = Path(operation['stage']) / self.good.name
        shutil.copy2(self.good, incoming)
        daemon.terminal(operation['job'], downloadSource='Soulseek', resolvedUsername=candidate_file.username,
                        resolvedFilename=candidate_file.share_path, downloadPath=str(incoming))
        scheduler.tick()
        self.assertEqual(track['status'], 'verifying')
        self.assertEqual(library.digest(self.path), library.digest(self.original))
        scheduler.tick()
        _, work = scheduler.verifying
        work.result(timeout=30)
        scheduler.tick()
        self.assertEqual(track['status'], 'review')
        self.assertEqual(library.digest(self.path), library.digest(self.original))
        self.assertNotIn('action', track)
        report = json.loads(scheduler.report().read_text())
        self.assertEqual(report['immediate_upgrades'], 1)
        self.assertEqual(report['queue_pass_upgrades'], 0)
        scheduler.awaiting_resume = True
        scheduler.command('apply', track['id'])
        scheduler.tick()
        self.assertTrue(scheduler.awaiting_resume)
        self.assertEqual(track['status'], 'upgraded')
        self.assertNotEqual(library.digest(self.path), library.digest(self.original))
        self.assertFalse(list(self.stage.rglob('original-backup.mp3')))

    def test_manual_improvement_preserves_mp3_path_and_tags(self):
        self.track.update(manual_request=True, current_quality='PASS')
        verified = self.verify(self.good)
        self.assertTrue(verified['applicable'], verified['alignment'])
        start, _ = library.tag_bounds(self.path)
        tags = self.path.read_bytes()[:start]
        self.track['verified'] = verified
        self.track['action'] = {'kind': 'apply', 'manual_approval': True, 'token': 'manual-apply', 'previous': self.track['fingerprint']}
        library.apply(self.track, lambda: None)
        self.assertTrue(self.path.is_file())
        self.assertEqual(self.path.read_bytes()[:start], tags)
        self.assertNotEqual(library.digest(self.path), library.digest(self.original))

    def test_inconclusive_manual_candidate_is_reviewable_and_never_auto_applied(self):
        sync.encode_mp3(self.good, self.path)
        before = library.digest(self.path)
        self.track.update(manual_request=True, fingerprint=sync.fingerprint(self.path))
        share = candidate(seconds=6, size=self.good.stat().st_size)
        daemon = Daemon()
        daemon.result = [share]
        store = overnight.Store(self.stage)
        state = overnight.create_session([self.track], ['Library'], overnight.Settings(),
                                         'http://127.0.0.1:5030', 1000, automatic=True,
                                         order=overnight.QUEUE_MANUAL_ONLY)
        scheduler = overnight.Scheduler(store, state, self.cfg, backend=daemon, clock=lambda: 1005)
        self.addCleanup(scheduler.close)
        for _ in range(4):
            scheduler.tick()
        track = state['tracks'][0]
        operation = track['transfer']
        incoming = Path(operation['stage']) / self.good.name
        shutil.copy2(self.good, incoming)
        daemon.terminal(operation['job'], downloadSource='Soulseek', resolvedUsername=share.username,
                        resolvedFilename=share.share_path, downloadPath=str(incoming))
        scheduler.tick()
        scheduler.tick()
        scheduler.verifying[1].result(timeout=30)
        for _ in range(6):
            scheduler.tick()
            if track['status'] == 'review':
                break
        self.assertEqual(track['status'], 'review')
        self.assertFalse(track['verified']['applicable'])
        self.assertTrue(Path(track['verified']['staged']).is_file())
        self.assertNotIn('action', track)
        self.assertEqual(library.digest(self.path), before)

    def test_manual_lossless_original_is_reviewed_at_its_existing_path(self):
        self.path = self.path.with_suffix('.flac')
        shutil.copy2(self.transcode, self.path)
        self.track.update(path=str(self.path), fingerprint=sync.fingerprint(self.path), manual_request=True)
        before = library.digest(self.path)
        verified = self.verify(self.good)
        self.assertFalse(verified['applicable'])
        self.assertIn('DJ library references require manual relinking', verified['alignment'])
        self.assertEqual(Path(verified['staged']).suffix, '.mp3')
        self.assertEqual(library.digest(self.path), before)
