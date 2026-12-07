"""Read-only library analysis, pair evidence, and persistent review decisions."""

from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from functools import lru_cache
from itertools import combinations
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import uuid
import zlib

import audio_quality
import dj_sync_runtime as runtime
import duplicate_audio as acoustics
import duplicate_waveform as waveform
from duplicate_names import Name, representation, similarity, title_match, title_representations, fuzz

EXACT = 'Exact duplicate'
HIGH = 'Confirmed audio match'
LIKELY = 'Likely duplicate'
POSSIBLE = 'Possible duplicate'
ALTERNATE = 'Partial audio match'
SAME_TITLE = 'Same title / possible duplicate'
POSSIBLE_ALTERNATE = 'Possible alternate version'
WEAK = 'Weak match'
TIERS = (EXACT, HIGH, LIKELY, POSSIBLE, SAME_TITLE, ALTERNATE, POSSIBLE_ALTERNATE, WEAK)
FILE_HASH, PCM_HASH, METADATA, CHROMA, LANDMARKS = (
    'File hash', 'Decoded PCM hash', 'Metadata', 'Chromaprint', 'Spectral landmarks')
BASE_EXTENSIONS = {'.aac', '.ac3', '.aif', '.aifc', '.aiff', '.alac', '.ape', '.au', '.caf', '.dff',
                   '.dsf', '.eac3', '.flac', '.m4a', '.m4b', '.mka', '.mp2', '.mp3', '.mp4', '.mpc',
                   '.oga', '.ogg', '.opus', '.ra', '.spx', '.tak', '.tta', '.wav', '.wave',
                   '.webm', '.wma', '.wv'}
AUDIO_METHODS = (CHROMA, LANDMARKS)
FINGERPRINT_METHODS = (*AUDIO_METHODS, waveform.PEAKS)
QUALITY = 'Quality'
BASE_TITLE = 'Base title'
TITLE_ALGORITHM_VERSION = 4
ANALYSIS_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)
ACOUSTIC_ERRORS = (RuntimeError, ValueError, TypeError, ArithmeticError, AttributeError, IndexError)
GROUP_SIZE = 16


@dataclass
class Track:
    path: Path
    identity: str = ''
    size: int = 0
    created: float | None = None
    modified: float | None = None
    downloaded: str = ''
    metadata: dict = field(default_factory=dict)
    tags: dict = field(default_factory=dict)
    quality: dict = field(default_factory=dict)
    digest: str = ''
    pcm: str = ''
    fingerprints: dict = field(default_factory=dict, repr=False)
    errors: dict = field(default_factory=dict)
    name: Name | None = None
    tagged_name: Name | None = None
    titles: tuple = ()

    @property
    def duration(self):
        return self.metadata.get('duration') or 0


@dataclass(frozen=True)
class Candidate:
    left: int
    right: int
    tier: str
    evidence: dict
    name_score: float
    duration_difference: float | None
    audio: tuple = ()
    title_score: float | None = None
    audio_status: tuple = ()

    @property
    def key(self):
        return self.left, self.right


@dataclass
class ScanResult:
    root: Path
    tracks: list
    candidates: dict
    groups: dict
    decisions: dict
    stats: dict
    report: Path | None = None
    keepers: set = field(default_factory=set)

    def pairs(self, *, dismissed=False, unmatched=False):
        if unmatched:
            for left, right in combinations(range(len(self.tracks)), 2):
                if (left, right) not in self.candidates:
                    yield Candidate(left, right, 'Unmatched', {}, 0,
                                    duration_difference(self.tracks[left], self.tracks[right]))
        else:
            for key, candidate in self.candidates.items():
                if (key in self.decisions) == dismissed:
                    yield candidate


