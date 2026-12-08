from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import mp3_cleanup as cleanup
import soulseek_dj_sync as sync


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'Requires FFmpeg')
class MP3CleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.fixtures.cleanup)
        cls.files = Path(cls.fixtures.name).resolve()
        cls.recording = cls.files / 'recording.wav'
        cls.other = cls.files / 'other.wav'
        for path, multiplier in ((cls.recording, 1), (cls.other, 1.24)):
            # Non-repeating two-channel material with transients and a moving frequency.
            voice = f'0.22*sin(2*PI*{multiplier}*(210*t+22*t*t))+0.09*sin(2*PI*{multiplier}*1101*t)'
            cls.ffmpeg('-f', 'lavfi', '-i',
                       f'aevalsrc={voice}|0.8*({voice})+0.06*sin(2*PI*817*t):s=44100:d=4',
                       '-metadata', 'title=Test Recording', path)

    @staticmethod
    def ffmpeg(*args):
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', *map(str, args)],
                       capture_output=True, check=True, timeout=30)

    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve() / 'library'
        self.root.mkdir()
        self.trash = self.root.parent / 'test-trash'
        self.trash.mkdir()
        self.backups = self.root.parent / 'backups'
        self.config = {}
        self.enterContext(patch.object(sync, 'config_load', return_value=self.config))
        self.enterContext(patch.object(sync, 'analyze_audio', return_value={'status': 'PASS', 'decoded_duration': 4}))
        self.enterContext(patch.object(sync, 'record'))
        self.enterContext(patch.object(sync, 'REPORT_DIR', self.backups))
        self.enterContext(patch.object(cleanup, 'databases', side_effect=lambda _: getattr(self, 'db_paths', [])))
        self.enterContext(patch.object(cleanup, 'mixxx_closed', return_value=True))
        self.move = self.enterContext(patch.object(cleanup.runtime, 'move_to_trash', side_effect=self.move_to_test_trash))

    def move_to_test_trash(self, file):
        return file.rename(self.trash / file.name)

    def source(self, name='Track.wav'):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == '.wav':
            shutil.copyfile(self.recording, path)
        else:
            codec = {'.flac': 'flac', '.m4a': 'alac', '.aiff': 'pcm_s16be'}[path.suffix]
            self.ffmpeg('-i', self.recording, '-c:a', codec, path)
        return path

    def pair(self, name='Track.wav'):
        source = self.source(name)
        destination = source.with_suffix('.mp3')
        sync.encode_mp3(source, destination)
        return cleanup.verify(sync, source, destination)

    def database(self, source, destination=None):
        path = self.root.parent / 'mixxxdb.sqlite'
        self.db_paths = [path]
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE settings(name TEXT, value TEXT);
                INSERT INTO settings VALUES ('mixxx.schema.version', '39');
                CREATE TABLE track_locations(id INTEGER PRIMARY KEY, location TEXT UNIQUE, filename TEXT,
                    directory TEXT, filesize INTEGER, fs_deleted INTEGER, needs_verification INTEGER);
                CREATE TABLE library(id INTEGER PRIMARY KEY, location INTEGER, samplerate INTEGER, channels INTEGER,
                    beats BLOB, bpm_lock INTEGER, rating INTEGER, timesplayed INTEGER);
                CREATE TABLE cues(track_id INTEGER, hotcue INTEGER, position REAL, length REAL, label TEXT, color INTEGER);
                CREATE TABLE PlaylistTracks(playlist_id INTEGER, track_id INTEGER);
                CREATE TABLE crate_tracks(crate_id INTEGER, track_id INTEGER);
                INSERT INTO library VALUES (9, 1, 44100, 2, X'102030', 1, 4, 12);
                INSERT INTO cues VALUES (9, 2, 1183.25, 42.5, 'Loop', 12);
                INSERT INTO PlaylistTracks VALUES (7, 9);
                INSERT INTO crate_tracks VALUES (8, 9);
            """)
            db.execute('INSERT INTO track_locations VALUES (1, ?, ?, ?, ?, 0, 0)',
                       (str(source), source.name, str(source.parent), source.stat().st_size))
            if destination:
                db.execute('INSERT INTO track_locations VALUES (2, ?, ?, ?, ?, 0, 0)',
                           (str(destination), destination.name, str(destination.parent), destination.stat().st_size))
                db.execute('INSERT INTO library VALUES (10, 2, 44100, 2, X\'ABCD\', 1, 5, 22)')
        return path

    def dj_state(self, path):
        with closing(sqlite3.connect(path)) as db:
            return tuple(db.execute(f'SELECT * FROM {table}').fetchall()
                         for table in ('library', 'cues', 'PlaylistTracks', 'crate_tracks'))

    def test_verified_formats_and_nested_conversion_support_explicit_trash(self):
        for name in ('nested/genre/Track.wav', 'Lossless.flac', 'ALAC.m4a', 'PCM.aiff'):
            self.source(name)
        results = list(sync.convert_library_mp3(self.root, delete_sources=True))
        self.assertEqual(len(results), 4)
        for path, state, detail in results:
            self.assertEqual(state, 'Converted', detail)
            self.assertFalse(path.exists())
            self.assertTrue(path.with_suffix('.mp3').is_file())
            self.assertTrue((self.trash / path.name).is_file())

    def test_default_conversion_keeps_source_and_existing_mp3(self):
        source = self.source('nested/Track.wav')
        original = sync.audio_digest(source)
        result, = list(sync.convert_library_mp3(self.root))
        self.assertEqual(result[1], 'Converted', result[2])
        mp3 = source.with_suffix('.mp3')
        digest = sync.audio_digest(mp3)
        results = dict((path, status) for path, status, _ in sync.convert_library_mp3(self.root))
        self.assertEqual(results[source], 'Skipped')
        self.assertEqual(sync.audio_digest(source), original)
        self.assertEqual(sync.audio_digest(mp3), digest)
        self.move.assert_not_called()

    def test_aac_m4a_with_encoder_delay_and_padding(self):
        original = self.root / 'AAC.m4a'
        self.ffmpeg('-i', self.recording, '-c:a', 'aac', '-b:a', '192k', original)
        pair = self.root / 'AAC.mp3'
        sync.encode_mp3(original, pair)
        timing = cleanup.verify(sync, original, pair).timing
        self.assertLess(abs(timing['source_seconds'] - timing['mp3_seconds']), .085)
        self.assertLess(abs(timing['offset_seconds']), .001)
        padded = self.root / 'padded.mp3'
        sync.encode_mp3(original, padded, audio_filter='adelay=25:all=1,apad=pad_dur=0.028')
        padded_timing = cleanup.verify(sync, original, padded).timing
        self.assertAlmostEqual(padded_timing['offset_seconds'], .025, delta=.001)

    def test_chapter_labels_and_timing_must_survive_id3_rounding(self):
        original = {'chapters': [{'start_time': '0.3125', 'end_time': '4.0625', 'tags': {'title': 'Marker'}}]}
        matching = {'chapters': [{'start_time': '0.313', 'end_time': '4.063', 'tags': {'title': 'Marker'}}]}
        cleanup.verify_chapters(original, matching)
        with self.assertRaisesRegex(ValueError, 'chapter markers'):
            cleanup.verify_chapters(original, {'chapters': []})
        matching['chapters'][0]['tags']['title'] = 'Other'
        with self.assertRaisesRegex(ValueError, 'chapter markers'):
            cleanup.verify_chapters(original, matching)

    def test_embedded_artwork_and_tags_verify_before_trash(self):
        image = self.root.parent / 'cover.ppm'
        image.write_bytes(b'P6\n8 8\n255\n' + bytes([32, 96, 160])*64)
        cover = image.with_suffix('.png')
        self.ffmpeg('-i', image, '-frames:v', '1', cover)
        source = self.root / 'Artwork.m4a'
        self.ffmpeg('-i', self.recording, '-i', cover, '-map', '0:a', '-map', '1:v',
                    '-c:a', 'alac', '-c:v', 'copy', '-disposition:v', 'attached_pic',
                    '-metadata', 'artist=Test Artist', source)
        result, = list(sync.convert_library_mp3(self.root, delete_sources=True))
        self.assertEqual(result[1], 'Converted', result[2])
        meta = sync.probe(source.with_suffix('.mp3'), include_tags=True)
        self.assertEqual(meta['tags']['artist'], 'Test Artist')
        self.assertEqual(meta['tags']['title'], 'Test Recording')
        self.assertEqual(len(meta['artwork_streams']), 1)

    def test_existing_verified_counterpart_is_preserved_byte_for_byte(self):
        pair = self.pair()
        before = sync.audio_digest(pair.mp3)
        actual = pair.mp3.with_name('TRACK.MP3')
        pair.mp3.rename(actual)
        self.assertIn((pair.source, 'Converted'), [(path, state) for path, state, _ in sync.convert_library_mp3(self.root, delete_sources=True)])
        self.assertEqual(sync.audio_digest(actual), before)

    def test_two_mp3s_and_unpaired_source_are_excluded_from_cleanup(self):
        source = self.source('Unpaired.wav')
        one = self.root / 'One.mp3'
        two = self.root / 'Two.mp3'
        sync.encode_mp3(source, one)
        shutil.copyfile(one, two)
        before = {path: sync.audio_digest(path) for path in (one, two, source)}
        groups = cleanup.candidates([one, two, source])
        self.assertEqual(groups.get((source.parent, cleanup.name_key(source.stem))), None)
        self.assertEqual({path: sync.audio_digest(path) for path in before}, before)
        self.move.assert_not_called()

    def test_same_name_different_recording_corruption_and_similar_remix_are_errors(self):
        source = self.source()
        destination = source.with_suffix('.mp3')
        remix = self.root / 'Track (Remix).mp3'
        sync.encode_mp3(self.other, remix)
        self.assertNotIn((source.parent, cleanup.name_key(source.stem)), cleanup.candidates([remix]))
        for content in (remix.read_bytes(), b'broken MP3 payload'):
            destination.write_bytes(content)
            results = {path: (status, message) for path, status, message in sync.convert_library_mp3(self.root, delete_sources=True)}
            self.assertEqual(results[source][0], 'Failed')
            self.assertTrue(source.exists())
            self.assertEqual(destination.read_bytes(), content)
        self.move.assert_not_called()

    def test_mp3_safeguard_protects_suffix_and_disguised_content(self):
        from dataclasses import replace
        pair = self.pair()
        with self.assertRaisesRegex(ValueError, 'MP3 protection'):
            cleanup.trash_source(sync, replace(pair, source=pair.mp3), source_id=pair.mp3_identity)
        disguised = pair.source.with_name('disguised.wav')
        shutil.copyfile(pair.mp3, disguised)
        with self.assertRaisesRegex(ValueError, 'MP3 protection'):
            cleanup.trash_source(sync, replace(pair, source=disguised), source_id=cleanup.identity(disguised))
        self.move.assert_not_called()

    def test_mixxx_migration_preserves_identity_and_dj_data(self):
        pair = self.pair()
        path = self.database(pair.source)
        before = self.dj_state(path)
        result = cleanup.retire(sync, pair, self.root, self.config, self.backups)
        self.assertEqual(result['mixxx']['track_id'], 9)
        self.assertEqual(self.dj_state(path), before)
        self.assertEqual(self.dj_state(result['mixxx']['backup']), before)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute('SELECT location FROM track_locations WHERE id=1').fetchone(),
                             (str(pair.mp3),))
        self.assertFalse(pair.source.exists())

    def test_mixxx_destination_conflict_retains_both_entries(self):
        pair = self.pair()
        path = self.database(pair.source, pair.mp3)
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, 'already has an entry'):
            cleanup.retire(sync, pair, self.root, self.config, self.backups)
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(pair.source.exists())
        self.move.assert_not_called()

    def test_failed_migration_and_failed_trash_keep_original_and_dj_data(self):
        pair = self.pair()
        path = self.database(pair.source)
        before = path.read_bytes()
        with patch.object(cleanup, 'verified_backup', side_effect=sqlite3.OperationalError('backup unavailable')):
            results = dict((p, status) for p, status, _ in sync.convert_library_mp3(self.root, delete_sources=True))
        self.assertEqual(results[pair.source], 'Failed')
        self.move.assert_not_called()

        def fail_after_move(file):
            self.move_to_test_trash(file)
            raise OSError('Trash failed after moving the file')

        self.move.side_effect = fail_after_move
        results = dict((p, status) for p, status, _ in sync.convert_library_mp3(self.root, delete_sources=True))
        self.assertEqual(results[pair.source], 'Failed')
        self.assertTrue(pair.source.exists())
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(cleanup.identity(pair.mp3), pair.mp3_identity)
        self.assertEqual(list(self.root.glob('.dj-mp3-recovery-*')), [])

    def test_mixxx_new_process_after_trash_restores_original_and_rolls_back(self):
        pair = self.pair()
        path = self.database(pair.source)
        before = path.read_bytes()
        with patch.object(cleanup, 'mixxx_closed', side_effect=[True, False]):
            with self.assertRaisesRegex(ValueError, 'Close Mixxx'):
                cleanup.retire(sync, pair, self.root, self.config, self.backups)
        self.assertTrue(pair.source.exists())
        self.assertEqual(path.read_bytes(), before)

    def test_counterpart_changed_after_verification_prevents_trash(self):
        pair = self.pair()
        with pair.mp3.open('ab') as stream:
            stream.write(b'changed')
        with self.assertRaisesRegex(ValueError, 'changed'):
            cleanup.retire(sync, pair, self.root, self.config, self.backups)
        self.assertTrue(pair.source.exists())
        self.move.assert_not_called()


if __name__ == '__main__':
    unittest.main()
