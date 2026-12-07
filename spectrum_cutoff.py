"""Measured spectral extent, not source-quality certification.

Report sharp low-pass edges below 19.5 kHz or sustained broadband support reaching
19.5 kHz and above. None means inconclusive, not a low-pass or quality verdict.
Natural instrumentation, mastering filters, and sample-rate conversion can all
produce edges; a lossy source can also retain or synthesize high frequencies.
"""

import array
import math
import statistics
import subprocess
from dj_sync_runtime import run_command
import sys


DEFAULT_CUTOFF_HZ = 19500.0
SAMPLE_RATE = 48000
FFT_SIZE = 4096
BAND_BINS = 16
BAND_HZ = SAMPLE_RATE * BAND_BINS / FFT_SIZE  # 187.5 Hz
BOUNDARY_TOLERANCE_HZ = BAND_HZ
MAX_SUPPORT_HZ = 118 * BAND_HZ  # Ignore the resampler/Nyquist transition.
SEGMENT_SECONDS = 2.0
FRAMES_PER_CHANNEL = 16
_WINDOW = tuple(0.5 - 0.5 * math.cos(2 * math.pi * i / (FFT_SIZE - 1))
                for i in range(FFT_SIZE))


try:
    import numpy as _np
except ImportError:
    _np = None

