from contextlib import closing
import json
from pathlib import Path
import sqlite3
import shutil
import subprocess
import threading
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import library_filenames as names
from playlist_downloads import versioned_title
from song_titles import _title_parts, format_title, soulseek_content_rating
import soulseek_dj_sync as sync


class FilenameTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.manifests = self.root / 'journal'

    def media(self, filename):
        path = self.root / filename
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b'encoded audio + embedded tags')
        return path

    def proposal(self, path, metadata=None, history=('', '', ''), references=()):
        return names.propose(path, self.root, metadata or {}, history, references)

    def test_tag_credits_file_versions_and_artist_folders(self):
        cases = [
            ('01 - Buunshin - Walk Me Home [Digital Media] [FLAC].mp3',
             {'artist': 'Buunshin & Taiki Nulight', 'title': 'Walk Me Home'},
             'Buunshin & Taiki Nulight - Walk Me Home.mp3'),
            ('Zoey808/4. B2b.mp3', {}, 'Zoey808 - B2b.mp3'),
            ('ISOxo/08 MOLLY TALK.mp3', {}, 'ISOxo - MOLLY TALK.mp3'),
            ('Artist/Album/01 - Song.flac', {}, 'Artist - Song.flac'),
            ('Artist_Title_Original_Mix.mp3', {}, 'Artist - Title (Original Mix).mp3'),
            ('Artist - Song - Remixer Remix.mp3', {}, 'Artist - Song (Remixer Remix).mp3'),
            ('Artist - Song [Extended Edit].mp3', {}, 'Artist - Song (Extended Edit).mp3'),
            ('Artist/1999.FLAC', {'title': '1999'}, 'Artist - 1999.FLAC'),
            ('Artist - 7 Rings.mp3', {}, 'Artist - 7 Rings.mp3'),
        ]
        for src, meta, expected in cases:
            with self.subTest(src=src):
                path = self.media(src)
                self.assertEqual(self.proposal(path, meta).name, expected)
        path = self.media('Bass/01 - Title.mp3')
        self.assertEqual(self.proposal(path).name, '')
        verified = self.proposal(path, history=('GRiZ;Artist B', 'Title', ''))
        self.assertEqual(verified.name, 'GRiZ & Artist B - Title.mp3')

    def test_preview_examples_and_second_pass(self):
        examples = {
            'Gala - Freed From Desire (Club Mix) [Dirty] 128 BPM.mp3':
                'Gala - Freed From Desire (Club Mix).mp3',
            'Jack Harlow - SUVs _Zarka Flip_ FREE DL.mp3':
                'Jack Harlow - SUVs (Zarka Flip).mp3',
            'Shoreline Mafia - BANDS [Twopercent Flip] 140BPM.mp3':
                'Shoreline Mafia - BANDS (Twopercent Flip).mp3',
            'Cloonee - Sippin Yak (DENNETT Remix) (Dirty).mp3':
                'Cloonee - Sippin Yak (DENNETT Remix).mp3',
            'ATB - 9PM (Till I Come) (Original Mix).mp3':
                'ATB - 9PM (Till I Come) (Original Mix).mp3',
            'DJ - Track [Club Mix | Dirty | 128 BPM] | (Explicit).mp3':
                'DJ - Track (Club Mix).mp3',
        }
        paths = {self.media(name): expected for name, expected in examples.items()}
        atb = next(path for path in paths if path.name.startswith('ATB'))
        linked = next(path for path in paths if path.name.startswith('Gala'))
        before = {path.name for path in self.root.iterdir()}
        with patch.object(names, 'read_tags', return_value={}):
            rows, errors = names.scan(self.root, None, {names.path_key(linked)}, threading.Event())
        self.assertEqual(errors, [])
        self.assertEqual({row.path: row.name for row in rows},
                         {path: expected for path, expected in paths.items() if path != atb})
        self.assertEqual({path.name for path in self.root.iterdir()}, before)
        self.assertFalse(next(row for row in rows if row.path == linked).safe_default)
        for expected in examples.values():
            self.assertEqual(self.proposal(self.media(expected)).name, expected)

    def test_title_words_and_version_labels_keep_their_meaning(self):
        for title in ('Talk Dirty', 'Dirty', 'Explicit Content', 'Song 128', '212',
                      '128 BPM', '9PM (Till I Come)', 'Song (12)'):
            self.assertEqual(format_title(title)[0], title)
        self.assertEqual(soulseek_content_rating('Talk Dirty'), ('Talk Dirty', False))
        self.assertEqual(soulseek_content_rating('Talk Dirty (Dirty)'), ('Talk Dirty', False))
        self.assertEqual(soulseek_content_rating('Talk Dirty [Clean]'), ('Talk Dirty', True))
        self.assertEqual(format_title('Song 128', '128.0'), ('Song', ''))
        self.assertEqual(format_title('128', '128'), ('128', ''))
        self.assertEqual(format_title('Song 128 128 BPM', '128'), ('Song 128', '128'))
        row = self.proposal(self.media('DJ - Song 128.mp3'),
                            {'artist': 'DJ', 'title': 'Song 128', 'bpm': '128'})
        self.assertEqual((row.name, row.tag_title), ('DJ - Song 128.mp3', ''))
        row = self.proposal(self.media('DJ - Song 130.mp3'), {'title': 'Song', 'bpm': '130'})
        self.assertEqual(row.name, 'DJ - Song.mp3')
        for label in ('Club Mix', 'Extended Mix', 'Original Mix', 'Radio Edit',
                      'DENNETT Remix', 'Zarka Flip', 'VIP', 'Bootleg'):
            formatted, _ = format_title(f'Song [{label}] [Explicit]')
            self.assertEqual(formatted, f'Song ({label})')
            self.assertEqual(format_title(formatted)[0], formatted)
        self.assertEqual(_title_parts('BANDS [Twopercent Flip] 140BPM'),
                         ('bands', {('flip', 'Twopercent')}))
        self.assertEqual(versioned_title('SUVs _Zarka Flip_ FREE DL'),
                         ('suvs', ('zarka flip',)))

    def test_conflicting_version_labels_are_preserved_for_review(self):
        path = self.media('DJ - Song (Club Mix) [Dirty].mp3')
        row = self.proposal(path, {'artist': 'DJ', 'title': 'Song (Extended Mix) [Explicit]'})
        self.assertEqual(row.name, 'DJ - Song (Club Mix).mp3')
        self.assertEqual(row.tag_title, 'Song (Extended Mix)')
        self.assertFalse(row.safe_default)

    def test_new_download_uses_verified_label_and_keeps_parentheses(self):
        filename = 'Gala - Freed From Desire (Club Mix) [Dirty] 128 BPM.mp3'
        candidate = sync.Candidate(300, 'peer', filename, '.mp3', filename)
        candidate.matched_title = 'Freed From Desire (Club Mix)'
        item = {'artist': 'Gala', 'title': 'Freed From Desire'}
        title, bpm = sync.download_title(item, candidate)
        self.assertEqual((title, bpm), ('Freed From Desire (Club Mix)', '128'))
        with patch.object(sync, 'db') as db:
            db.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = []
            destination = sync.new_download_path(self.root, f'Gala - {title}', 'test')
        self.assertEqual(destination.name, 'Gala - Freed From Desire (Club Mix).mp3')

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg tools unavailable')
    def test_real_preview_updates_title_and_preserves_dj_tags_with_undo(self):
        from mutagen.id3 import ID3, TBPM, TIT2, TXXX

        path = self.root / 'DJ - Track [Zarka Flip] (Dirty) 128 BPM.mp3'
        subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i',
                        'sine=frequency=440:duration=0.1', str(path)], check=True)
        tags = ID3(path)
        tags.add(TIT2(encoding=3, text=['Track [Zarka Flip] (Dirty) 128 BPM']))
        tags.add(TBPM(encoding=3, text=['128']))
        annotations = {'Explicit': '1', 'Mixxx Cue Points': 'cues', 'Beat Grid': 'grid'}
        for key, value in annotations.items():
            tags.add(TXXX(encoding=3, desc=key, text=[value]))
        tags.save(path)
        original = path.read_bytes()

        rows, errors = names.scan(self.root, None, set(), threading.Event())
        self.assertEqual(errors, [])
        self.assertEqual([(row.name, row.tag_title) for row in rows],
                         [('DJ - Track (Zarka Flip).mp3', 'Track (Zarka Flip)')])
        self.assertEqual(path.read_bytes(), original)
        manifest = names.apply(rows, self.manifests, set())
        tags = ID3(path.with_name(rows[0].name))
        self.assertEqual(str(tags['TIT2']), 'Track (Zarka Flip)')
        self.assertEqual(str(tags['TBPM']), '128')
        for key, value in annotations.items():
            self.assertEqual(str(tags[f'TXXX:{key}']), value)
        self.assertEqual(names.scan(self.root, None, set(), threading.Event()), ([], []))
        self.assertEqual(names.undo(manifest, set()), [])
        self.assertEqual(path.read_bytes(), original)

    def test_metadata_only_preview_is_journaled_and_restored(self):
        from mutagen.id3 import ID3, TIT2

        path = self.media('DJ - Song.mp3')
        tags = ID3()
        tags.add(TIT2(encoding=3, text=['Song (Explicit) (140 BPM)']))
        tags.save(path)
        original = path.read_bytes()
        row = self.proposal(path, {'artist': 'DJ', 'title': str(tags['TIT2'])})
        self.assertEqual((row.name, row.tag_title, row.tempo), (path.name, 'Song', '140'))
        manifest = names.apply([row], self.manifests, set())
        tags = ID3(path)
        self.assertEqual((str(tags['TIT2']), str(tags['TBPM'])), ('Song', '140'))
        self.assertEqual(names.undo(manifest, set()), [])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(names.undo(manifest, set()), [])

    def test_collision_blocks_whole_batch_and_rollback_preserves_file(self):
        a, b = self.media('A.mp3'), self.media('B.mp3')
        first = self.proposal(a, {'artist': 'DJ', 'title': 'Song'})
        second = self.proposal(b, {'artist': 'DJ', 'title': 'Song'})
        with self.assertRaises(FileExistsError):
            names.apply([first, second], self.manifests, set())
        self.assertTrue(a.exists() and b.exists())
        self.assertFalse(self.manifests.exists())
        original = a.read_bytes()
        manifest = names.apply([first], self.manifests, set())
        self.assertEqual(a.with_name(first.name).read_bytes(), original)
        self.assertFalse(a.exists())
        self.assertEqual(names.undo(manifest, set()), [])
        self.assertEqual(a.read_bytes(), original)

    def test_failed_second_move_restores_first_without_overwriting(self):
        a, b = self.media('A.mp3'), self.media('B.mp3')
        first = self.proposal(a, {'artist': 'DJ', 'title': 'First'})
        second = self.proposal(b, {'artist': 'DJ', 'title': 'Second'})
        move = names.move

        def failure(source, target):
            if source == b:
                raise OSError('Simulated file failure')
            return move(source, target)
        with patch.object(names, 'move', side_effect=failure):
            with self.assertRaisesRegex(RuntimeError, 'rolled back'):
                names.apply([first, second], self.manifests, set())
        self.assertTrue(a.exists() and b.exists())
        self.assertFalse(a.with_name(first.name).exists())

    def test_mixxx_reference_is_read_only_and_requires_explicit_override(self):
        path = self.media('Song.mp3')
        database = self.root / 'mixxxdb.sqlite'
        with closing(sqlite3.connect(database)) as db, db:
            db.execute('CREATE TABLE track_locations(location TEXT)')
            db.execute('INSERT INTO track_locations VALUES (?)', (str(path),))
        before = database.read_bytes()
        refs, errors = names.mixxx_references([database])
        self.assertFalse(errors)
        item = self.proposal(path, {'artist': 'DJ', 'title': 'Song'}, references=refs)
        self.assertTrue(item.referenced)
        self.assertFalse(item.safe_default)
        with self.assertRaisesRegex(ValueError, 'Mixxx references'):
            names.apply([item], self.manifests, refs)
        manifest = names.apply([item], self.manifests, refs, allow_referenced=True)
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(json.loads(manifest.read_text())['entries'][0]['state'], 'renamed')


if __name__ == '__main__':
    unittest.main()
