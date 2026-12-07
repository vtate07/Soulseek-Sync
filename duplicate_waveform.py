"""Local, polarity insensitive waveform checks for duplicate audio."""

from collections import defaultdict
from dataclasses import dataclass

import dj_sync_runtime as runtime
from duplicate_audio import np

METHOD = 'Waveform alignment'
PEAKS = 'Waveform landmarks'
VERSION = 1
RATE = 4096
FRAME = 2048
HOP = 512


@dataclass(frozen=True)
class WaveformMatch:
    score: float
    left_start: float
    right_start: float
    seconds: float
    coverage: float
    sections: int
    inverted: bool
    method: str = METHOD


def decode(path):
    decoded = runtime.run_command([
        'ffmpeg', '-nostdin', '-v', 'error', '-i', str(path), '-map', '0:a:0',
        '-ac', '1', '-ar', str(RATE), '-c:a', 'pcm_s16le', '-f', 's16le', '-',
    ], capture_output=True, timeout=600)
    error = decoded.stderr.decode(errors='replace').strip()[-350:]
    if decoded.returncode or len(decoded.stdout) < FRAME * 2:
        raise ValueError(error or 'Insufficient decoded audio for waveform analysis')
    return np.frombuffer(decoded.stdout, dtype='<i2'), error


def landmarks(path):
    """Store only packed pairs of prominent frequencies from the decoded audio."""
    samples, error = decode(path)
    frames = np.lib.stride_tricks.sliding_window_view(samples, FRAME)[::HOP]
    window = np.hanning(FRAME)
    packed = []
    for start in range(0, len(frames), 256):
        runtime.check_cancelled()
        fft = np.abs(np.fft.rfft(frames[start:start + 256] * window, axis=1))
        power = fft[:, 1:].reshape(len(fft), 256, 4).max(axis=2)
        log = np.log1p(power)
        padded = np.pad(log, ((0, 0), (2, 2)), mode='edge')
        prominence = log - .5 * (padded[:, :256] + padded[:, 4:])
        prominence[:, :4] = -100
        prominence[power < 1000] = -100
        first = prominence.argmax(axis=1)
        prominence[np.abs(np.arange(256) - first[:, None]) <= 2] = -100
        second = prominence.argmax(axis=1)
        useful = (prominence.max(axis=1) > 0) & (power.max(axis=1) > 10000)
        packed.append(np.where(useful, (first | second << 8) + 1, 0).astype('<u4'))
    return np.concatenate(packed), error


def events(frames):
    packed = np.maximum(frames, 1) - 1
    a, b = packed & 255, packed >> 8
    here = np.minimum(a, b) | np.maximum(a, b) << 8
    slots = []
    for lag in (4, 8, 13):
        times = np.flatnonzero((frames[:-lag] != 0) & (frames[lag:] != 0)).astype(np.int32)
        for later in (a, b):
            slots.append((here[times] | later[times + lag] << 16 | lag << 24, times))
    return tuple(np.concatenate(values) for values in zip(*slots))


def index_offsets(fingerprints, *, check_cancelled):
    """Find shared offsets independently of titles or the older audio indexes."""
    if not fingerprints:
        return {}
    parts = {index: events(frames) for index, frames in fingerprints.items()}
    keys = np.concatenate([value[0] for value in parts.values()])
    if not keys.size:
        return {}
    times = np.concatenate([value[1] for value in parts.values()])
    slots = np.repeat(list(parts), [len(value[0]) for value in parts.values()])
    order = keys.argsort()
    keys, times, slots = keys[order], times[order], slots[order]
    zero = int(times.max()) + 1
    stride = 2 * zero
    voted = defaultdict(list)
    for index, (query, positions) in parts.items():
        check_cancelled()
        starts = np.searchsorted(keys, query)
        counts = np.searchsorted(keys, query, side='right') - starts
        # Dense keys usually describe repetitive beats rather than a recording.
        useful = (counts >= 2) & (counts <= 48)
        starts, counts, positions = starts[useful], counts[useful], positions[useful]
        hits = np.repeat(starts, counts) + np.arange(counts.sum()) - np.repeat(np.cumsum(counts) - counts, counts)
        higher = slots[hits] > index
        origin = np.repeat(positions, counts)[higher]
        delta = times[hits[higher]] - origin
        encoded = slots[hits[higher]] * stride + delta + zero
        values, groups, votes = np.unique(encoded, return_inverse=True, return_counts=True)
        first = np.full(len(values), zero, dtype=np.int32)
        last = np.zeros(len(values), dtype=np.int32)
        np.minimum.at(first, groups, origin)
        np.maximum.at(last, groups, origin)
        for slot in np.flatnonzero(votes >= 12):
            other, offset = divmod(int(values[slot]), stride)
            voted[index, other].append((int(votes[slot]), (offset - zero) * HOP,
                                        int(first[slot]) * HOP, int(last[slot]) * HOP))
    return voted


