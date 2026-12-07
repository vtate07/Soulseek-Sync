"""Regression tests through the app scanner and its review model."""

from contextlib import closing, contextmanager
from itertools import combinations
from pathlib import Path
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

import duplicate_audio
import duplicate_waveform
from duplicate_references import find_references
from duplicate_review_gui import DISMISSED, REVIEWED_AUDIO, UNMATCHED, DuplicateReview, group_review_rows, planned_removals, review_rows
from duplicate_scan import (Candidate, ScanResult, Track, EXACT, POSSIBLE, SAME_TITLE, POSSIBLE_ALTERNATE, quality_recommendation, measure_quality,
                            review_decision, trash_candidate)
import soulseek_dj_sync as sync


KNOWN_PAIRS = (
    ('SPLATA - FROGZ _FREE DL.mp3', 'SPLATA - FROGZ.wav', 233, 233),
    ('Zarka - SUVs - Jack Harlow _Zarka Flip_ FREE DL.mp3', 'SUVs - Jack Harlow (Zarka Flip).wav', 124, 124),
    ('Virx - Tate McRae - Housewife _Virx Remix.mp3', 'Tate McRae - Housewife (Virx Remix).wav', 136, 136),
    ('AYCH_ Know Good_ Big Gigantic - Ray Charles - Hit The Road Jack.mp3',
     'AYCH x KNOW GOOD x BIG GIGANTIC - Hit The Road Jack.wav', 258, 258),
    ('Twopercent - Shoreline Mafia- BANDS _Twopercent Flip.mp3', 'Twopercent - BANDS.wav', 184, 184),
    ('Twopercent - Pebbles_TamTam- PINK LIKE SUKI _Twopercent Flip.mp3', 'Twopercent - PINKLIKESUKI.wav', 186, 186),
    ('zoey808 - playboi carti - evil j0rdan _zoey808 remix.mp3', 'Playboi Carti - Evil J0rdan (Zoey808 Remix).wav',
     152, 148),
    ('Pop Smoke - Welcome To The Party _Slang Dogs x GRIMWERX.mp3',
     'Pop Smoke - Welcome to the Party (Slang Dogs x GRIMWERX).wav', 181, 181),
    ('Cloonee - Sippin Yak _DENNETT remix.mp3', '12 - Cloonee - Sippin’ Yak (Dennett remix).flac', 119, 112),
)
ACTUAL_FILENAME_ALIASES = (
    ('AYCH_ Know Good_ Big Gigantic - Ray Charles - Hit The Road Jack _AYCH_ Know Good_ Big Gigantic Flip.mp3',
     KNOWN_PAIRS[3][1], 258, 258),
    ('Pop Smoke - Welcome To The Party _Slang Dogs x GRIMWERX Remix.mp3',
     'Pop Smoke - Welcome to the Party (Slang Dogs x GRIMWERX Remix).wav', 181, 181),
)


@contextmanager
def app_sandbox(folder, *, probe=None, tool_lookup=None):
    workspace = Path(folder)
    with patch.multiple(sync, DATA=workspace, DATABASE=workspace / 'quality.sqlite3',
                        REPORT_DIR=workspace / 'DJ Sync Reports', CONFIG_FILE=workspace / 'config.json'):
        with patch.object(sync, 'probe', side_effect=probe or sync.probe), \
                patch.object(sync.runtime, 'find_executable', side_effect=tool_lookup or sync.runtime.find_executable):
            yield workspace / 'duplicates.sqlite3'


def mapped_pairs(result, pairs=None):
    if pairs is None:
        pairs = review_rows(result)
    return {frozenset(result.tracks[i].path.name for i in pair.key): pair for pair in pairs}


def only_probe(tool, **_):
    if tool == 'ffprobe':
        return sys.executable
    raise RuntimeError(f'{tool} missing for this test')


