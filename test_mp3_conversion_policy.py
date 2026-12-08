"""MP3 source bitrate, staging, and M4A workflow regressions."""
from fractions import Fraction
from pathlib import Path
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import overnight_audio
import overnight_library
from overnight_selection import ManualLibrary
import soulseek_dj_sync as sync


class BitratePolicyTests(unittest.TestCase):
    def test_lossy_ceilings_round_down_and_exact_rates_are_available(self):
        metadata = {'codec': 'aac', 'sample_rate': 44100, 'kbps': 999}
        for measured, target in ((128, 128), (192, 192), (256, 256), (173, 160),
                                 (Fraction('255.999'), 224), (31, 24), (8, 8)):
            with self.subTest(measured=measured), patch.object(sync, 'measured_audio_bitrate', return_value=measured):
                self.assertEqual(sync.mp3_encoding_settings('input.m4a', metadata)[0], target)

    def test_companded_pcm_does_not_get_the_lossless_exemption(self):
        metadata = {'codec': 'pcm_mulaw', 'sample_rate': 8000}
        with patch.object(sync, 'measured_audio_bitrate', return_value=64):
            self.assertEqual(sync.mp3_encoding_settings('input.wav', metadata)[0], 64)

    def test_packet_bitrate_uses_only_timed_audio_payload(self):
        packet_response = {'streams': [{'time_base': '1/48000'}], 'packets': [
            {'size': '400', 'duration': '960'}, {'size': '560', 'duration': '960'}]}
        result = subprocess.CompletedProcess([], 0, json.dumps(packet_response), '')
        with patch.object(sync, 'run_command', return_value=result) as tool:
            self.assertEqual(sync.measured_audio_bitrate('input.m4a'), 192)
        self.assertIn('a:0', tool.call_args.args[0])
        packet_response['packets'][0].pop('duration')
        result.stdout = json.dumps(packet_response)
        with patch.object(sync, 'run_command', return_value=result):
            with self.assertRaisesRegex(ValueError, 'safe lossy source bitrate'):
                sync.measured_audio_bitrate('input.m4a')

    def test_encrypted_m4a_is_rejected_by_probe(self):
        metadata = json.dumps({'streams': [{'codec_name': 'aac', 'codec_type': 'audio', 'codec_tag_string': 'enca'}]})
        with patch.object(sync, 'run_command', return_value=subprocess.CompletedProcess([], 0, metadata, '')):
            with self.assertRaisesRegex(ValueError, 'DRM'):
                sync.probe('encrypted.m4a')

    def test_soulseek_parses_m4a_share(self):
        report = json.dumps([{'User': {'Username': 'Peer'}, 'File': {
            'Filename': 'Music/Artist - Song.M4A', 'Codec': 'ALAC', 'Length': 240}}],
            ensure_ascii=False)
        candidate, = sync.parse_results(report, 'artist song')
        self.assertEqual(candidate.extension, '.m4a')
        self.assertTrue(sync.candidate_is_lossless(candidate))
        self.assertFalse(sync.advertised_quality(candidate))

    def test_candidate_preference_uses_codec_when_reported(self):
        def candidate(extension, bitrate, codec=''):
            return sync.Candidate(60, 'peer/track'+extension, 'track'+extension, extension, 'query',
                                  score=1.0, free_slot=True, bitrate=bitrate, codec=codec)

        candidates = [candidate('.mp3', 128), candidate('.m4a', 256), candidate('.mp3', 320),
                      candidate('.m4a', None, 'alac'), candidate('.flac', 1000)]
        ranked = sorted(candidates, key=sync.candidate_rank)
        self.assertTrue(all(sync.candidate_is_lossless(c) for c in ranked[:2]))
        self.assertEqual([(c.extension, c.bitrate) for c in ranked[2:]],
                         [('.mp3', 320), ('.m4a', 256), ('.mp3', 128)])
        self.assertTrue(all(not sync.advertised_quality(c) for c in ranked[:-1]))
        self.assertIn('320 kbps', sync.advertised_quality(ranked[-1]))


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'Requires FFmpeg and FFprobe')
class ConversionWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.fixtures = Path(folder.name).resolve()
        cls.make('Artist - Song.flac', '-f', 'lavfi', '-i',
                 'anoisesrc=r=48000:d=4:amplitude=0.25:seed=91', '-ac', '2')
        ppm = cls.fixtures / 'cover.ppm'
        ppm.write_bytes(b'P6\n8 8\n255\n' + bytes([30, 90, 200])*64)
        cls.make('cover.png', '-i', ppm, '-frames:v', '1')
        cls.make('Artist - Song.m4a', '-i', cls.fixtures/'Artist - Song.flac', '-i', cls.fixtures/'cover.png',
                 '-map', '0:a', '-map', '1:v', '-c:a', 'alac', '-c:v', 'copy',
                 '-disposition:v', 'attached_pic', '-metadata', 'artist=Artist', '-metadata', 'title=Song',
                 '-metadata', 'album=Test album')
        for rate in (128, 192, 256):
            cls.make(f'aac-{rate}.m4a', '-i', cls.fixtures/'Artist - Song.flac', '-c:a', 'aac', '-b:a', f'{rate}k')
        cls.make('raw.aac', '-i', cls.fixtures/'Artist - Song.flac', '-c:a', 'aac', '-b:a', '128k')
        cls.make('raw-remux.m4a', '-i', cls.fixtures/'raw.aac', '-c:a', 'copy')
        cls.make('vbr.m4a', '-i', cls.fixtures/'Artist - Song.flac', '-c:a', 'aac', '-q:a', '1.4')
        cls.make('source.opus', '-i', cls.fixtures/'Artist - Song.flac', '-c:a', 'libopus', '-b:a', '160k')
        cls.make('version.m4a', '-i', cls.fixtures/'Artist - Song.flac', '-c:a', 'aac',
                 '-b:a', '256k', '-metadata', 'version=Original Mix', '-movflags', 'use_metadata_tags')
        cls.make('native.mp3', '-i', cls.fixtures/'Artist - Song.flac', '-c:a', 'libmp3lame', '-b:a', '320k')

    @classmethod
    def make(cls, filename, *args):
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', *map(str, args), str(cls.fixtures/filename)],
                       check=True, timeout=25)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        context = patch.multiple(sync, DATA=self.root/'data', DATABASE=self.root/'quality.sqlite3',
                                 CONFIG_FILE=self.root/'config.json', REPORT_DIR=self.root/'reports')
        context.start()
        self.addCleanup(context.stop)
        self.cfg = {**sync.default_config(), 'output_dir': str(self.root/'library'), 'playlists': []}
        sync.ensure_tables()

    def test_real_aac_uses_measured_packet_bitrate_even_if_metadata_is_overstated(self):
        for filename in ('aac-128.m4a', 'aac-192.m4a', 'aac-256.m4a', 'vbr.m4a'):
            with self.subTest(filename=filename):
                source = self.fixtures/filename
                measured = sync.measured_audio_bitrate(source)
                expected = max(rate for rate in sync.MP3_HIGH_RATES if rate <= measured)
                destination = self.root/Path(filename).with_suffix('.mp3')
                real_probe = sync.probe
                def overstated(path):
                    result = real_probe(path)
                    return {**result, 'kbps': 999} if path == source else result
                with patch.object(sync, 'probe', side_effect=overstated):
                    result = sync.encode_mp3(source, destination)
                self.assertEqual(sync.probe(destination)['kbps'], expected)
                self.assertLessEqual(sync.measured_audio_bitrate(destination), measured)
                self.assertEqual(result['source_codec'], 'aac')
                self.assertEqual(result['source_kbps'], float(measured))

    def test_raw_aac_transport_headers_do_not_raise_the_measured_audio_bitrate(self):
        self.assertEqual(sync.measured_audio_bitrate(self.fixtures/'raw.aac'),
                         sync.measured_audio_bitrate(self.fixtures/'raw-remux.m4a'))

    def test_lossless_conversion_and_native_copy_keep_tags_and_cover(self):
        for name in ('Artist - Song.flac', 'Artist - Song.m4a'):
            source = self.fixtures/name
            output = self.root/(source.suffix[1:]+'.mp3')
            sync.encode_mp3(source, output)
            self.assertEqual(sync.probe(output)['kbps'], 320)
        output = self.root/'m4a.mp3'
        tags = sync.tags(output)
        self.assertEqual((tags['artist'], tags['title']), ('Artist', 'Song'))
        result = subprocess.check_output(['ffprobe','-v','error','-show_streams','-show_format','-of','json',str(output)])
        metadata = json.loads(result)
        self.assertEqual(metadata['format']['tags']['album'], 'Test album')
        self.assertTrue(any(s['disposition']['attached_pic'] for s in metadata['streams']))
        original = self.root/'original-untagged.mp3'
        native = self.fixtures/'native.mp3'
        start, end = overnight_library.tag_bounds(native)
        original.write_bytes(native.read_bytes()[start:end])
        prepared = self.root/'tagged-replacement.mp3'
        overnight_library.preserve_tags(original, output, prepared)
        self.assertEqual(sync.tags(prepared), tags)
        self.assertEqual(len(sync.probe(prepared)['artwork_streams']), 1)
        sync.encode_mp3(self.fixtures/'version.m4a', self.root/'version.mp3')
        self.assertEqual(sync.tags(self.root/'version.mp3')['version'], 'Original Mix')
        with patch.object(sync, 'measured_audio_bitrate', side_effect=AssertionError('Native MP3 should be copied')):
            sync.encode_mp3(native, self.root/'native.mp3')
        self.assertEqual(native.read_bytes(), (self.root/'native.mp3').read_bytes())

    def test_universal_conversion_uses_codec_and_keeps_sources(self):
        kinds = {
            'wav': ['-c:a', 'pcm_s16le'],
            'aiff': ['-c:a', 'pcm_s16be'],
            'aifc': ['-f', 'aiff', '-c:a', 'pcm_s16le'],
            'aac': ['-af', 'lowpass=f=6000', '-c:a', 'aac', '-b:a', '128k'],
            'opus': ['-af', 'lowpass=f=6000', '-c:a', 'libopus', '-b:a', '160k'],
            'ogg': ['-c:a', 'vorbis', '-strict', 'experimental', '-q:a', '5'],
            'wma': ['-c:a', 'wmav2', '-b:a', '192k'],
            'wv': ['-c:a', 'wavpack'],
        }
        library = self.root / 'universal'
        library.mkdir()
        for kind, opts in kinds.items():
            source = library / f'Audio {kind}.{kind}'
            subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(self.fixtures/'Artist - Song.flac'),
                            '-map', '0:a:0', '-map_metadata', '-1', *opts, str(source)], check=True, timeout=25)
        native = library / 'Native.mp3'
        shutil.copyfile(self.fixtures/'native.mp3', native)
        before = {path: sync.audio_digest(path) for path in library.iterdir()}
        rows = {path.suffix[1:]: (state, reason) for path, state, reason in sync.convert_library_mp3(library, delete_sources=False)}
        self.assertEqual(rows['mp3'][0], 'Skipped')
        for kind in kinds:
            self.assertEqual(rows[kind][0], 'Converted', rows[kind])
            source = library / f'Audio {kind}.{kind}'
            meta = sync.probe(source)
            output = sync.probe(source.with_suffix('.mp3'))
            if sync.is_lossless_codec(meta['codec']):
                self.assertEqual(output['kbps'], 320)
            else:
                self.assertLessEqual(output['kbps'], sync.measured_audio_bitrate(source))
        self.assertEqual(before, {path: sync.audio_digest(path) for path in before})

    def test_youtube_and_soundcloud_publication_use_native_download_and_shared_encoder(self):
        for provider, filename, url in (
            ('youtube', 'source.opus', 'https://www.youtube.com/watch?v=abcdefghijk'),
            ('soundcloud', 'aac-256.m4a', 'https://soundcloud.com/artist/song'),
        ):
            with self.subTest(provider=provider):
                src = self.fixtures/filename
                def download(cmd, **kwargs):
                    self.assertNotIn('--audio-format', cmd)
                    self.assertNotIn('-x', cmd)
                    folder = Path(cmd[cmd.index('-o')+1]).parent
                    shutil.copy2(src, folder/filename)
                    return subprocess.CompletedProcess(cmd, 0)

                item = {'artist': 'Artist', 'title': 'Song', 'uri': url, 'seconds': 4}
                output = self.root/f'{provider}.mp3'
                sync.download_playlist_track({'name': 'Test'}, item, url, output, provider=provider, runner=download)
                self.assertLessEqual(sync.measured_audio_bitrate(output), sync.measured_audio_bitrate(src))
                saved = sync.published_audio_quality(output)
                encoding = saved['measurements'][-1]['encoding']
                self.assertEqual(encoding['source_codec'], sync.probe(src)['codec'])
                self.assertIn('lossy format conversion', saved['reason'])

    def test_soulseek_alac_m4a_download_publishes_a_verified_mp3(self):
        source = self.fixtures/'Artist - Song.m4a'
        candidate = sync.Candidate(4, 'peer/Artist - Song.m4a', 'Artist - Song.m4a',
                                   '.m4a', 'artist song', size=source.stat().st_size)
        item = {'artist': 'Artist', 'title': 'Song', 'uri': 'offline:song', 'seconds': 4}

        def transfer(cmd, **kwargs):
            output_dir = Path(cmd[cmd.index('--output-dir')+1])
            shutil.copy2(source, output_dir/candidate.filename)
            return subprocess.CompletedProcess(cmd, 0)

        output = self.root/'soulseek.mp3'
        with patch.object(sync, 'find_sockseek', return_value='offline-sockseek'):
            sync.download_playlist_track({'name': 'Test'}, item, 'slsk://peer/Artist%20-%20Song.m4a',
                                         output, candidate=candidate, runner=transfer, extended_candidate=False)
        self.assertEqual(sync.probe(output)['codec'], 'mp3')
        self.assertEqual(sync.probe(output)['kbps'], 320)
        self.assertEqual(sync.published_audio_quality(output)['measurements'][-1]['encoding']['source_codec'], 'alac')
        self.assertFalse(list(self.root.rglob('*.m4a')))

    def test_manual_lookup_and_library_conversion_keep_m4a_source(self):
        original = self.root/'Artist - Song.m4a'
        shutil.copy2(self.fixtures/'Artist - Song.m4a', original)
        before = sync.audio_digest(original)
        lookup = ManualLibrary({**self.cfg, 'output_dir': str(self.root)}, self.root/'staging', threading.Event())
        rows, errors = lookup.files('artist song', [original], None)
        self.assertEqual(errors, [])
        self.assertEqual([r['current_format'] for r in rows], ['M4A'])
        self.assertEqual(list(sync.convert_library_flac(self.root))[0][1], 'Converted')
        self.assertEqual(sync.audio_digest(original), before)
        self.assertEqual(sync.probe(original.with_suffix('.mp3'))['kbps'], 320)

    def test_old_inflated_overnight_candidate_cannot_replace_a_library_file(self):
        original = self.root/'Song.mp3'
        source = self.root/'candidate.m4a'
        staged = self.root/'candidate.mp3'
        shutil.copy2(self.fixtures/'native.mp3', original)
        shutil.copy2(self.fixtures/'aac-128.m4a', source)
        shutil.copy2(self.fixtures/'native.mp3', staged)
        unchanged = sync.audio_digest(original)
        track = {'path': str(original), 'fingerprint': sync.fingerprint(original), 'status': 'review',
                 'action': {'kind': 'apply', 'manual_approval': True},
                 'verified': {'staged': str(staged), 'candidate': {'codec': 'aac'}, 'applicable': True, 'aligned': True,
                              'original_hash': unchanged, 'staged_hash': sync.audio_digest(staged)}}
        with self.assertRaisesRegex(ValueError, '320 kbps Soulseek source minimum'):
            overnight_library.apply(track, self.fail)
        self.assertEqual(sync.audio_digest(original), unchanged)
        self.assertFalse((self.root/'publication.mp3').exists())

    def test_overnight_rejects_low_bitrate_aac_before_conversion(self):
        original = self.root/'Song.mp3'
        shutil.copy2(self.fixtures/'native.mp3', original)
        stage = self.root/'incoming'
        stage.mkdir()
        incoming = stage/'Artist - Song.m4a'
        shutil.copy2(self.fixtures/'aac-128.m4a', incoming)
        candidate = sync.Candidate(4, 'peer/Artist - Song.m4a', incoming.name, '.m4a', 'artist song',
                                   size=incoming.stat().st_size)
        track = {'path': str(original), 'fingerprint': sync.fingerprint(original), 'manual_request': True,
                 'item': {'artist': 'Artist', 'title': 'Song', 'uri': '', 'seconds': 4}}
        with patch.object(sync, 'handle_audio') as convert, self.assertRaisesRegex(ValueError, '320 kbps'):
            overnight_audio.verify(track, candidate, incoming, stage, stage/'verify', self.cfg, 3)
        convert.assert_not_called()
        self.assertEqual(original.read_bytes(), (self.fixtures/'native.mp3').read_bytes())