def correlate(probe, search):
    """Pearson r for every sample offset of differentiated audio."""
    left = np.diff(probe.astype(np.float64))
    right = np.diff(search.astype(np.float64))
    if len(right) < len(left) or not len(left):
        return None
    left -= left.mean()
    power = np.dot(left, left)
    if power < 100 * len(left):
        return None
    size = 1 << (len(left) + len(right) - 1).bit_length()
    product = np.fft.rfft(left[::-1], size) * np.fft.rfft(right, size)
    covariance = np.fft.irfft(product, size)[len(left) - 1:len(right)]
    squares = np.r_[0., np.cumsum(right * right)]
    sums = np.r_[0., np.cumsum(right)]
    n = len(left)
    variance = squares[n:] - squares[:-n] - (sums[n:] - sums[:-n]) ** 2 / n
    scores = covariance / np.sqrt(power * np.maximum(variance, 1))
    position = int(np.argmax(np.abs(scores)))
    return position, float(np.clip(scores[position], -1, 1))


def verify(left, right, offsets, *, check_cancelled):
    """Confirm coherent sample offsets using sections spread across the overlap."""
    width = 5 * RATE
    matches = []
    tried = []
    for _, estimate, anchor_first, anchor_last in sorted(offsets, reverse=True):
        if any(abs(estimate - seen) <= 2 * HOP for seen in tried):
            continue
        tried.append(estimate)
        low = max(0, -estimate)
        high = min(len(left), len(right) - estimate) - width
        if high < low:
            continue
        # Sample the shared span rather than limiting analysis to the intro.
        count = min(24, max(1, (high - low) // width + 1))
        survey = set(np.linspace(low, high, count, dtype=int))
        # Cover the area where the independent fingerprints found evidence,
        # even if it is only a short passage inside two long arrangements.
        local = np.clip([anchor_first - HOP, anchor_first + width - HOP,
                         anchor_last - width, anchor_last - 2 * width], low, high)
        hits = defaultdict(list)
        for start in sorted(survey.union(local)):
            check_cancelled()
            begin = max(0, start + estimate - RATE // 2)
            end = min(len(right), start + estimate + width + RATE // 2)
            found = correlate(left[start:start + width], right[begin:end])
            if not found:
                continue
            shift, score = found
            if abs(score) >= .72:
                actual = int(begin + shift - start)
                hits[score < 0].append((int(start), actual, score))
        for inverted, aligned in hits.items():
            for anchor in {offset for _, offset, _ in aligned}:
                consistent = [(x, y, r) for x, y, r in aligned if abs(y - anchor) <= 3]
                # Two non-overlapping sections with the same sample offset
                # distinguish shared audio from a coincidental beat or tone.
                if len(consistent) < 2 or consistent[-1][0] - consistent[0][0] < width:
                    continue
                disjoint = []
                for section in consistent:
                    if not disjoint or section[0] >= disjoint[-1][0] + width:
                        disjoint.append(section)
                first, offset, _ = disjoint[0]
                span = min(len(left) - max(0, -offset), len(right) - max(0, offset))
                surveyed = sum(x in survey for x, _, _ in consistent)
                sampled = len(disjoint) * width
                coverage = max(sampled, surveyed / count * span) / max(len(left), len(right))
                matches.append(WaveformMatch(
                    100 * sum(abs(r) for _, _, r in disjoint) / len(disjoint),
                    first / RATE, (first + offset) / RATE, sampled / RATE,
                    coverage, len(disjoint), inverted))
    return max(matches, key=lambda match: (match.coverage, match.score), default=None)
