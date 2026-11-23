"""Measured spectral extent, not source-quality certification.

Report sharp low-pass edges below 18 kHz or sustained broadband support reaching
18 kHz and above. None means inconclusive, not a low-pass or quality verdict.
Natural instrumentation, mastering filters, and sample-rate conversion can all
produce edges; a lossy source can also retain or synthesize high frequencies.
"""

import array
import math
import statistics
import subprocess
from dj_sync_runtime import run_command
import sys


DEFAULT_CUTOFF_HZ = 18000.0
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


def _power_bands(samples):
    """Hann-windowed radix-2 FFT, summed into fixed-width power bands."""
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
    # The upper edge of a partially occupied band may straddle exactly 18 kHz.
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


def measure_spectrum(path, duration):
    """Return (spectral extent in Hz, high-to-mid band ratio in dB).

    Below 18 kHz this is an apparent sharp low-pass edge. At/above 18 kHz it
    is the upper edge of contiguous occupied bands (at least 1125 Hz wide,
    above -40 dB relative to the 8-14 kHz reference), not necessarily a cutoff.
    A caller can gate on result is not None and result >= DEFAULT_CUTOFF_HZ;
    this is evidence of spectral support, never certification of provenance.

    Decode at most three two-second excerpts, 16 FFT frames per channel per
    excerpt. Stereo channels are never summed for analysis. Memory is bounded
    independently of track length (one <=768 KB f32 stereo excerpt plus FFTs).
    FFmpeg has single-thread limits and a 20-second timeout per excerpt. Any
    decode failure makes the whole result inconclusive. At least two sampled
    positions must agree on low-pass versus high-band support, and no sampled
    position may be inconclusive (one position suffices for short clips).
    Low edges must agree within two bands;
    high support returns the minimum supported edge across measured positions.

    Resolution is 187.5 Hz, not single-Hz accuracy. High support uses occupied
    band upper edges, so a partial band straddling 18 kHz accepts the exact
    boundary, with nominal one-band (187.5 Hz) tolerance plus FFT/FIR leakage.
    This also means near-boundary cutoffs cannot be strictly distinguished.
    Sharp low edges keep a one-band margin below 18 kHz; ambiguous edges with
    neither confident low-pass nor boundary support return None. High results
    are capped at MAX_SUPPORT_HZ (22125 Hz), not an estimate of Nyquist cutoff.
    """
    try:
        duration = float(duration)
    except (TypeError, ValueError, OverflowError):
        return None, None
    if not math.isfinite(duration) or duration < FFT_SIZE / SAMPLE_RATE:
        return None, None
    positions = sorted({max(0.0, min(duration - SEGMENT_SECONDS, duration * f))
                        for f in (0.12, 0.48, 0.80)})
    edges, energy = [], []
    for position in positions:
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
            return None, None
        if result.returncode or len(result.stdout) % 8:
            return None, None
        pcm = array.array("f")
        pcm.frombytes(result.stdout)
        if sys.byteorder != "little":
            pcm.byteswap()
        frames = len(pcm) // 2
        if frames < FFT_SIZE or any(not math.isfinite(v) for v in pcm):
            return None, None
        count = min(FRAMES_PER_CHANNEL, frames // FFT_SIZE)
        offsets = [round(i * (frames - FFT_SIZE) / max(1, count - 1))
                   for i in range(count)]
        position_edges = []
        for channel in (0, 1):
            bands = [0.0] * (FFT_SIZE // 2 // BAND_BINS)
            for offset in offsets:
                samples = pcm[2 * offset + channel:2 * (offset + FFT_SIZE):2]
                power = _power_bands(samples)
                for i, value in enumerate(power):
                    bands[i] += value / count
            # Ignore quiet windows, and keep energy independent of edge detection.
            mid = sum(bands[59:83])
            high = sum(bands[92:107])
            if mid > 1e-3:
                energy.append((mid, high))
            edge = _edge(bands)
            if edge is not None:
                position_edges.append(edge)
        if position_edges:
            edges.append(max(position_edges))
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
