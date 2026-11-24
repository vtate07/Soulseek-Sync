from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import library_filenames as names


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
