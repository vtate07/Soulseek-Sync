"""Offline SoundCloud metadata contracts; never invoke tools or touch music."""

import json
import subprocess
import unittest
from unittest.mock import patch

import soundcloud_support as sc


TRACK = 'https://soundcloud.com/performer/song'
SET = 'https://soundcloud.com/curator/sets/favorites'


def track(**updates):
    return dict({'extractor': 'soundcloud', 'id': '12345678901',
                 'webpage_url': TRACK, 'title': 'Performer - Song (Named Remix)',
                 'duration': 123.5, 'uploader': 'Unrelated Record Label'}, **updates)


class SoundCloudTests(unittest.TestCase):
    def setUp(self):
        self.guard = patch.object(sc.runtime, 'run_command',
                                  side_effect=AssertionError('Unexpected real command'))
        self.guard.start()
        self.addCleanup(self.guard.stop)
        self.calls = []

    def runner(self, metadata):
        def run(args, **kwargs):
            self.calls.append((args, kwargs))
            return subprocess.CompletedProcess(args, 0, json.dumps(metadata), '')
        return run

    def test_public_private_mobile_and_api_tracks(self):
        for url in (TRACK, TRACK + '/s-token?si=share',
                    TRACK.replace('soundcloud.com', 'www.soundcloud.com'),
                    TRACK.replace('https://soundcloud.com', 'http://m.soundcloud.com'),
                    'https://api.soundcloud.com/tracks/123?secret_token=s-private',
                    'https://api-v2.soundcloud.com/tracks/123',
                    'https://api-v2.soundcloud.com/tracks/soundcloud%3Atracks%3A123'):
            with self.subTest(url=url):
                self.assertTrue(sc.is_soundcloud_url(url))
                self.assertTrue(sc.is_soundcloud_track(url))
                self.assertFalse(sc.is_soundcloud_playlist(url))

    def test_sets_and_private_sets(self):
        for url in (SET, SET + '/s-private?si=keep', SET.replace('soundcloud', 'www.soundcloud')):
            self.assertTrue(sc.is_soundcloud_playlist(url))
            self.assertFalse(sc.is_soundcloud_track(url))

    def test_short_urls_are_provisional_in_both_modes(self):
        for url in ('https://on.soundcloud.com/AbC123?si=private',
                    'http://soundcloud.app.goo.gl/Abc123'):
            self.assertTrue(sc.is_soundcloud_track(url))
            self.assertTrue(sc.is_soundcloud_playlist(url))

    def test_spoofs_credentials_schemes_ports_and_malformed_fail_closed(self):
        for url in (None, {}, '', 'soundcloud.com/a/b', '//soundcloud.com/a/b',
                    'ftp://soundcloud.com/a/b', 'https://soundcloud.com.evil/a/b',
                    'https://evil/soundcloud.com/a/b', 'https://soundcloud.com@evil/a/b',
                    'https://evil@soundcloud.com/a/b', 'https://soundcloud.com:443/a/b',
                    'https://soundcloud.com:bad/a/b', 'https://soundcloud.com./a/b',
                    'https://soundcloud.com\\@evil/a/b', 'https://soundcloud.com/a/ b',
                    'https://[soundcloud.com/a/b', 'https://on.soundcloud.com/',
                    'https://api.soundcloud.com/tracks/not-numeric',
                    'https://api.soundcloud.com/users/123'):
            with self.subTest(url=url):
                self.assertFalse(sc.is_soundcloud_url(url))

    def test_collections_and_landing_pages_are_not_tracks_or_sets(self):
        for path in ('/', '/artist', '/artist/sets', '/artist/likes', '/artist/tracks',
                     '/artist/albums', '/artist/reposts', '/artist/followers',
                     '/artist/spotlight', '/search/anything', '/stations/track/a/b',
                     '/artist/song/recommended', '/artist/song/sets', '/artist//song', '//a/b'):
            self.assertFalse(sc.is_soundcloud_url('https://soundcloud.com' + path), path)

    def test_playlist_flags_timeout_limit_and_original_url(self):
        original = SET + '/s-private?si=do-not-lose'
        entry = {'_type': 'url_transparent', 'url': TRACK, 'ie_key': 'Soundcloud', 'id': '123'}
        data = {'extractor': 'soundcloud:set', '_type': 'playlist', 'entries': [entry, None, entry]}
        result = sc.playlist_entries(original, limit=2, runner=self.runner(data))
        self.assertEqual(result, [entry])
        args, kwargs = self.calls[0]
        for flag in ('--ignore-config', '--skip-download', '--flat-playlist',
                     '--dump-single-json', '--ignore-errors'):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index('--playlist-end') + 1], '2')
        self.assertEqual(args[-2:], ['--', original])
        self.assertEqual(kwargs, {'capture_output': True, 'text': True, 'timeout': 90, 'check': True})
        self.assertIsNot(result[0], entry)

    def test_invalid_limits_never_fetch(self):
        for limit in (0, -1, True, 1.5, '2'):
            with self.assertRaises(ValueError):
                sc.playlist_entries(SET, limit=limit)

    def test_empty_set_and_extractor_key_supported(self):
        self.assertEqual(sc.playlist_entries(SET, runner=self.runner(
            {'extractor_key': 'SoundcloudSet', '_type': 'playlist', 'entries': []})), [])
        self.assertNotIn('--playlist-end', self.calls[0][0])

    def test_playlist_rejects_single_user_and_wrong_provider_metadata(self):
        for metadata in (track(), {'extractor': 'soundcloud:user', '_type': 'playlist', 'entries': []},
                         {'extractor': 'youtube:tab', '_type': 'playlist', 'entries': []},
                         {'extractor': 'soundcloud:set', 'entries': []},
                         {'extractor': 'soundcloud:set', '_type': 'playlist', 'entries': None}):
            with self.assertRaises(ValueError):
                sc.playlist_entries('https://on.soundcloud.com/Abc', runner=self.runner(metadata))

    def test_flat_entries_always_fully_resolved(self):
        flat = {'url': TRACK, 'id': '123', 'title': 'Stale flat title'}
        result = sc.track_metadata(flat, runner=self.runner(track()))
        self.assertEqual(result['title'], 'Song (Named Remix)')
        self.assertEqual(len(self.calls), 1)
        args = self.calls[0][0]
        self.assertIn('--no-playlist', args)
        self.assertNotIn('--flat-playlist', args)
        self.assertIn('--skip-download', args)

    def test_normalized_schema_and_namespace_cannot_collide_with_youtube(self):
        result = sc.track_metadata(TRACK, runner=self.runner(track()))
        self.assertEqual(result, {'uri': TRACK, 'source_url': TRACK,
                                 'id': 'soundcloud:12345678901', 'provider': 'soundcloud',
                                 'artist': 'Performer', 'artists': ['Performer'],
                                 'featured_artists': [], 'title': 'Song (Named Remix)',
                                  'seconds': 123.5, 'structured_artists': False})

    def test_share_token_retained_and_canonical_uri_normalized(self):
        original = TRACK + '/s-private?secret_token=s-private&si=share'
        result = sc.track_metadata(original, runner=self.runner(track(
            webpage_url=original.replace('soundcloud.com', 'm.soundcloud.com'))))
        self.assertEqual(result['uri'], TRACK)
        self.assertEqual(result['source_url'], original)
        self.assertEqual(self.calls[0][0][-1], original)

    def test_numeric_private_api_flat_entry_preserved(self):
        original = 'https://api-v2.soundcloud.com/tracks/123?secret_token=s-private'
        result = sc.track_metadata({'url': original, 'webpage_url': TRACK},
                                   runner=self.runner(track()))
        self.assertEqual(result['source_url'], original)

    def test_numeric_id_only_soundcloud_entry_resolved_via_api(self):
        result = sc.track_metadata({'id': '123', 'ie_key': 'Soundcloud'},
                                   runner=self.runner(track()))
        self.assertEqual(result['source_url'], 'https://api-v2.soundcloud.com/tracks/123')
        for entry in ({'id': '123', 'ie_key': 'Youtube'}, {'id': '123'},
                      {'url': 'https://evil/a', 'id': 'notnumeric'}):
            with self.assertRaises(ValueError):
                sc.track_metadata(entry)

    def test_playlist_never_silently_passes_single_mode(self):
        for data in ({'extractor': 'soundcloud:set', '_type': 'playlist', 'entries': []},
                     track(entries=[]), track(_type='playlist'), track(extractor='youtube')):
            with self.assertRaises(ValueError):
                sc.track_metadata('https://on.soundcloud.com/AbC', runner=self.runner(data))
        with self.assertRaises(ValueError):
            sc.track_metadata(SET)
        for entry in ({'url': TRACK, 'entries': []}, {'url': TRACK, '_type': 'playlist'}):
            with self.assertRaises(ValueError):
                sc.track_metadata(entry)

    def test_metadata_requires_numeric_id_and_canonical_webpage(self):
        for changes in ({'id': None}, {'id': 'abcdefghijk'}, {'id': 'soundcloud:12'},
                        {'webpage_url': 'https://evil/a/b'}, {'webpage_url': SET},
                        {'webpage_url': 'https://api.soundcloud.com/tracks/123'},
                        {'webpage_url': None}):
            with self.assertRaises(ValueError):
                sc.track_metadata(TRACK, runner=self.runner(track(**changes)))

    def test_structured_credit_roles_and_named_version(self):
        result = sc.track_metadata(TRACK, runner=self.runner(track(
            artists=['A', 'B', 'Guest'], artist='A & B feat. Guest',
            featured_artists=['Guest'], track='Tune feat. Guest (DJ Named Remix)')))
        self.assertEqual(result['artist'], 'A & B feat. Guest')
        self.assertEqual(result['artists'], ['A', 'B'])
        self.assertEqual(result['featured_artists'], ['Guest'])
        self.assertEqual(result['title'], 'Tune (DJ Named Remix)')

    def test_unstructured_band_not_split_and_artist_prefix_removed(self):
        result = sc.track_metadata(TRACK, runner=self.runner(track(
            artist='Earth, Wind & Fire', title='Earth, Wind & Fire - Song (Radio Edit)')))
        self.assertEqual(result['artists'], ['Earth, Wind & Fire'])
        self.assertEqual(result['title'], 'Song (Radio Edit)')

    def test_uploader_is_not_assumed_to_be_artist(self):
        result = sc.track_metadata(TRACK, runner=self.runner(track(title='Song (VIP Version)')))
        self.assertEqual(result['artist'], '')
        self.assertEqual(result['artists'], [])
        self.assertEqual(result['title'], 'Song (VIP Version)')
        self.assertEqual(result['source_url'], TRACK)

    def test_missing_title_and_invalid_durations_rejected(self):
        for changes in ({'title': ''}, {'duration': 'bad'}, {'duration': -1},
                        {'duration': float('nan')}, {'duration': float('inf')}):
            with self.assertRaises(ValueError):
                sc.track_metadata(TRACK, runner=self.runner(track(**changes)))
        self.assertEqual(sc.track_metadata(TRACK, runner=self.runner(track(duration=None)))['seconds'], 0.0)

    def test_invalid_json_and_nonobject_metadata(self):
        for value in ('broken json', '[]', 'null'):
            def run(*args, **kwargs):
                return subprocess.CompletedProcess(args, 0, value, '')
            with self.assertRaises(ValueError):
                sc.track_metadata(TRACK, runner=run)

    def test_runtime_default_is_looked_up_at_call_time(self):
        with patch.object(sc.runtime, 'run_command', side_effect=self.runner(track())) as run:
            self.assertEqual(sc.track_metadata(TRACK)['provider'], 'soundcloud')
            run.assert_called_once()

    def test_timeout_errors_and_cancellation_propagate(self):
        for error in (subprocess.TimeoutExpired('yt-dlp', 90),
                      subprocess.CalledProcessError(1, 'yt-dlp'), KeyboardInterrupt()):
            def run(*args, **kwargs):
                raise error
            with self.assertRaises(type(error)):
                sc.track_metadata(TRACK, runner=run)

    def test_known_collaboration_prefix_features_do_not_erase_song_title(self):
        metadata = track(artist='Alpha & Bravo & Guest', artists=['Alpha', 'Bravo', 'Guest'],
                         title='Bravo & Alpha feat. Guest - Actual Song (Named Remix)')
        item = sc.track_metadata(TRACK, runner=self.runner(metadata))
        self.assertEqual(item['title'], 'Actual Song (Named Remix)')
        self.assertEqual(item['artists'], ['Alpha', 'Bravo'])
        self.assertEqual(item['featured_artists'], ['Guest'])

    def test_specific_display_version_is_not_lost_to_generic_track_metadata(self):
        item = sc.track_metadata(TRACK, runner=self.runner(track(artist='Performer', track='Song',
                    title='Performer - Song (Named Extended Remix)')))
        self.assertEqual(item['title'], 'Song (Named Extended Remix)')

    def test_conflicting_prefix_keeps_the_full_title_instead_of_dropping_the_song(self):
        item = sc.track_metadata(TRACK, runner=self.runner(track(artist='Known Artist',
                    title='Different Artist feat. Guest - Actual Song')))
        self.assertEqual(item['title'], 'Different Artist feat. Guest - Actual Song')


if __name__ == '__main__':
    unittest.main()
