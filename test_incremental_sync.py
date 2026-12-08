"""Production entry points with isolated providers and temporary library files."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, redirect_stdout
import io
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
import zlib
from unittest.mock import patch

import download_library
import playlist_downloads
import soulseek_dj_sync as engine
import youtube_extended as finder
import youtube_playlist_matches as destination
from test_youtube_extended import FakeAPI, item, video
from youtube_finder import YtDlpReader


SPOTIFY = 'A' * 22
DESTINATION = 'PLdestination123'


def spotify_song(title, duration=200, artists=('Artist',)):
    return {'id': (title + 'A' * 22)[:22], 'name': title, 'duration_ms': duration * 1000,
            'type': 'track', 'artists': [{'name': artist} for artist in artists]}


class FinderIncrementalTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.data = Path(self.stack.enter_context(TemporaryDirectory()))
        self.reader = YtDlpReader()
        self.uploads = []
        self.searches = []
        self.missing = False
        self.stack.enter_context(patch.object(self.reader, '_extract', side_effect=self.extract))

    def extract(self, target, **options):
        if 'playlist?' in target:
            if self.missing:
                raise finder.FinderRequestError('authentication')
            self.assertIsNone(options.get('end'))
            return {'title': 'Destination', 'entries': self.uploads, 'playlist_count': len(self.uploads)}
        self.searches.append(target)
        return {'entries': []}

    def upload(self, title, duration, ident='BBBBBBBBBBB', **details):
        self.uploads.append({'id': ident, 'title': title, 'duration': duration, **details})

    def scan(self, tracks, **options):
        with patch('spotify_source.read_playlist', return_value=('Source', tracks)) as read:
            plan = finder.scan_playlist(self.reader, SPOTIFY_URL, self.data, destination_id=DESTINATION, **options)
        self.assertTrue(read.call_args.kwargs['complete'])
        return plan

    def test_all_present_skips_search_in_different_artist_order_and_upload_format(self):
        self.upload('Same Song - Artist (Official Video)', 203)
        self.upload('Another Artist & Artist – Second [Official Audio]', 201, 'CCCCCCCCCCC')
        self.upload('Another Artist & Artist – Second [Official Audio]', 201, 'CCCCCCCCCCC')
        source = [spotify_song('Same Song'), spotify_song('Second', artists=('Artist', 'Another Artist'))]
        plan = self.scan(source)
        self.assertEqual([row['state'] for row in plan['rows']], ['ALREADY_PRESENT'] * 2)
        self.assertEqual(self.searches, [])
        self.assertEqual(finder.load_plan(plan['path'])['rows'], plan['rows'])

    def test_partial_destination_only_searches_missing_and_wrong_remix(self):
        self.upload('Artist – First (Original Mix)', 200)
        self.upload('Artist – Shared (Other DJ Remix)', 200, 'CCCCCCCCCCC')
        self.upload('Possibly', 200, 'DDDDDDDDDDD')
        plan = self.scan([spotify_song('First'), spotify_song('Shared (Wanted DJ Remix)'), spotify_song('Possibly')])
        self.assertEqual(plan['rows'][0]['state'], 'ALREADY_PRESENT')
        self.assertFalse(any('First' in search for search in self.searches))
        self.assertTrue(any('Wanted DJ Remix' in search for search in self.searches))
        self.assertTrue(plan['rows'][2]['possible_existing'])
        self.assertNotEqual(plan['rows'][2]['state'], 'ALREADY_PRESENT')

    def test_extended_requirement_and_full_rescan(self):
        self.upload('Artist - Song (Original Mix)', 200)
        plan = self.scan([spotify_song('Song')], prefer_extended=True)
        self.assertNotEqual(plan['rows'][0]['state'], 'ALREADY_PRESENT')
        self.assertTrue(self.searches)
        self.upload('Artist - Song (Extended Mix)', 265, 'CCCCCCCCCCC')
        self.searches.clear()
        plan = self.scan([spotify_song('Song')], prefer_extended=True)
        self.assertEqual(plan['rows'][0]['state'], 'ALREADY_PRESENT')
        self.assertEqual(self.searches, [])
        plan = self.scan([spotify_song('Song')], prefer_extended=True, force_full_rescan=True)
        self.assertNotEqual(plan['rows'][0]['state'], 'ALREADY_PRESENT')
        self.assertEqual(plan['rows'][0]['destination_match']['relation'], 'extended')

    def test_inaccessible_destination_preserves_search_and_notifies(self):
        self.missing = True
        notices = []
        plan = self.scan([spotify_song('Song')], progress=notices.append)
        self.assertEqual(plan['destination_check'], 'unavailable')
        self.assertTrue(any(event.get('destination_unavailable') for event in notices))
        self.assertTrue(self.searches)

    def test_partial_destination_checks_available_entries_and_reports_the_gap(self):
        self.upload('Artist - Song', 200)
        self.upload('[Private video]', 0, 'CCCCCCCCCCC')
        plan = self.scan([spotify_song('Song')])
        self.assertEqual(plan['rows'][0]['state'], 'ALREADY_PRESENT')
        self.assertTrue(plan['destination_incomplete'])
        self.assertEqual(self.searches, [])

    def test_resume_rechecks_destination_after_interrupted_comparison(self):
        self.upload('Artist - Song', 200)
        cancel = threading.Event()
        compare = destination.Destination.matches

        def compare_and_cancel(lookup, *args, **kwargs):
            result = compare(lookup, *args, **kwargs)
            cancel.set()
            return result

        with patch.object(destination.Destination, 'matches', compare_and_cancel):
            plan = self.scan([spotify_song('Song'), spotify_song('Second')], cancel=cancel)
        self.assertEqual(plan['phase'], 'cancelled')
        self.assertEqual([row['state'] for row in plan['rows']], ['PENDING', 'PENDING'])
        self.uploads.clear()
        resumed = finder.scan_playlist(self.reader, SPOTIFY_URL, self.data, plan_path=plan['path'])
        self.assertTrue(all(row['state'] != 'ALREADY_PRESENT' for row in resumed['rows']))
        self.assertTrue(any('Song' in search for search in self.searches))

    def test_saved_mapping_recovers_missing_upload_artist(self):
        self.upload('Song', 200)
        source = spotify_song('Song')
        (self.data / 'extended-prior.json').write_text(
            '{"source":{"provider":"spotify"},"rows":[{"spotify_track_id":"'
            + source['id'] + '","video_id":"BBBBBBBBBBB"}]}')
        plan = self.scan([source])
        self.assertEqual(plan['rows'][0]['state'], 'ALREADY_PRESENT')

    def test_public_video_detail_recovers_artist_before_searching(self):
        self.upload('Song', 200)
        extract = self.extract

        def with_detail(target, **options):
            if 'watch?' in target:
                return {'id': 'BBBBBBBBBBB', 'title': 'Song', 'artist': 'Artist', 'duration': 200}
            return extract(target, **options)

        with patch.object(self.reader, '_extract', side_effect=with_detail):
            plan = self.scan([spotify_song('Song')])
        self.assertEqual(plan['rows'][0]['state'], 'ALREADY_PRESENT')
        self.assertEqual(self.searches, [])

    def test_append_skips_existing_ids_and_equivalent_alternative_uploads(self):
        api = FakeAPI()
        api.playlists[DESTINATION] = {'id': DESTINATION, 'snippet': {'channelId': 'owner'}}
        api.items[DESTINATION] = [item('normal', 1)]
        api.videos.update(other=video('other', 'Song – Artist (Official Audio)', 182),
                          remix=video('remix', 'Artist - Song (Named DJ Remix)', 180))
        rows = [{'index': i, 'playlist_item_id': str(i), 'state': 'NO_MATCH', 'available': True,
                 'seconds': 180, 'title': api.videos[vid]['snippet']['title'], 'video_id': vid,
                 'decision': None, 'candidates': []}
                for i, vid in enumerate(('normal', 'other', 'remix', 'remix'))]
        plan = {'schema': 1, 'path': str(self.data / 'append.json'), 'data_dir': str(self.data), 'journal': {},
                'source': {'provider': 'spotify', 'id': SPOTIFY}, 'snapshot_complete': True, 'rows': rows}
        finder.save_plan(plan)
        result = finder.edit_playlist(api, plan, 'append', DESTINATION)
        self.assertEqual(result['count'], 1)
        self.assertEqual([finder._video_id(entry) for entry in api.items[DESTINATION]], ['normal', 'remix'])
        self.assertEqual(len([call for call in api.calls if call[0] == 'POST']), 1)


SPOTIFY_URL = f'https://open.spotify.com/playlist/{SPOTIFY}'


class DownloadLibraryTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.data = Path(self.stack.enter_context(TemporaryDirectory())).resolve()
        self.root = self.data / 'Music'
        self.root.mkdir()
        self.custom = self.root / 'Target'
        self.custom.mkdir()
        self.database = self.data / 'events.sqlite3'
        self.track = {'artist': 'Artist', 'title': 'Song', 'seconds': 200, 'id': 'BBBBBBBBBBB',
                      'uri': 'https://www.youtube.com/watch?v=BBBBBBBBBBB'}
        self.playlist = {'name': 'Test list', 'url': 'https://www.youtube.com/playlist?list=PLtest1234',
                         'output_dir': str(self.custom)}
        self.tags = {}
        self.stack.enter_context(patch.object(playlist_downloads, 'read_tags', side_effect=lambda path, **_: self.tags[path]))
        for name, value in {'DATA': self.data, 'DEST': self.root, 'DATABASE': self.database,
                            'EVENT_FILE': None}.items():
            self.stack.enter_context(patch.object(engine, name, value))
        self.stack.enter_context(patch.object(engine, 'config_load', return_value={'output_dir': str(self.root)}))
        self.stack.enter_context(redirect_stdout(io.StringIO()))
        engine.ensure_tables()

    def file(self, name, **metadata):
        path = self.root / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b'temporary audio')
        self.tags[path] = {'artist': 'Artist', 'title': 'Song', 'duration': 202, **metadata}
        return path

    def run_pipeline(self, track=None, **options):
        return engine.extended_first_playlist(self.playlist, tracks=[track or self.track],
                                              discover_extended=False, **options)[1][0]

    def test_manual_cross_format_source_and_folder_then_moved_or_renamed(self):
        path = self.file('Genre 1/random manual.flac')
        with patch.object(engine, 'download_with_fallback') as transfer:
            self.assertEqual(self.run_pipeline()['local_file'], str(path))
            moved = self.root / 'Genre 2' / 'edited name.m4a'
            moved.parent.mkdir()
            path.rename(moved)
            self.tags[moved] = self.tags.pop(path)
            soundcloud = {**self.track, 'provider': 'soundcloud', 'uri': 'https://soundcloud.com/a/b'}
            row = self.run_pipeline(soundcloud)
            self.assertEqual((row['status'], row['local_file']), ('ALREADY_IN_LIBRARY', str(moved)))
        transfer.assert_not_called()
        self.assertEqual(list(self.custom.iterdir()), [])

    def test_wrong_remixer_and_original_for_extended_do_not_skip(self):
        self.file('Other/Artist - Song (Wrong DJ Remix).mp3', title='Song (Wrong DJ Remix)')
        self.file('Other/Artist - Song (Original Mix).mp3', title='Song (Original Mix)')
        for title in ('Song (Requested DJ Remix)', 'Song (Extended Mix)'):
            track = {**self.track, 'title': title}
            index = download_library.LibraryIndex([self.root], self.data, self.database)
            self.assertIsNone(index.check(track)[0])

    def test_stale_history_conflicts_with_real_tags_and_same_title_is_possible(self):
        path = self.file('Other/Artist - Song.mp3', title='Completely Different')
        engine.record(source_ref=self.track['uri'], media_id=engine.source_media_id(self.track),
                      source_artist='Artist', source_title='Song', output_file=str(path), status='PASS_BASIC_SCREEN')
        uncertain = self.file('Other/Song.mp3', artist='', duration=200)
        index = download_library.LibraryIndex([self.root], self.data, self.database)
        strong, possible = index.check({**self.track, 'media_id': engine.source_media_id(self.track)})
        self.assertIsNone(strong)
        self.assertIn(possible, (path, uncertain))

    def test_conflicting_artist_tags_override_same_title_filename(self):
        path = self.file('Other/Artist - Song.mp3', artist='Unrelated Artist')
        with patch.object(engine, 'download_with_fallback', side_effect=RuntimeError('confirm transfer attempted')):
            row = self.run_pipeline()
        self.assertEqual(row['status'], 'FAILED')
        self.assertIn(f'Possible existing match: {path}', row['details'])

    def test_refreshed_index_keeps_the_verified_version_of_an_existing_download(self):
        path = self.file('Other/Artist - Song.mp3')
        index = download_library.LibraryIndex([self.root], self.data, self.database)
        request = {**self.track, 'media_id': engine.source_media_id(self.track)}
        index.add(path, request, extended=True)
        refreshed = download_library.LibraryIndex([self.root], self.data, self.database)
        self.assertIsNone(refreshed.check(request)[0])
        self.assertEqual(refreshed.check({**request, 'title': 'Song (Extended Mix)'}), (path, None))

    def test_cached_exact_audio_fingerprint_can_confirm_an_uncertain_file(self):
        path = self.file('Other/Song.flac', artist='', duration=200)
        reference = self.data / 'reference.wav'
        reference.write_bytes(b'temporary reference')
        with closing(sqlite3.connect(self.data / 'duplicates.sqlite3')) as cache, cache:
            cache.execute('CREATE TABLE duplicate_measurements(path, method, identity, version, payload)')
            cache.executemany('INSERT INTO duplicate_measurements VALUES (?,?,?,?,?)', [
                (str(file), download_library.PCM_HASH, engine.quality_identity(file), 'test',
                 zlib.compress(json.dumps('same decoded audio').encode())) for file in (path, reference)
            ])
        index = download_library.LibraryIndex([self.root], self.data, self.database)
        self.assertEqual(index.check(self.track), (None, path))
        self.assertEqual(index.check({**self.track, 'local_ref': str(reference)}), (path, None))

    def test_concurrent_standard_jobs_download_once_and_publish_to_other_destination(self):
        started, release = threading.Event(), threading.Event()

        def download(*args, **kwargs):
            path = args[2]
            self.tags[path] = {'artist': 'Artist', 'title': 'Song', 'duration': 200}
            path.write_bytes(b'completed')
            started.set()
            if not release.wait(5):
                raise RuntimeError('test release timed out')
            return path, 'PASS_BASIC_SCREEN', '', ''

        with patch.object(engine, 'download_with_fallback', side_effect=download) as transfer:
            with ThreadPoolExecutor(2) as pool:
                first = pool.submit(self.run_pipeline)
                self.assertTrue(started.wait(5))
                second = pool.submit(self.run_pipeline, {**self.track, 'uri': 'https://youtu.be/CCCCCCCCCCC'})
                time.sleep(.15)
                self.assertEqual(transfer.call_count, 1)
                release.set()
                self.assertEqual(first.result()['status'], 'NORMAL_FALLBACK')
                self.assertEqual(second.result()['status'], 'ALREADY_IN_LIBRARY')
        self.assertEqual(transfer.call_count, 1)

    def test_force_extended_path_can_bypass_an_existing_recording(self):
        self.file('Other/Artist - Song.flac')
        with patch.object(engine, 'download_with_fallback', side_effect=RuntimeError('attempt verified')):
            self.assertEqual(self.run_pipeline(force=True)['status'], 'FAILED')
