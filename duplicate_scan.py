"""Read-only library analysis, pair evidence, and persistent review decisions."""

from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import datetime
from itertools import combinations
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
from duplicate_names import Name, representation, similarity, fuzz

EXACT = 'Exact duplicate'
HIGH = 'High-confidence duplicate'
LIKELY = 'Likely duplicate'
POSSIBLE = 'Possible duplicate'
ALTERNATE = 'Alternate version or partial audio match'
TIERS = (EXACT, HIGH, LIKELY, POSSIBLE, ALTERNATE)
FILE_HASH, PCM_HASH, METADATA, CHROMA, LANDMARKS = (
    'File hash', 'Decoded PCM hash', 'Metadata', 'Chromaprint', 'Spectral landmarks')
BASE_EXTENSIONS = {'.aac', '.ac3', '.aif', '.aifc', '.aiff', '.alac', '.ape', '.au', '.caf', '.dff',
                   '.dsf', '.eac3', '.flac', '.m4a', '.m4b', '.mka', '.mp2', '.mp3', '.mp4', '.mpc',
                   '.oga', '.ogg', '.opus', '.ra', '.spx', '.tak', '.tta', '.wav', '.wave',
                   '.webm', '.wma', '.wv'}
AUDIO_METHODS = (CHROMA, LANDMARKS)
QUALITY = 'Quality'
ANALYSIS_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)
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
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS duplicate_measurements (
                path TEXT, method TEXT, identity TEXT, version TEXT, payload BLOB,
                PRIMARY KEY (path, method)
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
            if method in AUDIO_METHODS:
                return acoustics.np.frombuffer(payload, dtype='<u4')
            return json.loads(payload)
        except (ValueError, zlib.error):
            return None

    def put(self, track, method, version, value):
        payload = value.tobytes() if method in AUDIO_METHODS else json.dumps(value).encode()
        self.db.execute('INSERT OR REPLACE INTO duplicate_measurements VALUES (?, ?, ?, ?, ?)',
                        (str(track.path), method, track.identity, version, zlib.compress(payload, level=1)))

    def decisions(self, tracks):
        by_path = {str(track.path): (i, track.digest) for i, track in enumerate(tracks) if track.digest}
        decisions = {}
        for a, b, da, db, action in self.db.execute('SELECT * FROM duplicate_decisions'):
            if a in by_path and b in by_path and by_path[a][1] == da and by_path[b][1] == db:
                decisions[tuple(sorted((by_path[a][0], by_path[b][0])))] = action
        return decisions


def review_decision(cache_path, left, right, action, *, identity):
    if action not in ('Keep both', 'Dismissed as not a duplicate', None):
        raise ValueError('Unknown duplicate review action.')
    first, second = sorted((left, right), key=lambda track: str(track.path))
    with Cache(cache_path) as cache, cache.db:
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


def compare_pair(a, b, left, right, *, frequency, population, audio, duration_only):
    difference = duration_difference(a, b)
    evidence, strong, name_score = text_evidence(a, b, difference, frequency, population)
    versions_a = a.name.versions | (a.tagged_name.versions if a.tagged_name else frozenset())
    versions_b = b.name.versions | (b.tagged_name.versions if b.tagged_name else frozenset())
    remixes_differ = bool(a.name.remixers and b.name.remixers and not (a.name.remixers & b.name.remixers))
    alternate = bool((versions_a and versions_b and not (versions_a & versions_b)) or remixes_differ)
    exact = False
    if a.digest and a.digest == b.digest:
        evidence[FILE_HASH] = ['Identical file contents (SHA-256)']
        exact = True
    if a.pcm and a.pcm == b.pcm:
        evidence[PCM_HASH] = ['Identical decoded PCM (SHA-256)']
        exact = True
    complete_audio = any(match.coverage >= .78 for match in audio)
    for match in audio:
        note = f'{match.score:.0f}/100 bit similarity score'
        time = f'{match.seconds:.1f} seconds from {match.left_start:.1f}s in A and {match.right_start:.1f}s in B'
        if match.rate != 1:
            time += f' with {match.rate:.2f}× time alignment in B'
        evidence[match.method] = [f'{note}. Matching audio over {time}']
    if not evidence and duration_only and difference is not None and difference <= 2:
        evidence['Duration only'] = ['Durations within two seconds']
        strong = 1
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
    if alternate:
        evidence['Version comparison'] = ['Different version labels or remixer credits']
    duration_trim = difference is not None and difference > 15 and not complete_audio
    tier = (EXACT if exact else HIGH if complete_audio else ALTERNATE if audio or alternate or
            (duration_trim and strong >= 2) else (POSSIBLE, POSSIBLE, LIKELY, HIGH)[strong])
    return Candidate(left, right, tier, evidence, name_score, difference, tuple(audio))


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
    first, second = a.quality, b.quality
    if not first.get('decoded_duration') or not second.get('decoded_duration'):
        return 'Quality recommendation unavailable until both files have decoded measurements.'
    if candidate.tier == EXACT:
        return 'Identical contents or decoded samples. Choose based on library references, tags or location.'
    lead = 'For the shared recording, ' if candidate.tier == ALTERNATE else ''
    forward = audio_quality.compare_quality(first, second)
    reverse = audio_quality.compare_quality(second, first)
    improvements = ('Strong improvement', 'Likely improvement')
    if forward[0] in improvements and reverse[0] not in improvements:
        return f'{lead}B appears better. {forward[1]}'
    if reverse[0] in improvements and forward[0] not in improvements:
        return f'{lead}A appears better. {reverse[1]}'
    if (forward[0] == 'Worse candidate') != (reverse[0] == 'Worse candidate'):
        worse, reason = ('B', forward[1]) if forward[0] == 'Worse candidate' else ('A', reverse[1])
        return f'{lead}review {worse} first. {reason}'
    return f'{lead}no clear quality preference. {forward[1]}.'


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
             'exhaustive': exhaustive, 'duration_only_enabled': duration_only, 'dependencies': {}, 'warnings': [],
             'pair_methods_evaluated': Counter(), 'matches_by_method': Counter(), 'cache_hits': Counter()}
    found = {}
    for tool in ('ffprobe', 'ffmpeg', 'fpcalc'):
        try:
            found[tool] = runtime.find_executable(tool, explicit=tools.get(tool) or None)
        except RuntimeError as exc:
            stats['warnings'].append(str(exc))
    if acoustics.np is None:
        stats['warnings'].append('NumPy is missing. See Duplicate Checker setup for local acoustic analysis.')
    if fuzz is None:
        stats['warnings'].append('RapidFuzz is missing. Using the standard-library fuzzy matcher.')
    stats['dependencies'] = {**found, 'numpy': acoustics.np is not None, 'rapidfuzz': fuzz is not None}
    stats['pair_rules'] = [
        'Every distinct regular audio-file pair receives filename comparison. Available tags are cross-compared.',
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
        'or 16 seconds for a time-scale change.',
    ]
    progress('Enumerating library', 0, None)
    tracks, walk_errors, excluded = enumerate_tracks(root, extensions | BASE_EXTENSIONS,
                                                     progress=progress, check_cancelled=check, identity=identity)
    stats.update(discovered=len(tracks), formats=Counter(track.path.suffix[1:].lower() for track in tracks),
                 enumeration_errors=walk_errors, excluded=excluded, possible_pairs=math.comb(len(tracks), 2))
    if walk_errors or excluded:
        stats['warnings'].append(f'{len(walk_errors)} enumeration errors and {len(excluded)} excluded paths.')

    def tool_version(name):
        return executable_identity(found[name])

    def metadata(path):
        details = probe(path)
        return details, details.pop('tags', {})

    def run_operation(track, operation):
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
                return None, str(exc)

    workers = min(6, max(2, (os.cpu_count() or 2) // 2))
    with Cache(cache_path) as cache, ThreadPoolExecutor(max_workers=workers) as pool:
        def stage(label, method, version, selected, operation, apply):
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
                        pending.append((track, None, pool.submit(run_operation, track, operation)))
                completed = []
                for track, value, job in pending:
                    if job is not None:
                        value, error = job.result()
                        if error:
                            track.errors[method] = error
                        elif method in AUDIO_METHODS:
                            value, warning = value
                            if warning:
                                track.errors[method] = warning
                        if value is not None and method not in track.errors:
                            completed.append((track, value))
                    if value is not None:
                        apply(track, value)
                # A decoder can take minutes. Hold the SQLite write lock only
                # after the batch finishes, so other scans can use the cache.
                with cache.db:
                    for track, value in completed:
                        cache.put(track, method, version, value)
                progress(label, min(start + GROUP_SIZE, total), total)

        def apply_metadata(track, value):
            track.metadata, track.tags = value
            if track.tags.get('title'):
                track.tagged_name = representation(track.tags.get('title', ''), track.tags.get('artist', ''),
                                                   track.tags.get('version') or track.tags.get('mix') or '')

        if 'ffprobe' in found:
            stage('Reading metadata and duration', METADATA, '2:' + tool_version('ffprobe'), tracks,
                  lambda path, _: metadata(path), apply_metadata)
        stage('Hashing file contents', FILE_HASH, '1', tracks,
              lambda path, _: digest(path), lambda track, value: setattr(track, 'digest', value))
        if 'ffmpeg' in found:
            stage('Hashing decoded audio', PCM_HASH, '1:' + tool_version('ffmpeg'), tracks,
                  lambda path, track: acoustics.pcm_hash(path, track.metadata),
                  lambda track, value: setattr(track, 'pcm', value))
        if acoustics.np is not None:
            for method, tool, operation in ((CHROMA, 'fpcalc', acoustics.chromaprint),
                                            (LANDMARKS, 'ffmpeg', acoustics.spectral_landmarks)):
                if tool in found:
                    stage(f'Generating {method} fingerprints', method,
                          f'{acoustics.VERSION}:{tool_version(tool)}', tracks,
                          lambda path, _: operation(path),
                          lambda track, value: track.fingerprints.update({method: value}))

        frequency = Counter(word for track in tracks
                            for word in track.name.words | (track.tagged_name.words if track.tagged_name else frozenset()))
        fingerprints = {method: {i: acoustics.prepare(track.fingerprints[method]) for i, track in enumerate(tracks)
                                 if method in track.fingerprints and
                                 len(track.fingerprints[method]) >= acoustics.MIN_FRAMES[method]}
                        for method in AUDIO_METHODS}
        proposals = {}
        for method, fingerprints_by_index in fingerprints.items():
            progress(f'Indexing {method}', 0, None)
            proposals[method] = (set() if exhaustive else
                                 acoustics.indexed_pairs(fingerprints_by_index, check_cancelled=check))
        stats['acoustic_proposals'] = {method: len(pairs) for method, pairs in proposals.items()}

        candidates = {}
        evaluated = stats['pair_methods_evaluated']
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
            audio = []
            for method in AUDIO_METHODS:
                values = fingerprints[method]
                if left in values and right in values:
                    evaluated[f'{method} eligible'] += 1
                    if exhaustive or (left, right) in proposals[method]:
                        evaluated[method] += 1
                        match = acoustics.compare(values[left], values[right], method, exhaustive=exhaustive,
                                                  check_cancelled=check)
                        if match:
                            audio.append(match)
            candidate = compare_pair(a, b, left, right, frequency=frequency, population=len(tracks),
                                     audio=audio, duration_only=duration_only)
            if candidate:
                candidates[candidate.key] = candidate
                stats['matches_by_method'].update(candidate.evidence.keys())
            if number % 256 == 0 or number == total_pairs:
                progress('Comparing file pairs', number, total_pairs)

        progress('Grouping candidate pairs', 0, len(candidates))
        membership = connected_groups(candidates, check)
        progress('Grouping candidate pairs', len(candidates), len(candidates))
        decisions = cache.decisions(tracks)
        quality_tracks = [tracks[i] for i in sorted(membership) if tracks[i].metadata]
        if 'ffmpeg' in found and quality_tracks:
            version = quality_version(preset, found['ffmpeg'])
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
                      for method, usable in fingerprints.items()},
        quality_available_at_scan=sum(bool(track.quality) for track in tracks),
        quality_analysis='Reuse existing measurements at scan time. Analyze remaining files when a pair is opened.',
        unique_candidate_pairs=len(candidates), groups=len(set(membership.values())),
        unmatched_pairs=stats['possible_pairs'] - len(candidates),
        confidence_tiers={tier: sum(pair.tier == tier for pair in candidates.values()) for tier in TIERS},
        dismissed=sum(key in decisions for key in candidates),
    )
    for method in ('Filename', 'Filename ↔ metadata', 'Metadata title or credits', FILE_HASH, PCM_HASH,
                   CHROMA, LANDMARKS, 'Duration only'):
        stats['pair_methods_evaluated'].setdefault(method, 0)
        stats['matches_by_method'].setdefault(method, 0)
    if tracks and (stats['metadata_failures'] or stats['pcm_hash_successes'] < len(tracks)
                   or any(row['unavailable_or_too_short'] or row['analysis_warnings']
                          for row in stats['fingerprints'].values())):
        stats['warnings'].append('Some metadata or decoded audio evidence was incomplete. See the per-file report.')
    result = ScanResult(root, tracks, candidates, membership, decisions, stats)
    if report_dir is not None:
        result.report = write_report(result, report_dir)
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
    except (OSError, ValueError, sqlite3.Error) as exc:
        stats['warnings'].append(f'Could not read existing quality history: {exc}')


def write_report(result, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f'duplicate_scan_{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}.json'
    temporary = path.with_suffix('.tmp')
    data = {**result.stats, 'root': str(result.root),
            'files': [{'path': str(track.path), 'metadata': track.metadata, 'tags': track.tags,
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
