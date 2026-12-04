"""Regression tests for cue-safe timing correction and separate quality evidence."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import audio_quality as quality
import overnight_audio as audio
import overnight_gui as gui
import overnight_timing as timing
import overnight_upgrade as upgrade
import soulseek_dj_sync as sync


def measurement(codec, bitrate, cutoff, band, **kwargs):
    return {'metadata': {'codec': codec, 'kbps': bitrate, 'sample_rate': 44100, 'channels': 2},
            'status': 'PASS', 'codes': [], 'decoded_duration': 208, 'cutoff_hz': cutoff,
            'high_band_db': band, **kwargs}


class QualityComparisonTests(unittest.TestCase):
    def test_quba_evidence_with_and_without_a_measured_ceiling(self):
        original = measurement('mp3', 128, None, -88.1, status='REVIEW')
        flac = measurement('flac', 1171, 22125, -4.8)
        replacement = measurement('mp3', 320, 20250, -4.8)
        self.assertEqual(quality.compare_quality(original, replacement, source=flac)[0], 'Likely improvement')
        original['spectral_ceiling'] = {'edge_hz': 15796.875, 'matching': 7, 'sampled': 7}
        self.assertEqual(quality.compare_quality(original, replacement, source=flac)[0], 'Strong improvement')
        self.assertEqual(quality.compare_quality(original, replacement, source={**flac, 'upconversion': 'confirmed'})[0],
                         'Worse candidate')

    def test_filtered_lossless_and_all_presets_are_advisory(self):
        signal = measurement('flac', 900, 15600, -63, decode_error='', decode_completed=True)
        for preset in quality.PRESETS:
            with self.subTest(preset=preset):
                self.assertEqual(quality.assess(signal, preset=preset)['status'], 'REVIEW')
        self.assertEqual(quality.compare_quality(signal, signal)[0], 'No demonstrated improvement')

    def test_saved_original_quality_overrides_the_queue_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            store = upgrade.Store(Path(folder))
            track = {'path': '/example/track.mp3', 'item': {'artist': 'Artist', 'title': 'Song'},
                     'current_quality': 'Not analyzed', 'current_kbps': 128}
            state = upgrade.create_session([track], ['Test'], upgrade.Settings(), 'http://localhost:5030', 100)
            t = state['tracks'][0]
            t['status'] = 'review'
            t['verified'] = {'quality_comparison': {'original': {'status': 'REVIEW'},
                                                   'source': {'status': 'PASS'},
                                                   'assessment': 'Strong improvement'},
                             'initial_timing': {'duration_delta': -.156, 'offset': -.155},
                             'timing_alignment': {'status': 'Requires review'}, 'decision': 'Review required'}
            store.save(state)
            retrieved = store.latest(state['id'])['tracks'][0]
            self.assertEqual(gui.file_values(retrieved)[-1], 'REVIEW')
            self.assertIn('-155.0 ms', gui.review_details(retrieved))
            self.assertIn('Strong improvement', gui.review_details(retrieved))


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'Requires FFmpeg and FFprobe')
class TimingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.master = cls.root / 'original.wav'
        cls.make(cls.master, '-f', 'lavfi', '-i', 'anoisesrc=r=48000:d=10:seed=142:amplitude=.4',
                 '-af', 'adelay=250:all=1,apad=pad_dur=0.35,pan=stereo|c0=c0|c1=-0.8*c0')

    @staticmethod
    def make(path, *args):
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', *map(str, args), str(path)],
                       check=True, timeout=25)

    @staticmethod
    def compare(original, candidate, **kwargs):
        return timing.compare(original, candidate, sync.probe(original), sync.probe(candidate), **kwargs)

    def test_sustained_ceiling_scan_includes_low_bitrate_mp3(self):
        original = self.root / '128-kbps.mp3'
        self.make(original, '-i', self.master, '-c:a', 'libmp3lame', '-b:a', '128k', '-cutoff', '16000')
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.multiple(sync, DATA=root, DATABASE=root/'audit.sqlite3',
                                CONFIG_FILE=root/'config.json'):
                evidence = sync.analyze_audio(original)
        self.assertEqual(evidence['metadata']['kbps'], 128)
        self.assertEqual(evidence['status'], 'REVIEW')
        ceiling = evidence['spectral_ceiling']
        self.assertGreaterEqual(ceiling['matching'], 5)
        self.assertGreater(ceiling['edge_hz'], 15000)
        self.assertLess(ceiling['edge_hz'], 16500)

    def test_silence_corrections_verify_after_320_kbps_conversion(self):
        for milliseconds in (-155, 500, 2000):
            with self.subTest(milliseconds=milliseconds):
                flac = self.root / f'{milliseconds}.flac'
                command = ('atrim=start=0.155,asetpts=PTS-STARTPTS' if milliseconds < 0
                           else f'adelay={milliseconds}:all=1')
                self.make(flac, '-i', self.master, '-af', command)
                measured = self.compare(self.master, flac)
                self.assertTrue(measured.get('correction_possible'), measured)
                self.assertAlmostEqual(measured['offset'], milliseconds/1000, delta=.001)
                corrected = self.root / f'{milliseconds}.mp3'
                before = sync.probe(self.master)
                timing.encode_corrected(flac, corrected, before, sync.probe(flac), measured)
                after = self.compare(self.master, corrected, search_offset=False)
                self.assertEqual(after['status'], 'Verified compatible', after)
                self.assertEqual(sync.probe(corrected)['kbps'], 320)
                self.assertLessEqual(abs(after['waveform_duration_delta']), .010)

    def test_missing_intro_is_never_replaced_by_silence(self):
        missing = self.root / 'missing.flac'
        self.make(missing, '-i', self.master, '-af', 'atrim=start=0.5,asetpts=PTS-STARTPTS')
        check = self.compare(self.master, missing)
        self.assertAlmostEqual(check['offset'], -.5, delta=.001)
        self.assertIn('original intro', check['reason'])
        self.assertFalse(check.get('correction_possible'))

    def test_added_musical_intro_cannot_be_trimmed(self):
        added = self.root / 'added.flac'
        self.make(added, '-f', 'lavfi', '-i', 'sine=f=331:r=48000:d=0.5', '-i', self.master,
                  '-filter_complex', '[0:a]pan=stereo|c0=c0|c1=c0[x];[x][1:a]concat=n=2:v=0:a=1')
        check = self.compare(self.master, added)
        self.assertAlmostEqual(check['offset'], .5, delta=.001)
        self.assertIn('candidate intro', check['reason'])
        self.assertFalse(check.get('correction_possible'))

    def test_drift_and_distinct_recording_require_review(self):
        drift = self.root / 'drift.flac'
        self.make(drift, '-i', self.master, '-af', 'asetrate=48036,aresample=48000')
        check = self.compare(self.master, drift)
        self.assertIn('offset varies', check['reason'])
        other = self.root / 'other.flac'
        self.make(other, '-f', 'lavfi', '-i', 'anoisesrc=r=48000:d=10:seed=214:amplitude=.4',
                  '-af', 'adelay=250:all=1,apad=pad_dur=0.35,pan=stereo|c0=c0|c1=-0.8*c0')
        check = self.compare(self.master, other)
        self.assertNotEqual(check['status'], 'Verified compatible')
        self.assertFalse(check.get('correction_possible'))

    def test_sample_rate_difference_can_be_corrected_but_channel_difference_is_held(self):
        different_rate = self.root / '44100.flac'
        self.make(different_rate, '-i', self.master, '-ar', '44100')
        measured = self.compare(self.master, different_rate)
        self.assertTrue(measured.get('correction_possible'), measured)
        corrected = self.root / 'resampled.mp3'
        timing.encode_corrected(different_rate, corrected, sync.probe(self.master),
                               sync.probe(different_rate), measured)
        self.assertEqual(sync.probe(corrected)['sample_rate'], 48000)
        self.assertEqual(self.compare(self.master, corrected, search_offset=False)['status'], 'Verified compatible')
        mono = self.root / 'mono.flac'
        self.make(mono, '-i', self.master, '-af', 'pan=mono|c0=c0')
        check = self.compare(self.master, mono)
        self.assertIn('Channel count differs', check['reason'])
        self.assertFalse(check.get('correction_possible'))

    def test_failed_reencode_verification_discards_only_the_temporary_correction(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            staged = work/'candidate.mp3'
            staged.write_bytes(b'keep this comparison')
            meta = {'sample_rate': 48000, 'duration': 208, 'channels': 2}
            source = measurement('flac', 1000, 22000, -5)
            baseline = measurement('mp3', 128, 16000, -88)
            proposal = {'status': 'Requires review', 'correction_possible': True, 'offset': -.155}
            reject = {'status': 'Requires review', 'reason': 'Waveform did not verify at zero offset'}
            with patch.object(timing, 'compare', side_effect=[proposal, reject]), \
                    patch.object(timing, 'encode_corrected', side_effect=lambda _s, dst, *_: dst.touch()), \
                    patch.object(sync, 'analyze_audio', return_value=measurement('mp3', 320, 20250, -5)):
                corrected, _, reason = audio.verify_correction(self.master, meta, self.master, source,
                                                                baseline, staged, work, None)
            self.assertIsNone(corrected)
            self.assertIn('failed verification', reason['reason'])
            self.assertFalse((work/'candidate-timing.mp3').exists())
            self.assertEqual(staged.read_bytes(), b'keep this comparison')


if __name__ == '__main__':
    unittest.main()
