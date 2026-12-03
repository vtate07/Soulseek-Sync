"""Offline regressions for requested versions and Sockseek's v3.0.6 event stream."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import soulseek_dj_sync as sync


RIORDAN = {'artist': 'Riordan', 'title': 'WGTF? (Extended Mix)', 'seconds': 319}
CHARLIE = {'artist': 'Charlie Shell', 'title': 'HITZ 4 THE HOOD (Original Mix) (No Instruction)', 'seconds': 213}


def row(name, length=None, *, user='peer', slot=True, queue=None, speed=1, bitrate=320):
    return {'User': {'Username': user, 'HasFreeUploadSlot': slot, 'QueueLength': queue,
                     'UploadSpeed': speed},
            'File': {'Filename': name, 'Length': length, 'Bitrate': bitrate, 'SampleRate': 44100}}


class MatchingTests(unittest.TestCase):
    def assess(self, song, name, duration, **kwargs):
        cand, = sync.parse_results(json.dumps([row(name, duration)]), 'fixture')
        return sync.assess(song, cand, require_extended=False, **kwargs)

    def test_active_flac_search_compares_available_mp3_and_lossless(self):
        calls = []

        def search(cmd, **kwargs):
            query = cmd[1]
            calls.append(query)
            shares = {
                'riordan wgtf': [row('Riordan - WGTF.mp3', 319, user='mp3')],
                'riordan wgtf flac': [row('Riordan - WGTF.flac', 319, user='slow',
                                         slot=False, queue=80, speed=0.01)],
                'wgtf': [row(r'Music\Riordan\Album\08 of 12 - WGTF.flac', 319, user='lossless')],
            }
            return subprocess.CompletedProcess(cmd, 0, json.dumps(shares.get(query, [])), '')

        with patch.object(sync, 'find_sockseek', return_value='mock-sockseek'), \
                patch.object(sync, 'pace_search'):
            candidates = sync.search_normal_candidates(RIORDAN, runner=search)
        self.assertEqual(calls, ['riordan wgtf', 'riordan wgtf extended mix', 'riordan wgtf flac', 'wgtf'])
        self.assertEqual([candidate.username for candidate in candidates], ['lossless', 'mp3', 'slow'])

    def test_compilation_folders_are_weak_and_numbered_underscores_are_normalized(self):
        self.assertFalse(self.assess(RIORDAN, '08 of 12 - Riordan_-_WGTF.flac', 319)[0])
        generic_artist = {**RIORDAN, 'artist': 'Compilation'}
        self.assertTrue(self.assess(generic_artist, 'Music/Compilation/WGTF.flac', 319)[0])

    def test_riordan_requested_version(self):
        self.assertEqual(sync.soulseek_query(RIORDAN), 'riordan wgtf')
        for name in ('Riordan - WGTF? (Original Mix) [Hot Creations].aiff', 'riordan - wgtf.mp3',
                     'Riordan - WGTF (Original Mix) 133.mp3', 'WGTF (Full Length) — Riordan.flac',
                     r'Music\Riordan\Release\WGTF (Extended Edit).flac',
                     'Riordan - WGTF (Club Mix) [133 BPM].wav'):
            with self.subTest(name=name):
                self.assertEqual(self.assess(RIORDAN, name, 318)[0], '')
        self.assertIn('shorter', self.assess(RIORDAN, 'Riordan - WGTF.flac', 206)[0])
        self.assertIn('without sufficient version evidence', self.assess(RIORDAN, 'Riordan - WGTF.mp3', 381)[0])
        issue, score = self.assess(RIORDAN, 'Riordan - WGTF (Extended Mix).flac', 381)
        self.assertFalse(issue)
        self.assertLess(score, self.assess(RIORDAN, 'Riordan - WGTF.flac', 318)[1])
        self.assertTrue(self.assess(RIORDAN, 'Riordan - WGTF.mp3', 315)[0])
        self.assertFalse(self.assess(RIORDAN, 'Riordan - WGTF.mp3', 315, tolerance=4)[0])

    def test_charlie_requested_version(self):
        self.assertEqual(sync.soulseek_query(CHARLIE), 'charlie shell hitz 4 the hood')
        for name in ('Charlie Shell - HITZ 4 THE HOOD (Original Mix).flac',
                     'Charlie Shell - HITZ 4 THE HOOD.mp3',
                     '31. Charlie Shell - HITZ 4 THE HOOD (Original Mix).mp3'):
            with self.subTest(name=name):
                self.assertFalse(self.assess(CHARLIE, name, 212)[0])
        self.assertTrue(self.assess(CHARLIE, 'Charlie Shell - HITZ 4 THE HOOD.mp3', 141)[0])
        self.assertTrue(self.assess(CHARLIE, 'Charlie Shell - HITZ 4.mp3', 212)[0])

    def test_named_versions_with_reordered_artists_and_same_duration(self):
        song = {**RIORDAN, 'artists': ['Riordan', 'Guest'], 'title': 'WGTF? (Named Remix)'}
        self.assertFalse(self.assess(song, 'WGTF Named Remix - Guest + Riordan.mp3', 319)[0])
        self.assertFalse(self.assess(song, 'Riordan - WGTF (Named Remix).mp3', 319)[0])
        for suffix in ('(Other Remix)', '(Named Bootleg)', '(Named Edit)', '(Live)', ''):
            with self.subTest(suffix=suffix):
                self.assertTrue(self.assess(song, f'Riordan - WGTF {suffix}.mp3', 319)[0])

    def test_results_collect_past_first_hundred_and_prioritize_peers(self):
        results = [row('Riordan - Unrelated.mp3', 318, user=f'other{i}') for i in range(120)]
        filename = 'Riordan - WGTF.mp3'
        results.extend([row(filename, 318, user='queued', slot=False, queue=60, speed=500),
                        row(filename, 318, user='slower', queue=1, speed=0.1),
                        row(filename, 318, user='fast', queue=1, speed=20),
                        row(filename, 318, user='larger queue', queue=8, speed=50),
                        row(filename, 318, user='low bitrate', bitrate=128),
                        row(filename, user='no duration')])
        result = subprocess.CompletedProcess([], 0, json.dumps(results), '')
        diagnostics = []
        with patch.object(sync, 'find_sockseek', return_value='mock-sockseek'), patch.object(
                sync, 'pace_search'), patch.object(sync, 'config_load', return_value=sync.default_config()):
            candidates = sync.search_normal_candidates(RIORDAN, runner=lambda *_a, **_k: result,
                                                       diagnostics=diagnostics)
        self.assertEqual([c.username for c in candidates], ['fast', 'slower', 'larger queue', 'queued', 'no duration', 'low bitrate'])
        self.assertIsNone(candidates[-2].seconds)
        self.assertLess(candidates[-1].bitrate, 315)
        self.assertTrue(any('126 results received' in line for line in diagnostics))
        self.assertTrue(any('bitrate kbps=128' in line for line in diagnostics))

    def test_title_only_fallback_finds_artist_in_share_folder(self):
        diagnostics, commands = [], []

        def search(cmd, **kwargs):
            commands.append(cmd[1])
            if cmd[1] != 'wgtf':
                return subprocess.CompletedProcess(cmd, 1, '[]', '')
            rows = [row(r'Music\Riordan\Album\WGTF.flac', 318)]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(rows), '')

        with patch.object(sync, 'find_sockseek', return_value='mock-sockseek'), patch.object(
                sync, 'pace_search'), patch.object(sync, 'config_load', return_value=sync.default_config()):
            candidate, = sync.search_normal_candidates(RIORDAN, runner=search, diagnostics=diagnostics)
        self.assertEqual(commands, ['riordan wgtf', 'riordan wgtf extended mix', 'riordan wgtf flac', 'wgtf'])
        self.assertEqual(candidate.artist_evidence, 'exact primary artist folder')

    def test_empty_query_falls_back_and_reports_distinct_outcomes(self):
        for rows, expected in (([], 'No Soulseek search results'),
                               ([row('Riordan - Other.mp3', 318)], 'No matching Soulseek results'),
                               ([row('Riordan - WGTF.mp3', 318, bitrate=4)], 'No acceptable Soulseek quality results')):
            with self.subTest(expected=expected), patch.object(sync, 'find_sockseek', return_value='mock-sockseek'), patch.object(
                    sync, 'pace_search'), patch.object(sync, 'config_load', return_value=sync.default_config()):
                commands, diagnostics = [], []

                def search(cmd, **kwargs):
                    commands.append(cmd[1])
                    return subprocess.CompletedProcess(cmd, int(not rows), json.dumps(rows), '')

                self.assertEqual(sync.search_normal_candidates(RIORDAN, runner=search, diagnostics=diagnostics), [])
                self.assertEqual(commands, ['riordan wgtf', 'riordan wgtf extended mix', 'riordan wgtf flac', 'wgtf'])
                self.assertEqual(diagnostics[-1], expected)


class TransferTests(unittest.TestCase):
    def setUp(self):
        data = tempfile.TemporaryDirectory(prefix='soulseek-transfer-tests-')
        self.addCleanup(data.cleanup)
        database = patch.object(sync, 'DATABASE', Path(data.name) / 'quality.sqlite3')
        database.start()
        self.addCleanup(database.stop)

    def simulate(self, stage, cand, timeline, *, size=7):
        clock = [0.0]
        killed = []
        final = stage / cand.filename
        events = iter(timeline)
        next_event = next(events, None)

        class Process:
            pid = 99999

            def __init__(self, _cmd, *, stdout, **_options):
                self.output = stdout

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def poll(self):
                nonlocal next_event
                while next_event is not None and next_event[0] <= clock[0]:
                    _, kind, data = next_event
                    if kind == 'exit':
                        return data
                    if kind == 'track_state' and data.get('terminalOutcome') == 'Succeeded':
                        final.write_bytes(b'x' * size)
                    self.output.write(json.dumps({'type': kind, 'data': data}).encode() + b'\n')
                    self.output.flush()
                    next_event = next(events, None)
                return None

        with patch.object(sync.subprocess, 'Popen', Process), patch.object(
                sync.time, 'monotonic', side_effect=lambda: clock[0]), patch.object(
                sync.runtime, 'cancellable_sleep', side_effect=lambda _: clock.__setitem__(0, clock[0] + 1)), patch.object(
                sync.runtime, 'stop_process_tree', side_effect=killed.append), patch.object(sync.runtime, 'check_cancelled'):
            try:
                result = sync.watch_sockseek_transfer(['mock-sockseek'], cand, stage, 45, 120)
            except sync.SockseekError as exc:
                result = exc
        return result, clock[0], bool(killed)

    def candidate(self, name='peer'):
        candidate, = sync.parse_results(json.dumps([row(r'Music\Riordan - WGTF.mp3', 318, user=name)]), 'test')
        candidate.size = 7
        return candidate

    def events_for_success(self, stage, candidate, success_time):
        return [(success_time, 'track_state', {'terminalOutcome': 'Succeeded', 'username': candidate.username,
                                               'filename': candidate.share_path,
                                               'downloadPath': str(stage / candidate.filename), 'size': 7}),
                (success_time, 'exit', 0)]

    def test_queued_and_stalled_transfers_cancel_before_fallback_to_slow_share(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            candidates = [self.candidate(peer) for peer in ('queued', 'stalled', 'slow')]
            attempts, times = [], []

            def download(_playlist, _item, _link, destination, *, candidate, **_kwargs):
                stage = root / candidate.username
                stage.mkdir()
                if candidate.username == 'queued':
                    timeline = [(1, 'download_start', {}), (4, 'download_progress', {'bytesTransferred': 0})]
                elif candidate.username == 'stalled':
                    timeline = [(1, 'download_progress', {'bytesTransferred': 1}),
                                (80, 'download_progress', {'bytesTransferred': 1})]
                else:
                    timeline = [(44 + i * 105, 'download_progress', {'bytesTransferred': i + 1})
                                for i in range(10)]
                    candidate.size = 12
                    timeline += self.events_for_success(stage, candidate, 1080)
                result, elapsed, killed = self.simulate(stage, candidate, timeline, size=candidate.size)
                attempts.append(candidate.username)
                times.append((elapsed, killed))
                if isinstance(result, Exception):
                    raise result
                self.assertEqual(result.download_path, (stage / candidate.filename).resolve())
                return destination, 'PASS_BASIC_SCREEN', ''

            with patch.object(sync, 'search_normal_candidates', return_value=candidates), patch.object(
                    sync, 'download_playlist_track', side_effect=download), patch.object(
                    sync, 'record') as report, patch.object(sync, 'youtube_source_for') as fallback, patch.object(
                    sync, 'config_load', return_value=sync.default_config()):
                sync.download_with_fallback({'name': 'Offline'}, {**RIORDAN, 'uri': 'fixture'}, root / 'chosen.mp3')
            self.assertEqual(attempts, ['queued', 'stalled', 'slow'])
            self.assertEqual(times, [(45, True), (121, True), (1080, False)])
            fallback.assert_not_called()
            details = report.call_args.kwargs['reason']
            self.assertIn('Download start timeout (45s', details)
            self.assertIn('Download inactivity timeout (120s', details)
            self.assertIn('Selected slow/', details)

    def test_reports_transfer_failures_when_provider_fallback_also_fails(self):
        item = {**RIORDAN, 'uri': 'fixture'}
        with patch.object(sync, 'search_normal_candidates', return_value=[self.candidate()]), patch.object(
                sync, 'download_playlist_track', side_effect=sync.TransferError('peer rejected request')), patch.object(
                sync, 'youtube_source_for', side_effect=RuntimeError('video fallback unavailable')), patch.object(
                sync, 'record') as report, patch.object(sync, 'config_load', return_value=sync.default_config()):
            with self.assertRaisesRegex(RuntimeError, 'Soulseek transfer failures'):
                sync.download_with_fallback({'name': 'Offline'}, item, Path('unused.mp3'))
        details = report.call_args.kwargs['reason']
        self.assertIn('Transfer failed: peer rejected request', details)
        self.assertIn('video fallback unavailable', details)

    def test_configured_start_and_inactivity_timeouts_reach_watcher(self):
        with tempfile.TemporaryDirectory() as work, patch.object(sync, 'watch_sockseek_transfer') as watch:
            log = Path(work) / 'debug.log'
            sync.run_peer_transfer(['mock-sockseek'], self.candidate(), log,
                                   cfg={'soulseek_start_timeout': 12, 'soulseek_inactivity_timeout': 245})
        self.assertEqual(watch.call_args.args[-2:], (12, 245))

    def test_live_backend_success_requires_complete_staged_file(self):
        with tempfile.TemporaryDirectory() as work:
            stage = Path(work)
            candidate = self.candidate()
            result, _, _ = self.simulate(stage, candidate, [(1, 'exit', 0)])
            self.assertIn('without confirming', str(result))
            result, _, _ = self.simulate(stage, candidate, self.events_for_success(stage, candidate, 1), size=5)
            self.assertIn('file size differs', str(result))

    def test_unknown_reported_duration_must_pass_decoded_duration_check(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            data = root / 'data'
            candidate = self.candidate()
            candidate.seconds = None
            item = {**RIORDAN, 'uri': 'fixture'}

            def staged(cmd, **kwargs):
                stage = Path(cmd[cmd.index('--output-dir') + 1])
                (stage / candidate.filename).write_bytes(b'mock mp3')
                return subprocess.CompletedProcess(cmd, 0)

            meta = {'duration': 206, 'codec': 'mp3', 'kbps': 320, 'sample_rate': 44100, 'channels': 2}
            decoded = {'metadata': meta, 'decoded_duration': 206, 'status': 'REVIEW',
                       'codes': ['expected_duration'], 'reason': 'Requested duration differs'}
            with patch.object(sync, 'DATA', data), patch.object(sync, 'DATABASE', data / 'quality.sqlite3'), patch.object(
                    sync, 'find_sockseek', return_value='mock-sockseek'), patch.object(
                    sync, 'analyze_audio', return_value=decoded), patch.object(
                    sync, 'config_load', return_value=sync.default_config()):
                with self.assertRaisesRegex(RuntimeError, 'Decoded duration 206.0s: 113.0s shorter'):
                    sync.download_playlist_track({'name': 'Offline'}, item, 'slsk://test', root / 'selected.mp3',
                                                 candidate=candidate, runner=staged, extended_candidate=False)
            self.assertFalse((root / 'selected.mp3').exists())
            self.assertEqual(list(data.glob('playlist-track-*')), [])