def _power_bands(samples):
    """Hann-windowed radix-2 FFT, summed into fixed-width power bands."""
    if _np is not None:
        transform = _np.fft.rfft(_np.asarray(samples) * _WINDOW)
        power = _np.abs(transform[:-1]) ** 2
        power[0] = 0
        return power.reshape(-1, BAND_BINS).sum(axis=1).tolist()
    x = [complex(value * window) for value, window in zip(samples, _WINDOW)]
    n = FFT_SIZE
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            x[i], x[j] = x[j], x[i]
    length = 2
    while length <= n:
        angle = -2 * math.pi / length
        wm = complex(math.cos(angle), math.sin(angle))
        half = length // 2
        for start in range(0, n, length):
            w = 1 + 0j
            for k in range(start, start + half):
                t = w * x[k + half]
                u = x[k]
                x[k], x[k + half] = u + t, u - t
                w *= wm
        length *= 2
    bands = [0.0] * (n // 2 // BAND_BINS)
    for k in range(1, n // 2):
        bands[k // BAND_BINS] += x[k].real ** 2 + x[k].imag ** 2
    return bands


def _edge(bands):
    """Return a sharp low edge or occupied high-band edge for one profile."""
    reference = statistics.median(bands[43:75])  # approximately 8-14 kHz
    if reference <= 1e-8 or reference < max(bands) * 1e-4:
        return None
    # Quiet broadband shelves are still support. Require 1125 Hz of adjacent
    # bands above -40 dB, rather than accepting isolated tones or deep noise.
    # The upper edge of a partially occupied band may straddle exactly 19.5 kHz.
    support = None
    last_band = int(MAX_SUPPORT_HZ / BAND_HZ)
    for i in range(math.ceil(DEFAULT_CUTOFF_HZ / BAND_HZ) - 6, last_band - 5):
        if all(p > reference * 1e-4 for p in bands[i:i + 6]):
            upper = (i + 6) * BAND_HZ
            if upper >= DEFAULT_CUTOFF_HZ:
                support = upper
    if support is not None:
        return support
    for i in range(43, math.ceil(DEFAULT_CUTOFF_HZ / BAND_HZ) + 1):
        # Leave one transition band: an edge can fall anywhere inside a band.
        before = bands[i - 5:i - 1]
        local = statistics.median(before)
        if min(before) < reference * 0.03 or local < reference * 0.1:
            continue
        # A hard edge needs a rapid >=45 dB drop, not a mastering shelf or
        # gradual rolloff, followed by a persistently deep stopband.
        floor = min(reference, local) * 10 ** (-45 / 10)
        if max(bands[i:i + 3]) > floor:
            continue
        tail = bands[i:last_band]  # stop below resampler/Nyquist transition
        if sum(p <= floor for p in tail) < 0.9 * len(tail):
            continue
        edge = (i - 0.5) * BAND_HZ
        if edge + BOUNDARY_TOLERANCE_HZ < DEFAULT_CUTOFF_HZ:
            return edge
    return None


def _ceiling(bands):
    """Measure a broad transition into a sustained stopband in one channel."""
    reference = statistics.median(bands[43:71])  # 8–13.3 kHz
    if reference <= 1e-8 or reference < max(bands) * 1e-5:
        return None
    power_db = [10 * math.log10(max(value / reference, 1e-15)) for value in bands]
    supported = []
    for i in range(54, math.ceil(DEFAULT_CUTOFF_HZ / BAND_HZ)):
        before = statistics.median(power_db[i - 9:i - 3])
        after = statistics.median(power_db[i + 3:i + 10])
        tail = power_db[i + 3:112]
        drop = before - after
        suppressed = sum(band <= before - 35 for band in tail) / len(tail)
        if before >= -24 and after <= -50 and drop >= 40 and suppressed >= .88:
            supported.append((drop, i, after))
    if not supported:
        # A gradual but deep transition can miss the sharp-edge test. Require
        # populated bands below it and broad suppression through the top band.
        for i in range(72, 99):
            before = statistics.median(power_db[i - 9:i - 3])
            tail = power_db[i + 5:112]
            after = statistics.median(tail)
            drop = before - after
            if before >= -28 and after <= -55 and drop >= 38 and max(tail) <= before - 25:
                supported.append((drop, i, after))
    if not supported:
        return None
    drop, _, after = max(supported)
    # Adjacent bins can be equally plausible within the transition width.
    edge = statistics.median(i * BAND_HZ for contrast, i, _ in supported if contrast >= drop - 3)
    return dict(edge_hz=edge, drop_db=round(drop, 1), stopband_db=round(after, 1))


def _moderate_ceiling(bands):
    """Identify a narrower shelf even when faint upper bands remain present."""
    reference = statistics.median(bands[43:71])
    if reference <= 1e-8 or reference < max(bands) * 1e-5:
        return None
    power = [10 * math.log10(max(value / reference, 1e-15)) for value in bands]
    supported = []
    for i in range(66, 93):
        before = statistics.median(power[i - 6:i - 1])
        after = statistics.median(power[i + 2:i + 8])
        tail = power[i + 3:105]
        drop = before - after
        if (before >= -28 and after <= -38 and drop >= 28 and
                sum(v <= before - 23 for v in tail) >= .78 * len(tail)):
            supported.append((drop, i, after))
    if supported:
        drop, i, after = max(supported)
        return {'edge_hz': i * BAND_HZ, 'drop_db': round(drop, 1), 'stopband_db': round(after, 1)}
    return None


def _window_ceiling(frames):
    """Measure a shelf in active frames even when treble transients lift the mean."""
    normalized = []
    for bands in frames:
        reference = statistics.median(bands[43:71])
        if reference > 1e-8 and reference > max(bands) * 1e-5:
            normalized.append([value / reference for value in bands])
    if len(normalized) < math.ceil(.6 * len(frames)):
        return None
    profile = [statistics.median(values) for values in zip(*normalized)]
    edge = _ceiling(profile) or _moderate_ceiling(profile)
    if edge:
        return edge
    # A broad slope can straddle the fine bins. Require a populated shoulder
    # and a sustained drop over multiple wider bands, even on the upper side.
    power = [10 * math.log10(max(value, 1e-15)) for value in profile]
    for i in range(74, 91):
        shoulder = statistics.median(power[i-7:i-2])
        above = statistics.median(power[i+2:i+7])
        tail = statistics.median(power[i+7:108])
        if shoulder >= -27 and shoulder - above >= 18 and shoulder - tail >= 26 and tail <= -43:
            return {'edge_hz': i * BAND_HZ, 'drop_db': shoulder - above, 'stopband_db': tail}
    return None


def sustained_ceiling(segments, *, possible=False):
    """Summarize a consistent ceiling, without inferring encoder ancestry."""
    populated = [row for row in segments if row.get('edge_hz')]
    if not populated:
        return None
    cluster = max(([row for row in populated if abs(row['edge_hz'] - center['edge_hz']) <= 2 * BAND_HZ]
                   for center in populated), key=len)
    persistent = len(cluster) >= 5 and len(cluster) >= .70 * len(segments)
    if not persistent and not (possible and len(cluster) >= max(3, math.ceil(.55 * len(segments)))):
        return None
    result = dict(edge_hz=statistics.median(row['edge_hz'] for row in cluster),
                matching=len(cluster), sampled=len(segments),
                drop_db=round(statistics.median(row['drop_db'] for row in cluster), 1),
                stopband_db=round(statistics.median(row['stopband_db'] for row in cluster), 1))
    if possible:
        result['persistent'] = persistent
    return result


def measure_spectrum(path, duration, *, ceiling_segments=None, moderate_ceiling=False):
    """Return (spectral extent in Hz, high-to-mid band ratio in dB).

    Below 19.5 kHz this is an apparent sharp low-pass edge. At/above 19.5 kHz it
    is the upper edge of contiguous occupied bands (at least 1125 Hz wide,
    above -40 dB relative to the 8-14 kHz reference), not necessarily a cutoff.
    A caller can gate on result is not None and result >= DEFAULT_CUTOFF_HZ;
    this is evidence of spectral support, never certification of provenance.

    The base measurement uses three two-second excerpts and 16 FFT frames per
    channel. If requested, ceiling evidence adds four excerpts at eight frames
    per channel, and requires continued stopband suppression across the track.
    Stereo channels are never summed for analysis. Memory is bounded to one
    stereo excerpt and its FFTs. FFmpeg has single-thread limits and a
    20-second timeout per excerpt. Failed excerpts count as inconclusive.
    At least two sampled
    positions must agree on low-pass versus high-band support, and no sampled
    position may be inconclusive (one position suffices for short clips).
    Low edges must agree within two bands;
    high support returns the minimum supported edge across measured positions.

    Resolution is 187.5 Hz, not single-Hz accuracy. High support uses occupied
    band upper edges, so a partial band straddling 19.5 kHz accepts the exact
    boundary, with nominal one-band (187.5 Hz) tolerance plus FFT/FIR leakage.
    This also means near-boundary cutoffs cannot be strictly distinguished.
    Sharp low edges keep a one-band margin below 19.5 kHz; ambiguous edges with
    neither confident low-pass nor boundary support return None. High results
    are capped at MAX_SUPPORT_HZ (22125 Hz), not an estimate of Nyquist cutoff.
    """
    try:
        duration = float(duration)
    except (TypeError, ValueError, OverflowError):
        return None, None
    if not math.isfinite(duration) or duration < FFT_SIZE / SAMPLE_RATE:
        return None, None
    limit = max(0.0, duration - SEGMENT_SECONDS)
    positions = {min(limit, duration * f) for f in (0.12, 0.48, 0.80)}
    extra = ({min(limit, duration * f) for f in (0.05, 0.24, 0.64, 0.94)}
             if ceiling_segments is not None else set())
    edges, energy = [], []
    for position in sorted(positions | extra):
        segment = {'position_s': round(position, 2)}
        if ceiling_segments is not None:
            ceiling_segments.append(segment)
        command = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
                   "-threads", "1", "-filter_threads", "1",
                   "-filter_complex_threads", "1", "-ss", str(position),
                   "-i", str(path), "-t", str(min(SEGMENT_SECONDS, duration)),
                   "-map", "0:a:0", "-vn", "-sn", "-dn", "-ac", "2",
                   "-ar", str(SAMPLE_RATE), "-threads", "1",
                   "-c:a", "pcm_f32le", "-f", "f32le", "pipe:1"]
        try:
            result = run_command(command, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=20,
                                    check=False)
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
        if result.returncode or len(result.stdout) % 8:
            continue
        pcm = array.array("f")
        pcm.frombytes(result.stdout)
        if sys.byteorder != "little":
            pcm.byteswap()
        frames = len(pcm) // 2
        if frames < FFT_SIZE or any(not math.isfinite(v) for v in pcm):
            continue
        count = min(FRAMES_PER_CHANNEL if position in positions else 8, frames // FFT_SIZE)
        offsets = [round(i * (frames - FFT_SIZE) / max(1, count - 1))
                   for i in range(count)]
        position_edges, ceilings = [], []
        for channel in (0, 1):
            bands = [0.0] * (FFT_SIZE // 2 // BAND_BINS)
            frame_bands = []
            for offset in offsets:
                samples = pcm[2 * offset + channel:2 * (offset + FFT_SIZE):2]
                power = _power_bands(samples)
                if moderate_ceiling:
                    frame_bands.append(power)
                for i, value in enumerate(power):
                    bands[i] += value / count
            # Track the band ratio even when there is no measurable edge.
            mid = sum(bands[59:83])
            high = sum(bands[92:107])
            if position in positions and mid > 1e-3:
                energy.append((mid, high))
            if position in positions:
                edge = _edge(bands)
                if edge is not None:
                    position_edges.append(edge)
            if ceiling_segments is not None:
                ceilings.append(_ceiling(bands) or
                                (_window_ceiling(frame_bands) if moderate_ceiling else None))
        if position_edges:
            edges.append(max(position_edges))
        if (ceilings and all(ceilings)
                and abs(ceilings[0]['edge_hz'] - ceilings[1]['edge_hz']) <= 4 * BAND_HZ):
            segment.update(edge_hz=statistics.mean(edge['edge_hz'] for edge in ceilings),
                           drop_db=min(edge['drop_db'] for edge in ceilings),
                           stopband_db=max(edge['stopband_db'] for edge in ceilings))
    strongest = sorted(energy, reverse=True)[:6]
    ratio = (round(10 * math.log10(max(sum(high for _, high in strongest), 1e-18)
                                  / sum(mid for mid, _ in strongest)), 1) if strongest else None)
    # Require agreement across positions, not merely the two stereo channels.
    if len(edges) != len(positions):
        return None, ratio
    if min(edges) >= DEFAULT_CUTOFF_HZ:
        return float(min(edges)), ratio
    if max(edges) >= DEFAULT_CUTOFF_HZ:
        return None, ratio
    if max(edges) - min(edges) > 2 * BAND_HZ:
        return None, ratio
    return float(statistics.median(edges)), ratio


def estimate_cutoff(path, duration):
    return measure_spectrum(path, duration)[0]
