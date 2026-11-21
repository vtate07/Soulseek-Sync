from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import soundcloud_matches as matches
import soundcloud_support as soundcloud
import soulseek_dj_sync as sync
import spotify_source as spotify
import youtube_extended as finder


PLAYLIST = 'https://soundcloud.com/label/sets/set'
TRACK = 'https://soundcloud.com/label/track'
SPOTIFY = 'A' * 22


def youtube(ident, title, seconds, *, artists=None):
    snippet = {'title': title, 'channelTitle': 'Promo channel'}
    if artists:
        snippet.update(artists=artists, track=title)
    return {'id': ident, 'snippet': snippet, 'contentDetails': {'duration': f'PT{seconds}S'},
            'status': {'privacyStatus': 'public'}}


class Provider:
    def __init__(self, tracks=None, videos=()):
        self.tracks = tracks if tracks is not None else [{'id': '17', 'url': TRACK}]
        self.videos = {video['id']: video for video in videos}
        self.extractions = []
        self.requests = []

    def soundcloud_metadata(self, url, *, playlist=False, end=None):
        self.extractions.append((url, playlist, end))
        if playlist:
            return {'extractor': 'soundcloud:set', '_type': 'playlist', 'title': 'Label playlist',
                    'playlist_count': len(self.tracks), 'entries': self.tracks[:end]}
        name = 'PREMIERE: Café & Beta – The Track (Original Mix) [Label Records] [2025-01-15] [FREE DOWNLOAD]'
        return {'extractor': 'soundcloud', 'id': '17', 'title': name, 'track': name,
                'uploader': 'Label account', 'duration': 240, 'webpage_url': url}

    def get(self, resource, params):
        self.requests.append(resource)
        if resource == 'search':
            return {'items': [{'id': {'videoId': ident}} for ident in self.videos]}
        if resource == 'videos':
            return {'items': [self.videos[ident] for ident in params['id'].split(',')]}
        raise AssertionError(resource)


class SoundCloudMatchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.path = self.directory / 'soundcloud-test.json'
        self.spotify = {'id': SPOTIFY, 'title': 'The Track', 'track': 'The Track',
                        'artists': ['Beta', 'Cafe'], 'seconds': 241, 'available': True}

    def scan(self, api, **kwargs):
        return finder.scan_playlist(api, PLAYLIST, self.directory, plan_path=self.path, **kwargs)

    def test_public_playlist_matches_both_platforms_and_preserves_duplicate_occurrences(self):
        entries = [{'id': '17', 'url': TRACK + '?utm_source=test'}, None,
                   {'id': '17', 'url': TRACK}, {'availability': 'private', 'id': '999'}]
        api = Provider(entries, [youtube('a' * 11, 'Beta & Café - The Track (Original Mix)', 242),
                                 youtube('b' * 11, 'Café & Beta - The Track (Radio Edit)', 172),
                                 youtube('c' * 11, 'Café & Beta - The Track (Extended Mix)', 315),
                                 youtube('d' * 11, 'Café & Beta - The Track Two', 241)])
        with patch.object(spotify, 'authorize', return_value={}), patch.object(
                spotify, 'search_tracks', return_value=[self.spotify]) as search:
            plan = self.scan(api, spotify_client_id='client')
        first, unavailable, duplicate, private = plan['rows']
        self.assertEqual([row['index'] for row in plan['rows']], [0, 1, 2, 3])
        self.assertEqual(first['artist'], 'Café & Beta')
        self.assertEqual(first['seconds'], 240)
        self.assertEqual(first['searches'], {'youtube': 'Matches', 'spotify': 'Matches'})
        self.assertEqual(matches.best_match(first, 'youtube')['rating'], 'Strong')
        self.assertEqual(matches.best_match(first, 'spotify')['rating'], 'Strong')
        self.assertCountEqual([candidate['relation'] for candidate in first['candidates']],
                              ['Equivalent', 'Equivalent', 'Short edit', 'Longer version'])
        self.assertEqual(duplicate['candidates'], first['candidates'])
        self.assertEqual((unavailable['state'], private['state']), ('UNAVAILABLE', 'UNAVAILABLE'))
        self.assertEqual(api.extractions, [(PLAYLIST, True, None), (TRACK, False, None)])
        self.assertEqual(api.requests.count('search'), 1)
        self.assertEqual(search.call_count, 1)
        self.assertEqual(finder.load_plan(self.path)['rows'][0]['uri'], TRACK)
        self.assertNotIn('utm_source', self.path.read_text())

    def test_named_remix_and_bootleg_need_same_identity(self):
        for label in ('Nova Remix', 'Nova Bootleg'):
            with self.subTest(label=label):
                item = {'artist': 'Café', 'title': f'The Track ({label})', 'seconds': 240}
                row = {**item, 'identity': finder.video_identity(item)}
                for title in ('The Track', 'The Track (Someone Else Remix)'):
                    other = {**self.spotify, 'artists': ['Café'], 'title': title, 'track': title}
                    self.assertIsNone(matches._match(row, other, 'spotify'))
                same = {**self.spotify, 'artists': ['Café'], 'title': item['title'], 'track': item['title']}
                self.assertEqual(matches._match(row, same, 'spotify')['relation'], 'Equivalent')

    def test_no_match_and_missing_artist_are_distinct(self):
        api = Provider(videos=[youtube('a' * 11, 'Different Artist - The Track', 240)])
        with patch.object(spotify, 'authorize', return_value={}), patch.object(spotify, 'search_tracks', return_value=[]):
            row = self.scan(api, spotify_client_id='client')['rows'][0]
        self.assertEqual(row['searches'], {'youtube': 'No Match', 'spotify': 'No Match'})
        self.assertEqual(row['uri'], TRACK)
        identity = finder.video_identity({'title': 'The Track', 'uploader': 'A Label'})
        self.assertEqual(matches._queries(identity), [])

    def test_rate_limit_and_resume_preserve_other_platform_matches(self):
        api = Provider(videos=[youtube('a' * 11, 'Café & Beta - The Track', 242)])
        with patch.object(spotify, 'authorize', return_value={}), patch.object(
                spotify, 'search_tracks', side_effect=[finder.PlanError('Spotify rate limit reached'), [self.spotify]]):
            initial = self.scan(api, spotify_client_id='client')
            self.assertEqual(initial['phase'], 'paused')
            self.assertEqual(initial['rows'][0]['searches']['spotify'], 'Search Paused')
            self.assertEqual(initial['rows'][0]['searches']['youtube'], 'Matches')
            searches_before_resume = api.requests.count('search')
            resumed = self.scan(api, spotify_client_id='client')
        self.assertEqual(resumed['phase'], 'review')
        self.assertEqual(resumed['rows'][0]['searches']['spotify'], 'Matches')
        self.assertEqual(api.requests.count('search'), searches_before_resume)
        self.assertEqual(len(api.extractions), 2)

    def test_spotify_http_429_reports_retry_after(self):
        error = HTTPError('https://api.spotify.com/v1/search', 429, 'Too Many Requests', {'Retry-After': '15'}, None)
        with patch.object(spotify, 'urlopen', side_effect=error), self.assertRaisesRegex(
                finder.PlanError, 'Resume Scan after 15 seconds'):
            spotify.search_tracks('cafe the track', {'Authorization': 'Bearer fixture'})

    def test_spotify_search_reads_track_metadata_only(self):
        source = {'id': SPOTIFY, 'type': 'track', 'name': 'The Track', 'duration_ms': 241000,
                  'artists': [{'name': 'Beta'}, {'name': 'Cafe'}]}
        hits = {'tracks': {'items': [source, {**source, 'restrictions': {'reason': 'market'}}]}}
        with patch.object(spotify, '_json', return_value=hits) as request:
            self.assertEqual(spotify.search_tracks('cafe the track', {}), [self.spotify])
        self.assertIn('type=track&limit=10', request.call_args.args[0])

    def test_cancel_and_resume_keep_completed_rows(self):
        cancel = threading.Event()
        api = Provider([{'id': '17', 'url': TRACK}, {'id': '17', 'url': TRACK}])
        events = []
        def progress(event):
            events.append(event)
            if event['index'] == 0:
                cancel.set()
        canceled = self.scan(api, cancel=cancel, progress=progress)
        self.assertNotIn('total', events[0])
        self.assertEqual((events[-1]['index'], events[-1]['total']), (0, 2))
        self.assertEqual(canceled['phase'], 'cancelled')
        self.assertEqual(canceled['rows'][0]['state'], 'NO_MATCH')
        self.assertEqual(canceled['rows'][1]['state'], 'PENDING')
        self.assertEqual(self.scan(api)['rows'][1]['state'], 'NO_MATCH')
        self.assertEqual(len(api.extractions), 2)

    def test_large_playlist_and_incomplete_count(self):
        api = Provider([None] * 5001)
        plan = self.scan(api)
        self.assertEqual(len(plan['rows']), 5001)
        self.assertEqual(len(finder.load_plan(self.path)['rows']), 5001)
        with self.assertRaisesRegex(ValueError, 'only part'):
            soundcloud.playlist_snapshot(PLAYLIST, extractor=lambda *a, **kw: {
                'extractor': 'soundcloud:set', '_type': 'playlist', 'playlist_count': 4, 'entries': [None]})

    def test_approved_match_carries_provenance_and_short_edit_cannot_drive_sync(self):
        api = Provider(videos=[youtube('a' * 11, 'Café & Beta - The Track (Extended Mix)', 315),
                               youtube('b' * 11, 'Café & Beta - The Track (Radio Edit)', 172)])
        plan = self.scan(api)
        row = plan['rows'][0]
        self.assertEqual(row['searches']['youtube'], 'No Match')
        self.assertEqual(matches.best_match(row, 'youtube'), {})
        source = {key: row[key] for key in ('id', 'uri', 'provider', 'artist', 'artists', 'title', 'seconds')}
        selected = next(c for c in row['candidates'] if c['relation'] == 'Longer version')
        matches.set_decision(plan, 0, selected)
        target = matches.approved_target(source, matches.approved_matches(self.directory))
        self.assertEqual((target['id'], target['uri'], target['provider']), ('soundcloud:17', TRACK, 'soundcloud'))
        self.assertEqual((target['matched_platform'], target['seconds']), ('youtube', 315))
        with patch.object(sync, 'search_normal_candidates', return_value=[]), patch.object(
                sync, 'download_soulseek_candidates', return_value=(None, None, 'No shares')), patch.object(
                sync, 'download_playlist_track', return_value=(self.directory / 'out.mp3', 'PASS_BASIC_SCREEN', '')) as download, patch.object(
                sync, 'record_soulseek_report'):
            sync.download_with_fallback({'name': 'Set'}, source, self.directory / 'out.mp3', preferred=target)
            self.assertEqual(download.call_args.args[2], 'https://www.youtube.com/watch?v=' + 'a' * 11)
            self.assertEqual(sync.source_media_id(download.call_args.args[1]), 'soundcloud:17')
        matches.set_decision(plan, 0, next(c for c in row['candidates'] if c['relation'] == 'Short edit'))
        self.assertIsNone(matches.approved_target(source, matches.approved_matches(self.directory)))
        matches.set_decision(plan, 0)
        self.assertEqual(matches.approved_matches(self.directory), {})
