"""Current-file eligibility, decoding and native-rate spectrum regressions."""
from collections import Counter
import json
from pathlib import Path
import os
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import overnight_decode
import overnight_gui as gui
import overnight_quality as quality
from overnight_spectrum import np
from overnight_upgrade import Store
import soulseek_dj_sync as sync


@unittest.skipUnless(np is not None and shutil.which('ffmpeg') and shutil.which('ffprobe'),
                     'Requires NumPy, FFmpeg and FFprobe')
class OvernightQualityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name).resolve()
        cls.media = cls.root / 'media'
        cls.media.mkdir()
        cls.rate = 48000
        seconds = 16
        rng = np.random.default_rng(173)
        samples = rng.normal(size=(2, seconds * cls.rate))
        frequencies = np.fft.rfftfreq(samples.shape[-1], 1 / cls.rate)
        transform = np.fft.rfft(samples) / np.sqrt(1 + frequencies / 260)
        # Common dynamic broadband input with a brief low-energy passage.
        time = np.arange(samples.shape[-1]) / cls.rate
        envelope = np.where((time > 5) & (time < 6), .04, .45 + .35 * np.sin(2 * np.pi * 3.7 * time)**2)
        lower = frequencies <= 16000
        high_gain = np.where(np.sin(2 * np.pi * 1.4 * time) > .4, .038, .009)
        low_audio = np.fft.irfft(transform * lower)
        treble = np.fft.irfft(transform * ~lower)
        broadband = (low_audio + treble) * envelope
        bandlimited = np.fft.irfft(np.fft.rfft(broadband) * lower)
        cls.raw('master.wav', broadband)
        cls.raw('hard.flac', bandlimited)
        cls.raw('leakage.flac', bandlimited + treble * .000009)
        cls.raw('shelved.flac', bandlimited + treble * high_gain)
        cls.raw('shelved-source.wav', bandlimited + treble * high_gain)
        impulse = np.clip((time % 4 - .7) * 16, 0, 1) * np.clip((1.05 - time % 4) * 16, 0, 1)
        cls.raw('intermittent.flac', bandlimited + treble * .05 * impulse * (time < 10))
        dark = np.fft.irfft(transform * np.exp(-(frequencies / 4700)**1.35)) * envelope
        cls.raw('dark.wav', dark)
        cls.raw('antiphase.wav', np.vstack((broadband[0], -broadband[0])))
        cls.encode('master.wav', 'native-128.mp3', '-b:a', '128k')
        cls.encode('native-128.mp3', 'inflated.mp3', '-b:a', '320k')
        cls.encode('native-128.mp3', 'inflated.flac')
        cls.encode('master.wav', 'native-320.mp3', '-b:a', '320k')
        cls.encode('master.wav', 'native-224.mp3', '-b:a', '224k')
        cls.encode('master.wav', 'vbr.mp3', '-q:a', '0')
        cls.encode('master.wav', 'vbr-244.mp3', '-abr', '1', '-b:a', '249k', '-cutoff', '20500')
        cls.encode('shelved-source.wav', 'shelved-320.mp3', '-b:a', '320k')
        damaged = (cls.media / 'hard.flac').read_bytes()
        (cls.media / 'corrupt.flac').write_bytes(damaged[:len(damaged) // 2])

    @classmethod
    def raw(cls, name, samples):
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'f32le', '-ar', str(cls.rate), '-ac', '2',
                        '-i', 'pipe:0', str(cls.media / name)],
                       input=samples.T.astype('<f4').tobytes(), check=True)

    @classmethod
    def encode(cls, source, name, *args):
        subprocess.run(['ffmpeg', '-v', 'error', '-i', str(cls.media / source), *args, str(cls.media / name)],
                       check=True)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name).resolve()
        self.library = self.state / 'library'
        self.library.mkdir()
        self.cfg = {**sync.default_config(), 'output_dir': str(self.library), 'playlists': []}
        isolation = patch.multiple(sync, DATA=self.state, DATABASE=self.state / 'quality.sqlite3',
                                   CONFIG_FILE=self.state / 'config.json')
        isolation.start()
        self.addCleanup(isolation.stop)

    def copy(self, name, alias=None):
        return Path(shutil.copyfile(self.media / name, self.library / (alias or name)))

    def test_controlled_rate_and_bandwidth_calibration(self):
        selected = {'native-128.mp3', 'inflated.mp3', 'inflated.flac', 'hard.flac',
                    'leakage.flac', 'native-224.mp3', 'corrupt.flac'}
        clean = {'native-320.mp3', 'vbr.mp3', 'vbr-244.mp3', 'master.wav', 'antiphase.wav'}
        unselected = clean | {'dark.wav', 'shelved.flac', 'shelved-320.mp3', 'intermittent.flac'}
        for name in selected | unselected:
            self.copy(name)
        rows = {Path(row['path']).name: row for row in quality.scan_library(self.cfg)}
        self.assertEqual({name for name, row in rows.items() if row['automatic_eligible']}, selected,
                         {name: row['priority_evidence'] for name, row in rows.items()})
        self.assertEqual(rows['native-224.mp3']['priority_name'], 'Medium')
        self.assertEqual(rows['corrupt.flac']['priority_name'], 'Critical')
        for name in ('inflated.mp3', 'inflated.flac'):
            self.assertTrue(rows[name]['suspected_inflation'])
            self.assertEqual(rows[name]['priority_name'], 'High')
        for name in ('hard.flac', 'leakage.flac', 'inflated.flac', 'inflated.mp3'):
            result = rows[name]['analysis']['spectrum']
            self.assertEqual(result['classification'], 'Hard spectral cutoff')
            self.assertGreaterEqual(result['matching'], 7)
            self.assertAlmostEqual(result['edge_hz'], 16800 if name.startswith('inflated') else 16000, delta=500)
        for name in ('shelved.flac', 'shelved-320.mp3'):
            result = rows[name]['analysis']['spectrum']
            self.assertEqual(result['classification'], 'Partial spectral shelving')
            self.assertGreater(result['detail_frames_pct'], 9)
        self.assertIn(rows['intermittent.flac']['analysis']['spectrum']['classification'],
                      ('Intermittent high-frequency content', 'Partial spectral shelving'))
        self.assertEqual(rows['dark.wav']['analysis']['spectrum']['classification'], 'Gradual natural roll-off')
        for name in clean:
            self.assertEqual(rows[name]['analysis']['spectrum']['classification'], 'Healthy high-frequency bandwidth')
        self.assertFalse(sync.mp3_is_constant_rate(self.library / 'vbr-244.mp3'))
        self.assertAlmostEqual(rows['vbr-244.mp3']['encoded_audio_kbps'], 244, delta=6)

    def test_probe_and_spectral_failures_keep_successful_decode(self):
        path = self.copy('native-128.mp3')
        real_probe = sync.probe

        def malformed_tags(path, **options):
            if options.get('include_tags'):
                raise ValueError('metadata extraction failed')
            return real_probe(path, **options)

        for dependency, overrides, expected in (
                (sync, {'probe': malformed_tags}, 'FFprobe failure'),
                (quality.spectrum, {'measure': lambda *args: None}, 'Failed spectral analysis'),
                (sync, {'probe': lambda *args, **kwargs: {}}, 'Missing metadata')):
            with self.subTest(expected=expected), patch.multiple(dependency, **overrides):
                row, = quality.scan_library(self.cfg)
                self.assertFalse(row['automatic_eligible'])
                self.assertEqual(row['analysis']['status'], 'Analysis incomplete')
                self.assertTrue(row['analysis']['verification']['normal']['completed'])
                self.assertIn(expected, [issue['type'] for issue in row['analysis']['issues']])
        self.assertEqual(quality.eligible_tracks(self.cfg)[0]['path'], str(path))

    def test_missing_and_stale_share_no_corruption_state_with_clean_file(self):
        path = self.copy('native-320.mp3')
        self.copy('native-128.mp3', '.dj-convert-queued.mp3')
        (self.library / '.dj-replacement-a').mkdir()
        self.copy('native-128.mp3', '.dj-replacement-a/original.mp3')
        missing = self.library / 'old name.mp3'
        renamed = self.library / 'previous location.mp3'
        database = self.state / 'mixxxdb.sqlite'
        self.cfg['mixxx_rekordbox'] = {'database': str(database)}
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE track_locations(id INTEGER PRIMARY KEY, location TEXT)')
            db.execute('CREATE TABLE library(location INTEGER, mixxx_deleted INTEGER)')
            db.execute('INSERT INTO track_locations VALUES (1, ?)', (str(renamed),))
            db.execute('INSERT INTO library VALUES (1, 0)')
        sync.record(status='REVIEW_SPECTRUM', output_file=str(missing))
        with patch.object(quality, 'mixxx_databases', return_value=[database]):
            rows = quality.scan_library(self.cfg)
        self.assertEqual(Counter(row['analysis']['status'] for row in rows),
                         {'Stale library path': 2, 'Decoded successfully': 1})
        self.assertFalse(any(row['automatic_eligible'] for row in rows))
        self.assertEqual(quality.analyze(renamed)['status'], 'Missing file')
        self.assertTrue(path.is_file())

    def test_recoverable_mp3_packet_warning_is_not_corruption(self):
        path = self.copy('native-320.mp3')
        encoded = bytearray(path.read_bytes())
        packets = json.loads(subprocess.check_output(
            ['ffprobe', '-v', 'error', '-select_streams', 'a:0', '-show_packets',
             '-show_entries', 'packet=pos', '-of', 'json', str(path)]))['packets']
        offset = int(packets[100]['pos'])
        encoded[offset:offset + 4] = bytes(4)
        path.write_bytes(encoded)
        row, = quality.scan_library(self.cfg)
        verification = row['analysis']['verification']
        self.assertEqual(verification['status'], 'Decoded with recoverable warnings')
        self.assertTrue(verification['normal']['completed'])
        self.assertNotEqual(verification['strict']['returncode'], 0)
        self.assertIn('Header missing', verification['normal']['stderr'])
        self.assertFalse(row['automatic_eligible'])

    def test_ffmpeg_timeout_unsupported_codec_and_setup_failure_are_incomplete(self):
        path = self.copy('native-128.mp3')
        with patch.object(overnight_decode, 'run_command', side_effect=subprocess.TimeoutExpired(['ffmpeg'], 1)):
            row, = quality.scan_library(self.cfg)
        self.assertEqual(row['analysis']['status'], 'Analysis incomplete')
        self.assertEqual(row['analysis']['issues'][0]['type'], 'FFmpeg timeout')
        self.assertFalse(row['automatic_eligible'])
        report = subprocess.CompletedProcess(['ffmpeg'], 1, '', 'Decoder mp3 not found')
        with patch.object(overnight_decode, 'run_command', return_value=report):
            row, = quality.scan_library(self.cfg)
        self.assertEqual(row['analysis']['issues'][0]['type'], 'Unsupported codec')
        self.assertFalse(row['automatic_eligible'])
        report = subprocess.CompletedProcess(['ffmpeg'], 1, '', 'No such filter: asetpts')
        with patch.object(overnight_decode, 'run_command', return_value=report):
            row, = quality.scan_library(self.cfg)
        self.assertIsNotNone(row['analysis']['verification']['declared_seconds'])
        self.assertEqual(row['analysis']['issues'][0]['type'], 'FFmpeg decoding failure')
        self.assertFalse(row['automatic_eligible'])
        self.assertTrue(path.is_file())

    def test_cache_current_threshold_analyzer_version_and_replacement(self):
        path = self.copy('inflated.mp3', 'song.mp3')
        original = path.stat()
        with patch.object(quality, 'analyze', wraps=quality.analyze) as analyze:
            self.assertTrue(quality.eligible_tracks(self.cfg))
            self.assertTrue(quality.eligible_tracks(self.cfg))
            self.assertEqual(analyze.call_count, 1)
            lowered = {**self.cfg, 'overnight_upgrade': {'effective_quality_kbps': 112}}
            self.assertEqual(quality.eligible_tracks(lowered), [])
            self.assertEqual(analyze.call_count, 2)
            with patch.object(quality, 'VERSION', quality.VERSION + 1):
                self.assertTrue(quality.eligible_tracks(self.cfg))
                self.assertEqual(analyze.call_count, 3)
            replacement = self.state / 'replacement.mp3'
            shutil.copyfile(self.media / 'native-320.mp3', replacement)
            os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
            replacement.replace(path)
            self.assertEqual(quality.eligible_tracks(self.cfg), [])
            self.assertEqual(analyze.call_count, 4)

    def test_production_catalog_keeps_review_manual_and_exclusion_independent(self):
        low = self.copy('native-224.mp3')
        shelf = self.copy('shelved.flac')
        healthy = self.copy('native-320.mp3')
        sync.record(status='REVIEW_SPECTRUM', output_file=str(healthy))
        store = Store(self.state / 'sessions')
        controller = gui.Controller(self.cfg, store=store)
        self.addCleanup(controller.thread.join, 5)
        self.addCleanup(controller.send, 'shutdown')

        def event(expected):
            while True:
                name, payload = controller.events.get(timeout=20)
                if name != 'catalog_progress':
                    self.assertEqual(name, expected, payload)
                    return payload

        tracks, _ = event('catalog')
        self.assertEqual([t['path'] for t in tracks], [str(low)])
        self.assertEqual(gui.draft_status(tracks[0], False), 'Automatic')
        controller.send('exclude', (str(low),), True)
        controller.send('quality_review')
        (review, errors, selected) = event('lookup')
        self.assertEqual(errors, [])
        self.assertFalse(selected)
        shelf_row, = [t for t in review if t['path'] == str(shelf)]
        self.assertFalse(shelf_row['automatic_eligible'])
        controller.send('add_manual', [shelf_row])
        tracks, _ = event('manual_queue')
        self.assertEqual([t['path'] for t in gui.draft_selected(tracks, store.draft_exclusions())], [str(shelf)])
        states = {t['path']: (t.get('automatic_eligible'), t.get('manual_request'),
                              gui.draft_status(t, bool(t.get('user_excluded')))) for t in tracks}
        self.assertEqual(states[str(low)], (True, False, 'Automatic · excluded'))
        self.assertEqual(states[str(shelf)], (False, True, 'Manual'))
        controller.send('set_target', gui.Settings(effective_quality_kbps=192))
        tracks, _ = event('target_catalog')
        self.assertEqual([t['path'] for t in tracks], [str(shelf)])
        self.assertEqual(store.draft_exclusions(), {str(low)})
        self.assertTrue(store.manual_requests()[0]['manual_request'])

    def test_old_nonapplicable_alternate_does_not_suppress_current_eligibility(self):
        path = self.copy('native-224.mp3')
        inventory = quality.scan_library(self.cfg)
        alternate = self.state / 'staged.mp3'
        alternate.touch()
        track = {'status': 'review', 'path': str(path), 'fingerprint': sync.fingerprint(path),
                 'verified': {'staged': str(alternate), 'applicable': False}}
        state = {'tracks': [track]}
        draft = gui.queue_catalog(inventory, [], set(gui.staged_upgrades(state)))
        self.assertEqual([row['path'] for row in draft], [str(path)])
        track['verified']['applicable'] = True
        self.assertEqual(gui.queue_catalog(inventory, [], set(gui.staged_upgrades(state))), [])
