"""Local decoded-audio fingerprints and offset-tolerant bitwise comparisons."""

from dataclasses import dataclass
import json
import re

import dj_sync_runtime as runtime

try:
    import numpy as np
except ImportError:
    np = None

VERSION = 1
FRAME_SECONDS = {'Chromaprint': 1365 / 11025, 'Spectral landmarks': 1024 / 8000}
MIN_FRAMES = {'Chromaprint': 96, 'Spectral landmarks': 112}
MIN_SCORE = {'Chromaprint': .78, 'Spectral landmarks': .83}
RATES = (1, .99, 1.01, .98, 1.02, .97, 1.03)
# Each projection uses complementary subsets of two frames separated in time.
# These are alignment seeds. The verifier scores all 32 bits of every frame.
PROJECTIONS = ((0x3333000F, 0x0F333300), (0xCCCC00F0, 0xF0CCCC00), (0x00FF0F00, 0x000FF0F0))
LAG = 5


@dataclass(frozen=True)
class AudioMatch:
    method: str
    score: float
    left_start: float
    right_start: float
    seconds: float
    rate: float
    coverage: float


def chromaprint(path):
    process = runtime.run_command(['fpcalc', '-algorithm', '2', '-length', '0', '-raw', '-json', str(path)],
                                  capture_output=True, text=True, timeout=600)
    try:
        data = json.loads(process.stdout)
        values = data['fingerprint']
        if isinstance(values, str):
            values = values.split(',')
        frames = np.asarray([int(value) & 0xFFFFFFFF for value in values], dtype='<u4')
        if not frames.size:
            raise ValueError('no frames')
    except (ValueError, KeyError, TypeError):
        raise ValueError(process.stderr.strip()[-350:] or 'fpcalc returned no fingerprint') from None
    if process.returncode or process.stderr.strip():
        # fpcalc can return usable frames even if the decoder reports a read error.
        return frames, process.stderr.strip()[-350:] or f'fpcalc exited with status {process.returncode}'
    return frames, ''


def pcm_hash(path, metadata):
    # Canonical floating-point PCM preserves native sample rate, channel count and
    # source precision through 32-bit integer or 64-bit floating-point PCM.
    rate, channels = metadata.get('sample_rate'), metadata.get('channels')
    known_layout = bool(rate and channels)
    process = runtime.run_command(['ffmpeg', '-nostdin', '-nostats', '-v', 'error' if known_layout else 'info',
                                   '-xerror', '-i', str(path), '-map', '0:a:0', '-c:a', 'pcm_f64le', '-f', 'hash',
                                   '-hash', 'sha256', '-'], capture_output=True, text=True, timeout=600)
    digest = re.fullmatch(r'SHA256=([a-f0-9]{64})', process.stdout.strip())
    if process.returncode or not digest:
        raise ValueError(process.stderr.strip()[-350:] or 'Decoded PCM hash unavailable')
    if not known_layout:
        layout = re.search(r'Audio: pcm_f64le, (\d+) Hz, ([^,]+),',
                           process.stderr.partition('Output #0')[2])
        if not layout:
            raise ValueError('Decoded sample rate or channel layout unavailable')
        rate, description = layout.groups()
        channels = {'mono': 1, 'stereo': 2}.get(description)
        if channels is None:
            explicit_channels = re.match(r'(\d+) channels?', description)
            surround = re.match(r'(\d+)\.(\d+)(?:\.(\d+))?', description)
            if explicit_channels:
                channels = explicit_channels[1]
            elif surround:
                channels = sum(int(part) for part in surround.groups() if part)
            else:
                channels = description
    return f'{rate}:{channels}:{digest[1]}'


def spectral_landmarks(path):
    """Derive time-local spectral contrast and change descriptors from mono PCM."""
    decoded = runtime.run_command(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(path),
                                   '-map', '0:a:0', '-ac', '1', '-ar', '8000', '-c:a', 'pcm_s16le',
                                   '-f', 's16le', '-'], capture_output=True, timeout=600)
    error = decoded.stderr.decode('utf-8', errors='replace').strip()[-350:]
    if decoded.returncode or len(decoded.stdout) < 4096:
        raise ValueError(error or 'Insufficient decoded audio for spectral landmarks')
    signal = np.frombuffer(decoded.stdout, dtype='<i2')
    frames = np.lib.stride_tricks.sliding_window_view(signal, 2048)[::1024]
    # Integrate broad, log-spaced frequency bands. Relative band changes are
    # insensitive to gain and more tolerant of small pitch shifts than FFT bins.
    edges = np.geomspace(24, 910, 25).astype(int)
    window = np.hanning(2048)
    bands = []
    for start in range(0, len(frames), 512):
        runtime.check_cancelled()
        power = np.abs(np.fft.rfft(frames[start:start + 512] * window)) ** 2
        bands.append(np.log(np.add.reduceat(power, edges, axis=1)[:, :-1] + 1))
    band = np.concatenate(bands)
    shape = band[:, 4:20] - (band[:, 1:17] + band[:, 7:23]) / 2
    delta = band[2:, 4:20] - band[:-2, 4:20]
    temporal = delta - np.median(delta, axis=1, keepdims=True)
    bits = np.concatenate((shape[:-2] > 0, temporal > 0), axis=1)
    words = np.packbits(bits, axis=1, bitorder='little').copy().view('<u4').ravel()
    # Descriptors for silence have no discriminative value.
    words[band[:-2].max(axis=1) < 12] = 0
    return words, error


