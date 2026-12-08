"""Deterministic native quality regressions. All media and databases are disposable."""
import array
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
import overnight_audio


class SpectralPolicyTests(unittest.TestCase):
    def test_single_target_preserves_legitimate_filtered_audio(self):
        self.assertEqual(sync.MIN_CUTOFF_HZ, 19500)
        evidence = {'metadata': {'sample_rate': 48000, 'duration': 180}, 'decoded_duration': 180,
                    'cutoff_hz': 18400, 'high_band_db': -20}
        assessment = audio_quality.assess(evidence)
        self.assertEqual(assessment['status'], 'REVIEW')
        self.assertNotIn('upconversion', assessment)
        self.assertEqual(audio_quality.assess({**evidence, 'cutoff_hz': 19500})['status'], 'PASS')

    def test_config_drops_removed_quality_setting(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'config.json'
            old_config = {'output_dir': '/library', 'quality_preset': 'previous-setting'}
            path.write_text(json.dumps(old_config))
            with patch.multiple(sync, DATA=Path(folder), CONFIG_FILE=path):
                loaded = sync.config_load()
                self.assertEqual(loaded['output_dir'], '/library')
                self.assertNotIn('quality_preset', loaded)
                sync.config_save(old_config)
                self.assertEqual(json.loads(path.read_text()), {'output_dir': '/library'})

    def test_bandwidth_gain_requires_extent_and_stronger_high_band(self):
        original = {'status': 'REVIEW', 'decoded_duration': 180, 'cutoff_hz': 18100, 'high_band_db': -34}
        better = {'status': 'PASS', 'decoded_duration': 180, 'cutoff_hz': 19900, 'high_band_db': -20}
        self.assertIsNotNone(audio_quality.quality_gain(original, better))
        self.assertIsNone(audio_quality.quality_gain(original, {**better, 'high_band_db': -33}))
        self.assertIsNone(audio_quality.quality_gain(original, {**better, 'cutoff_hz': 19300}))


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
        for source, name, bad_frames in (
                ('direct.mp3', 'isolated-header.mp3', (100,)),
                ('direct.mp3', 'repeated-headers.mp3', (100, 400, 700)),
                ('estimated.mp3', 'missing-xing-damaged.mp3', (100,)),
                ('boundary.mp3', 'truncated-with-bad-header.mp3', (100,))):
            input_file = cls.file(source)
            output = subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', 'a:0',
                                              '-show_packets', '-show_entries', 'packet=pos',
                                              '-of', 'json', str(input_file)])
            packets = json.loads(output)['packets']
            damaged = bytearray(input_file.read_bytes())
            for index in bad_frames:
                position = int(packets[index]['pos'])
                damaged[position:position + 4] = bytes(4)
            cls.file(name).write_bytes(damaged)
        data = cls.file('valid.wav').read_bytes()
        start = data.index(b'data') + 8
        cls.file('boundary.wav').write_bytes(data[:start + 4096 * 450])
        cls.make('filtered.flac', '-filter_complex',
                 'anoisesrc=r=48000:d=24:seed=412:amplitude=0.5[n];'
                 'sinc=r=48000:lp=16000:lptaps=2047[i];[n][i]afir=gtype=none[o]',
                 '-map', '[o]', '-t', 24, '-c:a', 'flac')
        cls.make('filtered-320.mp3', '-i', cls.file('filtered.flac'), '-b:a', '320k')
        cls.make('dark-320.mp3', '-filter_complex',
                 'aevalsrc=0.22*sin(2*PI*55*t)*(0.55+0.45*cos(2*PI*2*t))'
                 '+0.08*sin(2*PI*110*t)+0.035*sin(2*PI*880*t):s=44100:d=24[bass];'
                 'anoisesrc=color=pink:r=44100:d=24:seed=549:a=0.30,'
                 'lowpass=f=5200:p=2,volume=0.14[ambience];'
                 '[bass][ambience]amix=inputs=2:normalize=0[out]',
                 '-map', '[out]', '-c:a', 'libmp3lame', '-b:a', '320k')
        cls.make('clipped.flac', '-i', cls.file('master.flac'), '-af', 'volume=12', '-c:a', 'flac')
        cls.make('loud.flac', '-i', cls.file('master.flac'), '-af',
                 'volume=2.34,pan=stereo|c0=c0|c1=0.25*c0', '-c:a', 'flac')
        cls.make('one-clipped.flac', '-i', cls.file('master.flac'), '-af',
                 'pan=stereo|c0=12*c0|c1=c0', '-c:a', 'flac')
        cls.make('saturated.flac', '-i', cls.file('master.flac'),
                 '-af', 'volume=5,asoftclip=type=tanh,volume=0.98', '-c:a', 'flac')
        raw = subprocess.check_output(['ffmpeg', '-v', 'error', '-i', str(cls.file('master.flac')),
                                       '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1'])
        for name, events, length, amplitude in (
                ('isolated.wav', 1, 12, 1.535), ('mild.wav', 24, 95, 1.0),
                ('moderate.wav', 18, 300, 1.0)):
            samples = array.array('f', raw)
            for event in range(events):
                start = event * 44100 + 1000
                samples[start:start + length] = array.array('f', [amplitude]) * length
            pcm = cls.file('pcm.raw')
            pcm.write_bytes(samples.tobytes())
            cls.make(name, '-f', 'f32le', '-ar', '44100', '-ac', '1', '-i', pcm, '-c:a', 'pcm_f32le')
        pcm.unlink()
        for label, opts in [('wide', ()), ('limited', ('-cutoff', '15500'))]:
            cls.make(label + '-128.mp3', '-i', cls.file('master.flac'), '-c:a', 'libmp3lame', '-b:a', '128k', *opts)
            cls.make(label + '.flac', '-i', cls.file(label + '-128.mp3'), '-c:a', 'flac')
            cls.make(label + '-320.mp3', '-i', cls.file(label + '-128.mp3'), '-c:a', 'libmp3lame', '-b:a', '320k')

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
        for attr, value in dict(DEST=self.library, DATA=root / 'data', DATABASE=root / 'data' / 'quality.sqlite3',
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

    def test_normal_tolerance_recovers_only_isolated_mp3_errors(self):
        recovered = self.analyze('isolated-header.mp3', policy='soulseek_candidate')
        self.assertEqual(recovered['status'], 'REVIEW', recovered)
        self.assertIn('decode_recovered', recovered['codes'])
        self.assertEqual(sync.quality_rank(recovered), 2)
        self.assertTrue(recovered['normal_decode_completed'])
        self.assertEqual(recovered['normal_mp3_packet_errors'], 1)
        self.assertRegex(recovered['decode_error'], r'Header missing|Invalid data')
        self.assertLess(recovered['strict_decoded_duration'], 10)
        self.assertAlmostEqual(recovered['decoded_duration'], 24, delta=0.06)
        self.assertEqual(recovered['decoded_samples_per_channel'],
                         round(recovered['decoded_duration'] * 44100))
        for name, errors in [('repeated-headers.mp3', 3), ('truncated-with-bad-header.mp3', 1)]:
            failed = self.analyze(name, policy='soulseek_candidate')
            self.assertEqual(failed['status'], 'FAIL', failed)
            self.assertTrue(failed['normal_decode_completed'])
            self.assertEqual(failed['normal_mp3_packet_errors'], errors)
            self.assertIn('decode', failed['codes'])
        clean = self.analyze('direct.mp3')
        self.assertEqual(audio_quality.quality_gain(recovered, clean),
                         'Strict decoding succeeded with comparable bandwidth')
        self.assertIsNone(audio_quality.quality_gain(clean, recovered))

    def test_recovery_without_xing_requires_independent_track_length(self):
        name = 'missing-xing-damaged.mp3'
        measurement = self.analyze(name)
        self.assertEqual(measurement['status'], 'FAIL')
        self.assertIn('No independent duration reference', measurement['reason'])
        self.assertEqual(self.analyze(name, expected_duration=24)['status'], 'REVIEW')
        self.assertEqual(self.analyze(name, expected_duration=27)['status'], 'FAIL')

    def test_recovered_existing_mp3_is_playable_but_damaged_transfer_is_rejected(self):
        target = self.library / 'selected.mp3'
        source = self.file('missing-xing-damaged.mp3')
        share = sync.Candidate(24, 'peer/Song.mp3', 'Song.mp3', '.mp3', 'fixture',
                               size=source.stat().st_size)

        def transfer(cmd, *_args, **_kwargs):
            stage = Path(cmd[cmd.index('--output-dir') + 1])
            shutil.copyfile(source, stage / share.filename)
            return subprocess.CompletedProcess(cmd, 0)

        with patch.object(sync, 'find_sockseek', return_value='fixture'), \
                patch.object(sync, 'run_peer_transfer', transfer):
            result, _, _ = sync.download_soulseek_candidates(
                self.playlist, self.item, target, [share], [], extended_candidate=False,
                existing=None, progress=None, attempted=set())
        self.assertIsNone(result)
        self.assertFalse(target.exists())
        rescan = sync.analyze_audio(source, expected_duration=24)
        self.assertEqual(rescan['status'], 'REVIEW')
        self.assertEqual(rescan['expected_duration'], 24)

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

    def test_fixed_policy_flags_spectral_and_clipping_evidence_and_reuses_measurements(self):
        statuses = {
            'direct.mp3': 'PASS',
            'loud.flac': 'PASS',
            'saturated.flac': 'PASS',
            'isolated.wav': 'PASS',
            'mild.wav': 'REVIEW',
            'moderate.wav': 'REVIEW',
            'clipped.flac': 'REVIEW',
            'filtered.flac': 'REVIEW',
            'limited-320.mp3': 'REVIEW',
            'wide-320.mp3': 'PASS',
            'boundary.flac': 'FAIL',
            'truncated.wav': 'FAIL',
        }
        for name, expected in statuses.items():
            with self.subTest(name=name), patch.object(audio_quality, 'measure', wraps=audio_quality.measure) as measure:
                row = self.analyze(name)
                self.assertEqual(row['status'], expected, row['reason'])
                self.assertEqual(self.analyze(name), row)
                self.assertEqual(measure.call_count, 1)
        isolated = self.analyze('isolated.wav')
        self.assertAlmostEqual(isolated['channel_peaks'][0]['peak'], 1.535)
        self.assertIn('no repeated flat-topping', ' '.join(isolated['information']))

    def test_corroborates_lossless_upconversion_against_scanned_lower_bitrate_copy(self):
        self.assertNotIn('upconversion', self.analyze('wide.flac'))
        self.analyze('wide-128.mp3')
        matched = self.analyze('wide.flac')
        self.assertIn('128 kbps MP3', matched['upconversion'])
        self.assertEqual(matched['status'], 'REVIEW')
        self.assertNotIn('upconversion', self.analyze('master.flac'))
        recoded_path = self.file('wide-320.mp3')
        recoded = self.analyze('wide-320.mp3')
        self.assertNotIn('upconversion', recoded)
        # Previously stored reproduced-encode evidence remains readable.
        with sync.db() as cx:
            meta = recoded['metadata']
            digest = sync.pcm_sha256(recoded_path, 24)
            cx.execute('INSERT INTO pcm_quality_references VALUES (?, ?, ?, ?, ?)',
                       (meta['sample_rate'], meta['channels'], recoded['decoded_samples_per_channel'],
                        f'mp3-320:{digest}', 128))
        recoded = self.analyze('wide-320.mp3')
        self.assertEqual(recoded['status'], 'REVIEW')
        self.assertIn('128 kbps MP3', recoded['upconversion'])
        self.assertNotIn('upconversion', self.analyze('direct.mp3'))
        self.assertNotIn('upconversion', self.analyze('filtered-320.mp3'))

    def test_ceiling_separates_dark_audio_from_repeatable_band_limiting(self):
        clean = self.analyze('direct.mp3')
        self.assertEqual(clean['status'], 'PASS')
        self.assertIsNone(clean['spectral_ceiling'])
        self.assertEqual(clean['source_quality'], 'Broad high-frequency support')
        dark = self.analyze('dark-320.mp3')
        self.assertEqual(dark['status'], 'REVIEW')
        self.assertIsNone(dark['spectral_ceiling'])
        filtered = self.analyze('filtered-320.mp3')
        self.assertNotEqual(filtered['status'], 'FAIL')
        self.assertNotIn('upconversion', filtered)
        suspected = self.analyze('limited-320.mp3')
        self.assertEqual(suspected['status'], 'REVIEW')
        self.assertIn('sustained_ceiling', suspected['codes'])
        self.assertIn('Suspected lower-bitrate source', suspected['source_quality'])
        self.assertGreaterEqual(suspected['metadata']['kbps'], 319.9)
        self.assertNotIn('upconversion', suspected)
        self.assertGreaterEqual(suspected['spectral_ceiling']['matching'], 5)
        self.assertAlmostEqual(suspected['spectral_ceiling']['edge_hz'], 15500, delta=600)

    def test_new_ceiling_evidence_prioritizes_existing_pass_once_per_path(self):
        track = self.library / 'Artist - Song.mp3'
        shutil.copyfile(self.file('limited-320.mp3'), track)
        baseline = self.library / 'Artist - Another.mp3'
        shutil.copyfile(self.file('direct.mp3'), baseline)
        sync.record(source_ref=self.item['uri'], output_file=str(track), source_artist='Artist',
                    source_title='Song', status='PASS_BASIC_SCREEN', audio_source='soulseek_native')
        sync.record(source_ref='song:another', output_file=str(baseline), source_artist='Artist',
                    source_title='Another', status='PASS_BASIC_SCREEN', audio_source='youtube_opus_q0')
        self.assertEqual([item['path'] for item in overnight_audio.eligible_tracks(self.cfg)], [str(track)])
        digest = sync.audio_digest(track)
        list(sync.scan_quality([track, track]))
        sync.record(source_ref=self.item['uri'], output_file=str(track), source_artist='Artist',
                    source_title='Song', status='PASS_BASIC_SCREEN', audio_source='soulseek_native')
        for _ in range(2):
            candidates = overnight_audio.eligible_tracks(self.cfg)
            self.assertEqual([item['path'] for item in candidates], [str(track)])
            self.assertEqual(candidates[0]['priority_name'], 'High')
            self.assertIn('Hard spectral cutoff', candidates[0]['priority_evidence'])
            ceiling = candidates[0]['analysis']['spectrum']
            self.assertEqual(candidates[0]['priority_bandwidth'], 19500 - ceiling['edge_hz'])
        self.assertEqual(sync.audio_digest(track), digest)

    def test_overnight_inventory_uses_current_audio_and_documented_conversion_bitrate(self):
        import overnight_quality

        for name in ('direct.mp3', 'dark-320.mp3', 'master.flac', 'filtered.flac', 'limited-320.mp3', 'wide-128.mp3'):
            shutil.copyfile(self.file(name), self.library / name)
        self.make('high-vbr.mp3', '-filter_complex',
                  'anoisesrc=r=48000:d=24:seed=59:a=0.3[l];'
                  'anoisesrc=r=48000:d=24:seed=72:a=0.3[r];[l][r]amerge=inputs=2[out]',
                  '-map', '[out]', '-c:a', 'libmp3lame', '-q:a', '0')
        shutil.copyfile(self.file('high-vbr.mp3'), self.library / 'high-vbr.mp3')
        self.make('encoded.opus', '-i', self.file('master.flac'), '-c:a', 'libopus', '-b:a', '128k')
        shutil.copyfile(self.file('encoded.opus'), self.library / 'encoded.opus')
        self.make('intermittent.flac', '-i', self.file('filtered.flac'), '-filter_complex',
                  'aevalsrc=0.035*sin(2*PI*20500*t)*lt(mod(t\\,2)\\,0.35):s=48000:d=24[high];'
                  '[0:a][high]amix=inputs=2:normalize=0[out]', '-map', '[out]', '-t', '24')
        shutil.copyfile(self.file('intermittent.flac'), self.library / 'intermittent.flac')
        inflated = self.library / 'limited-320.mp3'
        clean = self.library / 'direct.mp3'
        sync.record(output_file=str(inflated), status='PASS_BASIC_SCREEN', audio_source='soulseek_native')
        sync.record(output_file=str(clean), status='REVIEW_SPECTRUM', audio_source='youtube_opus_q0')
        def rows():
            return {Path(row['path']).name: row for row in overnight_quality.scan_library(self.cfg)}

        first = rows()
        for name in ('direct.mp3', 'dark-320.mp3', 'master.flac', 'high-vbr.mp3'):
            self.assertEqual(first[name]['priority'], 0, name)
        for name in ('filtered.flac', 'limited-320.mp3', 'wide-128.mp3'):
            self.assertGreater(first[name]['priority'], 0, name)
        self.assertTrue(first['limited-320.mp3']['suspected_inflation'])
        self.assertAlmostEqual(first['wide-128.mp3']['encoded_audio_kbps'], 128, delta=1)
        self.assertEqual(first['encoded.opus']['bitrate_method'], 'Audio packets')
        self.assertGreater(first['encoded.opus']['current_kbps'], 0)
        self.assertLess(first['encoded.opus']['current_kbps'], 256)
        self.assertAlmostEqual(first['intermittent.flac']['analysis']['spectrum']['edge_hz'], 16000, delta=600)
        self.assertFalse(first['intermittent.flac']['automatic_eligible'])
        quality = {'measurements': [{'metadata': {'codec': 'aac'}},
                                    {'encoding': {'source_kbps': 128, 'mode': 'lossy source'}}]}
        with sync.db() as db:
            db.execute('INSERT INTO published_audio_quality VALUES (?, ?, ?)',
                       (str(clean), sync.quality_identity(clean), json.dumps(quality)))
        self.assertEqual(rows()['direct.mp3']['estimated_source_kbps'], 128)
        replacement = self.library / 'fresh-copy.mp3'
        shutil.copyfile(self.file('direct.mp3'), replacement)
        replacement.replace(clean)
        clean_row = rows()['direct.mp3']
        self.assertIsNone(clean_row['documented_source_kbps'])
        self.assertFalse(clean_row['suspected_inflation'])
        self.assertFalse(clean_row['automatic_eligible'])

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
                exported = list(csv.DictReader(stream))
                self.assertEqual([row['status'] for row in exported], ['REVIEW', 'PASS'])
                self.assertEqual([float(row['cutoff_target_hz']) for row in exported], [19500, 19500])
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

    def test_corrupt_candidate_retries_and_review_preserves_existing_audio(self):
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
        self.assertTrue(any('matches rejected audio' in line for line in diagnostics))
        self.assertIs(candidate, candidates[1])
        self.assertIn('truncation', self.analyze('boundary.mp3')['codes'])
        self.assertEqual(result[0].read_bytes(), direct.read_bytes())

        original = target.read_bytes()
        review = sync.Candidate(24, 'peer/Song.flac', 'Song.flac', '.flac', 'fixture')
        with patch.object(sync, 'find_sockseek', return_value='mock'):
            def runner(cmd, **kwargs):
                stage = Path(cmd[cmd.index('--output-dir') + 1])
                shutil.copyfile(self.file('clipped.flac'), stage / review.filename)
                return subprocess.CompletedProcess(cmd, 0)
            published, status, _ = sync.download_playlist_track(
                self.playlist, self.item, 'slsk://peer/Song.flac', target,
                runner=runner, candidate=review, extended_candidate=False,
                existing={'path': target, 'fingerprint': sync.fingerprint(target)})
        self.assertEqual(status, 'LAST_RESORT')
        self.assertNotEqual(published, target)
        self.assertTrue(published.is_file())
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(sync.quality_reviews(), [])

    def test_mixed_playlist_selects_best_and_publishes_last_resorts(self):
        self.analyze('wide-128.mp3')
        options = {
            'Best': ['clipped.flac', 'wide-320.mp3', 'direct.mp3'],
            'Warning': ['filtered.flac'],
            'Outlier': ['clipped.flac', 'limited-320.mp3'],
            'Only clipped': ['clipped.flac'],
            'Missing': ['boundary.flac'],
            'After failure': ['direct.mp3'],
            'Lower native': ['wide-128.mp3'],
        }
        items = [{**self.item, 'uri': f'song:{n}', 'id': str(n), 'title': title}
                 for n, title in enumerate(options)]
        fixtures, ranked = {}, {}
        for n, (title, names) in enumerate(options.items()):
            ranked[title] = []
            for index, name in enumerate(names):
                file = self.file(name)
                peer = f'peer{n}-{index}'
                remote = f'{title}{file.suffix}'
                candidate = sync.Candidate(24, f'{peer}/{remote}', remote, file.suffix, 'fixture',
                                           size=file.stat().st_size)
                ranked[title].append(candidate)
                fixtures[candidate.remote_path] = file
        calls = []
        def transfer(cmd, candidate, *_args, **_kwargs):
            calls.append(candidate.remote_path)
            stage = Path(cmd[cmd.index('--output-dir') + 1])
            shutil.copyfile(fixtures[candidate.remote_path], stage / candidate.filename)
            return subprocess.CompletedProcess(cmd, 0)
        with patch.object(sync, 'find_sockseek', return_value='mock'), patch.object(sync, 'run_peer_transfer', transfer), \
                patch.object(sync, 'search_normal_candidates', side_effect=lambda item, **kw: ranked[item['title']]), \
                patch.object(sync, 'youtube_source_for', side_effect=RuntimeError('Fixture has no fallback')), \
                patch.object(sync, 'emit_event') as events:
            code, rows = sync.extended_first_playlist(self.playlist, tracks=items, discover_extended=False)
        self.assertEqual(code, 1)
        states = {call.kwargs['index']: call.kwargs['state'] for call in events.call_args_list
                  if call.args == ('track',)}
        self.assertEqual(list(states.values()), ['COMPLETED', 'FAILED', 'LAST_RESORT', 'LAST_RESORT', 'FAILED',
                                                 'COMPLETED', 'LAST_RESORT'])
        self.assertEqual(sum('local_file' in row for row in rows), 5)
        self.assertEqual(sum(row['status'] == 'FAILED' for row in rows), 2)
        self.assertEqual(self.file('wide-320.mp3').stat().st_size, self.file('direct.mp3').stat().st_size)
        self.assertNotIn('peer0-2/Best.mp3', calls)
        outlier = next(Path(row['local_file']) for row in rows if row['track'].endswith('Outlier'))
        self.assertEqual(outlier.read_bytes(), self.file('limited-320.mp3').read_bytes())
        self.assertIn('ceiling', sync.published_audio_quality(outlier)['reason'])
        self.assertEqual(len(calls), 9)
        self.assertEqual(sync.quality_reviews(), [])
        self.assertFalse(list(sync.DATA.glob('ranked-*')))
        with sync.db() as cx:
            self.assertEqual(cx.execute("SELECT COUNT(*) FROM events WHERE status='FAKE_QUALITY_SKIPPED'").fetchone()[0], 0)
            self.assertEqual(cx.execute('SELECT COUNT(*) FROM published_audio_quality').fetchone()[0], 5)
        priorities = overnight_audio.eligible_tracks(self.cfg)
        self.assertEqual({track['item']['title'] for track in priorities}, {'Outlier', 'Lower native'})


    def test_previously_held_review_publishes_automatically_if_no_better_share(self):
        archive = sync.DATA / 'audio-review' / 'legacy'
        archive.mkdir(parents=True)
        original = archive / 'source.flac'
        prepared = archive / 'prepared.mp3'
        shutil.copyfile(self.file('filtered.flac'), original)
        shutil.copyfile(self.file('limited-320.mp3'), prepared)
        destination = self.library / 'Song.mp3'
        audit = dict(source_ref=self.item['uri'], source_title='Song', output_file=str(destination),
                     audio_source=None, spectrum_png=None)
        entry = dict(path=str(prepared), source=str(original), destination=str(destination),
                     digest=sync.audio_digest(prepared), audit=audit, item=self.item, extended=False, ready=True)
        with sync.db() as cx:
            cx.execute('INSERT INTO audio_review_queue VALUES (?, ?)', (str(destination), json.dumps(entry)))
        result, _, _ = sync.download_soulseek_candidates(
            self.playlist, self.item, destination, [], [], extended_candidate=False,
            existing=None, progress=None, attempted=set())
        self.assertEqual(result[1], 'LAST_RESORT')
        self.assertEqual(destination.read_bytes(), prepared.read_bytes())
        self.assertEqual(sync.quality_reviews(), [])
