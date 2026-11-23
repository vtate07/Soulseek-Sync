"""Offline tests using disposable Mixxx databases and the five-track pilot."""
from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from mixxx_changes import INITIAL, SYNC, preview_changes, review_version
from mixxx_library import list_playlists, locate_database, snapshot
from mixxx_manifest import Manifest
from mixxx_metadata import decode_fixed_grid, fingerprint
from mixxx_sync import discard_export, export_changes, file_hash, library_key, recover_export
from rekordbox_xml import file_url, local_path, validate_xml


PILOT = Path(os.environ.get('MIXXX_RB_PILOT', Path.home() / 'Music' / 'Mixxx-RB-Pilot'))
PLAYLIST = 'playlist:1'

SCHEMA = """
CREATE TABLE settings (name TEXT, value TEXT);
INSERT INTO settings VALUES ('mixxx.schema.version', '39');
CREATE TABLE library (
    id INTEGER PRIMARY KEY, location INTEGER, datetime_added TEXT, artist TEXT, title TEXT,
    album TEXT, album_artist TEXT, genre TEXT, composer TEXT, grouping TEXT, year TEXT,
    tracknumber TEXT, comment TEXT, duration REAL, bitrate INTEGER, samplerate INTEGER,
    channels INTEGER, bpm REAL, key TEXT, key_id INTEGER, rating INTEGER, color INTEGER,
    beats BLOB, beats_version TEXT, mixxx_deleted INTEGER
);
CREATE TABLE track_locations (id INTEGER PRIMARY KEY, location TEXT, fs_deleted INTEGER);
CREATE TABLE cues (
    id INTEGER PRIMARY KEY, track_id INTEGER, type INTEGER, position REAL, length REAL,
    hotcue INTEGER, label TEXT, color INTEGER
);
CREATE TABLE Playlists (id INTEGER PRIMARY KEY, name TEXT, hidden INTEGER, position INTEGER);
CREATE TABLE PlaylistTracks (id INTEGER PRIMARY KEY, playlist_id INTEGER, track_id INTEGER, position INTEGER);
CREATE TABLE crates (id INTEGER PRIMARY KEY, name TEXT, show INTEGER);
CREATE TABLE crate_tracks (crate_id INTEGER, track_id INTEGER);
INSERT INTO Playlists VALUES (1, 'Bassline & friends', 0, 1);
"""


def varint(number):
    encoded = bytearray()
    number %= 2 ** 64
    while number >= 128:
        encoded.append((number & 127) | 128)
        number >>= 7
    encoded.append(number)
    return bytes(encoded)


def grid(frame, bpm):
    position = b'\x08' + varint(frame)
    return b'\x0a\x09\x09' + struct.pack('<d', bpm) + b'\x12' + bytes([len(position)]) + position


def xml_tracks(path):
    return {node.attrib['TrackID']: node for node in ET.parse(path).findall('./COLLECTION/TRACK')}


def hot_cues(track):
    return {int(mark.get('Num')): mark for mark in track.findall('POSITION_MARK') if mark.get('Num') != '-1'}


class SyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.db = self.root / 'mixxxdb.sqlite'
        self.manifest = Manifest(self.root / 'data' / 'manifest.sqlite3')
        self.library = library_key(self.db)
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.executescript(SCHEMA)

    def sql(self, query, params=()):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            return connection.execute(query, params).fetchall()

    def track(self, identifier=10, filename='é 音 #100% [&].mp3', rate=48000, *, add=True):
        path = self.root / 'Songs' / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes([identifier]) * 140000)
        self.sql('INSERT INTO track_locations VALUES (?, ?, 0)', (identifier + 1000, str(path)))
        self.sql("""
            INSERT INTO library VALUES (?, ?, 'pilot-date', 'A & B', 'Tune <live>', 'Album', '',
                'Garage', 'Composer', 'Bassline', '2025', '2/7', 'a "quote"', 20, 320, ?, 1,
                120, 'Am', 22, 3, 16744448, ?, 'BeatGrid-2.0', 0)
        """, (identifier, identifier + 1000, rate, grid(-rate // 16, 120)))
        if add:
            self.sql('INSERT INTO PlaylistTracks (playlist_id, track_id, position) VALUES (1, ?, ?)',
                     (identifier, identifier))
        return path

    def cue(self, identifier, slot, seconds, *, rate=48000, kind=1, length=0, color=0xff8000, label=''):
        self.sql("""
            INSERT INTO cues (track_id, type, position, length, hotcue, label, color) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (identifier, kind, seconds * 2 * rate, length * 2 * rate, slot, label, color))

    def preview(self, mode=INITIAL, selected=(PLAYLIST,), complete=False):
        return preview_changes(self.db, selected, complete, self.manifest.load(self.library), mode)

    def export(self, plan, *, tracks=None, playlists=None, grids=(), copy=False):
        if tracks is None:
            tracks = {i for i, row in plan.tracks.items() if row.automatic}
        if playlists is None:
            playlists = {key for key, item in plan.playlists.items() if not item.blocked and item.reason != 'Unchanged'}
        return export_changes(self.manifest, self.library, plan, tracks, playlists, grids, self.root, copy)

    def confirm(self):
        self.manifest.complete(self.library, self.manifest.pending(self.library)['id'])

    def initial(self, *, copy=False):
        path = self.export(self.preview(), copy=copy)
        self.confirm()
        return path

    def test_schema_discovery_and_snapshot_read_only_in_wal(self):
        discovered = self.root / 'Library/Containers/org.mixxx.mixxx/Data/Library/Application Support/Mixxx'
        discovered.mkdir(parents=True)
        (discovered / 'mixxxdb.sqlite').touch()
        self.assertEqual(locate_database(self.root), discovered / 'mixxxdb.sqlite')
        with closing(sqlite3.connect(self.db)) as live:
            self.assertEqual(live.execute('PRAGMA journal_mode = WAL').fetchone()[0], 'wal')
            live.execute("INSERT INTO Playlists VALUES (2, 'Committed in WAL', 0, 2)")
            live.commit()
            live.execute("UPDATE Playlists SET name='Uncommitted' WHERE id=2")
            with snapshot(self.db) as reader:
                self.assertEqual(reader.execute('SELECT name FROM Playlists WHERE id=2').fetchone()[0],
                                 'Committed in WAL')
                with self.assertRaises(sqlite3.OperationalError):
                    reader.execute('DELETE FROM Playlists')
            live.rollback()
        self.sql("UPDATE settings SET value='40'")
        with self.assertRaisesRegex(ValueError, 'schema 40'):
            list_playlists(self.db)

    def test_initial_exact_timing_colors_unicode_and_playlist_order(self):
        first = self.track()
        second = self.track(20, 'Other.wav')
        self.cue(10, 0, 7.000010416666, label='A & 音')
        self.cue(10, 2, 10, kind=4, length=2)
        self.cue(10, -1, 3, kind=2)
        self.cue(10, -1, 14, kind=4, length=2)
        self.cue(10, 16, 2)
        self.cue(20, 1, 4)
        self.sql("INSERT INTO Playlists VALUES (2, 'Second', 0, 2), (3, 'History', 2, 3)")
        self.sql("INSERT INTO PlaylistTracks (playlist_id, track_id, position) VALUES (1, 20, -1), (2, 10, 0)")
        self.sql("INSERT INTO crates VALUES (4, 'Favorites', 1), (5, 'Hidden', 0)")
        self.sql('INSERT INTO crate_tracks VALUES (4, 20)')
        audio_before = {p: fingerprint(p) for p in (first, second)}
        plan = self.preview(selected=(PLAYLIST, 'playlist:2', 'crate:4'))
        self.assertEqual(list(list_playlists(self.db)), [PLAYLIST, 'playlist:2', 'crate:4'])
        path = self.export(plan)
        self.assertEqual(validate_xml(path), {'10': first, '20': second})
        tracks = xml_tracks(path)
        track = tracks['10']
        self.assertEqual(track.get('Name'), 'Tune <live>')
        self.assertEqual(track.get('Artist'), 'A & B')
        self.assertEqual(track.get('Comments'), 'a "quote"')
        self.assertEqual(track.get('TrackNumber'), '2')
        self.assertEqual(track.get('Tonality'), '8A')
        self.assertEqual(track.get('Rating'), '153')
        self.assertEqual(track.get('Colour'), '0xFF8000')
        self.assertEqual(track.find('TEMPO').attrib, {'Inizio': '-0.0625', 'Bpm': '120', 'Metro': '4/4', 'Battito': '1'})
        self.assertIn('%23100%25%20%5B%26%5D', track.get('Location'))
        self.assertEqual(local_path(track.get('Location')), first)
        self.assertEqual({int(m.get('Num')) for m in track.findall('POSITION_MARK')}, {-1, 0, 2})
        self.assertEqual(hot_cues(track)[0].get('Start'), '7.00001042')
        self.assertEqual(hot_cues(track)[0].get('Name'), 'A & 音')
        self.assertEqual([hot_cues(track)[0].get(channel) for channel in ('Red', 'Green', 'Blue')],
                         ['255', '128', '0'])
        loop = hot_cues(track)[2]
        self.assertEqual((loop.get('Type'), loop.get('Start'), loop.get('End')), ('4', '10', '12'))
        self.assertEqual([(m.get('Type'), m.get('Start'), m.get('End')) for m in track.findall(
            "POSITION_MARK[@Num='-1']")], [('0', '3', None), ('4', '14', '16')])
        folders = ET.parse(path).find('./PLAYLISTS/NODE')
        self.assertEqual([node.get('Key') for node in folders[0]], ['20', '10', '20'])
        self.assertEqual([node.get('Key') for node in folders[1]], ['10'])
        self.assertEqual([node.get('Key') for node in folders[2][0]], ['20'])
        self.assertTrue(any('slot 16' in msg for msg in plan.tracks['10'].track.unsupported))
        self.assertEqual({p: fingerprint(p) for p in audio_before}, audio_before)
        self.assertIn('A & B', (path.parent / 'import-notes.txt').read_text())

    def test_cue_additions_and_moves_omit_grid_and_protect_other_slots(self):
        path = self.track()
        self.cue(10, 0, 2, label='Original A')
        self.cue(10, 1, 4)
        original = xml_tracks(self.initial())['10']
        self.sql('UPDATE cues SET position=672000, label=? WHERE hotcue=0', ('New A label',))
        self.cue(10, 2, 10, label='Test C')
        self.sql('UPDATE library SET bpm=124, beats=?, key_id=17, title=?', (grid(4200, 124), 'Renamed'))
        plan = self.preview(SYNC)
        row = plan.tracks['10']
        self.assertTrue(row.grid_changed and row.metadata_changed and row.cues_changed)
        self.assertIn('Beatgrid Changed — Review Required', row.reasons)
        self.assertIn('Metadata changed (Name, Tonality)', row.reasons)
        self.assertTrue(any('label and color' in word for word in row.warnings))
        updated = xml_tracks(self.export(plan))['10']
        self.assertEqual(updated.get('Location'), file_url(path))
        self.assertEqual(updated.get('TrackID'), original.get('TrackID'))
        self.assertIsNone(updated.find('TEMPO'))
        self.assertIsNone(updated.get('AverageBpm'))
        self.assertIsNone(updated.get('Name'))
        self.assertIsNone(updated.get('Tonality'))
        marks = hot_cues(updated)
        self.assertEqual([marks[i].get('Start') for i in range(3)], ['7', '4', '10'])
        self.assertEqual(marks[0].get('Name'), 'Original A')
        self.assertEqual(marks[1].attrib, hot_cues(original)[1].attrib)
        self.assertEqual(self.preview(SYNC).tracks['10'].cue_updates.keys(), {'h0', 'h2'})
        self.confirm()
        row = self.preview(SYNC).tracks['10']
        self.assertEqual(row.cue_updates, {})
        self.assertTrue(row.grid_changed and row.metadata_changed and row.cues_changed)
        replacement = xml_tracks(self.export(self.preview(SYNC), grids={'10'}))['10']
        self.assertEqual(replacement.find('TEMPO').get('Inizio'), '0.0875')
        self.assertEqual(replacement.find('TEMPO').get('Bpm'), '124')
        self.assertEqual(replacement.findall('POSITION_MARK'), [])
        self.confirm()
        self.assertFalse(self.preview(SYNC).tracks['10'].grid_changed)
        self.assertTrue(self.preview(SYNC).tracks['10'].metadata_changed)

    def test_cue_deletion_loop_and_memory_changes_are_reported(self):
        self.track()
        self.cue(10, 0, 1)
        self.cue(10, -1, 2, kind=2)
        self.cue(10, 1, 5, kind=4, length=1)
        self.initial()
        self.sql('DELETE FROM cues WHERE hotcue=0')
        self.sql('UPDATE cues SET position=position+96000 WHERE hotcue IN (-1, 1)')
        row = self.preview(SYNC).tracks['10']
        self.assertIn('Deleted hot cue A', row.reasons)
        self.assertTrue(any('Deleting hot cue A' in warning for warning in row.warnings))
        self.assertTrue(any('loop and memory' in warning for warning in row.warnings))
        self.assertFalse(row.automatic)
        with self.assertRaisesRegex(ValueError, 'Select at least one'):
            self.export(self.preview(SYNC))
        self.cue(10, 2, 12)
        update = xml_tracks(self.export(self.preview(SYNC)))['10']
        self.assertEqual({i: m.get('Start') for i, m in hot_cues(update).items()}, {0: '1', 1: '5', 2: '12'})

    def test_new_playlist_membership_and_reordering_use_existing_identity_only(self):
        self.track()
        self.track(20, 'two.wav')
        self.initial()
        self.track(30, 'three.wav', add=False)
        self.sql("INSERT INTO Playlists VALUES (2, 'New set', 0, 2)")
        self.sql("INSERT INTO PlaylistTracks (playlist_id, track_id, position) VALUES (2, 30, 0), (2, 10, 1)")
        self.sql('UPDATE PlaylistTracks SET position=-1 WHERE playlist_id=1 AND track_id=20')
        before = self.preview(SYNC, selected=(PLAYLIST, 'playlist:2'))
        self.assertEqual(before.counts()['New tracks'], 1)
        self.assertEqual(before.counts()['New playlists'], 1)
        self.assertEqual(before.playlists[PLAYLIST].reason, 'Playlist reordered')
        with self.assertRaisesRegex(ValueError, 'Select all new tracks'):
            self.export(before, tracks=set())
        path = self.export(before)
        tracks = xml_tracks(path)
        self.assertEqual(set(tracks['10'].attrib), {'Location', 'TrackID'})
        self.assertIsNone(tracks['20'].find('TEMPO'))
        self.assertIsNotNone(tracks['30'].find('TEMPO'))
        self.confirm()
        self.sql('DELETE FROM PlaylistTracks WHERE playlist_id=1 AND track_id=10')
        after = self.preview(SYNC, selected=(PLAYLIST, 'playlist:2'))
        self.assertEqual(after.playlists[PLAYLIST].reason, 'Playlist membership changed')
        self.assertEqual(after.playlists[PLAYLIST].members, ['20'])
        self.assertEqual(after.playlists['playlist:2'].reason, 'Unchanged')

    def test_full_scope_includes_unfiled_and_missing_tracks_are_not_dropped_silently(self):
        self.track()
        second = self.track(20, 'unfiled.wav', add=False)
        self.assertEqual(set(self.preview(complete=True).tracks), {'10', '20'})
        self.sql('UPDATE library SET location=348573 WHERE id=10')
        second.unlink()
        plan = self.preview(complete=True)
        self.assertEqual(plan.counts()['Missing audio'], 2)
        self.assertTrue(plan.playlists[PLAYLIST].blocked)
        self.assertTrue(all(row.track.media is None for row in plan.tracks.values()))
        with self.assertRaisesRegex(ValueError, 'Select at least one'):
            self.export(plan)

    def test_removed_tracks_and_playlists_reported(self):
        self.track()
        self.track(20, 'second.wav')
        self.sql("INSERT INTO Playlists VALUES (2, 'Other', 0, 2)")
        self.sql('INSERT INTO PlaylistTracks (playlist_id, track_id, position) VALUES (2, 10, 0)')
        self.export(self.preview(selected=(PLAYLIST, 'playlist:2')))
        self.confirm()
        self.sql('DELETE FROM library WHERE id=20')
        self.sql('DELETE FROM Playlists WHERE id=2')
        plan = self.preview(SYNC)
        self.assertTrue(plan.playlists[PLAYLIST].blocked)
        self.assertTrue(any('removed or hidden' in text for text in plan.removed_tracks))
        self.assertTrue(any('Other: no longer visible' in text for text in plan.warnings))

    def test_same_path_replacement_and_relocation_require_manual_reconciliation(self):
        path = self.track()
        self.initial()
        original = path.stat()
        with path.open('r+b') as stream:
            stream.seek(48000)  # outside the three sampled windows
            stream.write(b'changed despite preserving size and mtime')
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
        self.cue(10, 0, 1)
        replaced = self.preview(SYNC)
        row = replaced.tracks['10']
        self.assertEqual(row.track.media['sample'], row.previous['media']['sample'])
        self.assertIn('Audio file replaced or changed', row.reasons)
        self.assertTrue(row.blocked and row.can_reconcile)
        self.manifest.reconcile(self.library, replaced.revision, row.id, row.track.as_source())
        self.assertTrue(self.preview(SYNC).tracks['10'].automatic)

        moved = path.with_name('Moved #.mp3')
        path.rename(moved)
        self.sql('UPDATE track_locations SET location=?', (str(moved),))
        plan = self.preview(SYNC)
        row = plan.tracks['10']
        self.assertIn('Audio relocated', row.reasons)
        self.assertTrue(row.blocked and row.can_reconcile)
        self.manifest.reconcile(self.library, plan.revision, row.id, row.track.as_source())
        result = xml_tracks(self.export(self.preview(SYNC)))['10']
        self.assertEqual(local_path(result.get('Location')), moved)

    def test_same_file_with_changed_library_and_location_ids_keeps_xml_id(self):
        path = self.track()
        self.initial()
        self.sql('UPDATE library SET id=51, datetime_added=? WHERE id=10', ('replacement row',))
        self.sql('UPDATE PlaylistTracks SET track_id=51')
        self.sql('UPDATE track_locations SET id=550')
        self.sql('UPDATE library SET location=550')
        self.cue(51, 0, 1)
        plan = self.preview(SYNC)
        self.assertEqual(list(plan.tracks), ['10'])
        self.assertEqual(plan.tracks['10'].track.source_id, 51)
        self.assertEqual(local_path(xml_tracks(self.export(plan))['10'].get('Location')), path)
        self.confirm()
        self.assertEqual(self.manifest.load(self.library).tracks['10']['source_id'], 51)

    def test_shared_physical_files_report_ambiguity(self):
        path = self.track()
        duplicate = self.track(20, 'two.wav')
        duplicate.unlink()
        os.link(path, duplicate)
        plan = self.preview()
        self.assertTrue(all(row.blocked for row in plan.tracks.values()))
        self.assertTrue(all('Ambiguous file identity' in row.reasons for row in plan.tracks.values()))

    def test_unsupported_grids_and_suspicious_timings_are_reported(self):
        self.track()
        self.track(20, 'two.wav')
        self.track(30, 'three.wav')
        self.sql("UPDATE library SET beats_version='BeatMap-1.0', bpm=355 WHERE id=10")
        self.sql("UPDATE library SET beats=x'0a99' WHERE id=20")
        self.sql("UPDATE library SET beats=NULL WHERE id=30")
        self.cue(20, 0, 50)
        self.cue(30, 0, 1)
        self.cue(30, 0, 2)
        plan = self.preview()
        self.assertTrue(any('variable-tempo grid' in text for text in plan.tracks['10'].track.warnings))
        self.assertTrue(any('Unusual BPM' in text for text in plan.tracks['10'].track.warnings))
        self.assertTrue(any('could not be decoded' in text for text in plan.tracks['20'].track.warnings))
        self.assertTrue(any('outside the audio duration' in text for text in plan.tracks['20'].track.warnings))
        self.assertIn('Missing beatgrid', plan.tracks['30'].track.warnings)
        self.assertTrue(any('Duplicate source' in text for text in plan.tracks['30'].track.unsupported))
        self.assertTrue(all(track.find('TEMPO') is None for track in xml_tracks(self.export(plan)).values()))
        self.assertEqual(decode_fixed_grid(grid(-255, 132)), (-255, 132))
        with self.assertRaises(ValueError):
            decode_fixed_grid(b'\x0a\xff')

    def test_legacy_grid_and_unlisted_audio_extension(self):
        self.track(filename='Legacy.opus')
        self.sql("UPDATE library SET beats=?, beats_version='BeatGrid-1.0'", (struct.pack('<dd', 136, 9600.5),))
        plan = self.preview()
        self.assertTrue(any('listed audio formats' in text for text in plan.tracks['10'].track.warnings))
        track = xml_tracks(self.export(plan))['10']
        self.assertAlmostEqual(float(track.find('TEMPO').get('Inizio')), 9600.5 / 48000, delta=1e-8)
        self.assertEqual(track.find('TEMPO').get('Bpm'), '136')

    def test_review_persists_and_invalidates_verification_after_grid_edit(self):
        self.track()
        self.initial()
        plan = self.preview(SYNC)
        track = plan.tracks['10'].track
        self.assertEqual(plan.review_status(plan.tracks['10']), 'Unchecked')
        self.manifest.set_review(self.library, '10',
                                 {'state': 'Manually Verified', 'version': review_version(track)})
        next_plan = self.preview(SYNC)
        self.assertEqual(next_plan.review_status(next_plan.tracks['10']), 'Manually Verified')
        self.sql('UPDATE library SET beats=?', (grid(100, 120),))
        changed = self.preview(SYNC)
        self.assertEqual(changed.review_status(changed.tracks['10']), 'Needs Review')

    def test_unconfirmed_exports_persist_and_cannot_reexport_until_resolved(self):
        self.track()
        before = self.preview()
        xml = self.export(before)
        pending = Manifest(self.manifest.path).pending(self.library)
        self.assertEqual(Path(pending['xml']), xml)
        self.assertEqual(pending['status'], 'pending')
        self.assertEqual(self.manifest.load(self.library).tracks, {})
        self.assertEqual(self.preview(SYNC).counts()['New tracks'], 1)
        with self.assertRaisesRegex(ValueError, 'pending export'):
            self.export(before)
        discard_export(self.manifest, self.library, pending)
        self.assertTrue(xml.is_file())
        self.assertIsNone(self.manifest.pending(self.library))
        xml2 = self.export(self.preview())
        self.assertNotEqual(xml, xml2)
        self.confirm()
        self.assertEqual(self.preview(SYNC).counts()['Unchanged tracks'], 1)
        with self.assertRaisesRegex(ValueError, 'Select at least one'):
            self.export(self.preview())
        self.assertFalse(self.manifest.pilot_ready())

    def test_staged_export_is_recoverable_before_and_after_atomic_rename(self):
        self.track()
        with patch('mixxx_sync.recover_export', side_effect=InterruptedError('interrupted before publish')):
            with self.assertRaises(InterruptedError):
                self.export(self.preview())
        pending = self.manifest.pending(self.library)
        self.assertEqual(pending['status'], 'staged')
        self.assertFalse(Path(pending['xml']).exists())
        with self.assertRaisesRegex(ValueError, 'Publish'):
            self.confirm()
        publish = self.manifest.publish

        def interrupted(library, identifier, callback):
            def interrupt_after_rename(row, data):
                callback(row, data)
                raise InterruptedError('interrupted after rename')
            return publish(library, identifier, interrupt_after_rename)

        with patch.object(self.manifest, 'publish', side_effect=interrupted):
            with self.assertRaises(InterruptedError):
                recover_export(self.manifest, self.library, pending['id'])
        xml = Path(pending['xml'])
        self.assertTrue(xml.is_file())
        self.assertEqual(self.manifest.pending(self.library)['status'], 'staged')
        self.assertEqual(recover_export(self.manifest, self.library, pending['id']), xml)
        self.confirm()
        self.assertEqual(self.preview(SYNC).counts()['Unchanged tracks'], 1)

    def test_stale_preview_and_tampered_xml_are_detected(self):
        self.track()
        before = self.preview()
        path = self.export(before)
        original = path.read_bytes()
        path.write_bytes(original + b' ')
        with self.assertRaisesRegex(ValueError, 'XML has changed'):
            self.confirm()
        self.assertFalse(self.manifest.load(self.library).tracks)
        path.write_bytes(original)
        self.confirm()
        with self.assertRaisesRegex(ValueError, 'sync history changed'):
            self.export(before)
        self.assertIsNone(self.manifest.pending(self.library))

    def test_copy_preserves_bytes_metadata_originals_and_stable_target(self):
        first = self.track(filename='folder one/Same name.mp3')
        second = self.track(20, 'folder two/Same name.mp3')
        first.chmod(0o640)
        before = {p: (p.stat(), file_hash(p)) for p in (first, second)}
        self.cue(10, 0, 1.25)
        p = self.initial(copy=True)
        locations = validate_xml(p)
        self.assertNotEqual(locations['10'], locations['20'])
        for key, source in (('10', first), ('20', second)):
            copied = locations[key]
            self.assertTrue(copied.is_relative_to(p.parent / 'Audio'))
            self.assertEqual(file_hash(copied), before[source][1])
            self.assertEqual(copied.stat().st_mode, before[source][0].st_mode)
            self.assertLess(abs(copied.stat().st_mtime_ns - before[source][0].st_mtime_ns), 1000)
            self.assertEqual(file_hash(source), before[source][1])
        self.assertEqual(hot_cues(xml_tracks(p)['10'])[0].get('Start'), '1.25')
        self.sql('UPDATE cues SET position=192000')
        update = self.export(self.preview(SYNC), copy=False)
        self.assertEqual(validate_xml(update), {'10': locations['10']})
        self.assertFalse((update.parent / 'Audio').exists())
        self.confirm()
        locations['10'].unlink()
        row = self.preview(SYNC).tracks['10']
        self.assertTrue(row.blocked and row.can_reconcile)

    def test_failed_copy_and_source_disappearance_do_not_publish(self):
        first = self.track()
        self.track(20, 'another.mp3')
        preview = self.preview()
        with patch('mixxx_sync.verified_copy', side_effect=OSError('copy failed')):
            with self.assertRaisesRegex(OSError, 'copy failed'):
                self.export(preview, copy=True)
        self.assertFalse(list(self.root.glob('Mixxx Rekordbox *')))
        self.assertFalse(list(self.root.glob('.mixxx-export-*')))
        self.assertIsNone(self.manifest.pending(self.library))
        first.unlink()
        with self.assertRaises(OSError):
            self.export(preview)
        self.assertFalse(list(self.root.glob('Mixxx Rekordbox *')))

    def test_validator_rejects_dangling_playlist_keys(self):
        self.track()
        xml = self.export(self.preview())
        tree = ET.parse(xml)
        tree.find('./PLAYLISTS/NODE/NODE/TRACK').set('Key', '999')
        modified = self.root / 'invalid.xml'
        tree.write(modified)
        with self.assertRaisesRegex(ValueError, 'Unresolved track'):
            validate_xml(modified)

    def test_five_track_confirmation_gate_uses_confirmed_cue_and_grid_history(self):
        for identifier in range(10, 15):
            self.track(identifier, f'{identifier}.wav')
        self.initial()
        self.assertFalse(self.manifest.pilot_ready())
        self.cue(10, 0, 7)
        self.export(self.preview(SYNC))
        self.assertFalse(self.manifest.pilot_ready())
        self.confirm()
        self.assertTrue(self.manifest.pilot_ready())
        self.assertEqual(self.preview(SYNC).counts()['Unchanged tracks'], 4)
        # Initial labels and colors on new hot cues still require verification on reimport.
        self.assertTrue(self.preview(SYNC).tracks['10'].cues_changed)


@unittest.skipUnless((PILOT / 'mixxx-five.sqlite').is_file(), 'Five-track Mixxx pilot is not available')
class BasslinePilotTests(unittest.TestCase):
    def test_real_schema_records_against_rekordbox_pilot_xml(self):
        fixture = PILOT / 'mixxx-five.sqlite'
        reference = xml_tracks(PILOT / 'exports/frankwap-bassline.xml')
        cue_probe = xml_tracks(PILOT / 'update-test/I-cue-update-no-tempo.xml')['12001']
        fixture_hash = file_hash(fixture)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            database = root / 'bassline.sqlite'
            shutil.copyfile(fixture, database)
            with closing(sqlite3.connect(database)) as db, db:
                name = db.execute("SELECT id FROM Playlists WHERE name='Bassline Pilot - Five Tracks'").fetchone()[0]
                for identifier, location in db.execute('SELECT id, location FROM track_locations').fetchall():
                    path = root / Path(location).name
                    # The timing comes from the real records. Temp media isolates the pilot's original paths.
                    path.write_bytes(b'disposable audio placeholder')
                    db.execute('UPDATE track_locations SET location=? WHERE id=?', (str(path), identifier))
                db.execute('UPDATE track_locations SET id=17001 WHERE id=947')
                db.execute('UPDATE library SET location=17001 WHERE id=947')
            selected = (f'playlist:{name}',)
            manifest = Manifest(root / 'history.sqlite3')
            library = library_key(database)

            def preview(mode):
                return preview_changes(database, selected, False, manifest.load(library), mode)

            initial = preview(INITIAL)
            output = export_changes(manifest, library, initial, initial.tracks, selected, (), root)
            tracks = xml_tracks(output)
            self.assertEqual(set(tracks), set(reference))
            self.assertEqual([n.get('Key') for n in ET.parse(output).find('./PLAYLISTS/NODE/NODE')],
                             ['945', '947', '946', '948', '949'])
            expected_anchor_frames = {'945': 18470, '946': 9383, '947': -255, '948': -73, '949': -9394}
            expected_cue_samples = {'948': {0: 1192417.38028169}, '949': {0: 1228612, 1: 8486212}}
            for identifier, track in tracks.items():
                old = reference[identifier]
                tempo = track.find('TEMPO')
                self.assertAlmostEqual(float(tempo.get('Inizio')), expected_anchor_frames[identifier] / 44100, delta=1e-8)
                self.assertLess(abs(float(tempo.get('Inizio')) - float(old.find('TEMPO').get('Inizio'))), .0005)
                self.assertEqual(float(tempo.get('Bpm')), float(old.find('TEMPO').get('Bpm')))
                self.assertEqual(track.get('Tonality'), old.get('Tonality'))
                marks = hot_cues(track)
                self.assertEqual(marks.keys(), hot_cues(old).keys())
                for slot, mark in marks.items():
                    start = float(mark.get('Start'))
                    self.assertAlmostEqual(start, expected_cue_samples[identifier][slot] / 88200, delta=1e-8)
                    self.assertAlmostEqual(float(hot_cues(old)[slot].get('Start')) - start, .011, delta=.0005)
            manifest.complete(library, manifest.pending(library)['id'])
            with closing(sqlite3.connect(database)) as db, db:
                db.execute('UPDATE cues SET position=? WHERE track_id=949 AND hotcue=0', (7 * 88200,))
                db.execute("""
                    INSERT INTO cues (track_id, type, position, length, hotcue, label, color)
                    VALUES (949, 1, ?, 0, 2, '', 16744448)
                """, (10 * 88200,))
            changes = preview(SYNC)
            updated = export_changes(manifest, library, changes, {'949'}, (), (), root)
            updated_tracks = xml_tracks(updated)
            self.assertEqual(set(updated_tracks), {'949'})
            track = updated_tracks['949']
            self.assertIsNone(track.find('TEMPO'))
            self.assertEqual(track.get('Location'), tracks['949'].get('Location'))
            self.assertEqual(float(hot_cues(track)[1].get('Start')), float(hot_cues(tracks['949'])[1].get('Start')))
            for slot in (0, 2):
                self.assertEqual(float(hot_cues(track)[slot].get('Start')), float(hot_cues(cue_probe)[slot].get('Start')))
        self.assertEqual(file_hash(fixture), fixture_hash)


if __name__ == '__main__':
    unittest.main()