def mask_constant_runs(frames):
    """Suppress extended silence and steady descriptors before aligning audio."""
    boundaries = np.r_[0, np.flatnonzero(frames[1:] != frames[:-1]) + 1, len(frames)]
    stable = np.flatnonzero(np.diff(boundaries) >= 8)
    if not stable.size:
        return frames
    masked = frames.copy()
    for i in stable:
        masked[boundaries[i]:boundaries[i + 1]] = 0
    return masked


def projection(frames, masks):
    a, b = masks
    return (frames[:-LAG].astype(np.uint64) & a) << 32 | (frames[LAG:] & b)


def lookups(keys, queries):
    """Expand all query hits in sorted keys and report query/key positions."""
    starts = np.searchsorted(keys, queries, side='left')
    lengths = np.searchsorted(keys, queries, side='right') - starts
    indices = np.repeat(np.arange(len(queries)), lengths)
    offsets = np.arange(len(indices)) - np.repeat(np.cumsum(lengths) - lengths, lengths)
    return indices, starts[indices] + offsets


@dataclass(frozen=True)
class Projection:
    keys: object
    positions: object
    unique_keys: object


@dataclass(frozen=True)
class Fingerprint:
    frames: object
    projections: tuple


def prepare(frames):
    frames = mask_constant_runs(frames)
    bands = []
    for masks in PROJECTIONS:
        queries = projection(frames, masks)
        order = np.argsort(queries)
        ordered = queries[order]
        keys, counts = np.unique(ordered, return_counts=True)
        usable = np.repeat((keys != 0) & (counts <= 8), counts)
        bands.append(Projection(ordered[usable], order[usable], keys))
    return Fingerprint(frames, tuple(bands))


