"""Deterministic native quality regressions. All media and databases are disposable."""
import contextlib
import csv
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import audio_quality
import soulseek_dj_sync as sync


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'Requires FFmpeg and FFprobe')
class NativeQualityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='dj-native-quality-')
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name).resolve()
        cls.fixtures = cls.root / 'fixtures'
        cls.fixtures.mkdir()
        cls.make('master.flac', '-f', 'lavfi', '-i',
                 'anoisesrc=color=pink:amplitude=0.65:duration=24:sample_rate=44100:seed=576',
                 '-af', 'volume=0.7', '-c:a', 'flac')
        cls.make('direct.mp3', '-i', cls.file('master.flac'), '-c:a', 'libmp3lame', '-b:a', '320k')
        cls.make('estimated.mp3', '-i', cls.file('master.flac'), '-c:a', 'libmp3lame', '-b:a', '320k', '-write_xing', '0')
        cls.make('valid.aiff', '-i', cls.file('master.flac'), '-c:a', 'pcm_s16be')
        cls.make('valid.wav', '-i', cls.file('master.flac'), '-c:a', 'pcm_s16le')
        for src, bad in [('master.flac', 'truncated.flac'), ('valid.wav', 'truncated.wav')]:
            data = cls.file(src).read_bytes()
            cls.file(bad).write_bytes(data[:int(len(data)*0.92)])
        for src, bad in [('master.flac', 'boundary.flac'), ('direct.mp3', 'boundary.mp3')]:
            result = subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', 'a:0',
                '-show_packets', '-show_entries', 'packet=pos,pts_time', '-of', 'json', str(cls.file(src))])
            packets = json.loads(result)['packets']
            frame = min(packets, key=lambda p: abs(float(p['pts_time']) - 22))
            cls.file(bad).write_bytes(cls.file(src).read_bytes()[:int(frame['pos'])])
        data = cls.file('valid.wav').read_bytes()
        start = data.index(b'data') + 8
        cls.file('boundary.wav').write_bytes(data[:start + 4096 * 450])
        cls.make('filtered.flac', '-filter_complex',
                 'anoisesrc=r=48000:d=24:seed=412:amplitude=0.5[n];'
                 'sinc=r=48000:lp=16000:lptaps=2047[i];[n][i]afir=gtype=none[o]',
                 '-map', '[o]', '-t', 24, '-c:a', 'flac')
        cls.make('clipped.flac', '-i', cls.file('master.flac'), '-af', 'volume=12', '-c:a', 'flac')
        cls.make('loud.flac', '-i', cls.file('master.flac'), '-af',
                 'volume=2.34,pan=stereo|c0=c0|c1=0.25*c0', '-c:a', 'flac')
        cls.make('one-clipped.flac', '-i', cls.file('master.flac'), '-af',
                 'pan=stereo|c0=12*c0|c1=c0', '-c:a', 'flac')
        for preset, opts in [('wide', ()), ('limited', ('-cutoff', '15500'))]:
            cls.make(preset + '-128.mp3', '-i', cls.file('master.flac'), '-c:a', 'libmp3lame', '-b:a', '128k', *opts)
            cls.make(preset + '.flac', '-i', cls.file(preset + '-128.mp3'), '-c:a', 'flac')
            cls.make(preset + '-320.mp3', '-i', cls.file(preset + '-128.mp3'), '-c:a', 'libmp3lame', '-b:a', '320k')

    @classmethod
    def file(cls, name):
        return cls.fixtures / name

    @classmethod
    def make(cls, name, *args):
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', *map(str, args), str(cls.file(name))],
                       check=True, capture_output=True)

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=self.root)))
        self.library = root / 'library'
        self.library.mkdir()
        for attr, value in dict(DATA=root / 'data', DATABASE=root / 'data' / 'quality.sqlite3',
                                REPORT_DIR=root / 'report', CONFIG_FILE=root / 'config.json').items():
            stack.enter_context(patch.object(sync, attr, value))
        self.cfg = {**sync.default_config(), 'output_dir': str(self.library)}
        stack.enter_context(patch.object(sync, 'config_load', return_value=self.cfg))
        self.playlist = {'name': 'Synthetic', 'url': 'https://www.youtube.com/playlist?list=test'}
        self.item = {'artist': 'Artist', 'title': 'Song', 'id': 'abcdefghijk',
                     'uri': 'https://www.youtube.com/watch?v=abcdefghijk', 'seconds': 24}
        sync.ensure_tables()

    def analyze(self, name, **kwargs):
        return sync.analyze_audio(self.file(name), **kwargs)

    def test_original_truncations_and_valid_pcm_boundary(self):
        for name in ('truncated.flac', 'truncated.wav', 'boundary.flac', 'boundary.wav', 'boundary.mp3'):
            with self.subTest(name=name):
                data = self.analyze(name)
                self.assertEqual(data['status'], 'FAIL', data)
                self.assertLess(data['decoded_duration'], 24)
                code = 'truncation' if name.startswith('boundary') else 'decode'
                self.assertIn(code, data['codes'])
        self.assertAlmostEqual(self.analyze('boundary.flac')['decoded_duration'], 21.989, places=2)

    def test_valid_formats_and_mp3_padding(self):
        for name in ('master.flac', 'valid.aiff', 'direct.mp3', 'valid.wav', 'estimated.mp3'):
            with self.subTest(name=name):
                row = self.analyze(name, policy='soulseek', expected_duration=24.35)
                self.assertEqual(row['status'], 'PASS', row)
                self.assertAlmostEqual(row['decoded_duration'], 24, delta=0.10)
        self.assertGreater(self.analyze('direct.mp3')['duration_reference'], 24)
        self.assertIsNone(self.analyze('estimated.mp3')['duration_reference'])

    def test_missing_duration_and_unreliable_metadata(self):
        path = self.file('estimated.mp3')
        metadata = sync.probe(path)
        with patch.object(sync, 'probe', return_value={**metadata, 'duration': 0, 'stream_duration': None,
                                                       'declared_duration': None}):
            report = self.analyze('estimated.mp3', expected_duration=30)
        self.assertEqual(report['status'], 'REVIEW')
        self.assertEqual(report['codes'], ['expected_duration'])
        self.assertAlmostEqual(report['decoded_duration'], 24, delta=0.1)
        self.assertEqual(self.analyze('estimated.mp3')['codes'], ['duration_unavailable'])
        self.assertEqual(self.analyze('estimated.mp3', expected_bytes=path.stat().st_size)['status'], 'PASS')
        self.assertIn('transfer_size', self.analyze('estimated.mp3', expected_bytes=1)['codes'])

    def test_missing_or_misleading_flac_sample_count(self):
        original = self.file('master.flac').read_bytes()
        header = int.from_bytes(original[18:26], 'big') & ~((1 << 36) - 1)
        for declared_samples, expected in ((0, 'REVIEW'), (22 * 44100, 'REVIEW')):
            with self.subTest(declared_samples=declared_samples):
                source = self.library / f'stream-{declared_samples}.flac'
                source.write_bytes(original[:18] + (header | declared_samples).to_bytes(8, 'big') + original[26:])
                analysis = sync.analyze_audio(source)
                self.assertEqual(analysis['status'], expected, analysis)
                self.assertAlmostEqual(analysis['decoded_duration'], 24.0, places=2)

    def test_spectral_limits_preserve_genuine_filtered_audio(self):
        for name in ('filtered.flac', 'limited.flac', 'limited-320.mp3'):
            result = self.analyze(name)
            self.assertEqual(result['status'], 'REVIEW', (name, result))
            self.assertLess(result['cutoff_hz'] or 0, 18000)
        for name in ('wide.flac', 'wide-320.mp3'):
            result = self.analyze(name)
            self.assertEqual(result['status'], 'PASS', (name, result))
            self.assertIn('Encoding history unverified', result['reason'])

    def test_clipping_channels_and_loud_clean_control(self):
        row = self.analyze('clipped.flac')
        self.assertEqual(row['status'], 'REVIEW')
        peak, = row['channel_peaks']
        self.assertEqual(peak['clipping'], 'substantial')
        self.assertAlmostEqual(peak['near_full_scale_percent'], 35.4, delta=0.5)
        self.assertGreater(peak['longest_flat_top'], 20)
        channels = self.analyze('one-clipped.flac')['channel_peaks']
        self.assertEqual([channel['clipping'] for channel in channels], ['substantial', 'none'])
        loud = self.analyze('loud.flac')
        self.assertGreater(loud['channel_peaks'][0]['peak'], 0.98)
        self.assertEqual(loud['status'], 'PASS', loud)

    def test_cache_read_only_scans_resume_and_invalidate(self):
        first, second = [self.library / name for name in ('A.flac', 'B.aiff')]
        shutil.copyfile(self.file('filtered.flac'), first)
        shutil.copyfile(self.file('valid.aiff'), second)
        hashes = {p: sync.audio_digest(p) for p in (first, second)}
        files = sync.quality_targets(self.library)
        stop = False
        generator = sync.scan_quality(files, canceled=lambda: stop)
        self.assertEqual(next(generator)[0], first)
        stop = True
        self.assertEqual(list(generator), [])
        sync.remember_selection(self.playlist, self.item, first, 'normal', True)
        with patch.object(audio_quality, 'measure', wraps=audio_quality.measure) as measure:
            self.assertEqual(sync.playlist_quality_paths(self.playlist), [first])
            list(sync.scan_quality(sync.playlist_quality_paths(self.playlist)))
            measure.assert_not_called()
            rows = list(sync.scan_quality(files))
            self.assertEqual(measure.call_count, 1)
            report = sync.REPORT_DIR / 'scan.csv'
            report.parent.mkdir()
            sync.write_quality_csv(rows, report)
            with report.open(encoding='utf-8-sig') as stream:
                self.assertEqual([row['status'] for row in csv.DictReader(stream)], ['REVIEW', 'PASS'])
            self.assertEqual(hashes, {p: sync.audio_digest(p) for p in files})
            # Same size and mtime, edited contents, different ctime.
            stat = first.stat()
            with first.open('r+b') as stream:
                stream.seek(-2, os.SEEK_END)
                stream.write(b'\0\0')
            os.utime(first, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            sync.analyze_audio(first)
            self.assertEqual(measure.call_count, 2)
            with patch.object(audio_quality, 'VERSION', audio_quality.VERSION + 1):
                sync.analyze_audio(second)
            self.assertEqual(measure.call_count, 3)

    def test_corrupt_candidate_retries_and_review_requires_approval(self):
        target = self.library / 'selected.mp3'
        direct = self.file('direct.mp3')
        damaged = self.file('boundary.mp3')
        calls = []
        candidates = [sync.Candidate(24, f'{peer}/Song.mp3', 'Song.mp3', '.mp3', 'fixture', size=file.stat().st_size)
                      for peer, file in [('bad', damaged), ('good', direct)]]

        def transfer(cmd, candidate, *_args, **_kwargs):
            calls.append(candidate.remote_path)
            stage = Path(cmd[cmd.index('--output-dir') + 1])
            file = direct if candidate is candidates[1] else damaged
            shutil.copyfile(file, stage / candidate.filename)
            return subprocess.CompletedProcess(cmd, 0)

        diagnostics = []
        with patch.object(sync, 'find_sockseek', return_value='mock'), patch.object(sync, 'run_peer_transfer', transfer):
            result, candidate, _ = sync.download_soulseek_candidates(
                self.playlist, self.item, target, [candidates[0], candidates[0], candidates[1]], diagnostics,
                extended_candidate=False, existing=None, progress=None, attempted=set())
        self.assertEqual(calls, ['bad/Song.mp3', 'good/Song.mp3'])
        with patch.object(sync, 'find_sockseek', return_value='mock'), patch.object(sync, 'run_peer_transfer', transfer):
            retry, _, _ = sync.download_soulseek_candidates(
                self.playlist, self.item, self.library / 'retry.mp3', [candidates[0]], diagnostics,
                extended_candidate=False, existing=None, progress=None, attempted=set())
        self.assertIsNone(retry)
        self.assertTrue(any('recently confirmed damaged share' in line for line in diagnostics))
        self.assertIs(candidate, candidates[1])
        self.assertIn('truncation', self.analyze('boundary.mp3')['codes'])
        self.assertEqual(result[0].read_bytes(), direct.read_bytes())

        original = target.read_bytes()
        review = sync.Candidate(24, 'peer/Song.flac', 'Song.flac', '.flac', 'fixture')
        with patch.object(sync, 'find_sockseek', return_value='mock'):
            def runner(cmd, **kwargs):
                stage = Path(cmd[cmd.index('--output-dir') + 1])
                shutil.copyfile(self.file('filtered.flac'), stage / review.filename)
                return subprocess.CompletedProcess(cmd, 0)
            with self.assertRaises(sync.QualityReviewPending):
                sync.download_playlist_track(self.playlist, self.item, 'slsk://peer/Song.flac', target,
                    runner=runner, candidate=review, extended_candidate=False,
                    existing={'path': target, 'fingerprint': sync.fingerprint(target)})
        entry, = sync.quality_reviews()
        self.assertTrue(Path(entry['source']).is_file())
        self.assertEqual(target.read_bytes(), original)
        published = sync.approve_quality_review(target)
        self.assertNotEqual(published, target)
        self.assertTrue(published.is_file())
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(sync.quality_reviews(), [])