class FilenameAndReviewTests(unittest.TestCase):
    def test_group_layout_and_removal_keep_direct_evidence(self):
        for size in (2, 3, 6):
            with self.subTest(size=size):
                confirmed = [Candidate(n, n+1, EXACT, {}, 100, 0) for n in range(size - 1)]
                alternate = Candidate(size - 1, size, POSSIBLE_ALTERNATE, {}, 100, 30)
                groups = list(group_review_rows((*confirmed, alternate)))
                self.assertEqual(len(groups), 1)
                self.assertIn('mixed evidence', groups[0].label)
                self.assertEqual(len(groups[0].files), size + 1)
                self.assertEqual(set(p.key for p in groups[0].pairs), {p.key for p in (*confirmed, alternate)})
                result = ScanResult(Path('/fixture'), [Track(Path(f'{n}.mp3')) for n in range(size + 1)],
                                    {p.key: p for p in (*confirmed, alternate)}, {}, {}, {})
                self.assertEqual(planned_removals(result, {0})[0].key, (0, 1))
                if size >= 3:
                    with self.assertRaisesRegex(ValueError, 'directly matched copy'):
                        planned_removals(result, {0, 1})

    def test_independent_title_pass_reaches_review_despite_conflicting_signals(self):
        specs = {
            '16 Freed From Desire.mp3': {'duration': 233, 'kbps': 128,
                                         'tags': {'title': 'Wrong Song', 'artist': 'Nobody'}},
            '16 16 Freed From Desire.aiff': {'duration': 231},
            'Freed from desire (Extended mix).mp3': {'duration': 278, 'kbps': 320,
                                                    'tags': {'title': 'Different', 'artist': 'Else'}},
            'Freed From Desire (Original Mix).mp3': {'duration': 233},
            'Gala - Freed From Desire.mp3': {'duration': 233},
            'Freed_From_Desire.mp3': {'duration': 233},
            'FreedFromDesire.mp3': {'duration': 233},
            'Freed From Desire (2024 Version) (Diplo Extended Mix).mp3': {'duration': 260},
            'Freed From Desire (Hsp Club Mix).mp3': {'duration': 260},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'Updated Mixxx'
            root.mkdir()
            for index, name in enumerate(specs):
                (root / name).write_bytes(f'unrelated encoded audio bytes {index}'.encode())
            with app_sandbox(directory, probe=lambda path, **_: dict(specs[path.name]), tool_lookup=only_probe):
                result = sync.library_duplicates(root)
            rows = mapped_pairs(result)
            first = '16 Freed From Desire.mp3'
            pair = frozenset((first, 'Freed from desire (Extended mix).mp3'))
            self.assertEqual(rows[pair].tier, SAME_TITLE)
            self.assertIn('Identical normalized base titles', rows[pair].evidence['Base title'][0])
            for name in list(specs)[1:]:
                with self.subTest(name=name):
                    self.assertEqual(rows[frozenset((first, name))].title_score, 100)
            for name in list(specs)[-2:]:
                self.assertEqual(rows[frozenset((first, name))].tier, POSSIBLE_ALTERNATE)
            self.assertEqual(result.stats['matches_by_method']['Base title'],
                             sum('Base title' in item.evidence for item in result.candidates.values()))
            self.assertIn(pair, mapped_pairs(result, review_rows(result)))

    def test_title_only_matches_with_no_tools_and_a_failed_report_write(self):
        fixtures = (
            ('Completely Different Artist - Éon - Radio Edit.opus', 'Eon.m4b', 100),
            ('Long Artist Credit - Luminous Waterfall - More Credit.spx',
             'Different Long Credit - Luminous Waterfal.aac', 96),
            ('02-16 Late Night Stars v2.ogg', 'LateNightStars.flac', 100),
            ('[ClubSource.net] Paper Mountains [2017 Remaster].tak',
             'Paper Mountains (2024 Version).wv', 100),
            ('7 - I.aif', 'Another Credit - I.mka', 100),
        )

        def missing(tool, **kwargs):
            raise RuntimeError(f'{tool} unavailable')

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'tracks'
            root.mkdir()
            for left, right, _ in fixtures:
                for name in (left, right):
                    # Unique, unsupported bytes force a genuine title route.
                    (root / name).write_bytes(name.encode())
            report_path = Path(directory) / 'DJ Sync Reports'
            report_path.write_text('A file already occupies the report directory')
            with app_sandbox(directory, tool_lookup=missing):
                result = sync.library_duplicates(root)
                rescanned = sync.library_duplicates(root)
            rows = mapped_pairs(result)
            for left, right, minimum in fixtures:
                with self.subTest(left=left, right=right):
                    pair = rows[frozenset((left, right))]
                    self.assertGreaterEqual(pair.title_score, minimum)
                    self.assertEqual(pair.audio, ())
                    self.assertNotIn('Metadata title or credits', pair.evidence)
            self.assertGreaterEqual(result.stats['title_only_candidates'], 1)
            self.assertEqual(result.stats['pair_methods_evaluated']['Base title'], 45)
            self.assertEqual(result.stats['metadata_failures'], 10)
            self.assertTrue(any('Could not write duplicate report' in warning for warning in result.stats['warnings']))
            self.assertEqual(set(rows), set(mapped_pairs(rescanned)))
            self.assertEqual(rescanned.stats['cache_hits']['File hash'], 10)

    def test_corrupt_measurement_database_does_not_block_title_review(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            root = workspace / 'library'
            root.mkdir()
            names = ('Early Flight.mp3', '13 EarlyFlight (VIP).opus')
            for name in names:
                (root / name).write_bytes(name.encode())
            with app_sandbox(directory, tool_lookup=only_probe, probe=lambda *_a, **_kw: {}) as cache:
                cache.write_bytes(b'invalid SQLite header')
                result = sync.library_duplicates(root)
            self.assertEqual(mapped_pairs(result)[frozenset(names)].title_score, 100)
            self.assertTrue(any('Duplicate cache unavailable' in warning for warning in result.stats['warnings']))
            self.assertEqual(cache.read_bytes(), b'invalid SQLite header')

    def test_nine_reported_pairs_and_real_name_aliases_reach_default_review(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'Updated Mixxx'
            music = root / 'nested' / 'bass'
            music.mkdir(parents=True)
            durations = {}
            for a, b, first, second in (*KNOWN_PAIRS, *ACTUAL_FILENAME_ALIASES):
                for name, duration in ((a, first), (b, second)):
                    (music / name).write_bytes(name.encode())
                    durations[name] = duration
            with app_sandbox(directory, probe=lambda path, **_: {'duration': durations[path.name]},
                             tool_lookup=only_probe):
                result = sync.library_duplicates(root)
            shown = mapped_pairs(result)
            for a, b, *_ in (*KNOWN_PAIRS, *ACTUAL_FILENAME_ALIASES):
                with self.subTest(a=a, b=b):
                    pair = shown[frozenset((a, b))]
                    self.assertIn('Filename', pair.evidence)
            self.assertEqual(len(durations), result.stats['discovered'])
            self.assertEqual(result.stats['pair_methods_evaluated']['Filename'], result.stats['possible_pairs'])
            self.assertTrue(result.report.is_file())

    def test_metadata_cross_match_reordered_artist_spelling_and_duration_only(self):
        specs = {
            'Café feat. Eve - Night Drvie.opus': {'duration': 127},
            '01 - Night Drive - Eve & CAFE HQ.aif': {'duration': 155},
            'Entirely unrelated filename.m4a': {'duration': 250, 'tags': {'title': 'Night Drive', 'artist': 'Café'}},
            'Astronomy for beginners.aac': {'duration': 128},
            'Algebra lesson.ogg': {'duration': 128},
            'Orphan audio with no duration.wv': {},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in specs:
                (root / name).write_bytes(name.encode())
            with app_sandbox(directory, probe=lambda path, **_: dict(specs[path.name]), tool_lookup=only_probe):
                high_recall = sync.library_duplicates(root)
                exhaustive = sync.library_duplicates(root, exhaustive=True, duration_only=True)
            matches = mapped_pairs(high_recall)
            first, second, third, fourth, fifth, sixth = specs
            self.assertIn(frozenset((first, second)), matches)
            self.assertIn('Filename ↔ metadata', matches[frozenset((second, third))].evidence)
            self.assertNotIn(frozenset((fourth, fifth)), matches)
            low = mapped_pairs(exhaustive)[frozenset((fourth, fifth))]
            self.assertEqual(low.tier, POSSIBLE)
            self.assertIn('Duration only', low.evidence)
            self.assertIn(frozenset((fifth, sixth)), mapped_pairs(exhaustive, review_rows(exhaustive, UNMATCHED)))
            self.assertEqual(exhaustive.stats['pair_methods_evaluated']['Filename'], 15)
            self.assertEqual(exhaustive.stats['cache_hits']['Metadata'], 6)

    def test_decisions_are_content_bound_and_trash_protects_overlapping_keepers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            names = ('Source One.wav', 'Independent Copy.m4a', 'Third Copy.opus')
            for name in names:
                (root / name).write_bytes(b'identical bytes')
            with app_sandbox(directory, probe=lambda *_args, **_kwargs: {}, tool_lookup=only_probe) as cache:
                result = sync.library_duplicates(root)
                self.assertEqual(len(result.candidates), 3)
                self.assertEqual(len(set(result.groups.values())), 1)
                self.assertTrue(all(candidate.tier == EXACT for candidate in result.candidates.values()))
                pair = result.candidates[(0, 1)]
                a, b = (result.tracks[i] for i in pair.key)
                review_decision(cache, a, b, 'Keep both', identity=sync.quality_identity)
                second = sync.library_duplicates(root)
                self.assertNotIn(pair.key, {row.key for row in review_rows(second)})
                self.assertIn(pair.key, {row.key for row in review_rows(second, DISMISSED)})
                with patch.object(sync.runtime, 'move_to_trash') as move:
                    with self.assertRaisesRegex(ValueError, 'Keep both'):
                        trash_candidate(second, second.candidates[(0, 2)], 0, cache_path=cache,
                                        identity=sync.quality_identity, move=move)
                    move.assert_not_called()
                    review_decision(cache, a, b, None, identity=sync.quality_identity)
                    trash_candidate(second, pair, 0, cache_path=cache, identity=sync.quality_identity, move=move)
                    move.assert_called_once_with(a.path)
                    with self.assertRaisesRegex(ValueError, 'selected keeper'):
                        trash_candidate(second, second.candidates[(1, 2)], 1, cache_path=cache,
                                        identity=sync.quality_identity, move=move)
                    review_decision(cache, a, b, 'Dismissed as not a duplicate', identity=sync.quality_identity)
                    with self.assertRaisesRegex(ValueError, 'Restore this reviewed pair'):
                        trash_candidate(second, pair, 0, cache_path=cache,
                                        identity=sync.quality_identity, move=move)
                    a.path.write_bytes(b'updated source')
                    with self.assertRaisesRegex(ValueError, 'unchanged'):
                        trash_candidate(second, pair, 0, cache_path=cache, identity=sync.quality_identity, move=move)
                third = sync.library_duplicates(root)
                self.assertFalse(third.decisions)
                self.assertEqual(third.stats['cache_hits']['File hash'], 2)
                self.assertNotEqual(third.tracks[0].digest, a.digest)

    def test_groups_keep_pair_evidence_instead_of_creating_a_transitive_match(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            names = ('Red Mountain Sunrise.flac', 'Night Storm.mp3', 'Completely Unrelated.wav')
            for name, payload in zip(names, ('first recording', 'second recording', 'second recording')):
                (root / name).write_bytes(payload.encode())
            with app_sandbox(directory, tool_lookup=only_probe, probe=lambda path, **_: {
                    'tags': {'title': 'Red Mountain Sunrise'} if path.name == names[1] else {}}):
                result = sync.library_duplicates(root)
            pairs = mapped_pairs(result)
            self.assertIn(frozenset(names[:2]), pairs)
            self.assertIn(frozenset(names[1:]), pairs)
            self.assertNotIn(frozenset(names[::2]), pairs)
            self.assertEqual(len(result.groups), 3)

    def test_analysis_workers_do_not_hold_the_cache_write_lock_between_jobs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('First file.wav', 'Second file.mp3'):
                (root / name).write_bytes(name.encode())
            with app_sandbox(directory, tool_lookup=only_probe, probe=lambda *_args, **_kwargs: {}) as cache:
                class Pool:
                    def __enter__(self):
                        return self

                    def __exit__(self, *_):
                        pass

                    def submit(self, job, *args):
                        def result():
                            with closing(sqlite3.connect(cache, timeout=.1)) as other, other:
                                other.execute('BEGIN IMMEDIATE')
                            return job(*args)
                        return SimpleNamespace(result=result)

                with patch('duplicate_scan.ThreadPoolExecutor', return_value=Pool()):
                    result = sync.library_duplicates(root)
            self.assertEqual(result.stats['file_hash_successes'], 2)

    def test_reads_mixxx_and_playlist_references_without_editing_databases(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            track = root / 'Keeper.flac'
            track.write_bytes(b'original')
            db = root / 'mixxxdb.sqlite'
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.executescript('CREATE TABLE track_locations(id INTEGER, location TEXT);'
                                   'CREATE TABLE library(location INTEGER, mixxx_deleted INTEGER);'
                                   'INSERT INTO library VALUES(1, 0);')
                conn.execute('INSERT INTO track_locations VALUES (1, ?)', (str(track),))
            (root / 'playlist.m3u8').write_text('#EXTM3U\nKeeper.flac\n')
            (root / 'rekordbox.xml').write_text(f'<DJ_PLAYLISTS><TRACK Location="{track.as_uri()}"/></DJ_PLAYLISTS>')
            data, modified = db.read_bytes(), db.stat().st_mtime_ns
            found, warnings = find_references(track, root, {'mixxx_rekordbox': {'database': str(db)}}, home=root)
            self.assertEqual(len(found), 3)
            self.assertFalse(warnings)
            self.assertEqual((db.read_bytes(), db.stat().st_mtime_ns), (data, modified))
            self.assertFalse(list(root.glob('*.sqlite-*')))

    def test_failed_decoders_and_missing_optional_dependencies_keep_name_and_hash_routes(self):
        discover = sync.runtime.find_executable

        def missing(tool, **kwargs):
            if tool == 'fpcalc':
                raise RuntimeError('Missing tool: fpcalc')
            return discover(tool, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('Distant Stars.mp3', 'Distant Stars.flac', 'different title.wav'):
                (root / name).write_bytes(b'corrupt audio')
            with app_sandbox(directory, tool_lookup=missing):
                result = sync.library_duplicates(root)
            self.assertGreaterEqual(result.stats['metadata_failures'], 2)
            self.assertEqual(result.stats['fingerprints']['Spectral landmarks']['successes'], 0)
            self.assertEqual(result.stats['fingerprints']['Chromaprint']['successes'], 0)
            self.assertTrue(result.stats['warnings'])
            self.assertEqual(len(mapped_pairs(result)), 3)
            self.assertTrue(all(track.errors for track in result.tracks))


def recording(path, seconds, seed):
    np = duplicate_audio.np
    rate = 44100
    rng = np.random.default_rng(seed)
    with wave.open(str(path), 'wb') as out:
        out.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        time = np.arange(rate // 2) / rate
        for step in range(seconds * 2):
            pitches = 55 * 2 ** (rng.integers(0, 55, 7) / 12)
            oscillations = np.sin(2 * np.pi * pitches[:, None] * time)
            envelopes = np.exp(-rng.uniform(1, 14, 7)[:, None] * time)
            beat = (oscillations * envelopes).sum(axis=0) * .11
            beat += .28 * np.sin(2 * np.pi * (50 * time - 25 * time ** 2)) * np.exp(-12 * time)
            beat += .02 * rng.normal(size=len(time)) * np.exp(-9 * time)
            beat *= np.minimum(1, time * 200)
            out.writeframes((beat * 23000).astype('<i2').tobytes())


class AcousticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if duplicate_audio.np is None:
            raise unittest.SkipTest('NumPy unavailable')
        try:
            cls.ffmpeg = sync.runtime.find_executable('ffmpeg')
            sync.runtime.find_executable('fpcalc')
        except RuntimeError as exc:
            raise unittest.SkipTest(str(exc))

    def convert(self, source, target, *args):
        subprocess.run([self.ffmpeg, '-nostdin', '-v', 'error', '-i', str(source),
                        '-map_metadata', '-1', *args, str(target)], check=True, capture_output=True)

    def test_audio_only_transcodes_trim_silence_speed_and_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'tracks'
            root.mkdir()
            source = root / 'Frozen canopy.wav'
            recording(source, 43, 842)
            outputs = {
                'Badger ridge.flac': ('-metadata', 'title=Different embedded title'),
                'Morning shadows.mp3': ('-b:a', '128k'),
                'Japanese lounge.mp3': ('-b:a', '320k', '-ar', '48000'),
                'Page eight.m4a': ('-c:a', 'aac', '-b:a', '112k'),
                'Midnight card.aac': ('-c:a', 'aac'),
                'Roadside ghost.m4a': ('-c:a', 'alac'),
                'Guitar workshop.aiff': (),
                'Leather lamp.opus': ('-c:a', 'libopus', '-b:a', '64k'),
                'Stone pickle.ogg': ('-ac', '2', '-c:a', 'vorbis', '-strict', 'experimental'),
                'Small shovel.wav': ('-ss', '5.7', '-t', '32.1', '-af', 'volume=0.54'),
                'Velvet mountain.wav': ('-af', 'adelay=4400:all=1,apad=pad_dur=3.8'),
                'Jade car radio.wav': ('-af', 'asetrate=44982,aresample=44100'),
                'Sweet umbrella.wav': ('-filter_complex', '[0:a]asplit[one][two];[one]atrim=end=22,apad=pad_dur=4[a];'
                                       '[two]atrim=start=22,asetpts=PTS-STARTPTS[b];[a][b]concat=n=2:v=0:a=1'),
            }
            for target, args in outputs.items():
                self.convert(source, root / target, *args)
            control = root / 'Control source.wav'
            recording(control, 32, 73)
            before = {file: (sync.quality_identity(file), sync.audio_digest(file)) for file in root.iterdir()}
            with app_sandbox(directory) as cache:
                result = sync.library_duplicates(root)
                shown = mapped_pairs(result)
                expected = list(combinations((source.name, *outputs), 2))
                missing = [pair for pair in expected if frozenset(pair) not in shown]
                self.assertFalse(missing, f'{len(expected)-len(missing)}/{len(expected)} audio matches. Missing {missing}')
                for pair in expected:
                    detected = shown[frozenset(pair)]
                    self.assertTrue({'Decoded PCM hash', 'Chromaprint', 'Spectral landmarks'} & detected.evidence.keys())
                self.assertIn('Decoded PCM hash', shown[frozenset((source.name, 'Badger ridge.flac'))].evidence)
                self.assertTrue(all(control.name not in key for key in shown))
                reviewed = next(track for track in result.tracks if track.path == source.resolve())
                quality_options = {'cache_path': cache, 'identity': sync.quality_identity, 'tools': {}, 'preset': None}
                first_quality = measure_quality(reviewed, **quality_options)
                self.assertGreater(first_quality['decoded_duration'], 42)
                with patch('duplicate_scan.audio_quality.measure') as measure_again:
                    self.assertEqual(measure_quality(reviewed, **quality_options), first_quality)
                measure_again.assert_not_called()
                again = sync.library_duplicates(root)
                self.assertEqual(len(result.candidates), len(again.candidates))
                self.assertEqual(again.stats['cache_hits']['Chromaprint'], len(before))
                self.assertEqual(again.stats['quality_available_at_scan'], 1)
                with patch.object(duplicate_audio, 'VERSION', duplicate_audio.VERSION + 1):
                    invalidated = sync.library_duplicates(root)
                self.assertEqual(invalidated.stats['cache_hits']['Chromaprint'], 0)
                self.assertEqual(invalidated.stats['cache_hits']['File hash'], len(before))
            self.assertEqual({file: (sync.quality_identity(file), sync.audio_digest(file)) for file in root.iterdir()},
                             before)

    def test_full_track_partial_audio_with_unrelated_intros_beyond_two_minutes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'tracks'
            root.mkdir()
            staging = Path(directory) / 'content.wav'
            recording(staging, 32, 345)
            a, b = root / 'Round letters.wav', root / 'Crown album.mp3'
            # Padding after 120 seconds catches default fpcalc truncation.
            self.convert(staging, a, '-af', 'adelay=126301:all=1')
            self.convert(staging, b, '-af', 'adelay=131877:all=1,volume=0.69', '-b:a', '160k')
            with app_sandbox(directory):
                result = sync.library_duplicates(root, exhaustive=True)
            pair = mapped_pairs(result)[frozenset((a.name, b.name))]
            self.assertIn('Chromaprint', pair.evidence)
            self.assertTrue(any(min(match.left_start, match.right_start) > 120 for match in pair.audio))

    def test_same_title_with_two_genuinely_different_recordings_and_real_tags(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            music = workspace / 'library'
            music.mkdir()
            a, b = (music / name for name in
                    ('16 Freed From Desire.mp3', 'Freed from desire (Extended mix).mp3'))
            for i, (target, duration, seed, rate) in enumerate(((a, 23, 249, '128k'), (b, 71, 92375, '320k'))):
                staging = workspace / f'input-{i}.wav'
                recording(staging, duration, seed)
                self.convert(staging, target, '-b:a', rate, '-metadata', f'title=Conflicting Tag {i}',
                             '-metadata', f'artist=Artist {i}')
            before = {path: (sync.quality_identity(path), sync.audio_digest(path)) for path in (a, b)}
            with app_sandbox(directory):
                result = sync.library_duplicates(music, exhaustive=True)
                pair = mapped_pairs(result)[frozenset((a.name, b.name))]
                self.assertEqual(pair.tier, SAME_TITLE)
                self.assertEqual(pair.title_score, 100)
                self.assertEqual(pair.audio, ())
                self.assertGreater(pair.duration_difference, 45)
                self.assertEqual([track.metadata['kbps'] for track in result.tracks], [128, 320])
                self.assertEqual(result.stats['pair_methods_evaluated']['Chromaprint'], 1)
                self.assertEqual(result.stats['pair_methods_evaluated']['Spectral landmarks'], 1)
                self.assertTrue(all('no qualifying alignment' in status for status in pair.audio_status))
                for track in result.tracks:
                    track.quality = {'decoded_duration': track.duration}
                self.assertIn('Compare the recordings', quality_recommendation(*result.tracks, pair))

                with patch.object(duplicate_audio, 'compare', side_effect=AttributeError('simulated audio failure')):
                    failed_audio = sync.library_duplicates(music, exhaustive=True)
                self.assertEqual(failed_audio.stats['fingerprint_comparison_errors'], {
                    'Chromaprint': 1, 'Spectral landmarks': 1})
                self.assertEqual(mapped_pairs(failed_audio)[frozenset((a.name, b.name))].tier, SAME_TITLE)

                if os.environ.get('DJ_SYNC_TEST_TK') == '1':
                    self.verify_tk_review(music, a, b)
            self.assertEqual(before, {path: (sync.quality_identity(path), sync.audio_digest(path)) for path in (a, b)})

    def verify_tk_review(self, music, a, b):
        import tkinter as tk
        from tkinter import ttk

        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        app = SimpleNamespace(root=root, tk=tk, ttk=ttk, runtime=sync.runtime, engine=sync)
        review = DuplicateReview(app, music)
        review.window.withdraw()
        # Let the production worker, queue and Treeview render the scan.
        deadline = time.monotonic() + 15
        while review.busy and time.monotonic() < deadline:
            root.update()
            time.sleep(.01)
        self.assertFalse(review.busy, review.status.get())
        self.assertEqual(review.tier.get(), 'All confidence tiers')
        rows = review.tree.get_children()
        self.assertEqual(len(rows), 1)
        group = rows[0]
        self.assertIn(SAME_TITLE, review.tree.item(group, 'text'))
        children = review.tree.get_children(group)
        self.assertEqual(len(children), 2)
        self.assertEqual({review.tree.item(row, 'text') for row in children}, {a.name, b.name})
        review.tree.selection_set(children[0])
        review.toggle_details()
        self.assertIn('Identical normalized base titles', review.evidence.get('1.0', 'end'))
        review.window.geometry('700x425')
        root.update_idletasks()
        self.assertTrue(review.remove_button.winfo_manager())
        review.window.destroy()

    def test_inverted_recording_with_offset_reaches_review_by_waveform(self):
        # The audited FLAC/MP3 recordings had a sample offset and opposite
        # polarity, with waveform evidence spread beyond the legacy match.
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            root = workspace / 'library'
            root.mkdir()
            first = root / 'Crescent Dispatch.flac'
            second = root / 'Daybreak Archive.mp3'
            raw = workspace / 'source.wav'
            recording(raw, 34, 35013)
            self.convert(raw, first, '-metadata', 'title=Unrelated tags')
            self.convert(raw, second, '-af', 'volume=-0.78,adelay=261:all=1', '-b:a', '256k',
                         '-metadata', 'title=Different metadata')
            before = {p: sync.quality_identity(p) for p in (first, second)}
            with app_sandbox(directory) as cache, patch.object(duplicate_audio, 'compare', return_value=None):
                result = sync.library_duplicates(root)
                pair = mapped_pairs(result)[frozenset((first.name, second.name))]
                a, b = (result.tracks[i] for i in pair.key)
                review_decision(cache, a, b, 'Dismissed as not a duplicate', identity=sync.quality_identity)
                again = sync.library_duplicates(root)
            self.assertFalse(list(review_rows(again)))
            self.assertEqual([pair.key], [item.key for item in review_rows(again, REVIEWED_AUDIO)])
            self.assertEqual(again.decisions[pair.key], 'Dismissed as not a duplicate')
            match, = pair.audio
            self.assertEqual(match.method, duplicate_waveform.METHOD)
            self.assertTrue(match.inverted)
            self.assertGreaterEqual(match.sections, 3)
            self.assertAlmostEqual(match.right_start - match.left_start, .261, delta=.03)
            self.assertEqual(len(result.groups), 2)
            self.assertEqual(result.stats['matches_by_method'][duplicate_waveform.METHOD], 1)
            self.assertEqual(again.stats['cache_hits'][duplicate_waveform.PEAKS], 2)
            self.assertEqual(again.stats['cache_hits'][duplicate_waveform.METHOD], 1)
            self.assertEqual(again.stats['pair_methods_evaluated'][duplicate_waveform.METHOD], 0)
            self.assertEqual(before, {p: sync.quality_identity(p) for p in before})
            second.write_bytes(b'invalid replacement fixture')
            with app_sandbox(directory):
                replaced = sync.library_duplicates(root)
            self.assertEqual(replaced.stats['cache_hits'][duplicate_waveform.METHOD], 0)
            self.assertFalse(replaced.decisions)
            self.assertNotIn(frozenset((first.name, second.name)), mapped_pairs(replaced))

    def test_shared_passage_in_two_otherwise_different_arrangements(self):
        # The audited mashup reused a passage at different positions.
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            root = workspace / 'library'
            root.mkdir()
            shared = workspace / 'motif.wav'
            sections = [workspace / f'section-{i}.wav' for i in range(4)]
            for path, seconds, seed in zip((shared, *sections), (12, 33, 27, 27, 33), (74203, 751, 999, 381, 70)):
                recording(path, seconds, seed)
            first = root / 'Paradise.flac'
            second = root / 'Montane.mp3'
            command = [self.ffmpeg, '-nostdin', '-v', 'error']
            subprocess.run([*command, '-i', str(sections[0]), '-i', str(shared), '-i', str(sections[1]),
                            '-filter_complex', 'concat=n=3:v=0:a=1', str(first)], check=True)
            subprocess.run([*command, '-i', str(sections[2]), '-i', str(shared), '-i', str(sections[3]),
                            '-filter_complex', 'concat=n=3:v=0:a=1', '-b:a', '256k', str(second)], check=True)
            with app_sandbox(directory), patch.object(duplicate_audio, 'compare', return_value=None):
                result = sync.library_duplicates(root)
            pair = mapped_pairs(result)[frozenset((first.name, second.name))]
            match, = pair.audio
            self.assertEqual(match.method, duplicate_waveform.METHOD)
            self.assertEqual(match.seconds, 10)
            self.assertLess(match.coverage, .35)
            self.assertAlmostEqual(abs(match.right_start - match.left_start), 6, delta=.05)
            self.assertEqual(len(set(result.groups.values())), 1)

    def test_repetitive_longest_run_cannot_hide_shorter_distinct_audio(self):
        np = duplicate_audio.np
        rng = np.random.default_rng(609)
        duplicate = rng.integers(0, 2 ** 32, size=136, dtype=np.uint32)
        filler = rng.integers(0, 2 ** 32, size=160, dtype=np.uint32)
        repetitive = np.tile(np.array([0xFA4200, 0x54304A77], dtype=np.uint32), 150)
        left = np.r_[repetitive, filler, duplicate]
        right = np.r_[repetitive, ~filler, duplicate]
        positions = np.arange(len(left))
        match = duplicate_audio.summarize(left, right, positions, positions, 'Chromaprint', 1)
        self.assertIsNotNone(match)
        self.assertGreater(match.left_start, 400 * duplicate_audio.FRAME_SECONDS['Chromaprint'])

    def test_exhaustive_search_works_without_anchor_votes(self):
        np = duplicate_audio.np
        rng = np.random.default_rng(432)
        common = rng.integers(0, 2 ** 32, size=140, dtype=np.uint32)
        left = np.concatenate((rng.integers(0, 2 ** 32, size=163, dtype=np.uint32), common))
        right = np.concatenate((common ^ np.uint32(0x1331), rng.integers(0, 2 ** 32, size=163, dtype=np.uint32)))
        with patch.object(duplicate_audio, 'alignment_seeds', return_value=(np.empty(0), np.empty(0))):
            match = duplicate_audio.compare(left, right, 'Chromaprint', exhaustive=True)
        self.assertIsNotNone(match)
        self.assertAlmostEqual(match.left_start, 163 * duplicate_audio.FRAME_SECONDS['Chromaprint'], delta=4)
        self.assertGreaterEqual(match.seconds, 12)


if __name__ == '__main__':
    unittest.main()
