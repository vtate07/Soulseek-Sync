"""Offline workflow tests: no login, HTTP, media tools, or music library access."""

import copy
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import youtube_extended as workflow


SOURCE = 'PLsource12345'


class APIError(RuntimeError):
    def __init__(self, message='failure', status=None, uncertain=False):
        super().__init__(message)
        self.status, self.uncertain = status, uncertain


class QuotaError(APIError):
    pass


def video(vid, title='Artist - Song', seconds=180, channel='Uploader', private=False):
    return {'id': vid, 'snippet': {'title': title, 'channelTitle': channel, 'channelId': 'uploader'},
            'contentDetails': {'duration': f'PT{seconds}S'},
            'status': {'privacyStatus': 'private' if private else 'public', 'uploadStatus': 'processed'}}


def item(vid, index, title='Artist - Song'):
    return {'id': f'item-{index}', 'snippet': {'title': title, 'resourceId': {'videoId': vid}},
            'contentDetails': {'videoId': vid}, 'status': {'privacyStatus': 'public'}}


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.playlists = {SOURCE: {'id': SOURCE, 'snippet': {'title': 'My playlist', 'channelId': 'other'},
                                   'status': {'privacyStatus': 'public'}}}
        self.items = {SOURCE: [item('normal', 0)]}
        self.videos = {'normal': video('normal'), 'extended': video('extended', 'Artist - Song (Extended Mix)', 300)}
        self.search = ['extended']
        self.fail_get = None
        self.fail_post = None
        self.after_post = None
        self.page_size = 50

    def get(self, resource, params=None):
        params = copy.deepcopy(params or {})
        self.calls.append(('GET', resource, params))
        if self.fail_get:
            self.fail_get(resource, params)
        if resource == 'playlists':
            values = list(self.playlists.values()) if params.get('mine') else [self.playlists[params['id']]]
        elif resource == 'playlistItems':
            values = self.items.get(params['playlistId'], [])
        elif resource == 'videos':
            return {'items': [copy.deepcopy(self.videos[v]) for v in params['id'].split(',') if v in self.videos]}
        elif resource == 'search':
            return {'items': [{'id': {'videoId': v}} for v in self.search]}
        elif resource == 'channels':
            return {'items': [{'id': 'owner'}]}
        else:
            raise AssertionError(resource)
        start = int(params.get('pageToken', 0))
        size = min(self.page_size, params.get('maxResults', 50))
        result = {'items': copy.deepcopy(values[start:start + size])}
        if start + size < len(values):
            result['nextPageToken'] = str(start + size)
        return result

    def post(self, resource, body, params=None):
        self.calls.append(('POST', resource, copy.deepcopy(body)))
        self.assert_safe(resource, body)
        failure, self.fail_post = self.fail_post, None
        if failure and failure[0] == resource and failure[1] == 'before':
            raise failure[2]
        if failure and failure[0] != resource:
            self.fail_post = failure
        if resource == 'playlists':
            destination = f'destination-{len(self.playlists)}'
            result = {'id': destination, **copy.deepcopy(body)}
            result['snippet']['channelId'] = 'owner'
            self.playlists[destination] = result
            self.items[destination] = []
        else:
            snippet = body['snippet']
            values = self.items[snippet['playlistId']]
            result = item(snippet['resourceId']['videoId'], 'new-' + str(len(values)))
            values.append(result)
        if self.after_post:
            self.after_post(resource)
        if failure and failure[0] == resource and failure[1] == 'after':
            raise failure[2]
        return copy.deepcopy(result)

    @staticmethod
    def assert_safe(resource, body):
        assert resource in ('playlists', 'playlistItems')
        if resource == 'playlists':
            assert body['status']['privacyStatus'] == 'private'
        else:
            assert body['snippet']['playlistId'] != SOURCE

    def posts(self, resource=None):
        return [call for call in self.calls if call[0] == 'POST' and (resource is None or call[1] == resource)]


class ExtendedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for target in ('socket.socket', 'subprocess.run', 'subprocess.Popen'):
            blocker = patch(target, side_effect=AssertionError('Unexpected network/tool access'))
            blocker.start()
            self.addCleanup(blocker.stop)
        environment = patch.dict(os.environ, {'HOME': str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)
        reports = patch('dj_sync_runtime.reports_dir', return_value=self.root)
        reports.start()
        self.addCleanup(reports.stop)
        self.api = FakeAPI()

    def scan(self, **kwargs):
        return workflow.scan_playlist(self.api, SOURCE, self.root, **kwargs)

    def writable_playlist_api(self):
        class EditableAPI(FakeAPI):
            @staticmethod
            def assert_safe(resource, body):
                assert resource == 'playlistItems'

            def post(self, resource, body, params=None):
                result = super().post(resource, body, params)
                snippet = body['snippet']
                if 'position' in snippet:
                    values = self.items[snippet['playlistId']]
                    values.insert(snippet['position'], values.pop())
                return result

            def delete_playlist_item(self, item_id):
                self.calls.append(('DELETE', 'playlistItems', item_id))
                self.items[SOURCE] = [entry for entry in self.items[SOURCE] if entry['id'] != item_id]
                if self.fail_delete:
                    self.fail_delete = False
                    raise APIError('lost delete response', uncertain=True)

        self.api = EditableAPI()
        self.api.fail_delete = False
        self.api.playlists[SOURCE]['snippet']['channelId'] = 'owner'
        self.api.items[SOURCE].append(item('other', 1, 'Artist - Different Song'))
        self.api.videos['other'] = video('other', 'Artist - Different Song')
        return self.api

    def test_replace_preserves_position_and_recovers_lost_delete_response(self):
        api = self.writable_playlist_api()
        plan = self.scan()
        api.fail_delete = True
        with self.assertRaisesRegex(APIError, 'lost delete'):
            workflow.edit_playlist(api, plan, 'replace')
        result = workflow.edit_playlist(api, workflow.load_plan(plan['path']), 'replace')
        self.assertEqual(result['count'], 1)
        self.assertEqual([workflow._video_id(entry) for entry in api.items[SOURCE]], ['extended', 'other'])
        self.assertEqual([call[0] for call in api.calls if call[0] != 'GET'], ['POST', 'DELETE'])

    def test_cancel_after_replacement_insert_leaves_original_until_resume(self):
        api = self.writable_playlist_api()
        plan = self.scan()
        cancel = threading.Event()
        api.after_post = lambda resource: cancel.set()
        result = workflow.edit_playlist(api, plan, 'replace', cancel=cancel)
        self.assertEqual(result['state'], 'cancelled')
        self.assertEqual([workflow._video_id(entry) for entry in api.items[SOURCE]], ['extended', 'normal', 'other'])
        api.after_post = None
        workflow.edit_playlist(api, workflow.load_plan(plan['path']), 'replace')
        self.assertEqual([workflow._video_id(entry) for entry in api.items[SOURCE]], ['extended', 'other'])
        self.assertEqual(len(api.posts()), 1)

    def test_append_recovers_lost_insert_response_and_keeps_existing_tracks(self):
        api = self.writable_playlist_api()
        target = 'PLappend123456'
        api.playlists[target] = {'id': target, 'snippet': {'channelId': 'owner'}}
        api.items[target] = [item('unrelated', 'existing')]
        plan = self.scan()
        api.fail_post = ('playlistItems', 'after', APIError('lost insert response', uncertain=True))
        with self.assertRaisesRegex(APIError, 'lost insert'):
            workflow.edit_playlist(api, plan, 'append', target)
        result = workflow.edit_playlist(api, workflow.load_plan(plan['path']), 'append', target)
        self.assertEqual(result['count'], 2)
        self.assertEqual([workflow._video_id(entry) for entry in api.items[target]], ['unrelated', 'extended', 'other'])
        self.assertEqual([workflow._video_id(entry) for entry in api.items[SOURCE]], ['normal', 'other'])
        self.assertEqual([call[0] for call in api.calls if call[0] != 'GET'], ['POST', 'POST'])

    def test_replace_refuses_non_owner_and_stale_source_before_writes(self):
        api = self.writable_playlist_api()
        plan = self.scan()
        api.playlists[SOURCE]['snippet']['channelId'] = 'other'
        with self.assertRaisesRegex(workflow.PlanError, 'owns the target'):
            workflow.edit_playlist(api, plan, 'replace')
        api.playlists[SOURCE]['snippet']['channelId'] = 'owner'
        api.items[SOURCE].reverse()
        with self.assertRaises(workflow.PlanStale):
            workflow.edit_playlist(api, plan, 'replace')
        self.assertEqual([call for call in api.calls if call[0] != 'GET'], [])

    def test_scan_read_only_and_recommendation_not_approval(self):
        plan = self.scan()
        self.assertEqual(plan['phase'], 'review')
        self.assertEqual(plan['rows'][0]['candidates'][0]['rating'], 'Strong')
        self.assertIsNone(plan['rows'][0]['decision'])
        self.assertEqual(self.api.posts(), [])
        self.assertTrue(Path(plan['path']).is_file())

    def test_spotify_copy_falls_back_to_original_youtube_video(self):
        from youtube_finder import YtDlpReader

        source = 'https://open.spotify.com/playlist/' + 'S' * 22
        tracks = [{'type': 'track', 'name': name, 'artists': [{'name': 'Artist'}],
                   'duration_ms': 180000} for name in ('First', 'Second')]
        originals = {'First': 'original_01', 'Second': 'original_02'}
        extended = 'extended_01'

        def extract(target, **kwargs):
            name = 'First' if 'First' in target else 'Second'
            entries = [{'id': originals[name], 'title': f'Artist - {name}', 'duration': 180}]
            if name == 'First' and 'Extended Mix' in target:
                entries.append({'id': extended, 'title': 'Artist - First (Extended Mix)', 'duration': 330})
            return {'entries': entries}

        reader = YtDlpReader()
        with (patch('spotify_source.read_playlist', return_value=('Spotify source', tracks)),
              patch.object(reader, '_extract', side_effect=extract)):
            plan = workflow.scan_playlist(reader, source, self.root)
        plan = workflow.load_plan(plan['path'])
        self.assertEqual([r['state'] for r in plan['rows']], ['MATCHES', 'NO_MATCH'])
        for name, vid in originals.items():
            self.api.videos[vid] = video(vid, f'Artist - {name}')
        self.api.videos[extended] = video(extended, 'Artist - First (Extended Mix)', 330)
        result = workflow.create_copy(self.api, plan, use_recommendations=True)
        self.assertEqual([workflow._video_id(item) for item in self.api.items[result['destination_id']]],
                         [extended, originals['Second']])

    def test_strict_playlist_urls(self):
        self.assertEqual(workflow.playlist_id('https://music.youtube.com/playlist?list=' + SOURCE), SOURCE)
        for bad in ('https://soundcloud.com/a/sets/b', 'https://youtube.com.evil/playlist?list=' + SOURCE,
                    'soundcloud', 'not-a-playlist',
                    'https://youtu.be/' + SOURCE, 'https://youtube.com/watch?v=x&list=' + SOURCE,
                    'https://youtube.com/playlist?list=' + SOURCE + '&list=PLother12345'):
            with self.subTest(bad=bad), self.assertRaises(workflow.PlanError):
                workflow.playlist_id(bad)

    def test_snapshot_precedes_search(self):
        def inspect(resource, params):
            if resource == 'search':
                plans = list(self.root.glob('extended-*.json'))
                stored = workflow.load_plan(plans[0])
                self.assertTrue(stored['snapshot_complete'])
                self.assertEqual(stored['rows'][0]['playlist_item_id'], 'item-0')
        self.api.fail_get = inspect
        self.scan()

    def test_all_candidates_in_strong_result_available(self):
        self.api.videos['other'] = video('other', 'Artist - Song (12 Inch)', 330)
        self.api.search.append('other')
        plan = self.scan()
        self.assertEqual(len(plan['rows'][0]['candidates']), 2)
        self.assertEqual(sum(c[1] == 'search' for c in self.api.calls), 3)
        self.assertEqual(sum(c[1] == 'videos' for c in self.api.calls), 2)

    def test_wrong_artist_rejected_nonselectable(self):
        self.api.videos['extended']['snippet']['title'] = 'Wrong - Song (Extended Mix)'
        plan = self.scan()
        self.assertFalse(plan['rows'][0]['candidates'][0]['eligible'])
        with self.assertRaises(workflow.PlanError):
            workflow.set_decision(plan, 0, 'extended')

    def test_explicit_music_video_labels_are_ineligible_even_in_old_approvals(self):
        source = workflow._metadata(video('normal'))
        for label in ('Official Music Video', 'Official Video', 'Music Video', 'Video Version',
                      'Video Edit', 'Official MV', 'MV', 'M/V', 'Official 4K Music-Video Edit',
                      'Official Music Video, 4K HDR', 'Extended Mix | Official Music Video'):
            with self.subTest(label=label):
                upload = workflow._metadata(video('extended', f'Artist - Song (Extended Mix) [{label}]', 320))
                result = workflow._candidate(workflow.video_identity(source), source, upload)
                self.assertFalse(result['eligible'])
                self.assertIn('music video', result['reason'])
                old_approval = {**result, 'eligible': True, 'rating': 'Strong'}
                row = {**source, 'candidates': [old_approval]}
                self.assertIsNone(workflow.replacement_choice(row, use_recommendations=True))
                self.assertIsNone(workflow.replacement_choice({**row, 'decision': 'extended'}))

    def test_video_word_in_track_or_remix_credit_is_preserved(self):
        title = 'Artist - Video Games (Video Game Remix)'
        source = workflow._metadata(video('normal', title, 180))
        upload = workflow._metadata(video('extended', title + ' (Extended Mix) (Lyric Video)', 300))
        self.assertTrue(workflow._candidate(workflow.video_identity(source), source, upload)['eligible'])

    def test_bare_presentation_words_can_be_part_of_the_song_title(self):
        source = workflow._metadata(video('normal', 'Artist - Song Lyrics', 180))
        upload = workflow._metadata(video('extended', 'Artist - Song (Extended Mix)', 300))
        self.assertFalse(workflow._candidate(workflow.video_identity(source), source, upload)['eligible'])

    def test_generic_channel_does_not_prove_artist(self):
        self.api.videos['extended']['snippet']['title'] = 'Song (Extended Mix)'
        candidate = self.scan()['rows'][0]['candidates'][0]
        self.assertEqual(candidate['rating'], 'Review')
        self.assertTrue(candidate['eligible'])

    def test_topic_candidate_can_prove_artist(self):
        self.api.videos['extended']['snippet'].update(title='Song (Extended Mix)', channelTitle='Artist - Topic')
        self.assertEqual(self.scan()['rows'][0]['candidates'][0]['rating'], 'Strong')
        self.api.videos['extended']['snippet']['channelTitle'] = 'Wrong - Topic'
        with tempfile.TemporaryDirectory() as directory:
            plan = workflow.scan_playlist(self.api, SOURCE, directory)
        self.assertFalse(plan['rows'][0]['candidates'][0]['eligible'])

    def test_topic_source_identity(self):
        self.api.videos['normal']['snippet'].update(title='Song', channelTitle='Artist - Topic')
        self.assertEqual(self.scan()['rows'][0]['candidates'][0]['rating'], 'Strong')

    def test_explicit_labels_allow_small_positive_duration_increases(self):
        source = workflow._metadata(video('normal'))
        identity = workflow.video_identity(source)
        for label in ('Extended Mix', 'Extended Edit', 'Club Mix'):
            with self.subTest(label=label):
                close = workflow._metadata(video('extended', f'Artist - Song ({label})', 181))
                result = workflow._candidate(identity, source, close)
                self.assertEqual(result['rating'], 'Strong')
                for seconds in (177, 180):
                    self.assertFalse(workflow._candidate(identity, source, {**close, 'seconds': seconds})['eligible'])
                longer = workflow._candidate(identity, source, {**close, 'seconds': 190})
                self.assertGreater(longer['score'], result['score'])
                uncredited = {**close, 'title': f'Song ({label})'}
                self.assertFalse(workflow._candidate(identity, source, uncredited)['eligible'])

    def test_saved_short_candidate_is_ineligible_for_approval_and_copy(self):
        plan = self.scan()
        row = plan['rows'][0]
        row['candidates'][0]['seconds'] = row['seconds']
        with self.assertRaises(workflow.PlanError):
            workflow.set_decision(plan, 0, 'extended')
        self.assertIsNone(workflow.replacement_choice(row, use_recommendations=True))
        row['decision'] = 'extended'  # Approval saved before the duration rule changed.
        result = workflow.create_copy(self.api, plan, use_recommendations=True)
        items = self.api.items[result['destination_id']]
        self.assertEqual([entry['contentDetails']['videoId'] for entry in items], ['normal'])

    def test_unlabeled_minimum_is_saved_and_reused_for_copy(self):
        self.api.videos['extended'] = video('extended', 'Artist - Song', 189)
        self.assertFalse(self.scan()['rows'][0]['candidates'][0]['eligible'])
        self.api.videos['extended'] = video('extended', 'Artist - Song', 190)
        with tempfile.TemporaryDirectory() as directory:
            default_plan = workflow.scan_playlist(self.api, SOURCE, directory)
            self.assertTrue(default_plan['rows'][0]['candidates'][0]['eligible'])
            self.assertEqual(default_plan['min_duration_increase'], 10)
        # The cache still contains the 189-second candidate from the first scan.
        self.assertFalse(self.scan(min_duration_increase=20)['rows'][0]['candidates'][0]['eligible'])
        plan = self.scan(min_duration_increase=9)
        plan = workflow.load_plan(plan['path'])
        self.assertEqual(plan['min_duration_increase'], 9)
        self.assertTrue(plan['rows'][0]['candidates'][0]['eligible'])
        with self.assertRaisesRegex(workflow.PlanError, 'differs from the saved scan'):
            self.scan(plan_path=plan['path'], min_duration_increase=10)
        workflow.set_decision(plan, 0, 'extended')
        self.api.videos['extended'] = video('extended', 'Artist - Song', 189)
        result = workflow.create_copy(self.api, plan)
        self.assertEqual(self.api.items[result['destination_id']][0]['contentDetails']['videoId'], 'extended')

    def test_duration_cannot_override_track_identity(self):
        source = workflow._metadata(video('normal', 'Artist - Song (DJ Alpha Remix)'))
        identity = workflow.video_identity(source)
        for title in ('Artist - Different Song (DJ Alpha Remix) (Extended Mix)',
                      'Wrong - Song (DJ Alpha Remix) (Extended Mix)',
                      'Artist - Song (DJ Beta Remix) (Extended Mix)'):
            with self.subTest(title=title):
                candidate = workflow._metadata(video('extended', title, 350))
                self.assertFalse(workflow._candidate(identity, source, candidate)['eligible'])

    def test_unknown_artist_review_only(self):
        self.api.videos['normal']['snippet']['title'] = 'Song'
        self.api.videos['extended']['snippet']['title'] = 'Song (Extended Mix)'
        self.assertEqual(self.scan()['rows'][0]['candidates'][0]['rating'], 'Review')
        self.api.videos['extended']['snippet']['title'] = 'Artist - Song (Full Version)'
        with tempfile.TemporaryDirectory() as directory:
            plan = workflow.scan_playlist(self.api, SOURCE, directory)
        self.assertEqual(plan['rows'][0]['candidates'][0]['rating'], 'Review')

    def test_remixer_strict_and_brackets_preserved(self):
        self.api.videos['normal']['snippet']['title'] = 'Artist - Song (Named Remix)'
        self.api.videos['extended']['snippet']['title'] = 'Artist - Song (Other Remix Extended Mix)'
        plan = self.scan()
        self.assertFalse(plan['rows'][0]['candidates'][0]['eligible'])
        queries = [c[2]['q'] for c in self.api.calls if c[1] == 'search']
        self.assertTrue(all('(Named Remix)' in q for q in queries))

    def test_structured_primary_not_featured(self):
        self.api.videos['extended']['snippet']['title'] = 'Guest - Song (Extended Mix)'
        plan = self.scan(identity_resolver=lambda _: {'artist': 'Artist feat. Guest', 'artists': ['Artist', 'Guest'],
                                                     'featured_artists': ['Guest'], 'title': 'Song'})
        self.assertFalse(plan['rows'][0]['candidates'][0]['eligible'])
        self.assertTrue(all(not c[2]['q'].startswith('Guest -') for c in self.api.calls if c[1] == 'search'))

    def test_unsafe_and_duration_rejected(self):
        for title, seconds in [('Artist - Song (Extended Live)', 300), ('Artist - Song (Extended Mix)', 175),
                               ('Artist - Song (Extended Mix)', 2000), ('Artist - Song (Sped Up Extended)', 300)]:
            with self.subTest(title=title, seconds=seconds), tempfile.TemporaryDirectory() as directory:
                self.api.videos['extended'] = video('extended', title, seconds)
                plan = workflow.scan_playlist(self.api, SOURCE, directory)
                self.assertFalse(plan['rows'][0]['candidates'][0]['eligible'])

    def test_already_extended_skips_search(self):
        self.api.videos['normal']['snippet']['title'] += ' (Extended Mix)'
        plan = self.scan()
        self.assertEqual(plan['rows'][0]['state'], 'ALREADY_EXTENDED')
        self.assertFalse(any(c[1] == 'search' for c in self.api.calls))

    def test_search_bounded_three_and_top_ten(self):
        self.api.search = []
        self.scan()
        searches = [c for c in self.api.calls if c[1] == 'search']
        self.assertEqual(len(searches), 3)
        self.assertTrue(all(c[2]['maxResults'] == 10 for c in searches))

    def test_duplicates_order_and_pagination(self):
        self.api.items[SOURCE] = [item('normal', i) for i in range(53)]
        self.api.page_size = 20
        resolved = []
        plan = self.scan(identity_resolver=lambda vid: resolved.append(vid) or {'artist': 'Artist', 'title': 'Song'})
        self.assertEqual(resolved, ['normal'])
        self.assertEqual(len(plan['rows']), 53)
        result = workflow.create_copy(self.api, plan)
        self.assertEqual([v['contentDetails']['videoId'] for v in self.api.items[result['destination_id']]], ['normal'] * 53)
        self.assertEqual(len({v['id'] for v in self.api.items[result['destination_id']]}), 53)
        with patch.object(self.api, 'get', return_value={'items': [], 'nextPageToken': 'loop'}):
            with self.assertRaises(workflow.PlanError):
                workflow._items(self.api, SOURCE)
        self.api.items[SOURCE] = [item(f'v{i}', i) for i in range(53)]
        self.api.videos.update({f'v{i}': video(f'v{i}') for i in range(53)})
        with tempfile.TemporaryDirectory() as directory:
            workflow.scan_playlist(self.api, SOURCE, directory)
        batches = [c[2]['id'].split(',') for c in self.api.calls if c[1] == 'videos']
        self.assertTrue(all(len(batch) <= 50 for batch in batches))
        self.assertTrue(any(len(batch) == 50 for batch in batches))

    def test_unavailable_preserved_and_blocks_creation(self):
        self.api.items[SOURCE].append({'id': 'missing', 'snippet': {'title': 'Private video'}})
        plan = self.scan()
        self.assertEqual(plan['rows'][1]['state'], 'UNAVAILABLE')
        with self.assertRaises(workflow.PlanError):
            workflow.create_copy(self.api, plan)
        self.assertEqual(self.api.posts(), [])
        plan['skip_unavailable'] = True
        workflow.save_plan(plan)
        self.assertEqual(workflow.create_copy(self.api, plan)['state'], 'complete')

    def test_missing_video_metadata_blocks_creation(self):
        for duration in (None, '', 'PT0S', 'invalid'):
            with self.subTest(duration=duration), tempfile.TemporaryDirectory() as directory:
                self.api.videos['normal']['contentDetails'] = {'duration': duration}
                plan = workflow.scan_playlist(self.api, SOURCE, directory)
                with self.assertRaises(workflow.PlanError):
                    workflow.create_copy(self.api, plan)
                self.assertEqual(self.api.posts(), [])

    def test_limit_prefix_comparison_and_warning(self):
        self.api.items[SOURCE].append(item('normal', 1))
        plan = self.scan(limit=1)
        self.api.items[SOURCE][1] = item('changed', 1)
        self.assertIn('first 1', plan['notes'][0])
        self.assertEqual(workflow.create_copy(self.api, plan)['state'], 'complete')
        self.assertEqual(len(self.api.posts('playlistItems')), 1)

    def test_last_n_resumes_and_copies_the_tail_in_playlist_order(self):
        self.api.page_size = 2
        ids = ['first', 'second', 'third', 'fourth']
        self.api.items[SOURCE] = [item(vid, index) for index, vid in enumerate(ids)]
        self.api.videos.update({vid: video(vid, f'Artist - {vid}') for vid in ids})
        plan = self.scan(limit=2, limit_from_end=True)
        self.assertEqual([row['video_id'] for row in plan['rows']], ids[-2:])
        with self.assertRaises(workflow.PlanError):
            self.scan(limit=2, plan_path=plan['path'])
        resumed = self.scan(limit=2, limit_from_end=True, plan_path=plan['path'])
        self.api.items[SOURCE][0] = item('changed', 0)
        result = workflow.create_copy(self.api, resumed)
        actual = self.api.items[result['destination_id']]
        self.assertEqual([workflow._video_id(entry) for entry in actual], ids[-2:])

    def test_first_n_spans_pages_without_fetching_the_remainder(self):
        self.api.items[SOURCE] = [item('normal', i) for i in range(170)]
        for limit, sizes in ((50, [50]), (73, [50, 23]), (120, [50, 50, 20])):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as directory:
                self.api.calls.clear()
                plan = workflow.scan_playlist(self.api, SOURCE, directory, limit=limit)
                reads = [call[2] for call in self.api.calls if call[1] == 'playlistItems']
                self.assertEqual([read['maxResults'] for read in reads], sizes)
                self.assertEqual(len(plan['rows']), limit)
                self.assertEqual(plan['rows'][-1]['playlist_item_id'], f'item-{limit - 1}')

    def test_incomplete_scan_rows_load_as_pending_and_recover(self):
        plan = self.scan()
        row = plan['rows'][0]
        for field in ('title', 'state', 'candidates', 'seconds'):
            row.pop(field)
        workflow.save_plan(plan)
        loaded = workflow.load_plan(plan['path'])
        self.assertEqual(loaded['rows'][0]['state'], 'PENDING')
        with self.assertRaises(workflow.PlanError):
            workflow.create_copy(self.api, loaded)
        self.assertEqual(self.api.posts(), [])
        recovered = self.scan(plan_path=plan['path'])
        self.assertEqual(recovered['phase'], 'review')
        self.assertEqual(recovered['rows'][0]['title'], 'Artist - Song')
        self.assertTrue(recovered['rows'][0]['candidates'])

    def test_interrupted_pagination_does_not_commit_partial_snapshot(self):
        self.api.items[SOURCE] = [item('normal', i) for i in range(80)]
        def fail_second_page(resource, params):
            if resource == 'playlistItems' and params.get('pageToken'):
                raise OSError('interrupted')
        self.api.fail_get = fail_second_page
        with self.assertRaises(OSError):
            self.scan()
        path = next(self.root.glob('extended-*.json'))
        loaded = workflow.load_plan(path)
        self.assertFalse(loaded['snapshot_complete'])
        self.assertEqual(loaded['rows'], [])
        with self.assertRaises(workflow.PlanError):
            workflow.create_copy(self.api, loaded)
        self.api.fail_get = None
        self.assertEqual(len(self.scan(plan_path=path)['rows']), 80)

    def test_null_discovery_fields_are_refreshed_without_changing_approval(self):
        plan = self.scan()
        workflow.set_decision(plan, 0, 'extended')
        plan['rows'][0]['seconds'] = None
        plan['rows'][0]['available'] = None
        workflow.save_plan(plan)
        loaded = workflow.load_plan(plan['path'])
        self.assertEqual(loaded['rows'][0]['state'], 'PENDING')
        recovered = self.scan(plan_path=plan['path'])
        self.assertEqual(recovered['rows'][0]['seconds'], 180)
        self.assertEqual(recovered['rows'][0]['decision'], 'extended')

    def test_cancel_before_snapshot_loads_and_resumes(self):
        event = threading.Event()
        event.set()
        plan = self.scan(cancel=event)
        loaded = workflow.load_plan(plan['path'])
        self.assertFalse(loaded['snapshot_complete'])
        self.assertEqual(loaded['source'], {'id': SOURCE})
        self.assertEqual(loaded['rows'], [])
        self.assertEqual(self.scan(plan_path=plan['path'])['phase'], 'review')

    def test_missing_snapshot_flag_requires_new_snapshot(self):
        plan = self.scan()
        plan.pop('snapshot_complete')
        workflow.save_plan(plan)
        loaded = workflow.load_plan(plan['path'])
        self.assertFalse(loaded['snapshot_complete'])
        with self.assertRaises(workflow.PlanError):
            workflow.create_copy(self.api, loaded)
        self.assertTrue(self.scan(plan_path=plan['path'])['snapshot_complete'])

    def test_truncated_plan_reports_recoverable_error(self):
        path = self.root / 'broken.json'
        path.write_text('{"schema": 1,')
        with self.assertRaises(workflow.PlanError):
            workflow.load_plan(path)

    def test_source_changed_raises_before_writes(self):
        plan = self.scan()
        self.api.items[SOURCE][0]['id'] = 'replacement-occurrence'
        with self.assertRaises(workflow.PlanStale):
            workflow.create_copy(self.api, plan)
        self.assertEqual(self.api.posts(), [])

    def test_approved_candidate_refreshed_no_substitution(self):
        plan = self.scan()
        workflow.set_decision(plan, 0, 'extended')
        self.api.videos['extended']['status']['privacyStatus'] = 'private'
        with self.assertRaises(workflow.PlanError):
            workflow.create_copy(self.api, plan)
        self.assertEqual(self.api.posts(), [])
        self.api.videos['extended']['status']['privacyStatus'] = 'public'
        self.api.videos['extended']['snippet']['title'] = 'Wrong - Song (Extended Mix)'
        with self.assertRaises(workflow.PlanError):
            workflow.create_copy(self.api, plan)
        self.assertEqual(self.api.posts(), [])

    def test_explicit_decision_persisted_and_private_copy(self):
        plan = self.scan()
        plan['copy_title'] = 'My approved extended picks'
        workflow.set_decision(plan, 0, 'extended')
        self.assertEqual(workflow.load_plan(plan['path'])['rows'][0]['decision'], 'extended')
        result = workflow.create_copy(self.api, plan)
        destination = self.api.playlists[result['destination_id']]
        self.assertEqual(destination['status']['privacyStatus'], 'private')
        self.assertEqual(destination['snippet']['title'], 'My approved extended picks')
        self.assertEqual(self.api.items[result['destination_id']][0]['contentDetails']['videoId'], 'extended')
        self.assertEqual(self.api.items[SOURCE][0]['contentDetails']['videoId'], 'normal')
        with self.assertRaises(workflow.PlanError):
            workflow.set_decision(plan, 0)

    def test_finder_copy_uses_strong_review_and_originals_in_source_order(self):
        from youtube_finder import YtDlpReader

        tracks = [
            ('original_01', 'First Track', 'proposed_01', 'Artist - First Track (Extended Mix)'),
            ('original_02', 'Second Track', 'proposed_02', 'Artist - Second Track'),
            ('original_03', 'Third Track', 'proposed_03', 'Wrong Artist - Third Track (Extended Mix)'),
            ('original_04', 'Fourth Track', 'proposed_04', 'Artist - Fourth Track (Extended Mix)'),
        ]
        self.api.items[SOURCE] = [item(original, index, 'Artist - ' + title)
                                  for index, (original, title, _, _) in enumerate(tracks)]
        for original, title, proposed, candidate_title in tracks:
            self.api.videos[original] = video(original, 'Artist - ' + title)
            self.api.videos[proposed] = video(proposed, candidate_title, 320)

        def extract(target, **kwargs):
            if '/playlist?' in target:
                return {'entries': [{'id': ident, 'title': 'Artist - ' + title, 'duration': 180}
                                    for ident, title, _, _ in tracks]}
            self.assertTrue(target.startswith('ytsearch'), target)
            return {'entries': [{'id': ident, 'title': candidate_title, 'duration': 320}
                                for _, title, ident, candidate_title in tracks if title in target]}

        reader = YtDlpReader()
        with patch.object(reader, '_extract', side_effect=extract):
            plan = workflow.scan_playlist(reader, SOURCE, self.root)
        self.assertEqual([r['candidates'][0]['rating'] for r in plan['rows']],
                         ['Strong', 'Review', 'Rejected', 'Strong'])
        workflow.set_decision(plan, 3, None)
        plan = workflow.load_plan(plan['path'])
        source_before = copy.deepcopy(self.api.items[SOURCE])
        cancel = threading.Event()
        self.api.after_post = lambda resource: cancel.set() if resource == 'playlistItems' else None
        partial = workflow.create_copy(self.api, plan, use_recommendations=True, cancel=cancel)
        self.assertEqual(partial['state'], 'cancelled')
        self.api.after_post = None
        result = workflow.create_copy(self.api, workflow.load_plan(plan['path']))
        copy_id = result['destination_id']
        self.assertEqual(copy_id, partial['destination_id'])
        self.assertEqual(result['state'], 'complete')
        self.assertEqual([workflow._video_id(i) for i in self.api.items[copy_id]],
                         ['proposed_01', 'proposed_02', 'original_03', 'original_04'])
        self.assertEqual(self.api.playlists[copy_id]['status']['privacyStatus'], 'private')
        self.assertEqual(self.api.items[SOURCE], source_before)
        self.assertEqual(workflow.create_copy(self.api, plan)['destination_id'], copy_id)
        self.assertEqual(len(self.api.items[copy_id]), len(tracks))

    def test_quota_saved_pending_and_resume(self):
        events = []
        self.api.fail_get = lambda resource, params: (_ for _ in ()).throw(QuotaError(status=403)) if resource == 'search' else None
        with self.assertRaises(QuotaError):
            self.scan(progress=events.append)
        plan = workflow.load_plan(events[-1]['path'])
        self.assertEqual(plan['phase'], 'quota')
        self.assertEqual(plan['rows'][0]['state'], 'PENDING')
        self.assertNotIn('total', events[0])
        current = next(event for event in events if 'current' in event)
        self.assertEqual((current['current'], current['total']), (0, len(plan['rows'])))
        self.api.fail_get = None
        self.assertEqual(self.scan(plan_path=plan['path'])['phase'], 'review')

    def test_cancel_scan_saved_without_writes(self):
        event = threading.Event()
        def progress(value):
            event.set()
        plan = self.scan(cancel=event, progress=progress)
        self.assertEqual(plan['phase'], 'cancelled')
        self.assertEqual(plan['rows'][0]['state'], 'PENDING')
        self.assertEqual(self.api.posts(), [])
        event.clear()
        self.assertEqual(self.scan(plan_path=plan['path'], cancel=event)['phase'], 'review')

    def test_cache_discovery_private_no_credentials(self):
        plan = self.scan()
        count = len([c for c in self.api.calls if c[1] == 'search'])
        self.scan()
        self.assertEqual(len([c for c in self.api.calls if c[1] == 'search']), count)
        for path in (Path(plan['path']), self.root / 'cache.json'):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            text = path.read_text()
            self.assertNotIn('access_token', text)
            self.assertNotIn('api_key', text)
        cache = json.loads((self.root / 'cache.json').read_text())
        for entry in cache.values():
            entry['time'] = 0
        workflow._atomic(self.root / 'cache.json', cache)
        self.scan()
        self.assertGreater(len([c for c in self.api.calls if c[1] == 'search']), count)

    def test_uncertain_creation_adopts_exact_marker(self):
        plan = self.scan()
        self.api.fail_post = ('playlists', 'after', APIError(status=503, uncertain=True))
        with self.assertRaises(APIError):
            workflow.create_copy(self.api, plan)
        self.assertEqual(plan['journal']['intent']['kind'], 'create')
        result = workflow.create_copy(self.api, plan)
        self.assertEqual(result['state'], 'complete')
        self.assertEqual(len(self.api.posts('playlists')), 1)

    def test_uncertain_creation_absent_never_retries(self):
        plan = self.scan()
        self.api.fail_post = ('playlists', 'before', OSError('response lost'))
        with self.assertRaises(OSError):
            workflow.create_copy(self.api, plan)
        for retry in (False, True):
            with self.assertRaises(workflow.RecoveryRequired):
                workflow.create_copy(self.api, plan, retry_uncertain=retry)
        self.assertEqual(len(self.api.posts('playlists')), 1)

    def test_uncertain_creation_multiple_markers_rejected(self):
        plan = self.scan()
        self.api.fail_post = ('playlists', 'after', OSError('response lost'))
        with self.assertRaises(OSError):
            workflow.create_copy(self.api, plan)
        duplicate = copy.deepcopy(self.api.playlists['destination-1'])
        duplicate['id'] = 'duplicate'
        self.api.playlists['duplicate'] = duplicate
        with self.assertRaises(workflow.RecoveryRequired):
            workflow.create_copy(self.api, plan)
        self.assertEqual(len(self.api.posts('playlists')), 1)

    def test_uncertain_insert_adopts_next_occurrence(self):
        self.api.items[SOURCE] = [item('normal', i) for i in range(3)]
        plan = self.scan()
        self.api.fail_post = ('playlistItems', 'after', APIError(status=500, uncertain=True))
        with self.assertRaises(APIError):
            workflow.create_copy(self.api, plan)
        self.assertEqual(workflow.create_copy(self.api, plan)['state'], 'complete')
        self.assertEqual(len(self.api.posts('playlistItems')), 3)
        self.assertEqual(len(plan['journal']['completed']), 3)

    def test_uncertain_absent_insert_requires_explicit_retry(self):
        plan = self.scan()
        self.api.fail_post = ('playlistItems', 'before', OSError('lost'))
        with self.assertRaises(OSError):
            workflow.create_copy(self.api, plan)
        with self.assertRaises(workflow.RecoveryRequired):
            workflow.create_copy(self.api, plan)
        self.assertEqual(len(self.api.posts('playlistItems')), 1)
        self.assertEqual(workflow.create_copy(self.api, plan, retry_uncertain=True)['state'], 'complete')
        self.assertEqual(len(self.api.posts('playlistItems')), 2)

    def test_known_quota_write_failure_safe_resume(self):
        plan = self.scan()
        self.api.fail_post = ('playlistItems', 'before', QuotaError(status=403))
        with self.assertRaises(QuotaError):
            workflow.create_copy(self.api, plan)
        self.assertIsNone(plan['journal']['intent'])
        self.assertEqual(workflow.create_copy(self.api, plan)['state'], 'complete')

    def test_cancel_after_creation_records_destination(self):
        plan = self.scan()
        event = threading.Event()
        self.api.after_post = lambda _: event.set()
        result = workflow.create_copy(self.api, plan, cancel=event)
        self.assertEqual(result['state'], 'cancelled')
        stored = workflow.load_plan(plan['path'])
        self.assertTrue(stored['journal']['destination_id'])
        self.assertIsNone(stored['journal']['intent'])
        self.api.after_post = None
        self.assertEqual(workflow.create_copy(self.api, plan)['state'], 'complete')
        self.assertEqual(len(self.api.posts('playlists')), 1)

    def test_cancel_after_insert_records_returned_item(self):
        plan = self.scan()
        event = threading.Event()
        self.api.after_post = lambda resource: event.set() if resource == 'playlistItems' else None
        result = workflow.create_copy(self.api, plan, cancel=event)
        self.assertEqual(result['state'], 'cancelled')
        self.assertEqual(len(workflow.load_plan(plan['path'])['journal']['completed']), 1)
        self.api.after_post = None
        workflow.create_copy(self.api, plan)
        self.assertEqual(len(self.api.posts('playlistItems')), 1)

    def test_resume_uses_saved_approvals_after_source_changes(self):
        for failure in ('cancelled', 'uncertain'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                self.api = FakeAPI()
                self.api.items[SOURCE] = [item('normal', i) for i in range(3)]
                plan = workflow.scan_playlist(self.api, SOURCE, directory)
                workflow.set_decision(plan, 1, 'extended')
                event = threading.Event()
                if failure == 'cancelled':
                    self.api.after_post = lambda resource: event.set() if resource == 'playlistItems' else None
                    workflow.create_copy(self.api, plan, cancel=event)
                else:
                    self.api.fail_post = ('playlistItems', 'after', OSError('response lost'))
                    with self.assertRaises(OSError):
                        workflow.create_copy(self.api, plan)
                self.api.after_post = None
                self.api.items[SOURCE] = [item('changed', 0)]
                source_after_edit = copy.deepcopy(self.api.items[SOURCE])
                def forbid_source_read(resource, params):
                    if (resource == 'playlistItems' and params.get('playlistId') == SOURCE or
                            resource == 'playlists' and params.get('id') == SOURCE):
                        raise AssertionError('Resume fetched the modified source')
                self.api.fail_get = forbid_source_read
                loaded = workflow.load_plan(plan['path'])
                result = workflow.create_copy(self.api, loaded)
                self.assertEqual(result['state'], 'complete')
                copied = self.api.items[result['destination_id']]
                self.assertEqual([workflow._video_id(entry) for entry in copied], ['normal', 'extended', 'normal'])
                self.assertEqual(len(self.api.posts('playlistItems')), 3)
                self.assertEqual(len(self.api.posts('playlists')), 1)
                self.assertEqual(self.api.items[SOURCE], source_after_edit)

    def test_destination_owner_marker_private_and_source_guards(self):
        for change in ('owner', 'marker', 'private', 'source'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                self.api = FakeAPI()
                plan = workflow.scan_playlist(self.api, SOURCE, directory)
                self.api.fail_post = ('playlistItems', 'before', QuotaError(status=403))
                with self.assertRaises(QuotaError):
                    workflow.create_copy(self.api, plan)
                destination = self.api.playlists[plan['journal']['destination_id']]
                if change == 'owner':
                    destination['snippet']['channelId'] = 'intruder'
                elif change == 'marker':
                    destination['snippet']['description'] += ' altered'
                elif change == 'private':
                    destination['status']['privacyStatus'] = 'public'
                else:
                    plan['journal']['destination_id'] = SOURCE
                    # Simulate a corrupted journal on disk, bypassing the stale-save guard.
                    workflow._atomic(plan['path'], plan)
                with self.assertRaises(workflow.RecoveryRequired):
                    workflow.create_copy(self.api, plan)
                self.assertEqual(len(self.api.posts('playlistItems')), 1)

    def test_external_destination_edits_rejected(self):
        plan = self.scan()
        result = workflow.create_copy(self.api, plan)
        self.api.items[result['destination_id']][0]['id'] = 'external-replacement'
        with self.assertRaises(workflow.RecoveryRequired):
            workflow.create_copy(self.api, plan)
        self.assertEqual(len(self.api.posts('playlistItems')), 1)

    def test_sqlite_exclusive_lock_and_release(self):
        plan = self.scan()
        with workflow._copy_lock(self.root):
            with self.assertRaises(workflow.CopyInProgress):
                workflow.create_copy(self.api, plan)
        self.assertEqual(workflow.create_copy(self.api, plan)['state'], 'complete')


if __name__ == '__main__':
    unittest.main()
