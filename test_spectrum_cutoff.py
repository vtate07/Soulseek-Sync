"""Isolated, offline integration tests using real FFmpeg-generated PCM."""

import math
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import spectrum_cutoff as detector


class BandEvidenceTests(unittest.TestCase):
    def test_ceiling_requires_a_consistent_majority_of_excerpt_estimates(self):
        def excerpt(edge):
            return dict(edge_hz=edge, drop_db=55, stopband_db=-65)
        recurring = [excerpt(15800), excerpt(16000), excerpt(16100), excerpt(15900), excerpt(16300)]
        evidence = detector.sustained_ceiling(recurring + [{}, {}])
        self.assertEqual((evidence['matching'], evidence['sampled']), (5, 7))
        self.assertEqual(evidence['edge_hz'], 16000)
        self.assertIsNone(detector.sustained_ceiling(recurring[:4] + [excerpt(14500), {}, {}]))

    def test_ceiling_detection_covers_the_upper_range_below_target(self):
        bands = [1.0 if i < 100 else 1e-7 for i in range(128)]
        self.assertAlmostEqual(detector._ceiling(bands)['edge_hz'], 18750, delta=detector.BAND_HZ)

    def test_isolated_high_frequency_bin_does_not_hide_an_edge(self):
        bands = [1.0 if i < 86 else 1e-7 for i in range(128)]
        bands[110] = 1.0
        edge = detector._edge(bands)
        self.assertIsNotNone(edge)
        self.assertLess(edge, detector.DEFAULT_CUTOFF_HZ)

    def test_contiguous_high_frequency_bands_report_supported_edge(self):
        bands = [1.0 if i < 86 else 1e-7 for i in range(128)]
        bands[106:112] = [1.0] * 6
        edge = detector._edge(bands)
        self.assertEqual(edge, 112 * detector.BAND_HZ)
        self.assertGreaterEqual(edge, detector.DEFAULT_CUTOFF_HZ)

    def test_weak_isolated_passband_is_not_an_edge(self):
        bands = [1e-7] * 128
        bands[85] = 1.0
        self.assertIsNone(detector._edge(bands))

    def test_two_occupied_high_bands_are_insufficient(self):
        bands = [1.0 if i < 75 else 1e-7 for i in range(128)]
        bands[108:110] = [1.0] * 2
        self.assertLess(detector._edge(bands), detector.DEFAULT_CUTOFF_HZ)

    def test_shelves_and_gradual_rolloff_are_not_hard_edges(self):
        for shelf_db in (6, 20, 25, 30, 40):
            bands = [1.0 if i < 85 else 10 ** (-shelf_db / 10)
                     for i in range(128)]
            with self.subTest(shelf_db=shelf_db):
                edge = detector._edge(bands)
                self.assertTrue(edge is None or edge >= detector.DEFAULT_CUTOFF_HZ)
        bands = [10 ** (-max(0, i - 75) / 5) for i in range(128)]
        self.assertIsNone(detector._edge(bands))

    def test_deep_stopband_noise_is_not_high_support(self):
        bands = [1.0 if i < 86 else 1e-5 for i in range(128)]
        self.assertLess(detector._edge(bands), detector.DEFAULT_CUTOFF_HZ)

    def test_snippet_aggregation_requires_repeated_consistent_support(self):
        result = subprocess.CompletedProcess([], 0, b"\0" * (detector.FFT_SIZE * 8))
        for profiles, expected in (
                ([20062.5] * 2 + [22125.0] * 2 + [21000.0] * 2, 20062.5),
                ([16031.25] * 4 + [20062.5] * 2, None),
                ([None] * 4 + [20062.5] * 2, None),
                ([16031.25] * 4 + [None] * 2, None)):
            with self.subTest(profiles=profiles):
                with mock.patch.object(detector.subprocess, "run", return_value=result), \
                        mock.patch.object(detector, "_power_bands", return_value=[0.0] * 128), \
                        mock.patch.object(detector, "_edge", side_effect=profiles):
                    self.assertEqual(detector.estimate_cutoff("unused.wav", 6), expected)


@unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required")
class SpectrumCutoffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="spectrum-cutoff-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.paths = {}
        for cutoff in (16000, 17000, 18000, 18500, 19000, 19500, 20000):
            path = Path(cls.temp.name) / (str(cutoff) + ".wav")
            graph = ("anoisesrc=r=48000:d=6:seed=412:amplitude=0.5[noise];"
                     f"sinc=r=48000:lp={cutoff}:lptaps=2047[ir];"
                     "[noise][ir]afir=gtype=none,"
                     "pan=stereo|c0=c0|c1=-1*c0[out]")
            cls._generate(path, ["-filter_complex", graph, "-map", "[out]"])
            cls.paths[cutoff] = path
        cls.silence = Path(cls.temp.name) / "silence.wav"
        cls._generate(cls.silence, ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"])
        cls.tone = Path(cls.temp.name) / "tone.wav"
        cls._generate(cls.tone, ["-f", "lavfi", "-i", "sine=f=12000:r=48000"])
        cls.high_tone = Path(cls.temp.name) / "high-tone.wav"
        cls._generate(cls.high_tone, ["-f", "lavfi", "-i", "sine=f=20000:r=48000"])
        cls.fullband = Path(cls.temp.name) / "fullband.wav"
        cls._generate(cls.fullband, ["-f", "lavfi", "-i",
                                    "anoisesrc=r=48000:d=6:seed=413:amplitude=0.5,"
                                    "pan=stereo|c0=c0|c1=-1*c0"])
        cls.mp3 = Path(cls.temp.name) / "fullband-320.mp3"
        cls._generate(cls.mp3, ["-i", str(cls.fullband)],
                       codec_options=["-c:a", "libmp3lame", "-b:a", "320k"])
        cls.shelves = []
        for shelf_db in (6, 20, 25, 30):
            path = Path(cls.temp.name) / f"shelf-{shelf_db}.wav"
            cls._generate(path, ["-i", str(cls.paths[20000]), "-af",
                                f"firequalizer=gain='if(lt(f,16000),0,-{shelf_db})'"
                                ":accuracy=10:delay=0.05"])
            cls.shelves.append(path)
        cls.shelf_mp3 = Path(cls.temp.name) / "shelf-30-320.mp3"
        cls._generate(cls.shelf_mp3, ["-i", str(cls.shelves[-1])],
                      codec_options=["-c:a", "libmp3lame", "-b:a", "320k"])
        cls.shelf_opus = Path(cls.temp.name) / "shelf-30-256.opus"
        cls._generate(cls.shelf_opus, ["-i", str(cls.shelves[-1])],
                      codec_options=["-c:a", "libopus", "-b:a", "256k"])
        cls.compressed_lowpasses = []
        for codec, rate, extension in (("libopus", "256k", "opus"),
                                       ("libmp3lame", "320k", "mp3")):
            path = Path(cls.temp.name) / f"lowpass-16000.{extension}"
            cls._generate(path, ["-i", str(cls.paths[16000])],
                          codec_options=["-c:a", codec, "-b:a", rate])
            cls.compressed_lowpasses.append(path)
        cls.rolloff = Path(cls.temp.name) / "gradual-rolloff.wav"
        cls._generate(cls.rolloff, ["-i", str(cls.fullband), "-af",
                                   "lowpass=f=14000:p=2,lowpass=f=14000:p=2"])
        cls.mixed = Path(cls.temp.name) / "mixed.wav"
        cls._generate(cls.mixed, ["-i", str(cls.paths[16000]),
                                 "-i", str(cls.fullband), "-filter_complex",
                                 "[0:a]volume='if(lt(t,2),1,0)':eval=frame[low];"
                                 "[1:a]volume='if(lt(t,2),0,0.001)':eval=frame[quiet];"
                                 "[low][quiet]amix=inputs=2:normalize=0[out]",
                                 "-map", "[out]"])
        cls.brief_noise = Path(cls.temp.name) / "brief-noise.wav"
        cls._generate(cls.brief_noise, ["-f", "lavfi", "-i",
                                       "anoisesrc=r=48000:d=6:seed=414,"
                                       "volume='if(lt(t,2),1,0)':eval=frame"])

    @staticmethod
    def _generate(path, arguments, codec_options=None):
        if codec_options is None:
            codec_options = ["-c:a", "pcm_f32le"]
        subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
                        "-threads", "1", "-filter_threads", "1",
                        "-filter_complex_threads", "1", *arguments,
                        "-t", "6", *codec_options, "-y", str(path)],
                       check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, timeout=30)

    def test_real_lowpass_edges(self):
        for cutoff in (16000, 17000, 18000, 18500, 19000):
            with self.subTest(cutoff=cutoff):
                measured = detector.estimate_cutoff(self.paths[cutoff], 6)
                self.assertIsNotNone(measured)
                self.assertLessEqual(abs(measured - cutoff), 250)
                self.assertLess(measured + detector.BOUNDARY_TOLERANCE_HZ,
                                detector.DEFAULT_CUTOFF_HZ)

    def test_exact_boundary_accepts_measured_support_with_bin_tolerance(self):
        self.assertEqual(detector.DEFAULT_CUTOFF_HZ, 19500)
        measured = detector.estimate_cutoff(self.paths[19500], 6)
        self.assertIsNotNone(measured)
        self.assertGreaterEqual(measured, detector.DEFAULT_CUTOFF_HZ)
        self.assertLessEqual(measured - 19500, detector.BOUNDARY_TOLERANCE_HZ)

    def test_above_boundary_reports_support(self):
        for cutoff in (19500, 20000):
            with self.subTest(cutoff=cutoff):
                measured = detector.estimate_cutoff(self.paths[cutoff], 6)
                self.assertIsNotNone(measured)
                self.assertGreaterEqual(measured, detector.DEFAULT_CUTOFF_HZ)
                self.assertLessEqual(abs(measured - cutoff), 250)

    def test_real_fft_shelves_including_320_mp3_are_not_low_cutoffs(self):
        for path in [*self.shelves, self.shelf_mp3, self.shelf_opus, self.rolloff]:
            with self.subTest(path=path.name):
                measured = detector.estimate_cutoff(path, 6)
                self.assertTrue(measured is None or measured >= detector.DEFAULT_CUTOFF_HZ,
                                f"{path.name}: {measured}")

    def test_compressed_lowpass_is_low_or_inconclusive_not_high_support(self):
        # Codec smear can prevent a confident edge; None must remain reviewable.
        for path in self.compressed_lowpasses:
            with self.subTest(path=path.name):
                measured = detector.estimate_cutoff(path, 6)
                self.assertTrue(measured is None or measured < detector.DEFAULT_CUTOFF_HZ,
                                f"{path.name}: {measured}")

    def test_mixed_loud_lowpass_and_quiet_fullband_is_inconclusive(self):
        self.assertIsNone(detector.estimate_cutoff(self.mixed, 6))

    def test_twenty_khz_opposite_phase_stereo_reports_high_support(self):
        measured = detector.estimate_cutoff(self.paths[20000], 6)
        self.assertIsNotNone(measured)
        self.assertGreaterEqual(measured, detector.DEFAULT_CUTOFF_HZ)
        self.assertLessEqual(abs(measured - 20000), 250)

    def test_fullband_and_mp3_320_report_high_support(self):
        for path in (self.fullband, self.mp3):
            with self.subTest(path=path.name):
                measured = detector.estimate_cutoff(path, 6)
                self.assertIsNotNone(measured)
                self.assertGreaterEqual(measured, detector.DEFAULT_CUTOFF_HZ)
                self.assertLessEqual(measured, detector.MAX_SUPPORT_HZ)

    def test_high_support_in_only_one_snippet_is_inconclusive(self):
        self.assertIsNone(detector.estimate_cutoff(self.brief_noise, 6))

    def test_silence_and_tonal_audio_are_inconclusive(self):
        for path in (self.silence, self.tone, self.high_tone):
            with self.subTest(path=path.name):
                self.assertIsNone(detector.estimate_cutoff(path, 6))

    def test_short_excerpt(self):
        measured = detector.estimate_cutoff(self.paths[16000], 0.5)
        self.assertIsNotNone(measured)
        self.assertLessEqual(abs(measured - 16000), 250)

    def test_decode_error(self):
        self.assertIsNone(detector.estimate_cutoff(Path(self.temp.name) / "absent.wav", 6))
        self.assertIsNone(detector.estimate_cutoff(self.tone, 10000))

    def test_invalid_duration(self):
        for duration in (None, "bad", 0, -1, math.inf, math.nan):
            with self.subTest(duration=duration):
                self.assertIsNone(detector.estimate_cutoff(self.tone, duration))

    def test_ffmpeg_failure_and_timeout(self):
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("ffmpeg", 20)):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(detector.subprocess, "run", side_effect=error):
                    self.assertIsNone(detector.estimate_cutoff(self.tone, 6))

    def test_decode_resource_limits_are_preserved(self):
        with mock.patch.object(detector.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, b"")) as run:
            self.assertIsNone(detector.estimate_cutoff("unused.wav", 6000))
        command = run.call_args.args[0]
        self.assertEqual(run.call_args.kwargs["timeout"], 20)
        self.assertEqual(command[command.index("-t") + 1], "2.0")
        for option in ("-threads", "-filter_threads", "-filter_complex_threads"):
            self.assertEqual(command[command.index(option) + 1], "1")


if __name__ == "__main__":
    unittest.main()
