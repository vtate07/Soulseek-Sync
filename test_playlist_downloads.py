"""Regression fixtures for local comparison and read-only provider adapters."""

from contextlib import closing
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

import dj_sync_runtime as runtime
import playlist_downloads as audit
import playlist_download_sources as sources
import soulseek_dj_sync as engine
import spotify_source
from youtube_extended import FinderRequestError, PlanError

YT = 'https://www.youtube.com/playlist?list=PL1234567890'
SC = 'https://soundcloud.com/mix-artist/sets/selected-mixes'
SPOTIFY = 'https://open.spotify.com/playlist/' + 'p' * 22


def track(artist, title, **kwargs):
    return dict(artist=artist, title=title, **kwargs)


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / 'Music'
        self.folder = self.root / 'Playlists' / 'Bass'
        self.folder.mkdir(parents=True)
        self.store = audit.AuditStore(self.home / 'cache.sqlite')
        self.history = self.home / 'history.sqlite'
        self.metadata = {}
        self.read = Mock(side_effect=lambda path, **_: self.metadata.get(path, {}))
        self.cancel = threading.Event()
        self.progress = Mock()

    def file(self, name, *, parent=None, **tags):
        path = (self.folder if parent is None else parent) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'representative audio file contents')
        self.metadata[path] = tags
        return path

    def scan(self, full=False, *, metadata=None):
        return audit.scan_library(self.root, self.folder, full, self.store, self.history, self.cancel, self.progress,
                                  metadata=metadata or self.read)

    def compare(self, *tracks, scan=None, **kwargs):
        tracks = [{**value, 'position': position} for position, value in enumerate(tracks, 1)]
        return audit.compare(sources.Snapshot('Bass', tracks), scan or self.scan(), **kwargs)

    def create_history(self, *events):
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute('''CREATE TABLE events(id INTEGER PRIMARY KEY, output_file TEXT, status TEXT,
                       source_playlist_url TEXT, source_ref TEXT, source_artist TEXT, source_title TEXT,
                       source_file TEXT, item_name TEXT, credits_json TEXT, media_id TEXT, reason TEXT, created_at TEXT)''')
            for event in events:
                values = {'status': 'PASS_BASIC_SCREEN', 'item_name': 'Bass',
                          'created_at': datetime.now(timezone.utc).isoformat(), **event}
                db.execute(f"INSERT INTO events ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",
                           list(values.values()))

    def test_numbers_separators_case_and_artist_folders(self):
        fixtures = [('01 - Sploinky Dub.mp3', 'DJ', 'Sploinky Dub', 'DJ'),
                    ('4. Zoey808 - B2b.flac', 'Zoey808', 'b2B', ''),
                    ('08 MOLLY TALK.mp3', 'ISOxo', 'Molly talk', 'ISOxo'),
                    ('Artist_Title_Extended_Mix.mp3', 'Artist', 'Title [Extended Mix]', ''),
                    ('Artist_-_Track [Digital Media] [FLAC].mp3', 'Artist', 'track', ''),
                    ('Artist Name—1999.mp3', 'Artist Name', '1999', ''),
                    ('8 Room 2.mp3', 'Other', 'Room 2', 'Other')]
        for filename, _, _, folder in fixtures:
            self.file(filename, parent=self.folder / folder)
        rows = self.compare(*(track(artist, title) for _, artist, title, _ in fixtures))
        self.assertEqual([row.status for row in rows], [audit.DOWNLOADED] * len(fixtures))
        self.assertEqual(rows[2].local.artist, 'ISOxo')
        self.assertEqual(rows[2].file.path.name, '08 MOLLY TALK.mp3')
        self.assertEqual(self.compare(track('Other', 'Room 3'))[0].status, audit.MISSING)

    def test_metadata_handles_completely_different_filenames_and_full_credits(self):
        got = self.file('z_003629.flac', artist='A & B ft. C', title='Handoff [Extended Mix]', duration='240')
        rows = self.compare(track('A, B and C', 'Handoff (Extended Mix)', artists=['A', 'B', 'C'], seconds=243))
        self.assertEqual((rows[0].status, rows[0].file.path), (audit.DOWNLOADED, got))
        self.assertIn('audio tags', rows[0].reason)
        self.assertIn('duration agrees', rows[0].reason)
        other = self.compare(track('A feat. D', 'Handoff (Extended Mix)'))[0]
        self.assertEqual(other.status, audit.REVIEW)
        self.assertIn('artist', other.reason.lower())

    def test_known_artist_alias_and_band_with_punctuation(self):
        self.file('blob.flac', artist='Earth, Wind & Fire', title='September')
        self.file('DJ Alias - Different.flac')
        rows = self.compare(track('Earth, Wind & Fire', 'September', artists=['Earth, Wind & Fire']),
                            track('DJ A', 'Different'), aliases={'DJ Alias': 'DJ A'})
        self.assertEqual([row.status for row in rows], [audit.DOWNLOADED, audit.DOWNLOADED])

    def test_distinguishes_named_remixers_and_versions(self):
        self.file('Artist - One [Remixer A Remix].mp3')
        self.file('Artist - Two (Original Mix).mp3')
        self.file('Artist - Three.mp3')
        self.file('Artist - Four (Club Mix).mp3')
        self.file('Artist_Five_DJ_Mix_Remix.flac')
        self.file('Artist - Six (Live at Red Rocks).mp3')
        self.file('Artist - Seven [Dub Mix].mp3')
        rows = self.compare(track('Artist', 'One (Remixer B Remix)'), track('Artist', 'Two (Extended Mix)'),
                            track('Artist', 'Three (Extended Mix)'), track('Artist', 'Four (Radio Edit)'),
                            track('Artist', 'Five (DJ Mix Remix)'), track('Artist', 'Six'),
                            track('Artist', 'Seven (Instrumental)'))
        self.assertEqual([row.status for row in rows], [audit.REVIEW] * 4 + [audit.DOWNLOADED, audit.REVIEW, audit.REVIEW])
        self.assertEqual([row.reason for row in rows[:4]],
                         ['Different mix/version', 'Different mix/version', 'Version unknown', 'Different mix/version'])

    def test_conflicting_title_artist_and_version_metadata(self):
        self.file('Artist - One (Original Mix).mp3', artist='Artist', title='One', version='Extended Mix')
        self.file('Other Artist - Two.mp3', artist='Other Artist', title='Two')
        self.file('03 - Three.mp3')
        rows = self.compare(track('Artist', 'One (Extended Mix)'), track('Artist', 'Two'), track('Artist', 'Three'))
        self.assertEqual([row.status for row in rows], [audit.REVIEW] * 3)
        self.assertEqual([row.reason for row in rows],
                         ['Conflicting mix/version evidence', 'Conflicting artist credits', 'Artist unknown'])

    def test_tagged_title_conflict_can_still_be_reviewed_against_filename(self):
        self.file('Artist - Filename Song.mp3', artist='Artist', title='Different Tagged Song')
        rows = self.compare(track('Artist', 'Filename Song'), track('Artist', 'Different Tagged Song'))
        self.assertEqual([row.status for row in rows], [audit.REVIEW, audit.DOWNLOADED])
        self.assertIn('Tagged title conflicts', rows[0].reason)

    def test_undelimited_named_remix_and_distinct_extended_edits(self):
        self.file('Artist - One [DJ A Remix].mp3')
        self.file('Artist - Two (Extended Mix).mp3')
        rows = self.compare(track('Artist', 'One DJ A Remix'), track('Artist', 'Two (Extended Edit)'))
        self.assertEqual([row.status for row in rows], [audit.DOWNLOADED, audit.REVIEW])
        self.assertEqual(rows[1].reason, 'Different mix/version')

    def test_duration_adjusts_confidence_but_never_matches_by_itself(self):
        self.file('A - Near.mp3', duration='181')
        self.file('A - Far.mp3', duration='230')
        self.file('A - Same Duration.mp3', duration='180')
        rows = self.compare(track('A', 'Near', seconds=180), track('A', 'Far', seconds=180),
                            track('A', 'Absent', seconds=180))
        self.assertEqual([row.status for row in rows], [audit.DOWNLOADED, audit.REVIEW, audit.MISSING, audit.EXTRA])
        self.assertIn('Duration differs by 50', rows[1].reason)

    def test_multiple_versions_duplicates_missing_and_folder_scope(self):
        duplicate = self.file('A - Song.mp3')
        self.file('A - Song.flac')
        alternate = self.file('A - Different (Radio Edit).flac')
        self.file('A - Different (Extended Mix).mp3')
        elsewhere = self.file('A - Elsewhere.flac', parent=self.root / 'Other')
        self.file('A - Unrelated.mp3', parent=self.root / 'Other')
        tracks = (track('A', 'Song'), track('A', 'Different (Extended Mix)'), track('A', 'Elsewhere'),
                  track('A', 'Missing'), track('A', 'Song'))
        rows = self.compare(*tracks)
        self.assertEqual([row.status for row in rows], [audit.REVIEW, audit.DOWNLOADED, audit.ELSEWHERE,
                                                       audit.MISSING, audit.REVIEW, audit.EXTRA])
        self.assertEqual(rows[0].reason, 'Multiple plausible local files')
        self.assertEqual(len(rows[0].candidates), 2)
        self.assertEqual(rows[0].file.path, rows[4].file.path)
        self.assertIn(duplicate, {item.file.path for item in rows[0].candidates})
        self.assertEqual((rows[2].file.path, rows[-1].file.path), (elsewhere, alternate))
        full = self.compare(*tracks, scan=self.scan(full=True))
        self.assertEqual(full[2].status, audit.DOWNLOADED)
        self.assertEqual([row.track['position'] for row in rows if row.track], [1, 2, 3, 4, 5])

    def test_duplicate_occurrences_can_share_one_download_but_distinct_ids_cannot(self):
        self.file('A - Identical.flac')
        original = track('A', 'Identical', media_id='source:111')
        rows = self.compare(original, original)
        self.assertEqual([row.status for row in rows], [audit.DOWNLOADED, audit.DOWNLOADED])
        self.assertEqual(rows[0].file.path, rows[1].file.path)
        rows = self.compare(original, track('A', 'Identical', media_id='source:222'))
        self.assertEqual([row.status for row in rows], [audit.REVIEW, audit.REVIEW])
        self.assertIn('different playlist entries', rows[0].reason)

    def test_cached_metadata_and_manual_decisions_survive_a_rename_and_recheck(self):
        first = self.file('A - Song.mp3')
        other = self.file('Opaque Filename.flac')
        source = track('A', 'Song')
        key = audit.track_key(source)
        first_scan = self.scan()
        files = {file.path: file for file in first_scan.files}
        self.store.decide(YT, key, files[first].fingerprint, False)
        self.store.decide(YT, key, files[other].fingerprint, True)
        self.assertEqual(self.compare(source, decisions=self.store.decisions(YT))[0].file.path, other)
        self.assertEqual(self.read.call_count, 2)
        renamed = other.rename(other.with_name('Renamed Song.flac'))
        row = self.compare(source, decisions=self.store.decisions(YT))[0]
        self.assertEqual((row.status, row.file.path, row.reason), (audit.DOWNLOADED, renamed, 'Manually confirmed'))
        renamed.write_bytes(b'a new recording with a different file identity')
        self.assertEqual(self.compare(source, decisions=self.store.decisions(YT))[0].status, audit.MISSING)
        self.assertEqual(self.store.decisions(SC), {})
        self.assertEqual(self.compare(source)[0].status, audit.DOWNLOADED)

    def test_manual_match_does_not_confirm_two_different_entries(self):
        path = self.file('A - One.mp3')
        first, second = track('A', 'One'), track('B', 'Two')
        scan = self.scan()
        self.assertEqual(scan.files[0].path, path)
        self.store.decide(YT, audit.track_key(second), scan.files[0].fingerprint, True)
        rows = self.compare(first, second, scan=scan, decisions=self.store.decisions(YT))
        self.assertEqual([row.status for row in rows], [audit.REVIEW, audit.DOWNLOADED])
        self.store.decide(YT, audit.track_key(first), scan.files[0].fingerprint, True)
        self.assertEqual(len(self.store.decisions(YT)), 1)

    def test_history_with_messy_names_remote_paths_and_upgraded_versions(self):
        track_uri = 'https://www.youtube.com/watch?v=abcdefghijk'
        first = self.file('nonmatching code.mp3')
        second = self.file('another code.mp3')
        third = self.file('even more code.flac')
        self.create_history(
            dict(output_file=str(first), source_ref=track_uri, source_artist='DJ', source_title='Track (VIP)',
                 media_id='youtube:abcdefghijk'),
            dict(output_file=str(second), credits_json=json.dumps({'soulseek_path': 'Folder\\ISOxo\\08 MOLLY TALK.mp3'})),
            dict(output_file=str(third), source_artist='Artist', source_title='Upgraded', status='EXTENDED_UPGRADED'))
        rows = self.compare(track('DJ', 'Track [VIP]', uri=track_uri), track('ISOxo', 'Molly Talk'),
                            track('Artist', 'Upgraded'))
        self.assertEqual([row.status for row in rows], [audit.DOWNLOADED, audit.DOWNLOADED, audit.REVIEW])
        self.assertEqual([row.file.path for row in rows], [first, second, third])
        self.assertIn('Soulseek', rows[1].local.source)
        self.assertIn('alternate version', rows[2].reason)

    def test_saved_folder_uses_history_nested_or_external_path_and_override(self):
        playlist = {'name': 'Bass', 'url': YT + '&si=tracking'}
        root_default = self.root / engine.slug(playlist['name'])
        root_default.mkdir()
        self.assertEqual(audit.saved_folder(playlist, self.root, self.store, self.history, engine.slug), root_default)
        path = self.file('Blob.mp3', parent=self.home / 'External' / 'Playlist Downloads')
        self.create_history(dict(output_file=str(path), source_playlist_url=YT))
        self.assertEqual(audit.saved_folder(playlist, self.root, self.store, self.history, engine.slug), path.parent)
        self.assertEqual(audit.saved_folder({**playlist, 'output_dir': str(self.folder)}, self.root, self.store,
                                            self.history, engine.slug), self.folder)
        self.store.save_folder(YT, self.folder)
        self.assertEqual(audit.saved_folder(playlist, self.root, self.store, self.history, engine.slug), self.folder)

    def test_saved_folder_can_find_a_unique_nested_folder_without_history(self):
        playlist = {'name': 'Bass', 'url': YT}
        lookup = lambda: audit.saved_folder(playlist, self.root, self.store, self.history, engine.slug)
        self.assertEqual(lookup(), self.folder)
        (self.root / 'Another' / 'Bass').mkdir(parents=True)
        self.assertEqual(lookup(), self.root / 'Bass')

    def test_incomplete_scans_and_sources_do_not_claim_definitive_results(self):
        path = self.file('Unidentified.flac')
        rows = self.compare(track('', '[Private video]', issue='Unavailable', position_hint=1))
        self.assertEqual([row.status for row in rows], [audit.REVIEW, audit.REVIEW])
        self.assertEqual(rows[1].file.path, path)
        self.file('Bad Audio.flac')
        scan = self.scan(metadata=Mock(side_effect=ValueError('Bad audio header')))
        rows = self.compare(track('Artist', 'Otherwise missing'), scan=scan)
        self.assertTrue(scan.incomplete)
        self.assertEqual(rows[0].status, audit.REVIEW)
        self.assertIn('could not read', rows[0].reason)

    def test_scan_and_history_are_read_only_and_can_cancel(self):
        path = self.file('Artist - Vault (Live).flac')
        self.create_history(dict(output_file=str(path), source_title='Vault (Live)', source_artist='Artist'))
        before = {item: (item.read_bytes(), item.stat().st_mtime_ns) for item in (path, self.history)}
        rows = self.compare(track('Artist', 'Vault (Live)'))
        self.assertEqual(rows[0].status, audit.DOWNLOADED)
        self.assertEqual(list(self.folder.iterdir()), [path])
        self.assertEqual(before, {item: (item.read_bytes(), item.stat().st_mtime_ns) for item in before})
        self.cancel.set()
        with runtime.use_cancellation(self.cancel.is_set), self.assertRaises(KeyboardInterrupt):
            self.scan()

    @unittest.skipUnless(shutil.which('ffprobe') and shutil.which('ffmpeg'), 'FFmpeg tools unavailable')
    def test_real_id3_and_flac_tags_read_without_touching_audio(self):
        paths = []
        for extension in ('mp3', 'flac'):
            path = self.folder / ('opaque.' + extension)
            subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-f', 'lavfi', '-i', 'anullsrc', '-t', '1',
                            '-metadata', f'artist=Dj {extension}', '-metadata', 'title=A Name',
                            '-metadata', 'version=Extended Mix', str(path)], check=True, timeout=15)
            paths.append(path)
        snapshots = [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]
        scan = self.scan(metadata=audit.read_tags)
        rows = self.compare(track('DJ MP3', 'A Name [Extended Mix]'), track('DJ FLAC', 'A Name [Extended Mix]'), scan=scan)
        self.assertEqual([row.status for row in rows], [audit.DOWNLOADED, audit.DOWNLOADED])
        self.assertTrue(all(0.95 <= row.file.seconds <= 1.15 for row in rows))
        self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in paths], snapshots)

    def test_export_contains_source_order_status_candidates_and_paths(self):
        self.file('A - Song.mp3')
        self.file('A - Song.flac')
        scan = self.scan()
        snapshot = sources.Snapshot('Test', [track('A', 'Song', position=1, source_url='https://source.invalid/track')], YT)
        rows = audit.compare(snapshot, scan)
        csv_path, json_path = self.home / 'result.csv', self.home / 'result.json'
        audit.export_csv(csv_path, rows)
        audit.save_results(json_path, snapshot, scan, rows, 'First check')
        with csv_path.open() as stream:
            row = next(csv.DictReader(stream))
        self.assertEqual((row['status'], row['position'], row['source_url']),
                         (audit.REVIEW, '1', 'https://source.invalid/track'))
        payload = json.loads(json_path.read_text())
        self.assertEqual(len(payload['rows'][0]['candidates']), 2)
        self.assertEqual(payload['counts'][audit.REVIEW], 1)
        self.assertEqual(self.store.save_listing(YT, snapshot), 'First check')
        self.assertEqual(self.store.save_listing(YT, snapshot), 'Source unchanged')
        self.assertEqual(self.store.save_listing(YT, sources.Snapshot('Updated', snapshot.tracks)), 'Source changed')


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.cancel = threading.Event()
        self.reader = Mock()
        self.progress = Mock()

    def playlist(self, url, settings=None):
        return sources.read_playlist(url, engine, settings or {}, self.cancel, self.progress, reader=self.reader)

    def test_youtube_public_playlist_preserves_order_availability_and_credits(self):
        first = {'id': 'abcdefghijk', 'title': 'Artist - Track [Club Mix]', 'duration': 230, 'playlist_index': 1}
        unavailable = {'id': '123456789ab', 'title': '[Private video]', 'playlist_index': 3}
        repeated = {**first, 'playlist_index': 4}
        self.reader.playlist_snapshot.return_value = {'title': 'Bass', 'playlist_count': 4,
                                                      'entries': [first, None, unavailable, repeated]}
        snapshot = self.playlist(YT + '&si=tracking')
        self.reader.playlist_snapshot.assert_called_once_with(YT)
        self.reader.track_snapshot.assert_not_called()
        self.assertEqual(snapshot.title, 'Bass')
        self.assertEqual([track['position'] for track in snapshot.tracks], [1, 2, 3, 4])
        self.assertEqual(snapshot.tracks[0]['artist'], 'Artist')
        self.assertEqual(snapshot.tracks[0]['original_title'], first['title'])
        self.assertEqual(snapshot.tracks[0]['seconds'], 230)
        self.assertTrue(all(item.get('issue') for item in snapshot.tracks[1:3]))
        self.assertEqual(snapshot.tracks[0]['uri'], snapshot.tracks[-1]['uri'])
        self.assertTrue(snapshot.warnings)

    def test_youtube_partial_and_auth_failures_are_explicit(self):
        self.reader.playlist_snapshot.return_value = {'title': 'Bass', 'playlist_count': 20, 'entries': [{}]}
        with self.assertRaisesRegex(ValueError, '1 of 20'):
            self.playlist(YT)
        self.reader.playlist_snapshot.return_value = {'entries': [{'playlist_index': 2}]}
        with self.assertRaisesRegex(ValueError, 'missing or out-of-order'):
            self.playlist(YT)
        self.reader.playlist_snapshot.side_effect = FinderRequestError('authentication')
        with self.assertRaisesRegex(ValueError, 'YouTube requires sign-in'):
            self.playlist(YT)

    def test_soundcloud_public_set_and_unavailable_slots(self):
        uri = 'https://soundcloud.com/mix-artist/track'
        first = {'id': '51', 'artist': 'Mix Artist', 'title': 'A Track (VIP)', 'duration': 180,
                 'webpage_url': uri, 'playlist_index': 1}
        second = {'id': '700', 'url': 'https://api.soundcloud.com/tracks/700', 'title': 'Second'}
        full = {'extractor': 'soundcloud', 'id': '700', 'title': 'Second', 'artist': 'Another Artist',
                'duration': 210, 'webpage_url': 'https://soundcloud.com/another-artist/track'}
        self.reader.soundcloud_metadata.side_effect = [
            {'extractor': 'soundcloud:set', '_type': 'playlist', 'title': 'Cloud Set',
             'playlist_count': 3, 'entries': [first, second, None]}, full]
        snapshot = self.playlist(SC + '?si=retained')
        self.assertEqual(snapshot.title, 'Cloud Set')
        self.assertEqual(snapshot.tracks[0]['source_url'], uri)
        self.assertEqual(snapshot.tracks[1]['artist'], 'Another Artist')
        self.assertIn('unavailable', snapshot.tracks[2]['issue'])
        self.assertEqual(self.reader.soundcloud_metadata.call_args_list[0].args[0], SC + '?si=retained')
        self.assertEqual(self.reader.soundcloud_metadata.call_count, 2)

    def test_soundcloud_partial_and_inaccessible_set(self):
        self.reader.soundcloud_metadata.return_value = {'extractor': 'soundcloud:set', '_type': 'playlist',
                                                        'title': 'Cloud', 'playlist_count': 42, 'entries': [None]}
        with self.assertRaisesRegex(ValueError, '1 of 42'):
            self.playlist(SC)
        self.reader.soundcloud_metadata.side_effect = FinderRequestError('unavailable')
        with self.assertRaisesRegex(ValueError, 'SoundCloud.*unavailable'):
            self.playlist(SC)

    def test_spotify_adapter_full_pagination_and_credentials(self):
        with self.assertRaisesRegex(ValueError, 'requires a Client ID and browser sign-in'):
            self.playlist(SPOTIFY)
        item = {'id': 't' * 22, 'name': 'A Name (Extended Mix)', 'type': 'track', 'duration_ms': 184201,
                'artists': [{'name': 'A'}, {'name': 'B'}]}
        client = {'spotify_client_id': 'configured'}
        responses = [{'name': 'Spotify Bass'}, {'items': [{'item': item}, {'item': None}], 'offset': 0, 'total': 3, 'next': 'more'},
                     {'items': [{'track': item}], 'offset': 2, 'total': 3, 'next': None}]
        with patch.object(spotify_source, 'authorize', return_value={}), patch.object(spotify_source, '_json', side_effect=responses):
            snapshot = self.playlist(SPOTIFY, client)
        self.assertEqual([track['position'] for track in snapshot.tracks], [1, 2, 3])
        self.assertEqual(snapshot.tracks[0]['artists'], ['A', 'B'])
        self.assertEqual(snapshot.tracks[0]['seconds'], 184.201)
        self.assertEqual(snapshot.tracks[0]['source_url'], 'https://open.spotify.com/track/' + 't' * 22)
        self.assertIn('unavailable', snapshot.tracks[1]['issue'])
        incomplete = [{'name': 'Spotify Bass'}, {'items': [{'item': item}], 'total': 3, 'next': None}]
        with patch.object(spotify_source, 'authorize', return_value={}), patch.object(spotify_source, '_json', side_effect=incomplete):
            with self.assertRaisesRegex(PlanError, 'only 1 of 3'):
                self.playlist(SPOTIFY, client)

    def test_single_mode_supported_urls_or_typed_track(self):
        self.reader.track_snapshot.return_value = {'id': 'abcdefghijk', 'title': 'A - A Song', 'duration': 195}
        result = sources.read_single('', '', 'https://youtu.be/abcdefghijk', engine, {}, self.cancel, reader=self.reader)
        self.assertEqual((result.tracks[0]['artist'], result.tracks[0]['title']), ('A', 'A Song'))
        result = sources.read_single('Artist', 'Single', '', engine, {}, self.cancel)
        self.assertEqual(result.tracks, [track('Artist', 'Single', position=1)])
        with self.assertRaisesRegex(ValueError, 'track URL'):
            sources.read_single('', '', YT, engine, {}, self.cancel, reader=self.reader)

    def test_m3u_and_csv_import_keep_order_and_duration(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory).resolve()
            m3u = folder / 'Test.m3u8'
            m3u.write_text('#EXTM3U\n#EXTINF:260,Artist - Track [VIP]\nOpaque.mp3\nOther.mp3\n', encoding='utf-8')
            snapshot = sources.import_tracks(m3u)
            self.assertEqual(snapshot.tracks[0]['local_ref'], str(folder / 'Opaque.mp3'))
            self.assertEqual(snapshot.tracks[0]['seconds'], 260)
            self.assertEqual(snapshot.tracks[1]['position'], 2)
            path = folder / 'Import.csv'
            path.write_text('Track Name,Artist,Duration,URL\n"Title, Pt. 2",Artist,04:32,https://example.test/track\n',
                            encoding='utf-8')
            row = sources.import_tracks(path).tracks[0]
            self.assertEqual((row['title'], row['seconds'], row['source_url']),
                             ('Title, Pt. 2', 272, 'https://example.test/track'))


if __name__ == '__main__':
    unittest.main()
