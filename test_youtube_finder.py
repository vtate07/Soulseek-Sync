"""Offline regressions for the read-only yt-dlp boundary and scan recovery."""
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import youtube_extended as workflow
from youtube_extended_gui import proposal
from youtube_finder import FinderRequestError, YtDlpReader

SOURCE = 'PLsource12345'
ORIGINAL = 'original_01'
CANDIDATE = 'candidate01'


def entry(vid=ORIGINAL, title='Artist - Song', seconds=180):
    return {'id': vid, 'title': title, 'duration': seconds, 'channel': 'Artist - Topic'}


def music(vid, title, seconds, **metadata):
    return {'id': vid, 'title': title, 'duration': seconds, 'channel': 'House Music Archive',
            **metadata}


def completed_process(result=None, *, stderr=''):
    process = Mock(returncode=1 if stderr else 0)
    process.communicate.return_value = (json.dumps(result), stderr)
    process.__enter__ = Mock(return_value=process)
    process.__exit__ = Mock(return_value=False)
    return process


class ReaderTests(unittest.TestCase):
    def test_subprocess_is_metadata_only_ignores_configuration_and_bounds_requests(self):
        process = Mock(returncode=0)
        process.communicate.return_value = (json.dumps({'entries': []}), '')
        process.__enter__ = Mock(return_value=process)
        process.__exit__ = Mock(return_value=False)
        reader = YtDlpReader(limit=7)
        with patch('youtube_finder.subprocess.Popen', return_value=process) as popen:
            reader.get('playlists', {'id': SOURCE})
        args = popen.call_args.args[0]
        for flag in ('--ignore-config', '--skip-download', '--flat-playlist', '--dump-single-json', '--no-cache-dir'):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index('--playlist-end') + 1], '7')
        self.assertNotIn('--cookies', args)
        self.assertNotIn('-x', args)
        self.assertNotIn('-o', args)
        self.assertFalse(hasattr(reader, 'post'))

    def test_first_n_pagination_duplicates_and_unavailable_positions(self):
        reader = YtDlpReader(limit=73)
        values = [entry() for _ in range(73)]
        values[2] = None
        reader._extract = Mock(return_value={'title': 'Public', 'entries': values})
        source = workflow._playlist(reader, SOURCE)
        items = workflow._items(reader, SOURCE, limit=73)
        self.assertEqual(source['snippet']['title'], 'Public')
        self.assertEqual(len(items), 73)
        self.assertEqual(len({v['id'] for v in items}), 73)
        self.assertIsNone(workflow._video_id(items[2]))
        reader._extract.assert_called_once_with('https://www.youtube.com/playlist?list=' + SOURCE, flat=True, end=73)

    def test_missing_duration_fetches_metadata_once(self):
        reader = YtDlpReader()
        reader._remember(entry(seconds=None))
        reader._extract = Mock(return_value=entry())
        values = reader.get('videos', {'id': ORIGINAL + ',' + ORIGINAL})['items']
        self.assertEqual(values[0]['contentDetails']['duration'], 'PT180S')
        reader.get('videos', {'id': ORIGINAL})
        reader._extract.assert_called_once()

    def test_last_n_keeps_source_positions_and_unavailable_slots(self):
        reader = YtDlpReader(limit=2)
        reader.playlist_tail = 2
        reader._extract = Mock(return_value={'entries': [entry(), entry(), None, entry(CANDIDATE)]})
        items = workflow._items(reader, SOURCE, limit=2, limit_from_end=True)
        self.assertEqual([item['snippet']['position'] for item in items], [2, 3])
        self.assertEqual([workflow._video_id(item) for item in items], [None, CANDIDATE])
        reader._extract.assert_called_once_with('https://www.youtube.com/playlist?list=' + SOURCE,
                                                flat=True, end=None)

    def test_track_artist_metadata_can_confirm_fan_uploads(self):
        reader = YtDlpReader()
        reader._remember({**entry(title='Song'), 'artists': ['Artist'],
                          'track': 'Song', 'channel': 'Fan uploads'})
        reader._remember({**entry(CANDIDATE, 'Song (Extended Mix)', 320),
                          'artist': 'Artist', 'channel': 'Dance archives'})
        original, proposed = map(workflow._metadata, reader.get('videos', {
            'id': ORIGINAL + ',' + CANDIDATE,
        })['items'])
        identity = workflow.video_identity(original)
        candidate = workflow._candidate(identity, original, proposed)
        self.assertEqual(candidate['rating'], 'Strong')
        self.assertEqual(candidate['artist_credit'], 'Artist')
        self.assertEqual(workflow._candidate(
            identity, original, {**proposed, 'artist': 'Other Artist'}
        )['rating'], 'Rejected')

    def test_guest_prefix_is_corrected_by_full_credits_and_cached(self):
        reader = YtDlpReader()
        reader._remember(entry(CANDIDATE, 'Guest - Song by Main (feat. Guest)', 320))
        # This title has a duration, so only the optional credits lookup fetches details.
        reader._extract = Mock(return_value={**entry(CANDIDATE, 'Guest - Song (feat. Guest) (Extended Mix)', 320),
                                            'track': 'Song', 'artists': ['Main', 'Guest']})
        with tempfile.TemporaryDirectory() as directory:
            cache = workflow._Cache(directory)
            params = {'id': CANDIDATE}
            direct = cache.get(reader, 'credits', params, None)['items'][0]
            cached = workflow._Cache(directory).get(YtDlpReader(), 'credits', params, None)['items'][0]
        self.assertEqual(direct, cached)
        identity = workflow.video_identity(cached)
        self.assertEqual(identity['artists'], ['Main'])
        self.assertEqual(identity['featured_artists'], ['Guest'])
        self.assertEqual(identity['title'], 'Song (Extended Mix)')
        reader._extract.assert_called_once()

    def test_guest_only_proposal_cannot_confirm_primary_artist(self):
        original = {'title': 'Main - Song (feat. Guest)', 'seconds': 180}
        video = {'video_id': CANDIDATE, 'title': 'Guest - Song (Extended Mix)',
                 'seconds': 320, 'available': True}
        candidate = workflow._candidate(workflow.video_identity(original), original, video)
        self.assertEqual(candidate['rating'], 'Rejected')
        self.assertEqual(candidate['artist_credit'], '')

    def test_private_entries_do_not_trigger_detail_requests(self):
        reader = YtDlpReader()
        reader._remember(entry(title='[Private video]', seconds=None))
        reader._extract = Mock()
        self.assertFalse(workflow._metadata(reader.get('videos', {'id': ORIGINAL})['items'][0])['available'])
        reader._extract.assert_not_called()

    def test_cancel_before_request_and_request_budget(self):
        event = threading.Event()
        event.set()
        with patch('youtube_finder.subprocess.Popen') as popen:
            with self.assertRaises(workflow._Cancelled):
                YtDlpReader(cancel=event)._extract('ytsearch10:test')
            with self.assertRaisesRegex(workflow.PlanError, 'Request limit'):
                YtDlpReader(request_limit=0)._extract('ytsearch10:test')
        popen.assert_not_called()

    def test_request_limit_keeps_scan_file_resumable(self):
        process = Mock(returncode=0)
        process.communicate.return_value = (json.dumps({'entries': [entry()]}), '')
        process.__enter__ = Mock(return_value=process)
        process.__exit__ = Mock(return_value=False)
        with tempfile.TemporaryDirectory() as directory, patch('youtube_finder.subprocess.Popen', return_value=process):
            events = []
            with self.assertRaisesRegex(workflow.PlanError, 'Request limit'):
                workflow.scan_playlist(YtDlpReader(limit=1, request_limit=1), SOURCE, directory,
                                       limit=1, progress=events.append)
            saved = workflow.load_plan(events[-1]['path'])
            self.assertEqual(saved['phase'], 'budget')
            self.assertEqual(saved['failure'], 'budget')
            self.assertTrue(saved['snapshot_complete'])
            self.assertEqual(saved['rows'][0]['state'], 'PENDING')
            reader = YtDlpReader(limit=1)
            reader._extract = Mock(return_value={'entries': []})
            result = workflow.scan_playlist(reader, SOURCE, directory, limit=1, plan_path=saved['path'])
            self.assertEqual(result['phase'], 'review')
            self.assertEqual(result['rows'][0]['state'], 'NO_MATCH')

    def test_http_authentication_and_extractor_failures_are_distinct_and_not_retried(self):
        cases = [
            ('HTTP Error 429: Too Many Requests', 'http_429'),
            ('HTTP Error 403: Forbidden', 'http_403'),
            ('Sign in to confirm you’re not a bot', 'authentication'),
            ('HTTP Error 404: Not Found', 'unavailable'),
            ('Unable to extract initial player response', 'extractor'),
        ]
        for stderr, category in cases:
            with self.subTest(category=category):
                reader = YtDlpReader(request_limit=5)
                process = completed_process(stderr=stderr + ' secret upstream text')
                with patch('youtube_finder.subprocess.Popen', return_value=process) as popen:
                    with self.assertRaises(FinderRequestError) as raised:
                        reader._extract('ytsearch10:test')
                self.assertEqual(raised.exception.category, category)
                self.assertNotIn('secret upstream text', str(raised.exception))
                self.assertEqual(reader.remaining, 4)
                popen.assert_called_once()

    def test_one_transient_retry_spends_one_more_launch_and_stops_at_the_budget(self):
        for category, stderr in [('timeout', 'The read operation timed out'),
                                 ('server', 'HTTP Error 503: Service Unavailable'),
                                 ('network', 'Connection reset by peer')]:
            with self.subTest(category=category):
                reader = YtDlpReader(request_limit=2)
                failure = completed_process(stderr=stderr)
                with patch.object(reader, '_wait_until') as wait, patch(
                        'youtube_finder.subprocess.Popen',
                        side_effect=[failure, completed_process({'entries': []})]) as popen:
                    self.assertEqual(reader._extract('ytsearch10:test'), {'entries': []})
                    with self.assertRaises(FinderRequestError) as raised:
                        reader._extract('ytsearch10:test')
                self.assertEqual(raised.exception.category, 'budget')
                self.assertEqual(reader.remaining, 0)
                self.assertEqual(popen.call_count, 2)
                self.assertEqual(wait.call_count, 3)  # Two launch pacing checks and one backoff.

                reader = YtDlpReader(request_limit=1)
                with patch('youtube_finder.subprocess.Popen', return_value=failure) as popen:
                    with self.assertRaises(FinderRequestError) as raised:
                        reader._extract('ytsearch10:test')
                self.assertEqual(raised.exception.category, category)
                popen.assert_called_once()

    def test_permanent_video_failures_are_cached_across_readers(self):
        for category in ('authentication', 'unavailable'):
            with self.subTest(category=category), tempfile.TemporaryDirectory() as directory:
                reader = YtDlpReader()
                reader.use_cache(workflow._Cache(directory))
                reader._extract = Mock(side_effect=FinderRequestError(category))
                params = {'id': CANDIDATE}
                first = workflow._metadata(reader.get('videos', params)['items'][0])
                self.assertFalse(first['available'])
                self.assertEqual(first['metadata_failure'], category)
                reader._extract.assert_called_once()

                resumed = YtDlpReader()
                resumed.use_cache(workflow._Cache(directory))
                resumed._extract = Mock(side_effect=AssertionError('Repeated permanent failure'))
                for resource in ('videos', 'credits'):
                    self.assertEqual(workflow._metadata(resumed.get(resource, params)['items'][0]), first)
                resumed._extract.assert_not_called()

    def test_cancel_running_request_reaps_process(self):
        event = threading.Event()
        process = Mock()
        process.__enter__ = Mock(return_value=process)
        process.__exit__ = Mock(return_value=False)
        def communicate(**kwargs):
            event.set()
            import subprocess
            raise subprocess.TimeoutExpired('yt-dlp', .2)
        process.communicate.side_effect = communicate
        with patch('youtube_finder.subprocess.Popen', return_value=process), patch('youtube_finder.runtime.stop_process_tree') as stop:
            with self.assertRaises(workflow._Cancelled):
                YtDlpReader(cancel=event)._extract('ytsearch10:test')
        stop.assert_called_once_with(process)


class FinderScanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        # Metadata runner is always fake; no subprocess or network.
        self.blocker = patch('youtube_finder.subprocess.Popen', side_effect=AssertionError('Unexpected process'))
        self.blocker.start()
        self.addCleanup(self.blocker.stop)
        self.searches = []

    def reader(self, fail=None):
        reader = YtDlpReader(limit=2)
        def extract(target, **kwargs):
            if target.startswith('https://www.youtube.com/playlist'):
                return {'title': 'Public playlist', 'entries': [entry(), entry()]}
            if target.endswith(ORIGINAL):
                return {**entry(), 'track': 'Song', 'artist': 'Artist'}
            if target.endswith(CANDIDATE):
                return {**entry(CANDIDATE, 'Artist - Song', 320),
                        'track': 'Song', 'artist': 'Artist'}
            self.searches.append(target)
            if fail and fail(target):
                raise OSError('Interrupted')
            # Original and club queries must be reachable when extended has no match.
            return {'entries': [entry(CANDIDATE, 'Artist - Song', 320)]} if 'Original Mix' in target else {'entries': []}
        reader._extract = Mock(side_effect=extract)
        return reader

    def scan(self, reader=None, **kwargs):
        return workflow.scan_playlist(reader or self.reader(), SOURCE, self.root, limit=2, **kwargs)

    def scan_uploads(self, original, results, details=None, directory=None):
        reader = YtDlpReader(limit=1)
        videos = {value['id']: value for values in results.values() for value in values}
        videos[ORIGINAL] = original
        videos.update(details or {})

        def extract(target, **kwargs):
            if '/playlist?' in target:
                return {'entries': [original]}
            if target.startswith('ytsearch'):
                for suffix, values in results.items():
                    if target.endswith(suffix):
                        return {'entries': values}
                return {'entries': []}
            return videos[target.split('v=')[-1]]

        reader._extract = Mock(side_effect=extract)
        result = workflow.scan_playlist(reader, SOURCE, directory or self.root, limit=1)
        return result['rows'][0], reader._extract

    def test_music_video_uploads_do_not_stop_extended_discovery(self):
        original = entry(title='Artist - Video Games')
        video = music('video000001', 'Artist - Video Games (Extended Mix) [Official Music Video]', 330)
        visualizer = music('video000002', 'Artist - Video Games (Extended Mix) (Official Visualizer 4K)', 330)
        audio = music('video000003', 'Artist - Video Games (Extended Mix) (Official Audio)', 330,
                      view_count=2)
        art = music('video000004', 'Video Games (Extended Mix) (Art Track)', 330,
                    channel='Artist - Topic', view_count=1)
        lyric = music('video000005', 'Artist - Video Games (Extended Mix) (Official Lyric Video)', 330)
        row, _ = self.scan_uploads(original, {'12 Inch Full Length': [video],
                                              'Original Mix': [visualizer, audio, art, lyric]})
        candidates = {candidate['video_id']: candidate for candidate in row['candidates']}
        self.assertFalse(candidates[video['id']]['eligible'])
        self.assertIn('music video', candidates[video['id']]['reason'])
        for upload in (visualizer, audio, art, lyric):
            self.assertTrue(candidates[upload['id']]['eligible'], candidates[upload['id']])
        self.assertEqual(proposal(row)['video_id'], audio['id'])

    def test_credit_variations_are_eligible_through_discovery(self):
        cases = [
            ('A', 'Silva Bumpa & Riordan - Lifting', {},
             'Riordan, Silva Bumpa - Lifting', {}, 'Review'),
            ('B', 'Luke Dean & Omar+ - Make Believe (Radio Edit)', {},
             'Omar+ and Luke Dean — Make Believe (Official Audio)', {'channel': 'Eastenderz'}, 'Review'),
            ('C', 'Joe Rolet & Max Dean - No Hesitating (Max Dean Remix)', {},
             'Joe Rolet - No Hesitating (Max Dean Remix)', {}, 'Review'),
            ('D', 'Prospa & Cloonee & Other Artist & Third Artist - Free Your Mind', {},
             'Prospa × Cloonee - Free Your Mind (Extended Mix)', {}, 'Strong'),
            ('E', 'Asha & Kaito - Runaway (Niko Remix)',
             {'artists': ['Asha', 'Kaito', 'Niko'], 'remixer': 'Niko', 'track': 'Runaway (Niko Remix)'},
             'Kaito x Asha - Runaway (Niko Extended Remix)',
             {'artists': ['Asha', 'Kaito'], 'track': 'Runaway'}, 'Strong'),
            ('featured', 'Asha feat. Dani - Runaway (Niko Remix)',
             {'artists': ['Asha', 'Dani'], 'featured_artists': 'Dani'},
             'Asha - Runaway (Extended Mix)',
             {'artist': 'Asha feat. Dani', 'remix_artists': ['Niko']}, 'Strong'),
            ('remixer only in feature credit', 'Asha - Runaway (Niko Remix)', {},
             'Asha—Runaway (Remix) (Extended Mix)', {'featured_artists': ['Niko']}, 'Review'),
            ('corroborated label upload', 'Luke Dean & Omar+ - Make Believe (Radio Edit)', {},
             'Luke Dean x Omar+ - Make Believe (Official Audio)',
             {'artists': ['Omar+', 'Luke Dean'], 'track': 'Make Believe', 'channel': 'Eastenderz'}, 'Strong'),
            ('dash remix', 'Asha - Runaway - Niko Remix', {},
             'Asha - Runaway Niko Remix (Extended Mix)', {}, 'Strong'),
            ('punctuation and decorations', "Maya Jane Coles - Don't Put Me In Your Box", {},
             'Maya Jane Coles — Dont Put Me In Your Box - Extended Mix [Official Audio]', {}, 'Strong'),
        ]
        for name, source_title, source_info, title, info, rating in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                original = music(ORIGINAL, source_title, 180, **source_info)
                video = music(CANDIDATE, title, 320, **info)
                row, _ = self.scan_uploads(original, {'Full Length': [video]}, directory=directory)
                self.assertEqual(row['state'], 'MATCHES', row['candidates'])
                candidate = proposal(row)
                self.assertEqual(candidate['rating'], rating, candidate)
                self.assertTrue(candidate['eligible'])

    def test_bounded_detail_lookup_can_confirm_missing_remix_credit(self):
        original = music(ORIGINAL, 'Asha - Runaway (Niko Remix)', 180, artist='Asha')
        flat = music(CANDIDATE, 'Asha - Runaway (Extended Mix)', 320, artist='Asha')
        row, extract = self.scan_uploads(original, {'Full Length': [flat], 'Original Mix': [flat]},
                                         details={CANDIDATE: {**flat, 'version': 'Niko Remix'}})
        self.assertEqual(proposal(row)['rating'], 'Strong')
        self.assertEqual([call.args[0] for call in extract.call_args_list if '/watch?' in call.args[0]],
                         ['https://www.youtube.com/watch?v=' + CANDIDATE])

    def test_different_songs_and_versions_cannot_gain_confidence_from_views(self):
        original = music(ORIGINAL, 'Luke Dean & Omar+ - Make Believe (Radio Edit)', 180)
        uploads = [
            ('Luke Dean & Omar+ - Losing Control (Extended Mix)', 'Core song title differs'),
            ('Luke Dean & Omar+ - Make Believe Tonight (Extended Mix)', 'Core song title differs'),
            ('Luke Dean & Omar+ - Make Believe (Niko Remix)', 'Requested version differs'),
            ('Luke Dean & Omar+ - Make Believe (Radio Edit)', 'short edit'),
            ('Luke Dean & Omar+ - Make Believe (Live Set)', 'compilation'),
            ('Luke Dean & Omar+ - Make Believe (DJ Mix)', 'compilation'),
            ('Omar - Make Believe (Extended Mix)', 'Conflicting primary artist credit'),
        ]
        videos = [music(f'bad{i:08d}', title, 330, view_count=10_000_000)
                  for i, (title, _) in enumerate(uploads)]
        row, _ = self.scan_uploads(original, {'Full Length': videos})
        self.assertEqual(row['state'], 'NO_MATCH')
        self.assertEqual(len(row['candidates']), len(uploads))
        for candidate, (_, reason) in zip(row['candidates'], uploads):
            with self.subTest(title=candidate['title']):
                self.assertEqual(candidate['rating'], 'Rejected', candidate)
                self.assertIn(reason, candidate['reason'])
        self.assertNotIn(proposal(row).get('video_id'), [video['id'] for video in videos[:2]])

    def test_same_title_different_remixer_is_rejected(self):
        original = music(ORIGINAL, 'Joe Rolet - No Hesitating (Max Dean Remix)', 180)
        video = music(CANDIDATE, 'Joe Rolet - No Hesitating (Extended Mix)', 340, remixer='Riordan')
        row, _ = self.scan_uploads(original, {'Full Length': [video]})
        self.assertEqual(proposal(row)['rating'], 'Rejected')
        self.assertIn('remixer differs', proposal(row)['reason'])

    def test_strong_replaces_review_and_views_rank_matches_at_the_same_confidence(self):
        original = music(ORIGINAL, 'Luke Dean & Omar+ - Make Believe', 180)
        explicit = music(CANDIDATE, 'Luke Dean & Omar+ - Make Believe (Extended Mix)', 300, view_count=300)
        popular = music('popular0001', 'Omar+ x Luke Dean - Make Believe (Extended Mix)', None, view_count='5000')
        review = music('review00001', 'Omar+ x Luke Dean - Make Believe', 320, view_count=1_000_000)
        unknown = music('unknown0001', 'Make Believe (Extended Mix)', 350, view_count=2_000_000)
        missing = music('missing0001', 'Luke Dean & Omar+ - Make Believe (12 Inch)', 360)
        wrong = music('wrong000001', 'Luke Dean & Omar+ - Make Believe Again (Extended Mix)', 330,
                      view_count=1_000_000)
        results = {'Full Length': [review, unknown, wrong], 'Original Mix': [review, explicit, popular, missing]}
        row, extract = self.scan_uploads(original, results, details={
            'popular0001': music('popular0001', popular['title'], 320),
        })
        self.assertEqual([c['video_id'] for c in row['candidates']],
                         ['popular0001', CANDIDATE, 'missing0001', 'unknown0001', 'review00001', 'wrong000001'])
        self.assertEqual([c['rating'] for c in row['candidates']],
                         ['Strong', 'Strong', 'Strong', 'Review', 'Review', 'Rejected'])
        self.assertEqual(proposal(row)['view_count'], 5000)
        self.assertIsNone(row['candidates'][2]['view_count'])
        self.assertIsNone(row['decision'])
        lookups = [call.args[0] for call in extract.call_args_list if '/watch?' in call.args[0]]
        self.assertEqual(len(lookups), len(set(lookups)))
        cached, extract = self.scan_uploads(original, results)
        self.assertEqual(cached['candidates'], row['candidates'])
        self.assertFalse(any(call.args[0].startswith('ytsearch') or '/watch?' in call.args[0]
                             for call in extract.call_args_list))

    def test_budget_checkpoint_resumes_with_flat_search_metadata_and_partial_candidates(self):
        second = 'original_02'
        best = 'best0000001'
        originals = [entry(title='Artist - First Song'), entry(second, 'Artist - Second Song')]
        results = {
            'First Song': [entry('first000001', 'Artist - First Song (Extended Mix)', 320)],
            'Second Song': [
                entry(CANDIDATE, 'Artist - Second Song (Extended Mix)', 320),
                entry('invalid0001', 'Artist - Unrelated (Extended Mix)', None),
                {**entry(best, 'Artist - Second Song (Extended Mix)', None), 'view_count': 5000},
            ],
        }
        requests = []

        def popen(args, **kwargs):
            target = args[-1]
            requests.append(target)
            if '/playlist?' in target:
                return completed_process({'entries': originals})
            if target.startswith('ytsearch'):
                song = next(title for title in results if title in target)
                return completed_process({'entries': results[song]})
            self.assertTrue(target.endswith(best), target)
            return completed_process(entry(best, 'Artist - Second Song (Extended Mix)', 335))

        events = []
        with patch('youtube_finder.subprocess.Popen', side_effect=popen), patch.object(YtDlpReader, '_wait_until'):
            reader = YtDlpReader(limit=2, request_limit=3)
            with self.assertRaises(FinderRequestError) as raised:
                self.scan(reader, progress=events.append)
            self.assertEqual(raised.exception.category, 'budget')
            self.assertEqual(reader.remaining, 0)
            self.assertEqual(len(requests), 3)
            self.assertEqual(sum(request.startswith('ytsearch') for request in requests), 2)
            saved = workflow.load_plan(events[-1]['path'])
            self.assertEqual([row['state'] for row in saved['rows']], ['MATCHES', 'PENDING'])
            self.assertEqual(proposal(saved['rows'][1])['video_id'], CANDIDATE)
            resumed = self.scan(YtDlpReader(limit=2, request_limit=1), plan_path=saved['path'])

        self.assertEqual(requests[3:], ['https://www.youtube.com/watch?v=' + best])
        self.assertEqual(resumed['phase'], 'review')
        self.assertEqual(resumed['rows'][0], saved['rows'][0])
        self.assertEqual(proposal(resumed['rows'][1])['video_id'], best)
        self.assertEqual(proposal(resumed['rows'][1])['view_count'], 5000)

    def test_unrelated_or_conflicting_missing_durations_never_trigger_watch_requests(self):
        original = music(ORIGINAL, 'Artist - Song', 180)
        invalid = [music(CANDIDATE, 'Artist - Different Song', None),
                   music('invalid0001', 'Wrong Artist - Song (Extended Mix)', None),
                   music('invalid0002', 'Artist - Song (Live Set)', None)]
        row, extract = self.scan_uploads(original, {'Full Length': invalid})
        self.assertEqual(row['state'], 'NO_MATCH')
        self.assertTrue(all(candidate['rating'] == 'Rejected' for candidate in row['candidates']))
        self.assertEqual(extract.call_count, 4)  # One playlist, three searches, no video details.

    def test_optional_extractor_failure_keeps_the_candidate_for_review(self):
        reader = YtDlpReader(limit=2)
        original = entry()
        flat = music(CANDIDATE, 'Song (Extended Mix)', 330)

        def extract(target, **kwargs):
            if '/playlist?' in target:
                return {'entries': [original, original]}
            if target.startswith('ytsearch'):
                return {'entries': [flat]}
            raise FinderRequestError('extractor')

        reader._extract = Mock(side_effect=extract)
        result = self.scan(reader)
        self.assertEqual(result['phase'], 'review')
        self.assertEqual(result['notice'], 'optional_extractor')
        self.assertEqual([proposal(row)['rating'] for row in result['rows']], ['Review', 'Review'])
        self.assertEqual(sum('/watch?' in call.args[0] for call in reader._extract.call_args_list), 1)

    def test_http_429_during_optional_details_preserves_review_and_resumes_only_the_lookup(self):
        original = entry()
        flat = music(CANDIDATE, 'Song (Extended Mix)', 330)
        first = YtDlpReader(limit=2)

        def throttled(target, **kwargs):
            if '/playlist?' in target:
                return {'entries': [original]}
            if target.startswith('ytsearch'):
                return {'entries': [flat]}
            raise FinderRequestError('http_429')

        first._extract = Mock(side_effect=throttled)
        events = []
        with self.assertRaises(FinderRequestError) as raised:
            self.scan(first, progress=events.append)
        self.assertEqual(raised.exception.category, 'http_429')
        saved = workflow.load_plan(events[-1]['path'])
        self.assertEqual(saved['failure'], 'http_429')
        self.assertEqual(proposal(saved['rows'][0])['rating'], 'Review')
        self.assertTrue(saved['rows'][0]['candidates'][0]['pending_enrichment'])

        resumed = YtDlpReader(limit=2)
        resumed._extract = Mock(return_value={**flat, 'artists': ['Artist'], 'track': 'Song'})
        result = self.scan(resumed, plan_path=saved['path'])
        self.assertEqual(proposal(result['rows'][0])['rating'], 'Strong')
        self.assertEqual(len(result['rows'][0]['candidates']), 1)
        self.assertNotIn('failure', result)
        self.assertEqual([call.args[0] for call in resumed._extract.call_args_list],
                         ['https://www.youtube.com/watch?v=' + CANDIDATE])

    def test_clear_tracks_with_equivalent_search_text_share_one_extraction(self):
        reader = YtDlpReader(limit=2)
        second = entry('original_02', 'ARTIST - SONG')
        reader._extract = Mock(side_effect=[
            {'entries': [entry(), second]},
            {'entries': [entry(CANDIDATE, 'Artist - Song (Extended Mix)', 360)]},
        ])
        rows = self.scan(reader)['rows']
        self.assertEqual([proposal(row)['rating'] for row in rows], ['Strong', 'Strong'])
        self.assertEqual(reader._extract.call_count, 2)  # One playlist and one shared search.

    def test_structured_artist_names_do_not_fragment_into_collaborators(self):
        original = music(ORIGINAL, 'Earth, Wind & Fire - September', 180,
                         artists=['Earth, Wind & Fire'], track='September')
        legitimate = music(CANDIDATE, 'Earth, Wind & Fire - September (Extended Mix)', 300)
        unrelated = music('different01', 'Wind - September (Extended Mix)', 300, view_count=1_000_000)
        row, _ = self.scan_uploads(original, {'Full Length': [unrelated, legitimate]})
        self.assertEqual([c['rating'] for c in row['candidates']], ['Strong', 'Rejected'])
        self.assertEqual(proposal(row)['video_id'], CANDIDATE)

    def test_longer_original_and_club_queries_cache_duplicates_and_new_scans(self):
        result = self.scan()
        self.assertEqual(result['phase'], 'review')
        self.assertEqual(len(self.searches), 3)
        self.assertTrue(any('Club Mix' in q for q in self.searches))
        candidate = result['rows'][0]['candidates'][0]
        self.assertTrue(candidate['eligible'])
        self.assertEqual(candidate['score'], 65)
        self.assertEqual(candidate['seconds'], 320)
        self.assertIsNone(result['rows'][0]['decision'])
        self.scan()
        self.assertEqual(len(self.searches), 3)

    def test_charlie_shell_original_mix_with_label_is_a_strong_replacement(self):
        original = {**entry(ORIGINAL, 'Charlie Shell - HITZ 4 THE HOOD', 141),
                    'channel': 'Charlie Shell - Topic'}
        candidate = {**entry('tbd0RSjPCts', 'Charlie Shell - HITZ 4 THE HOOD (Original Mix) (No Instruction)', 212),
                     'channel': 'Addicted To Music'}
        row, extract = self.scan_uploads(original, {'Original Mix': [candidate]})
        self.assertEqual(proposal(row)['video_id'], candidate['id'])
        self.assertEqual(proposal(row)['rating'], 'Strong')
        searches = [call.args[0] for call in extract.call_args_list if call.args[0].startswith('ytsearch')]
        self.assertEqual(len(searches), 2)
        self.assertTrue(searches[-1].endswith('Charlie Shell - HITZ 4 THE HOOD Original Mix'))

    def test_release_tags_do_not_hide_meaningful_version_differences(self):
        original = music(ORIGINAL, 'Artist - Song', 180)
        uploads = [
            music(CANDIDATE, 'Artist - Song [Original Mix] [North Records] [Premiere]', 210),
            music('short000001', 'Artist - Song (Original Mix) [Label: North]', 189),
            music('remix000001', 'Artist - Song (Original Mix) [Guest Remix] [North Records]', 310),
            music('part0000001', 'Artist - Song (Original Mix) (Part Two) [North Records]', 310),
        ]
        row, _ = self.scan_uploads(original, {'Original Mix': uploads})
        ratings = {candidate['video_id']: candidate['rating'] for candidate in row['candidates']}
        self.assertEqual(ratings, {upload['id']: rating for upload, rating in
                                  zip(uploads, ['Strong', 'Rejected', 'Rejected', 'Rejected'])})

    def test_scan_enriches_guest_only_candidate_before_rejecting_it(self):
        reader = YtDlpReader(limit=2)
        original = {**entry(title='Main - Song (feat. Guest)'), 'artist': 'Main', 'channel': 'Fan uploads'}
        candidate = {**entry(CANDIDATE, 'Guest - Song (Extended Mix)', 320), 'channel': 'Fan uploads'}

        def extract(target, **kwargs):
            if '/playlist?' in target:
                return {'entries': [original]}
            if target.startswith('ytsearch'):
                return {'entries': [candidate]}
            self.assertTrue(target.endswith(CANDIDATE))
            return {**candidate, 'artists': ['Main', 'Guest'], 'track': 'Song (feat. Guest)'}

        reader._extract = Mock(side_effect=extract)
        result = self.scan(reader)
        proposed = result['rows'][0]['candidates'][0]
        self.assertEqual(proposed['artist_credit'], 'Main')
        self.assertEqual(proposed['identity']['featured_artists'], ['Guest'])
        self.assertEqual(proposed['rating'], 'Strong')
        self.assertEqual([call.args[0] for call in reader._extract.call_args_list
                          if '/watch?' in call.args[0]],
                         ['https://www.youtube.com/watch?v=' + CANDIDATE])

    def test_interruption_preserves_completed_query_cache_and_resume(self):
        events = []
        with self.assertRaises(OSError):
            self.scan(self.reader(fail=lambda q: 'Original Mix' in q), progress=events.append)
        path = events[-1]['path']
        saved = workflow.load_plan(path)
        self.assertEqual(saved['phase'], 'error')
        self.assertEqual(saved['rows'][0]['state'], 'PENDING')
        self.assertEqual(self.scan(plan_path=path)['phase'], 'review')
        self.assertEqual(sum('Extended Mix' in q for q in self.searches), 1)

    def test_completed_scan_resume_uses_no_online_reads(self):
        plan = self.scan()
        reader = self.reader()
        result = self.scan(reader, plan_path=plan['path'])
        self.assertEqual(result['rows'], plan['rows'])
        reader._extract.assert_not_called()

    def test_original_metadata_batches_survive_interruption(self):
        reader = YtDlpReader(limit=60)
        originals = [entry(f'v{i:010d}', seconds=None) for i in range(60)]
        def extract(target, **kwargs):
            if '/playlist?' in target:
                return {'entries': originals}
            vid = target.split('v=')[-1]
            if vid == 'v0000000051':
                raise OSError('Interrupted metadata')
            return entry(vid, title='Artist - Song (Extended Mix)')
        reader._extract = Mock(side_effect=extract)
        events = []
        with self.assertRaises(OSError):
            workflow.scan_playlist(reader, SOURCE, self.root, limit=60, progress=events.append)
        path = events[-1]['path']
        saved = workflow.load_plan(path)
        self.assertTrue(all(r.get('available') for r in saved['rows'][:51]))
        self.assertNotIn('available', saved['rows'][51])
        resumed_reader = YtDlpReader(limit=60)
        resumed_reader._extract = Mock(side_effect=lambda url, **kw: entry(url.split('v=')[-1], title='Artist - Song (Extended Mix)'))
        result = workflow.scan_playlist(resumed_reader, SOURCE, self.root, limit=60, plan_path=path)
        self.assertEqual(result['phase'], 'review')
        self.assertEqual(resumed_reader._extract.call_count, 9)

    def test_legacy_plan_and_decisions_are_preserved(self):
        result = self.scan()
        workflow.set_decision(result, 0, CANDIDATE)
        # Schema-1 plans from the former workflow retain local review decisions.
        workflow.save_plan(result)
        result = self.scan(plan_path=result['path'])
        self.assertEqual(result['rows'][0]['decision'], CANDIDATE)
        self.assertEqual(result['journal'], {})


if __name__ == '__main__':
    unittest.main()