class Cache:
    """A dedicated app database. File identity covers replacement and in-place changes."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=30)
        try:
            self.initialize()
        except sqlite3.Error:
            self.db.close()
            raise

    def initialize(self):
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS duplicate_measurements (
                path TEXT, method TEXT, identity TEXT, version TEXT, payload BLOB,
                PRIMARY KEY (path, method)
            );
            CREATE TABLE IF NOT EXISTS duplicate_waveform_checks (
                left_path TEXT, right_path TEXT, signature TEXT, result TEXT,
                PRIMARY KEY (left_path, right_path)
            );
            CREATE TABLE IF NOT EXISTS duplicate_decisions (
                left_path TEXT, right_path TEXT, left_digest TEXT, right_digest TEXT, action TEXT,
                PRIMARY KEY (left_path, right_path)
            );
        """)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def get(self, track, method, version):
        row = self.db.execute(
            'SELECT payload FROM duplicate_measurements WHERE path=? AND method=? AND identity=? AND version=?',
            (str(track.path), method, track.identity, version)).fetchone()
        if not row:
            return None
        try:
            payload = zlib.decompress(row[0])
            if method in FINGERPRINT_METHODS:
                return acoustics.np.frombuffer(payload, dtype='<u4')
            value = json.loads(payload)
            if method == METADATA:
                if not (isinstance(value, list) and len(value) == 2 and all(isinstance(part, dict) for part in value)):
                    return None
            elif method == QUALITY and not isinstance(value, dict):
                return None
            elif method in (FILE_HASH, PCM_HASH) and not isinstance(value, str):
                return None
            return value
        except (TypeError, ValueError, zlib.error):
            return None

    def put(self, track, method, version, value):
        payload = value.tobytes() if method in FINGERPRINT_METHODS else json.dumps(value).encode()
        self.db.execute('INSERT OR REPLACE INTO duplicate_measurements VALUES (?, ?, ?, ?, ?)',
                        (str(track.path), method, track.identity, version, zlib.compress(payload, level=1)))

    def waveform_check(self, left, right, signature):
        row = self.db.execute('SELECT result FROM duplicate_waveform_checks WHERE '
                              'left_path=? AND right_path=? AND signature=?',
                              (str(left.path), str(right.path), signature)).fetchone()
        if row:
            try:
                value = json.loads(row[0])
                return (waveform.WaveformMatch(**value) if value else None,)
            except (ValueError, TypeError):
                pass
        return ()

    def put_waveform_check(self, left, right, signature, match):
        self.db.execute('INSERT OR REPLACE INTO duplicate_waveform_checks VALUES (?, ?, ?, ?)',
                        (str(left.path), str(right.path), signature, json.dumps(asdict(match) if match else None)))

    def decisions(self, tracks):
        by_path = {str(track.path): (i, track.digest) for i, track in enumerate(tracks)
                   if track.digest and 'File status' not in track.errors}
        decisions = {}
        for a, b, da, db, action in self.db.execute('SELECT * FROM duplicate_decisions'):
            if a in by_path and b in by_path and by_path[a][1] == da and by_path[b][1] == db:
                decisions[tuple(sorted((by_path[a][0], by_path[b][0])))] = action
        return decisions


@contextmanager
def scan_cache(path, warnings):
    """Allow a scan to finish when the on-disk cache cannot be opened."""
    try:
        cache = Cache(path)
    except (OSError, sqlite3.Error) as exc:
        warnings.append(f'Duplicate cache unavailable. Scan will run without saved review decisions: {exc}')
        cache = Cache(':memory:')
    with cache:
        yield cache


def review_decision(cache_path, left, right, action, *, identity):
    review_decisions(cache_path, ((left, right),), action, identity=identity)


def review_decisions(cache_path, pairs, action, *, identity):
    if action not in ('Keep both', 'Dismissed as not a duplicate', None):
        raise ValueError('Unknown duplicate review action.')
    with Cache(cache_path) as cache, cache.db:
        for left, right in pairs:
            first, second = sorted((left, right), key=lambda track: str(track.path))
            if action is None:
                cache.db.execute('DELETE FROM duplicate_decisions WHERE left_path=? AND right_path=?',
                                 (str(first.path), str(second.path)))
            else:
                if any(not unchanged(track, identity) or not track.digest for track in (first, second)):
                    raise ValueError('Both files must be readable and unchanged since the scan.')
                cache.db.execute('INSERT OR REPLACE INTO duplicate_decisions VALUES (?, ?, ?, ?, ?)',
                                 (str(first.path), str(second.path), first.digest, second.digest, action))

def unchanged(track, identity):
    try:
        return bool(track.identity and not track.path.is_symlink() and identity(track.path) == track.identity)
    except OSError:
        return False


def trash_candidate(result, candidate, selected, *, cache_path, identity, move):
    """Move one explicitly chosen copy while protecting reviewed keepers."""
    if candidate.key not in result.candidates or selected not in candidate.key:
        raise ValueError('Select a file from a duplicate candidate first.')
    other = candidate.right if selected == candidate.left else candidate.left
    track, keeper = result.tracks[selected], result.tracks[other]
    with Cache(cache_path) as cache:
        decisions = cache.decisions(result.tracks)
    if selected in result.keepers:
        raise ValueError('This file is the selected keeper for an earlier Trash action in this scan.')
    if any(selected in pair and action == 'Keep both' for pair, action in decisions.items()):
        raise ValueError('This file was marked Keep both. Restore that pair before moving this file.')
    if not unchanged(track, identity) or not unchanged(keeper, identity):
        raise ValueError('Both copies must still be present and unchanged. Rescan the library.')
    if candidate.key in decisions:
        raise ValueError('Restore this reviewed pair before moving either file.')
    move(track.path)
    result.keepers.add(other)


def enumerate_tracks(root, extensions, *, progress, check_cancelled, identity):
    tracks, errors, excluded = [], [], []
    for folder, directories, filenames in os.walk(root, onerror=lambda error: errors.append(str(error))):
        check_cancelled()
        for directory in directories:
            path = Path(folder, directory)
            if path.is_symlink():
                excluded.append({'path': str(path), 'reason': 'Symbolic link to directory'})
        for filename in filenames:
            check_cancelled()
            path = Path(folder, filename)
            if path.suffix.casefold() not in extensions:
                continue
            track = Track(path)
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode):
                    excluded.append({'path': str(path), 'reason': 'Symbolic link or non-regular file'})
                    continue
                track.identity = identity(path)
                track.size = info.st_size
                track.created = getattr(info, 'st_birthtime', None)
                track.modified = info.st_mtime
            except OSError as exc:
                track.errors['File status'] = str(exc)
            track.name = representation(path.stem, filename=True)
            track.titles = title_representations(path.stem, filename=True)
            tracks.append(track)
        progress('Enumerating library', len(tracks), None)
    return sorted(tracks, key=lambda track: str(track.path)), errors, excluded