def indexed_pairs(fingerprints, *, check_cancelled):
    """Find promising file pairs independent of names, durations and formats."""
    if not fingerprints:
        return set()
    counts = {}
    numbers = sorted(fingerprints)
    for band in range(len(PROJECTIONS)):
        check_cancelled()
        slots = {i: fingerprints[i].projections[band].unique_keys for i in numbers}
        keys = np.concatenate(list(slots.values()))
        ids = np.repeat(numbers, [len(slots[i]) for i in numbers])
        order = np.argsort(keys)
        keys, ids = keys[order], ids[order]
        unique, multiplicity = np.unique(keys, return_counts=True)
        # Frequent keys are common music patterns or silence. The all-offset
        # exhaustive mode supplies the alternative for pairs missed here.
        usable = (unique != 0) & (multiplicity <= max(32, len(numbers) // 8))
        for i, queries in slots.items():
            check_cancelled()
            queries = queries[usable[np.searchsorted(unique, queries)]]
            _, matching = lookups(keys, queries)
            higher = ids[matching]
            others, votes = np.unique(higher[higher > i], return_counts=True)
            for other, votes_for_pair in zip(others.tolist(), votes.tolist()):
                pair = (i, other)
                counts[pair] = counts.get(pair, 0) + votes_for_pair
    return {pair for pair, count in counts.items() if count >= 3}


def alignment_seeds(left, right):
    positions = []
    for a, b in zip(left.projections, right.projections):
        i, j = lookups(b.keys, a.keys)
        if i.size:
            positions.append((a.positions[i], b.positions[j]))
    if not positions:
        return np.empty(0, dtype=int), np.empty(0, dtype=int)
    return tuple(np.concatenate(values) for values in zip(*positions))


def window_scores(left, right, width):
    differences = left ^ right
    if hasattr(np, 'bitwise_count'):
        errors = np.bitwise_count(differences)
    else:
        # NumPy 1.x can still score the same bits without a 32-bit popcount.
        byte_counts = np.array([int.bit_count(i) for i in range(256)], dtype=np.uint8)
        octets = differences.view(np.uint8).reshape(*differences.shape, 4)
        errors = byte_counts[octets].sum(axis=-1, dtype=np.uint8)
    # A constant/near-silent fingerprint should not confirm a recording.
    valid = (left != 0) & (right != 0)
    errors = np.where(valid, errors, 16)
    sums = np.cumsum(errors, axis=-1, dtype=np.int32)
    sums[..., width:] = sums[..., width:] - sums[..., :-width]
    return 1 - sums[..., width - 1:] / (32 * width)


def summarize(left, right, a, b, match_type, rate):
    # Drift shifts spectral energy between bands. Require longer evidence and
    # multiple alignment votes for this slightly more tolerant comparison.
    width = MIN_FRAMES[match_type] if rate == 1 else 128
    minimum = MIN_SCORE[match_type] if rate == 1 else .80
    if len(a) < width:
        return None
    scores = window_scores(left[a], right[b], width)
    good = np.flatnonzero(scores >= minimum)
    if not good.size:
        return None
    # Find the longest contiguous run supported by overlapping windows.
    runs = np.split(good, np.flatnonzero(np.diff(good) > 1) + 1)
    def strength(section):
        return len(section), scores[section].mean()

    best = max(runs, key=strength)

    def recording_match(run):
        start, end = run[0], run[-1] + width
        if (np.unique(left[a[start:end]]).size < width // 3
                or np.unique(right[b[start:end]]).size < width // 3):
            return None
        step = FRAME_SECONDS[match_type]
        return AudioMatch(match_type, float(scores[run].mean() * 100), float(a[start] * step),
                          float(b[start] * step), (end - start) * step, rate,
                          (end - start) / max(len(left), len(right)))

    if match := recording_match(best):
        return match
    # A long, repetitive section can score well and fail the diversity test.
    # Try the remaining sections at this offset before discarding the pair.
    for run in sorted((run for run in runs if run is not best), key=strength, reverse=True):
        if match := recording_match(run):
            return match
    return None


def coordinates(left_length, right_length, offset, rate):
    a = np.arange(max(0, int(-offset / rate) - 1), min(left_length, int((right_length - offset) / rate) + 1))
    b = np.rint(a * rate).astype(int) + offset
    valid = (b >= 0) & (b < right_length)
    return a[valid], b[valid]


def qualifying_offsets(left, right, offsets, width, minimum, rate, *, check_cancelled):
    """Check alignments in bounded-memory batches before collecting intervals."""
    if min(len(left), len(right)) < width:
        return
    axis = np.rint(np.arange(len(left)) * rate).astype(int)
    for start in range(0, len(offsets), 48):
        check_cancelled()
        batch_offsets = offsets[start:start + 48]
        positions = axis[None, :] + batch_offsets[:, None]
        valid = (positions >= 0) & (positions < len(right))
        # Invalidate even a single out-of-range frame in a scored window.
        batch = np.where(valid, right[np.clip(positions, 0, len(right) - 1)], 0)
        scores = window_scores(left, batch, width)
        usable = valid[:, :-width + 1] & valid[:, width - 1:]
        yield from batch_offsets[np.any((scores >= minimum) & usable, axis=1)].tolist()


def proposed_offsets(i, j, rate):
    if not i.size:
        return np.empty(0, dtype=int)
    deltas = j - np.rint(i * rate).astype(int)
    first = deltas.min()
    buckets = deltas - first
    votes = np.bincount(buckets)
    # Multiple projections of one frame do not establish a stable offset.
    earliest = np.full(votes.size, i.max(), dtype=int)
    latest = np.zeros(votes.size, dtype=int)
    np.minimum.at(earliest, buckets, i)
    np.maximum.at(latest, buckets, i)
    required = 2 if rate == 1 else 3
    return np.flatnonzero((votes >= required) & (latest - earliest >= 6)) + first


def compare(left, right, method, *, exhaustive=False, check_cancelled=runtime.check_cancelled):
    left = left if isinstance(left, Fingerprint) else prepare(left)
    right = right if isinstance(right, Fingerprint) else prepare(right)
    if min(len(left.frames), len(right.frames)) < MIN_FRAMES[method]:
        return None
    i, j = alignment_seeds(left, right)
    left, right = left.frames, right.frames
    if i.size < 2 and not exhaustive:
        return None
    best = None
    # The secondary descriptors also test constrained time-scale changes.
    rates = RATES if method == 'Spectral landmarks' else (1,)
    for rate in rates:
        check_cancelled()
        offsets = proposed_offsets(i, j, rate)
        width = MIN_FRAMES[method] if rate == 1 else 128
        minimum = MIN_SCORE[method] if rate == 1 else .80
        if len(offsets) > 20:
            offsets_to_verify = qualifying_offsets(left, right, offsets, width, minimum, rate,
                                                    check_cancelled=check_cancelled)
        else:
            offsets_to_verify = offsets
        for offset in offsets_to_verify:
            a, b = coordinates(len(left), len(right), offset, rate)
            match = summarize(left, right, a, b, method, rate)
            if match and (best is None or (match.seconds, match.score) > (best.seconds, best.score)):
                best = match
        if rate == 1 and exhaustive and best is None:
            all_offsets = np.arange(width - len(left), len(right) - width + 1)
            untested = np.setdiff1d(all_offsets, offsets, assume_unique=True)
            for offset in qualifying_offsets(left, right, untested, width, minimum, 1, check_cancelled=check_cancelled):
                a, b = coordinates(len(left), len(right), offset, 1)
                match = summarize(left, right, a, b, method, 1)
                if match and (best is None or (match.seconds, match.score) > (best.seconds, best.score)):
                    best = match
        if best and best.coverage >= .92:
            break
    return best
