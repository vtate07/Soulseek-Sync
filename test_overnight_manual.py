"""Manual overnight library lookup, queue and search regression coverage."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

import overnight_audio as audio
import overnight_gui as gui
from overnight_selection import MANUAL_REQUEST, ManualLibrary
import overnight_selection as selection
import overnight_upgrade as overnight
from playlist_downloads import AuditStore
import soulseek_dj_sync as sync
from test_overnight_upgrade import Daemon, candidate


class ManualOvernightTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.library = self.root / 'Updated Mixxx'
        self.cfg = {**sync.default_config(), 'output_dir': str(self.library), 'playlists': []}
        settings = patch.multiple(sync, DATA=self.root, DATABASE=self.root / 'audit.sqlite3',
                                  DEST=self.library, CONFIG_FILE=self.root / 'config.json',
                                  REPORT_DIR=self.root / 'reports')
        settings.start()
        self.addCleanup(settings.stop)
        self.store = overnight.Store(self.root / 'overnight')
        sync.ensure_tables()

    def file(self, folder, name):
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'original audio')
        return path

    def request(self, path, *, manual=True, priority=0):
        return {'path': str(path), 'fingerprint': sync.fingerprint(path), 'playlists': [],
                'manual_request': manual, 'priority': priority,
                'item': {'artist': 'Artist', 'title': path.stem, 'uri': '', 'seconds': 0}}

    def test_chosen_folder_catalog_replaces_original_scan_results(self):
        original = self.file(self.library, 'Original.mp3')
        other = self.root / 'Alternate Library'
        selected = self.file(other, 'Chosen.mp3')

        def discover(cfg):
            path, = Path(cfg['output_dir']).glob('*.mp3')
            return [self.request(path, manual=False, priority=3)]

        controller = gui.Controller(self.cfg, store=self.store, discover=discover)
        try:
            name, (tracks, _) = controller.events.get(timeout=3)
            self.assertEqual(name, 'catalog')
            self.assertEqual([t['path'] for t in tracks], [str(original)])
            controller.send('catalog', str(other))
            name, (tracks, _) = controller.events.get(timeout=3)
            self.assertEqual(name, 'folder_catalog')
            self.assertEqual([t['path'] for t in tracks], [str(selected)])
        finally:
            controller.send('shutdown')
            controller.thread.join(3)

    def save_quality(self, path, *, review=False, last_resort=False, cutoff_hz=20000):
        evidence = {'metadata': {'codec': 'mp3', 'kbps': 320, 'duration': 240, 'sample_rate': 48000},
                    'decoded_duration': 240, 'cutoff_hz': cutoff_hz, 'high_band_db': -12}
        if review:
            evidence['native_low_bitrate'] = evidence['metadata']['kbps'] = 128
        status = {'last_resort': last_resort, 'rank': int(review), 'measurements': [evidence]}
        with sync.db() as db:
            db.execute('INSERT INTO published_audio_quality VALUES (?,?,?)',
                       (str(path), sync.quality_identity(path), json.dumps(status)))

    def test_cached_passing_download_gets_current_spectral_warning(self):
        path = self.file(self.library, 'Artist - Filtered.mp3')
        self.save_quality(path, cutoff_hz=18400)
        quality = sync.published_audio_quality(path)
        self.assertEqual(quality['rank'], 1)
        self.assertIn('18.4 kHz', quality['reason'])

    def test_multiple_files_keep_pass_review_and_last_resort_classifications(self):
        files = [self.file(self.library, f'Artist - {title}.mp3') for title in ('Pass', 'Review', 'Fallback')]
        for path, review, last_resort in zip(files, (False, True, True), (False, False, True)):
            self.save_quality(path, review=review, last_resort=last_resort)
        controller = gui.Controller(self.cfg, store=self.store)
        try:
            name, data = controller.events.get(timeout=3)
            if name == 'catalog_progress':
                name, data = controller.events.get(timeout=3)
            self.assertEqual(name, 'catalog')
            self.assertEqual(len(data[0]), 3)
            self.assertTrue(all(track['priority_name'] == 'Critical' for track in data[0]))
            controller.send('lookup', '', tuple(map(str, files)), None)
            name, data = controller.events.get(timeout=3)
            if name == 'lookup_progress':
                name, data = controller.events.get(timeout=3)
            self.assertEqual(name, 'lookup')
            results, errors, select_all = data
            self.assertEqual(errors, [])
            self.assertTrue(select_all)
            self.assertEqual([r['current_quality'] for r in results], ['PASS', 'REVIEW', 'LAST RESORT'])
            self.assertEqual([r['current_kbps'] for r in results], [320, 128, 128])
            controller.send('add_manual', results)
            name, data = controller.events.get(timeout=3)
            if name == 'catalog_progress':
                name, data = controller.events.get(timeout=3)
            self.assertEqual(name, 'manual_queue')
            tracks, _ = data
            self.assertEqual(len(tracks), 3)
            self.assertTrue(all(track['manual_request'] and track['automatic_request'] for track in tracks))
            self.assertEqual([r['current_quality'] for r in self.store.manual_requests()],
                             ['PASS', 'REVIEW', 'LAST RESORT'])
        finally:
            controller.send('shutdown')
            controller.thread.join(3)

    def test_recursive_folder_and_saved_playlist_from_downloads(self):
        folder = self.root / 'Downloads' / 'Playlist archive'
        mp3 = self.file(folder, '07._Artist_-_Song_(Radio_Edit).MP3')
        flac = self.file(folder / 'Disc 2', 'Other Artist - Song.flac')
        wav = self.file(folder / 'Disc 2', 'Other Artist - Track.wav')
        self.file(folder, 'notes.txt')
        playlist = {'name': 'Saved', 'url': 'https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M'}
        self.cfg['playlists'] = [playlist]
        AuditStore(sync.DATA / 'playlist-download-checks.sqlite3').save_folder(playlist['url'], folder)
        library = ManualLibrary(self.cfg, self.store.root, Event())
        self.assertEqual(library.playlists, [('Saved', folder)])
        for args in ({'paths': (folder,)}, {'playlist': 0}):
            results, errors = library.files(**args)
            self.assertEqual(errors, [])
            self.assertCountEqual([r['path'] for r in results], list(map(str, (mp3, flac, wav))))
            self.assertEqual([r['current_format'] for r in results], ['MP3', 'FLAC', 'WAV'])
            self.assertTrue(all(r['playlists'] == ['Saved'] for r in results))
            self.assertEqual(results[0]['item']['artist'], 'Artist')
            self.assertEqual(results[0]['item']['title'], 'Song (Radio Edit)')

    def test_lookup_matches_tags_artist_folders_and_download_history(self):
        tagged = self.file(self.library, 'messy_file.mp3')
        inferred = self.file(self.library / 'The Artist', '08_My_New_Track.flac')
        historical = self.file(self.root / 'Downloads', '01.mp3')
        sync.record(status='PASS_BASIC_SCREEN', output_file=str(historical), source_artist='Prior Artist',
                    source_title='History Title')
        library = ManualLibrary(self.cfg, self.store.root, Event())

        def tags(path, **_):
            return ({'artist': 'Metadata Artist', 'title': 'Track Name', 'version': 'Club Mix'} if path == tagged
                    else {})

        with patch.object(selection, 'read_tags', side_effect=tags):
            results, _ = library.files(query='metadata track')
            self.assertEqual([r['path'] for r in results], [str(tagged)])
            self.assertEqual(results[0]['item']['title'], 'Track Name (Club Mix)')
            results, _ = library.files(query='the artist new track')
            self.assertEqual([r['path'] for r in results], [str(inferred)])
            self.assertEqual(results[0]['item']['title'], 'My New Track')
            results, _ = library.files(query='history title')
            self.assertEqual([r['path'] for r in results], [str(historical)])

    def test_duplicate_queue_and_removing_manual_keeps_automatic_entry(self):
        path = self.file(self.library, 'Title.mp3')
        automatic = self.request(path, manual=False, priority=5)
        manual = self.request(path)
        manual.pop('priority')
        controller = gui.Controller(self.cfg, store=self.store, discover=lambda _: [automatic])
        try:
            self.assertEqual(controller.events.get(timeout=3)[0], 'catalog')
            controller.send('add_manual', [manual, manual])
            _, (tracks, _) = controller.events.get(timeout=3)
            self.assertEqual(len(tracks), 1)
            self.assertEqual(tracks[0]['priority'], 5)
            self.assertTrue(tracks[0]['automatic_request'] and tracks[0]['manual_request'])
            controller.send('remove_manual', (str(path),))
            _, (tracks, _) = controller.events.get(timeout=3)
            self.assertEqual(tracks, [automatic])
            self.assertEqual(self.store.manual_requests(), [])
            self.assertEqual(path.read_bytes(), b'original audio')
        finally:
            controller.send('shutdown')
            controller.thread.join(3)

    def test_session_orders_and_stages_only_selected_manual_requests(self):
        automatic = self.request(self.file(self.library, 'Priority.mp3'), manual=False, priority=8)
        second = self.request(self.file(self.library, 'Second.mp3'), manual=False, priority=2)
        manual = self.request(self.file(self.library, 'My request.mp3'))
        excluded = self.request(self.file(self.library, 'Later.mp3'))
        tracks = [manual, second, automatic]
        settings = overnight.Settings()
        for order, expected in ((overnight.QUEUE_AUTO, [automatic, second, manual]),
                                (overnight.QUEUE_MANUAL_FIRST, [manual, automatic, second]),
                                (overnight.QUEUE_MANUAL_ONLY, [manual])):
            state = overnight.create_session(tracks, [], settings, gui.DEFAULT_ENDPOINT, 1000, order=order)
            self.assertEqual([t['path'] for t in state['tracks']], [t['path'] for t in expected])
        self.store.add_manual_requests([manual, excluded])
        self.store.save(state, consume_requests=True)
        self.assertEqual(self.store.latest()['order'], overnight.QUEUE_MANUAL_ONLY)
        self.assertEqual(self.store.manual_requests(), [excluded])

    def test_new_manual_batch_goes_first_in_saved_queue_and_session(self):
        older = self.request(self.file(self.library, 'Older.mp3'), priority=9)
        first = self.request(self.file(self.library, 'First.mp3'))
        second = self.request(self.file(self.library, 'Second.mp3'))
        self.store.add_manual_requests([older])
        self.store.add_manual_requests([first, second])

        stored = overnight.Store(self.store.root).manual_requests()
        automatic = self.request(Path(second['path']), manual=False, priority=8)
        tracks = overnight.order_requests(stored + [automatic], overnight.QUEUE_MANUAL_FIRST)
        self.assertEqual([t['path'] for t in tracks], [first['path'], second['path'], older['path']])
        self.assertTrue(tracks[1]['automatic_request'])

        state = overnight.create_session(tracks, [], overnight.Settings(), gui.DEFAULT_ENDPOINT, 1000,
                                         order=overnight.QUEUE_MANUAL_FIRST)
        self.assertEqual([t['path'] for t in state['tracks']], [t['path'] for t in tracks])

        self.store.add_manual_requests([older])
        self.assertEqual(self.store.manual_requests(), [older, first, second])

    def scheduler(self, track, daemon, **opts):
        state = overnight.create_session([track], [], overnight.Settings(), gui.DEFAULT_ENDPOINT, 1000,
                                         order=overnight.QUEUE_MANUAL_ONLY, automatic=True)
        scheduler = overnight.Scheduler(self.store, state, self.cfg, backend=daemon, clock=lambda: 1005, **opts)
        self.addCleanup(scheduler.close)
        return scheduler, state['tracks'][0]

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_search_prefers_available_flac_and_rejects_other_remixes(self, _):
        manual = self.request(self.file(self.library, 'Title.mp3'))
        manual['item']['title'] = 'Title (Extended Mix)'
        queries = []
        daemon = Daemon()

        def results(query):
            queries.append(query)
            wrong = candidate(peer='wrong', share='Artist - Title (Other Remix).flac', free_slot=True)
            mp3 = candidate(peer='direct', share='Artist - Title (Extended Mix).mp3', bitrate=320, free_slot=True)
            flac = candidate(peer='lossless', share='Artist - Title.flac', free_slot=True)
            return [wrong, mp3, flac]

        daemon.result = results
        scheduler, track = self.scheduler(manual, daemon)
        for _ in range(4):
            scheduler.tick()
        self.assertEqual(queries, ['artist title', 'artist title extended mix'])
        self.assertEqual(track['transfer']['peer'], 'lossless')
        self.assertIn('identity differs', track['diagnostics'][0]['reason'])

    @patch.object(audio, 'check_original', return_value={'duration': 240})
    def test_failed_manual_search_preserves_existing_file(self, _):
        path = self.file(self.library, 'Title.mp3')
        daemon = Daemon()
        daemon.result = []
        scheduler, track = self.scheduler(self.request(path), daemon)
        for _ in range(5):
            scheduler.tick()
        self.assertEqual(track['status'], 'deferred')
        self.assertEqual(path.read_bytes(), b'original audio')
        self.assertIn(MANUAL_REQUEST, Path(scheduler.state['report']).with_suffix('.csv').read_text())


if __name__ == '__main__':
    unittest.main()