def duration_difference(a, b):
    return abs(a.duration - b.duration) if a.duration and b.duration else None


def text_evidence(a, b, difference, frequency, population):
    routes = [('Filename', a.name, b.name)]
    if a.tagged_name:
        routes.append(('Filename ↔ metadata', a.tagged_name, b.name))
    if b.tagged_name:
        routes.append(('Filename ↔ metadata', a.name, b.tagged_name))
    if a.tagged_name and b.tagged_name:
        routes.append(('Metadata title or credits', a.tagged_name, b.tagged_name))
    evidence, strongest, score = {}, 0, 0
    for route, left, right in routes:
        points, method, structure, title_match, artists = similarity(left, right, difference, frequency, population)
        score = max(score, points)
        close = difference is not None and difference <= 5
        near = difference is not None and difference <= 15
        tier = 0
        if title_match or points >= 85:
            tier = 3 if points >= 91 or close else 2
        elif points >= 70:
            tier = 2 if near or artists or structure else 1
        elif points >= 50 and (structure or (near and artists) or
                                (difference is not None and difference <= 5 and left.words & right.words)):
            tier = 1
        if tier:
            strongest = max(strongest, tier)
            reason = f'{points:.0f}/100 {method} similarity score'
            if structure:
                reason = f'{structure}. {reason}'
            if artists:
                reason += '. Shared artist or remixer credit'
            evidence.setdefault(route, [])
            if reason not in evidence[route]:
                evidence[route].append(reason)
    return evidence, strongest, score


def compare_pair(a, b, left, right, *, frequency, population, audio, duration_only, title=None, audio_status=()):
    difference = duration_difference(a, b)
    evidence, strong, name_score = text_evidence(a, b, difference, frequency, population)
    versions_a = a.name.versions | (a.tagged_name.versions if a.tagged_name else frozenset())
    versions_b = b.name.versions | (b.tagged_name.versions if b.tagged_name else frozenset())
    remixers_a = a.name.remixers | (a.tagged_name.remixers if a.tagged_name else frozenset())
    remixers_b = b.name.remixers | (b.tagged_name.remixers if b.tagged_name else frozenset())
    remixes_differ = remixers_a != remixers_b
    generic = {'original mix', 'extended mix', 'mix', 'version'}
    alternate = bool(remixes_differ or (versions_a ^ versions_b) - generic
                     or versions_a and versions_b and not (versions_a & versions_b))
    exact = False
    if a.digest and a.digest == b.digest:
        evidence[FILE_HASH] = ['Identical file contents (SHA-256)']
        exact = True
    if a.pcm and a.pcm == b.pcm:
        evidence[PCM_HASH] = ['Identical decoded PCM (SHA-256)']
        exact = True
    complete_audio = any(match.coverage >= .78 for match in audio)
    waveform_confirmed = False
    for match in audio:
        if isinstance(match, waveform.WaveformMatch):
            polarity = ' · opposite polarity' if match.inverted else ''
            waveform_confirmed |= match.coverage >= .90 and match.score >= 88
            evidence[match.method] = [
                f'{match.score:.0f}/100 waveform correlation score · '
                f'{match.sections} aligned sections ({match.seconds:.0f} seconds verified) from '
                f'{match.left_start:.2f}s in A and {match.right_start:.2f}s in B{polarity}']
            continue
        note = f'{match.score:.0f}/100 bit similarity score'
        time = f'{match.seconds:.1f} seconds from {match.left_start:.1f}s in A and {match.right_start:.1f}s in B'
        if match.rate != 1:
            time += f' with {match.rate:.2f}× time alignment in B'
        evidence[match.method] = [f'{note}. Matching audio over {time}']
    if not evidence and duration_only and difference is not None and difference <= 2:
        evidence['Duration only'] = ['Durations within two seconds']
    if title:
        reason = 'Identical normalized base titles' if title.score == 100 else 'Similar normalized base titles'
        evidence[BASE_TITLE] = [f'{reason} · {title.score:.1f}/100 score · '
                                f'A {title.left.source} “{title.left.normalized}” · '
                                f'B {title.right.source} “{title.right.normalized}”']
    if not evidence:
        return None
    if difference is not None:
        support = ('very close' if difference <= 2 else 'close' if difference <= 5 else
                   'consistent with a trim' if difference <= 15 else 'possible different edit' if difference <= 30 else
                   'substantially different lengths')
        evidence['Duration difference'] = [f'{difference:.2f} seconds · {support}']
    if versions_a or versions_b:
        evidence['Version labels'] = [f"A: {', '.join(sorted(versions_a)) or 'unlabeled'} · "
                                      f"B: {', '.join(sorted(versions_b)) or 'unlabeled'}"]
    if remixers_a or remixers_b:
        evidence['Version credits'] = [f"A: {', '.join(sorted(remixers_a)) or 'unlabeled'} · "
                                      f"B: {', '.join(sorted(remixers_b)) or 'unlabeled'}"]
    if alternate:
        evidence['Version comparison'] = ['Different version labels or remixer credits']
    # Recording evidence takes precedence over a matching title. Explicit
    # version conflicts still warrant review, even if much of the audio matches.
    if exact:
        tier = EXACT
    elif waveform_confirmed:
        tier = HIGH
    elif alternate and (title or strong >= 2):
        tier = POSSIBLE_ALTERNATE
    elif complete_audio:
        tier = HIGH
    elif audio:
        tier = ALTERNATE
    elif title and title.score >= 85:
        tier = SAME_TITLE
    elif title:
        tier = LIKELY if strong >= 2 else POSSIBLE
    elif strong >= 2:
        tier = LIKELY
    elif 'Duration only' in evidence:
        tier = POSSIBLE
    else:
        tier = WEAK
    return Candidate(left, right, tier, evidence, name_score, difference, tuple(audio),
                     title.score if title else None, tuple(audio_status))


