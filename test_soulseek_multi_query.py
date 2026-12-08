"""Search-only Soulseek regressions using recorded filenames and synthetic peers."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import soulseek_dj_sync as sync


BADMAN = {'artist': 'Ragga Twins & A.R.D.', 'artists': ['Ragga Twins', 'A.R.D.'],
          'title': 'Badman (Skrillex Remix)', 'seconds': 249, 'uri': 'song:badman'}
BADMAN_QUERIES = ('badman skrillex remix', 'ragga twins badman skrillex remix', 'ragga twins badman')
PREFERRED = r'The Skrillex Remixes\30 - Badman (Skrillex remix).flac'


def share(path, peer, *, seconds=249, speed=2, free_slot=True):
    return {'User': {'Username': peer, 'HasFreeUploadSlot': free_slot, 'UploadSpeed': speed},
            'File': {'Filename': path, 'Length': seconds, 'SampleRate': 44100, 'Size': 34_937_078}}


class MultiQueryTests(unittest.TestCase):
    def setUp(self):
        mocks = patch.multiple(sync, find_sockseek=lambda: 'offline-sockseek', pace_search=lambda: None,
                               config_load=sync.default_config)
        mocks.start()
        self.addCleanup(mocks.stop)
        self.calls = []
        self.diagnostics = []

    def search(self, responses, item=BADMAN, cache=None):
        def runner(cmd, **kwargs):
            query = cmd[1]
            self.calls.append(query)
            self.assertEqual(cmd[-2:], ['--print', 'json-all'])
            self.assertEqual(kwargs['timeout'], sync.SOULSEEK_QUERY_TIMEOUT)
            value = responses.get(query, [])
            if isinstance(value, Exception):
                raise value
            return subprocess.CompletedProcess(cmd, 0 if value else 1, json.dumps(value), '')

        return sync.search_normal_candidates(item, runner=runner, diagnostics=self.diagnostics, search_cache=cache)

    def test_badman_aggregates_named_remix_and_artist_queries(self):
        first, full, broad = BADMAN_QUERIES
        repeated = PREFERRED.replace('\\', '/')
        responses = {
            first: [share(PREFERRED, 'preferred', speed=11.28), share(PREFERRED, 'slower')],
            full: [share(repeated, 'Preferred', speed=9), share('Ragga Twins - Badman (Skrillex Remix).flac', 'third', speed=4)],
            broad: [share('Ragga Twins - Badman (Skrillex Remix).mp3', 'direct'),
                    *[share(f'Ragga Twins - Badman ({suffix}).flac', f'wrong-{suffix}', speed=100)
                      for suffix in ('Original Mix', 'Frisk Remix', 'Teddy Killerz Remix',
                                     'Skrillex Remix) (Clean Version', 'Skrillex Remix) (Music Video Edit')]],
        }
        candidates = self.search(responses)
        self.assertEqual(tuple(self.calls), BADMAN_QUERIES)
        self.assertEqual([c.username for c in candidates], ['preferred', 'third', 'slower', 'direct'])
        self.assertEqual(candidates[0].filename, '30 - Badman (Skrillex remix).flac')
        self.assertEqual(candidates[0].queries, (first, full))
        self.assertEqual(candidates[0].size, 34_937_078)
        self.assertIn('release folder', candidates[0].artist_evidence)
        self.assertNotIn(sync.soulseek_share_key(candidates[0]),
                         {sync.soulseek_share_key(c) for c in sync.parse_results(json.dumps(responses[broad]), broad)})
        self.assertIn('9 unique shares, 5 rejected for version, 3 eligible FLAC shares',
                      '\n'.join(self.diagnostics))

    def test_artistless_mix_still_needs_exact_version_and_supporting_evidence(self):
        item = {key: value for key, value in BADMAN.items() if key != 'artists'}
        self.assertEqual(sync.soulseek_search_plan(item).core, BADMAN_QUERIES)
        for path, seconds, eligible in [
            ('Badman (Skrillex Remix).flac', 249, True),
            ('Ragga Twins - Badman Skrillex Remix.flac', 249, True),
            (PREFERRED, None, True),
            ('Badman (Skrillex Remix).flac', None, False),
            ('Badman (Frisk Remix).flac', 249, False),
            ('Unrelated Artist - Badman (Skrillex Remix).flac', 249, False),
            ('Music Videos/Badman (Skrillex Remix).flac', 249, False),
            ('Badman (Skrillex Remix) (Official Audio).flac', 249, True),
            ('Badman (Skrillex Remix) (Sped Up).flac', 249, False),
        ]:
            with self.subTest(path=path, seconds=seconds):
                candidate, = sync.parse_results(json.dumps([share(path, 'peer', seconds=seconds)]), 'offline')
                issue, _ = sync.assess(item, candidate, require_extended=False)
                self.assertEqual(not issue, eligible, issue)

    def test_collaborator_search_finds_numbered_folder_only_file(self):
        item = {'artist': "O'Neil & B2 feat. Guest", 'artists': ["O'Neil", 'B2'],
                'featured_artists': ['Guest'], 'title': 'Deep_In Love (Original Mix)', 'seconds': 249}
        responses = {
            'b2 deep_in love': [share('Music/B2 - Release/09 - Deep In Love.flac', 'second')],
            "o'neil deep_in love original mix": [
                share("O'Neil - Deep_In Love (Extended Mix).flac", 'extended'),
                share("O'Neil - Deep_In Love (Original Mix).aiff", 'aiff')],
        }
        candidates = self.search(responses, item)
        self.assertEqual(self.calls, ["o'neil deep_in love", "o'neil deep_in love original mix", 'b2 deep_in love'])
        self.assertEqual([candidate.username for candidate in candidates], ['extended', 'second', 'aiff'])
        self.assertEqual(candidates[1].artist_evidence, 'exact primary artist folder')

    def test_bounded_timeout_does_not_discard_other_queries_or_repeat_on_retry(self):
        first, full, broad = BADMAN_QUERIES
        cache = {}
        candidates = self.search({
            first: subprocess.TimeoutExpired(first, sync.SOULSEEK_QUERY_TIMEOUT),
            full: [share('Ragga Twins - Badman (Skrillex Remix).mp3', 'direct')],
            first + ' flac': [share(PREFERRED, 'lossless')],
        }, cache=cache)
        self.assertEqual(self.calls, [first, full, broad, first + ' flac'])
        self.assertEqual([c.username for c in candidates], ['lossless', 'direct'])
        reranked = self.search({}, cache=cache)
        self.assertEqual(reranked, candidates)
        self.assertEqual(len(self.calls), 4)
        self.assertTrue(any('timed out' in message for message in self.diagnostics))

    def test_exhaustion_has_bounded_title_only_probe(self):
        self.assertEqual(self.search({}), [])
        self.assertEqual(self.calls, [*BADMAN_QUERIES, BADMAN_QUERIES[0] + ' flac', 'badman'])

    def test_corrupt_first_flac_tries_next_aggregated_share(self):
        candidates = self.search({BADMAN_QUERIES[0]: [share(PREFERRED, 'broken', speed=9)],
                                  BADMAN_QUERIES[1]: [share(PREFERRED, 'backup', speed=4)]})
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            destination = folder / 'Badman.mp3'
            result = (destination, 'PASS_BASIC_SCREEN', None)
            with patch.multiple(sync, DATA=folder, DATABASE=folder / 'test.sqlite3'):
                sync.ensure_tables()
                with patch.object(sync, 'download_playlist_track',
                                  side_effect=[sync.AudioIntegrityFailure('Corrupted FLAC'), result]) as download:
                    outcome, selected, _ = sync.download_soulseek_candidates(
                        {'name': 'Test'}, BADMAN, destination, candidates, self.diagnostics,
                        extended_candidate=False, existing=None, progress=None, attempted=set())
            self.assertEqual(outcome, result)
            self.assertEqual(selected.username, 'backup')
            self.assertEqual([call.kwargs['candidate'].username for call in download.call_args_list],
                             ['broken', 'backup'])
            self.assertFalse(destination.exists())


if __name__ == '__main__':
    unittest.main()