def connected_groups(candidates, check_cancelled):
    parents = {}

    def find(i):
        parents.setdefault(i, i)
        while i != parents[i]:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    for left, right in candidates:
        check_cancelled()
        parents[find(right)] = find(left)
    membership = {}
    numbers = {}
    for i in sorted(parents):
        root = find(i)
        membership[i] = numbers.setdefault(root, len(numbers) + 1)
    return membership


def quality_recommendation(a, b, candidate):
    if candidate.tier not in (EXACT, HIGH):
        return 'Compare the recordings before choosing a copy. Quality alone does not establish a duplicate.'
    if candidate.tier == EXACT:
        return 'Identical contents or decoded samples. Choose based on library references, tags or location.'
    first, second = a.quality, b.quality
    if not first.get('decoded_duration') or not second.get('decoded_duration'):
        return 'Quality recommendation unavailable until both files have decoded measurements.'
    forward = audio_quality.compare_quality(first, second)
    reverse = audio_quality.compare_quality(second, first)
    improvements = ('Strong improvement', 'Likely improvement')
    if forward[0] in improvements and reverse[0] not in improvements:
        return f'B appears better. {forward[1]}'
    if reverse[0] in improvements and forward[0] not in improvements:
        return f'A appears better. {reverse[1]}'
    if (forward[0] == 'Worse candidate') != (reverse[0] == 'Worse candidate'):
        worse, reason = ('B', forward[1]) if forward[0] == 'Worse candidate' else ('A', reverse[1])
        return f'Review {worse} first. {reason}'
    return f'No clear quality preference. {forward[1]}.'


def executable_identity(path):
    info = Path(path).stat()
    return f'{path}:{info.st_size}:{info.st_mtime_ns}'


def quality_version(preset, executable):
    return f'{audio_quality.VERSION}:{preset}:{executable_identity(executable)}'


def measure_quality(track, *, cache_path, identity, tools, preset):
    """Measure a reviewed file independently of candidate detection."""
    if not track.metadata or not unchanged(track, identity):
        raise ValueError('Readable audio metadata and an unchanged file are required.')
    ffmpeg = runtime.find_executable('ffmpeg', explicit=tools.get('ffmpeg') or None)
    version = quality_version(preset, ffmpeg)
    with Cache(cache_path) as cache:
        previous = cache.get(track, QUALITY, version)
    if previous is not None:
        return previous
    with runtime.use_tools({**tools, 'ffmpeg': ffmpeg}):
        metrics = audio_quality.measure(track.path, track.metadata)
    if not unchanged(track, identity):
        raise ValueError('File changed during quality analysis. Rescan to review the current file.')
    analysis = audio_quality.assess({**metrics, 'metadata': track.metadata}, preset=preset)
    with Cache(cache_path) as cache, cache.db:
        cache.put(track, QUALITY, version, analysis)
    return analysis


def scan(root, *, cache_path, report_dir, tools, preset, quality_database, extensions, identity, digest, probe,
         canceled=lambda: False, progress=lambda *_: None, exhaustive=False, duration_only=False):
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f'Library folder does not exist: {root}')

    def check():
        if canceled():
            raise KeyboardInterrupt('Duplicate scan cancelled')
        runtime.check_cancelled()

    stats = {'mode': 'Exhaustive' if exhaustive else 'High recall (indexed acoustic alignment)',
             'title_algorithm_version': TITLE_ALGORITHM_VERSION,
             'exhaustive': exhaustive, 'duration_only_enabled': duration_only, 'dependencies': {}, 'warnings': [],
             'pair_methods_evaluated': Counter(), 'matches_by_method': Counter(), 'cache_hits': Counter()}
    found, versions = {}, {}
    for tool in ('ffprobe', 'ffmpeg', 'fpcalc'):
        try:
            executable = runtime.find_executable(tool, explicit=tools.get(tool) or None)
            version = executable_identity(executable)
            found[tool] = executable
            versions[tool] = version
        except (OSError, RuntimeError) as exc:
            stats['warnings'].append(str(exc))
    if acoustics.np is None:
        stats['warnings'].append('NumPy is missing. See Duplicate Checker setup for local acoustic analysis.')
    if fuzz is None:
        stats['warnings'].append('RapidFuzz is missing. Using the standard-library fuzzy matcher.')
    stats['dependencies'] = {**found, 'numpy': acoustics.np is not None, 'rapidfuzz': fuzz is not None}
    stats['pair_rules'] = [
        'Every distinct regular audio-file pair receives filename comparison. Available tags are cross-compared.',
        'Exhaustive base-title comparison uses filename and available tag titles before audio analysis. '
        'Artist, duration, bitrate, codec, quality and fingerprint results cannot exclude a title pair.',
        'File SHA-256 and decoded PCM SHA-256 compare across the whole library.',
        'No artist, duration, codec, format, bitrate, folder or size gate on candidate eligibility.',
        ('All available fingerprint pairs receive raw bitwise comparisons. If seeded offsets do not verify, '
         'all fixed offsets are searched. Spectral time-scale shifts use landmark offsets.' if exhaustive else
         'Acoustic index requires three shared projections within each fingerprint family. '
         'Projections common to more than max(32, 12.5% of fingerprinted tracks) are ignored. '
         'Indexed alignment uses keys occurring no more than eight times per track. '
         'It needs two temporally separated supporting projections, or three for rate changes. '
         'Use Exhaustive to search unseeded fixed offsets.'),
        'No maximum number of candidate pairs. Minimum acoustic evidence is about 12–14 seconds, '
        'or 16 seconds for a time-scale change for the original fingerprints.',
        'Waveform landmarks independently propose offsets. Two non-overlapping five-second sections must '
        'agree on the sample offset and polarity. Waveform correlation may match inverted polarity.',
    ]
    progress('Enumerating library', 0, None)
    tracks, walk_errors, excluded = enumerate_tracks(root, extensions | BASE_EXTENSIONS,
                                                     progress=progress, check_cancelled=check, identity=identity)
    stats.update(discovered=len(tracks), formats=Counter(track.path.suffix[1:].lower() for track in tracks),
                 enumeration_errors=walk_errors, excluded=excluded, possible_pairs=math.comb(len(tracks), 2))
    if walk_errors or excluded:
        stats['warnings'].append(f'{len(walk_errors)} enumeration errors and {len(excluded)} excluded paths.')

    def metadata(path):
        details = dict(probe(path))
        return details, details.pop('tags', {}) or {}

    def run_operation(track, operation, method):
        with runtime.use_tools(found), runtime.use_cancellation(canceled):
            check()
            try:
                if not unchanged(track, identity):
                    raise ValueError('File changed or could not be read.')
                value = operation(track.path, track)
                if not unchanged(track, identity):
                    raise ValueError('File changed during analysis.')
                return value, ''
            except ANALYSIS_ERRORS as exc:
                return None, str(exc) or type(exc).__name__
            except ACOUSTIC_ERRORS as exc:
                if method not in FINGERPRINT_METHODS:
                    raise
                return None, str(exc) or type(exc).__name__

    workers = min(6, max(2, (os.cpu_count() or 2) // 2))
    with scan_cache(cache_path, stats['warnings']) as cache, ThreadPoolExecutor(max_workers=workers) as pool:
        cache_write_failed = False

        def stage(label, method, version, selected, operation, apply):
            nonlocal cache_write_failed
            total = len(selected)
            progress(label, 0, total)
            for start in range(0, total, GROUP_SIZE):
                check()
                pending = []
                for track in selected[start:start + GROUP_SIZE]:
                    value = cache.get(track, method, version) if track.identity else None
                    if value is not None:
                        stats['cache_hits'][method] += 1
                        pending.append((track, value, None))
                    else:
                        pending.append((track, None, pool.submit(run_operation, track, operation, method)))
                completed = []
                for track, value, job in pending:
                    if job is not None:
                        value, error = job.result()
                        if error:
                            track.errors[method] = error
                        elif method in FINGERPRINT_METHODS:
                            value, warning = value
                            if warning:
                                track.errors[method] = warning
                        if value is not None and method not in track.errors:
                            completed.append((track, value))
                    if value is not None:
                        apply(track, value)
                # A decoder can take minutes. Hold the SQLite write lock only
                # after the batch finishes, so other scans can use the cache.
                if not cache_write_failed:
                    try:
                        with cache.db:
                            for track, value in completed:
                                cache.put(track, method, version, value)
                    except sqlite3.Error as exc:
                        cache_write_failed = True
                        stats['warnings'].append(f'Could not save duplicate measurements: {exc}')
                progress(label, min(start + GROUP_SIZE, total), total)

        def apply_metadata(track, value):
            track.metadata, track.tags = value
            if track.tags.get('title'):
                track.tagged_name = representation(track.tags.get('title', ''), track.tags.get('artist', ''),
                                                   track.tags.get('version') or track.tags.get('mix') or '')
                track.titles += title_representations(track.tags['title'], artist=track.tags.get('artist', ''))

        if 'ffprobe' in found:
            stage('Reading metadata and duration', METADATA, '2:' + versions['ffprobe'], tracks,
                  lambda path, _: metadata(path), apply_metadata)
        # Rebuild pair results on every scan. The disk cache holds only file
        # measurements and explicit review decisions.
        total_pairs = stats['possible_pairs']
        title_matches = {}
        progress('Comparing normalized titles', 0, total_pairs)
        for number, (left, right) in enumerate(combinations(range(len(tracks)), 2), 1):
            check()
            match = title_match(tracks[left].titles, tracks[right].titles)
            if match:
                title_matches[left, right] = match
            if number % 256 == 0 or number == total_pairs:
                progress('Comparing normalized titles', number, total_pairs)
        stats['pair_methods_evaluated'][BASE_TITLE] = total_pairs

        stage('Hashing file contents', FILE_HASH, '1', tracks,
              lambda path, _: digest(path), lambda track, value: setattr(track, 'digest', value))
        if 'ffmpeg' in found:
            stage('Hashing decoded audio', PCM_HASH, '1:' + versions['ffmpeg'], tracks,
                  lambda path, track: acoustics.pcm_hash(path, track.metadata),
                  lambda track, value: setattr(track, 'pcm', value))
        if acoustics.np is not None:
            for method, tool, operation in ((CHROMA, 'fpcalc', acoustics.chromaprint),
                                            (LANDMARKS, 'ffmpeg', acoustics.spectral_landmarks),
                                            (waveform.PEAKS, 'ffmpeg', waveform.landmarks)):
                if tool in found:
                    algorithm = waveform.VERSION if method == waveform.PEAKS else acoustics.VERSION
                    stage(f'Generating {method} fingerprints', method,
                          f'{algorithm}:{versions[tool]}', tracks,
                          lambda path, _: operation(path),
                          lambda track, value: track.fingerprints.update({method: value}))

        frequency = Counter(word for track in tracks
                            for word in track.name.words | (track.tagged_name.words if track.tagged_name else frozenset()))
        fingerprints = {method: {} for method in AUDIO_METHODS}
        proposals = {}
        for method, prepared in fingerprints.items():
            for i, track in enumerate(tracks):
                check()
                frames = track.fingerprints.get(method)
                if frames is None or len(frames) < acoustics.MIN_FRAMES[method]:
                    continue
                try:
                    prepared[i] = acoustics.prepare(frames)
                except ACOUSTIC_ERRORS as exc:
                    track.errors[method] = f'Could not prepare fingerprint: {exc}'
            progress(f'Indexing {method}', 0, None)
            try:
                proposals[method] = (set() if exhaustive else
                                     acoustics.indexed_pairs(prepared, check_cancelled=check))
            except ACOUSTIC_ERRORS as exc:
                stats['warnings'].append(f'Could not index {method}: {exc}')
                proposals[method] = set()
        comparison_errors = Counter()
        stats['acoustic_proposals'] = {method: len(pairs) for method, pairs in proposals.items()}
        wave_fingerprints = {i: track.fingerprints[waveform.PEAKS] for i, track in enumerate(tracks)
                             if waveform.PEAKS in track.fingerprints}
        wave_proposals = {}
        if wave_fingerprints:
            progress('Indexing waveform landmarks', 0, None)
            try:
                wave_proposals = waveform.index_offsets(wave_fingerprints, check_cancelled=check)
            except ACOUSTIC_ERRORS as exc:
                stats['warnings'].append(f'Could not index waveform landmarks: {exc}')
        stats['acoustic_proposals'][waveform.METHOD] = len(wave_proposals)
        wave_matches = {}
        evaluated = stats['pair_methods_evaluated']

        @lru_cache(maxsize=24)
        def wave_samples(index):
            track = tracks[index]
            value, error = run_operation(track, lambda path, _: waveform.decode(path), waveform.PEAKS)
            if error or value and value[1]:
                track.errors[waveform.METHOD] = error or value[1]
            return value[0] if value is not None else None

        if wave_proposals:
            progress('Verifying decoded waveform sections', 0, len(wave_proposals))
        wave_results = []
        for number, (key, offsets) in enumerate(sorted(wave_proposals.items()), 1):
            check()
            left, right = (tracks[i] for i in key)
            signature = sha256(json.dumps([waveform.VERSION, versions['ffmpeg'], left.identity,
                                           right.identity, sorted(offsets)]).encode()).hexdigest()
            cached = cache.waveform_check(left, right, signature) if left.identity and right.identity else ()
            verified = None
            if cached:
                stats['cache_hits'][waveform.METHOD] += 1
                verified, = cached
            else:
                samples = tuple(wave_samples(i) for i in key)
                if all(data is not None for data in samples):
                    evaluated[waveform.METHOD] += 1
                    try:
                        verified = waveform.verify(*samples, offsets, check_cancelled=check)
                    except ACOUSTIC_ERRORS as exc:
                        comparison_errors[waveform.METHOD] += 1
                        if comparison_errors[waveform.METHOD] == 1:
                            stats['warnings'].append(f'{waveform.METHOD} comparison failed: {exc}')
                    else:
                        if not any(waveform.METHOD in track.errors for track in (left, right)):
                            wave_results.append((left, right, signature, verified))
            if verified:
                wave_matches[key] = verified
            progress('Verifying decoded waveform sections', number, len(wave_proposals))
        if wave_results and not cache_write_failed:
            try:
                with cache.db:
                    for values in wave_results:
                        cache.put_waveform_check(*values)
            except sqlite3.Error as exc:
                stats['warnings'].append(f'Could not save waveform comparisons: {exc}')
        wave_samples.cache_clear()


        candidates = {}
        total_pairs = stats['possible_pairs']
        progress('Comparing file pairs', 0, total_pairs)
        for number, (left, right) in enumerate(combinations(range(len(tracks)), 2), 1):
            check()
            a, b = tracks[left], tracks[right]
            evaluated['Filename'] += 1
            evaluated['Filename ↔ metadata'] += int(a.tagged_name is not None or b.tagged_name is not None)
            evaluated['Metadata title or credits'] += int(a.tagged_name is not None and b.tagged_name is not None)
            evaluated[FILE_HASH] += int(bool(a.digest and b.digest))
            evaluated[PCM_HASH] += int(bool(a.pcm and b.pcm))
            evaluated['Duration only'] += int(bool(duration_only and a.duration and b.duration))
            wave_match = wave_matches.get((left, right))
            audio, audio_status = ([wave_match] if wave_match else []), []
            if (left, right) in wave_proposals and not wave_match:
                audio_status.append(f'{waveform.METHOD}: no qualifying alignment')
            for method in AUDIO_METHODS:
                values = fingerprints[method]
                if left in values and right in values:
                    evaluated[f'{method} eligible'] += 1
                    if exhaustive or (left, right) in proposals[method]:
                        evaluated[method] += 1
                        try:
                            match = acoustics.compare(values[left], values[right], method, exhaustive=exhaustive,
                                                      check_cancelled=check)
                        except ACOUSTIC_ERRORS as exc:
                            comparison_errors[method] += 1
                            if comparison_errors[method] == 1:
                                stats['warnings'].append(f'{method} comparison failed: {exc}')
                            audio_status.append(f'{method}: comparison failed')
                        else:
                            if match:
                                audio.append(match)
                            else:
                                audio_status.append(f'{method}: no qualifying alignment')
                    else:
                        audio_status.append(f'{method}: pair not selected by audio index')
                else:
                    audio_status.append(f'{method}: fingerprint unavailable or too short')
            candidate = compare_pair(a, b, left, right, frequency=frequency, population=len(tracks),
                                     audio=audio, duration_only=duration_only,
                                     title=title_matches.get((left, right)), audio_status=audio_status)
            if candidate:
                candidates[candidate.key] = candidate
                stats['matches_by_method'].update(candidate.evidence.keys())
            if number % 256 == 0 or number == total_pairs:
                progress('Comparing file pairs', number, total_pairs)

        progress('Grouping candidate pairs', 0, len(candidates))
        membership = connected_groups(candidates, check)
        progress('Grouping candidate pairs', len(candidates), len(candidates))
        quality_tracks = [tracks[i] for i in sorted(membership) if tracks[i].metadata]
        if 'ffmpeg' in found and quality_tracks:
            version = f"{audio_quality.VERSION}:{preset}:{versions['ffmpeg']}"
            for track in quality_tracks:
                check()
                previous = cache.get(track, QUALITY, version)
                if previous:
                    track.quality = previous
                    stats['cache_hits'][QUALITY] += 1
        reuse_quality(quality_database, quality_tracks, stats, preset)
        for track in tracks:
            if track.identity and not unchanged(track, identity):
                track.errors['File status'] = 'File changed during the scan. Rescan before reviewing or moving it.'
        decisions = cache.decisions(tracks)

    stats.update(
        analyzed=sum(bool(track.digest or track.metadata or track.fingerprints) for track in tracks),
        could_not_analyze=sum(not (track.digest or track.metadata or track.fingerprints) for track in tracks),
        metadata_successes=sum(bool(track.metadata) for track in tracks),
        metadata_failures=sum(not track.metadata for track in tracks),
        missing_title_tags=sum(not track.tags.get('title') for track in tracks),
        missing_durations=sum(not track.duration for track in tracks),
        file_hash_successes=sum(bool(track.digest) for track in tracks),
        pcm_hash_successes=sum(bool(track.pcm) for track in tracks),
        fingerprints={method: {'successes': len(usable), 'unavailable_or_too_short': len(tracks) - len(usable),
                               'missing_fingerprints': sum(method not in track.fingerprints for track in tracks),
                               'analysis_warnings': sum(method in track.errors for track in tracks)}
                      for method, usable in {**fingerprints, waveform.PEAKS: wave_fingerprints}.items()},
        fingerprint_comparison_errors=comparison_errors,
        quality_available_at_scan=sum(bool(track.quality) for track in tracks),
        quality_analysis='Reuse existing measurements at scan time. Analyze remaining files when a pair is opened.',
        unique_candidate_pairs=len(candidates), groups=len(set(membership.values())),
        unmatched_pairs=stats['possible_pairs'] - len(candidates),
        confidence_tiers={tier: sum(pair.tier == tier for pair in candidates.values()) for tier in TIERS},
        dismissed=sum(key in decisions for key in candidates),
        title_match_candidates=len(title_matches),
        title_only_candidates=sum(BASE_TITLE in pair.evidence and not pair.evidence.keys() & {
            'Filename', 'Filename ↔ metadata', 'Metadata title or credits', FILE_HASH, PCM_HASH,
            CHROMA, LANDMARKS, waveform.METHOD, 'Duration only'} for pair in candidates.values()),
    )
    for method in ('Filename', BASE_TITLE, 'Filename ↔ metadata', 'Metadata title or credits', FILE_HASH, PCM_HASH,
                   CHROMA, LANDMARKS, waveform.METHOD, 'Duration only'):
        stats['pair_methods_evaluated'].setdefault(method, 0)
        stats['matches_by_method'].setdefault(method, 0)
    if tracks and (stats['metadata_failures'] or stats['pcm_hash_successes'] < len(tracks)
                   or any(row['unavailable_or_too_short'] or row['analysis_warnings']
                          for row in stats['fingerprints'].values())):
        stats['warnings'].append('Some metadata or decoded audio evidence was incomplete. See the per-file report.')
    result = ScanResult(root, tracks, candidates, membership, decisions, stats)
    if report_dir is not None:
        try:
            result.report = write_report(result, report_dir)
        except (OSError, ValueError) as exc:
            stats['warnings'].append(f'Could not write duplicate report: {exc}')
    return result


def reuse_quality(database, tracks, stats, preset):
    """Read previously measured quality without initializing or writing the download database."""
    if not tracks or database is None or not Path(database).is_file():
        return
    by_identity = {track.identity: track for track in tracks if track.identity and not track.quality}
    by_path = {str(track.path): track for track in tracks}
    try:
        with closing(sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            identities = list(by_identity)
            for start in range(0, len(identities), 400):
                ids = identities[start:start + 400]
                placeholders = ','.join('?' for _ in ids)
                for identity, payload in db.execute(
                        f'SELECT identity,payload FROM audio_measurements WHERE version=? AND identity IN ({placeholders})',
                        (audio_quality.VERSION, *ids)):
                    measured = json.loads(payload)
                    if measured.get('decoded_duration'):
                        track = by_identity[identity]
                        track.quality = audio_quality.assess({**measured, 'metadata': track.metadata}, preset=preset)
                        stats['cache_hits']['Existing quality measurements'] += 1
            for path, date in db.execute("SELECT output_file,MAX(created_at) FROM events WHERE output_file IS NOT NULL "
                                         "AND status='PASS_BASIC_SCREEN' GROUP BY output_file"):
                if path in by_path:
                    by_path[path].downloaded = date or ''
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='published_audio_quality'").fetchone():
                paths = list(by_path)
                for start in range(0, len(paths), 400):
                    batch = paths[start:start + 400]
                    placeholders = ','.join('?' for _ in batch)
                    for path, identity, payload in db.execute(
                            f'SELECT path,identity,payload FROM published_audio_quality WHERE path IN ({placeholders})', batch):
                        track = by_path[path]
                        if identity != track.identity:
                            continue
                        measurements = json.loads(payload).get('measurements') or ()
                        encoding = (measurements[-1].get('encoding') or {}) if measurements else {}
                        if encoding.get('mode') == 'lossy source' and encoding.get('source_kbps'):
                            track.quality['estimated_source_kbps'] = encoding['source_kbps']
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error) as exc:
        stats['warnings'].append(f'Could not read existing quality history: {exc}')


def write_report(result, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f'duplicate_scan_{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}.json'
    temporary = path.with_suffix('.tmp')
    data = {**result.stats, 'root': str(result.root),
            'files': [{'path': str(track.path), 'metadata': track.metadata, 'tags': track.tags,
                       'normalized_titles': [asdict(title) for title in track.titles],
                       'errors': track.errors, 'fingerprints': {key: len(fp) for key, fp in track.fingerprints.items()},
                       'file_hash_available': bool(track.digest), 'pcm_hash_available': bool(track.pcm)}
                      for track in result.tracks],
            'pairs': [{**asdict(pair), 'left': str(result.tracks[pair.left].path),
                       'right': str(result.tracks[pair.right].path), 'group': result.groups[pair.left],
                       'decision': result.decisions.get(pair.key)} for pair in result.candidates.values()]}
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()
    return path
