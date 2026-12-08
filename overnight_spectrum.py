"""Native-rate PCM measurements for Overnight's source-quality decisions."""
import math
import statistics
import subprocess

from dj_sync_runtime import run_command

try:
    import numpy as np
except ImportError:
    np = None


BAND_HZ = 100
FFT_SIZE = 4096
EXCERPT_SECONDS = 2.4
POSITIONS = (.05, .15, .25, .35, .45, .55, .65, .75, .85, .95)


def _db(power):
    return 10 * np.log10(np.maximum(power, 1e-16))


def _frames(pcm, rate, channels):
    audio = np.frombuffer(pcm, '<f4').reshape(-1, channels)
    if len(audio) < FFT_SIZE or not np.isfinite(audio).all():
        return None
    frames = np.lib.stride_tricks.sliding_window_view(audio.T, FFT_SIZE, axis=-1)[:, ::1024]
    window = np.hanning(FFT_SIZE)
    # One-sided power, normalized so summing bins gives window-corrected mean square.
    power = abs(np.fft.rfft(frames * window)) ** 2 * (2 / (FFT_SIZE * (window ** 2).sum()))
    frequencies = np.fft.rfftfreq(FFT_SIZE, 1 / rate)
    end = min(22300, rate / 2 - 300)
    edges = np.arange(0, end + 1, BAND_HZ)
    bins = np.searchsorted(frequencies, edges)
    bands = np.add.reduceat(power, bins, axis=-1)[..., :-1]
    return (bands, power[..., :bins[-1]], bins)


def _active(bands):
    mid = np.median(bands[..., 60:100], axis=-1)
    rms = bands.sum(axis=-1)
    # Reject quiet excerpts and narrowband events even if they have strong bass.
    return (rms >= np.maximum(1e-4, np.max(rms) * .025)) & (mid >= np.maximum(1e-9, rms * 1e-6))


def _candidates(bands, active):
    mid = np.median(bands[..., 60:100], axis=-1)
    profile = np.percentile(_db(bands[active]) - _db(mid[active, None]), 85, axis=0)
    edges = np.arange(115, min(203, len(profile) - 10))
    below = np.median(profile[edges[:, None] + np.arange(-7, -2)], axis=1)
    above = np.median(profile[edges[:, None] + np.arange(2, 7)], axis=1)
    shoulder = np.median(profile[edges[:, None] + np.arange(-14, -8)], axis=1)
    drop = below - above
    valid = (below >= -39) & (drop >= 14) & (drop >= 1.5 * np.maximum(0, shoulder - below))
    return list(zip(drop[valid].tolist(), edges[valid].tolist()))


def _evidence(bands, power, bins, active, edge):
    # Each channel gets its own threshold. Either channel can retain upper detail.
    i = edge // BAND_HZ
    b = bands[active]
    p = power[active]
    mid = np.median(b[:, 60:100], axis=-1)
    below = b[:, i-7:i-2]
    above = b[:, i+2:i+7]
    local = np.median(below, axis=-1)
    broadband = (local >= mid * 10 ** -4) & (local >= 1e-11)
    if broadband.sum() < max(4, .12 * len(b)):
        return None
    low_db = _db(local[broadband])
    high_db = _db(np.median(above[broadband], axis=-1))
    db = _db(b)
    tail = db[:, i+4:min(216, b.shape[-1])]
    # Estimate the quiet upper-band baseline across time and frequency. Use a
    # fixed audibility/leakage bound as well, so a very low floor alone cannot
    # make residual numerical energy meaningful.
    start, end = bins[i+4], bins[i+4+tail.shape[-1]]
    tail_bins = p[:, start:end]
    floor = np.percentile(tail, 20)
    threshold = np.maximum.reduce((np.full(len(b), max(-100, min(-78, floor + 16))),
                                   _db(mid) - 50, _db(local) - 48))
    occupied = tail > threshold[:, None]
    # Require several adjacent populated bands and enough energy-bearing FFT
    # bins within them. This rejects isolated tones and single-bin spikes.
    bin_occupied = _db(tail_bins) > threshold[:, None] - 10
    clustered = np.lib.stride_tricks.sliding_window_view(occupied, min(7, tail.shape[-1]), axis=-1).sum(axis=-1)
    detail = (clustered.max(axis=-1) >= 5) & (bin_occupied.sum(axis=-1) >= 18)
    # Very brief spectrally flat events that also excite the Nyquist region
    # are compatible with impulses/quantization noise rather than bandwidth.
    flat = (np.percentile(tail, 85, axis=1) - np.percentile(tail, 15, axis=1)) < 13
    detail_grid = np.zeros(active.shape, dtype=bool)
    detail_grid[active] = detail
    sustained = np.zeros_like(detail_grid)
    streaks = np.lib.stride_tricks.sliding_window_view(detail_grid, 5, axis=-1).all(axis=-1)
    for offset in range(5):
        sustained[:, offset:offset+streaks.shape[-1]] |= streaks
    detail &= (~flat | sustained[active])
    profile = np.percentile(db[broadband] - _db(mid[broadband])[:, None], 65, axis=0)
    transition = profile[i-9:i+10]
    baseline = np.median(profile[i-7:i-2])
    start_step = np.flatnonzero(transition < baseline - 6)
    end_step = np.flatnonzero(transition < baseline - 28)
    width = int((end_step[0] - start_step[0]) * BAND_HZ) if len(start_step) and len(end_step) else None
    result = dict(active_frames=int(len(b)), broadband_frames=int(broadband.sum()),
                  below_dbfs=round(float(np.median(low_db)), 1),
                  above_dbfs=round(float(np.median(high_db)), 1),
                  upper_p95_dbfs=round(float(np.percentile(tail.max(axis=-1), 95)), 1),
                  noise_floor_dbfs=round(float(floor), 1),
                  drop_db=round(float(np.median(low_db - high_db)), 1),
                  transition_hz=width,
                  occupied_bins_pct=round(float(bin_occupied.mean() * 100), 2),
                  structured_bins_pct=round(float((bin_occupied & detail[:, None]).mean() * 100), 2),
                  detail_frames=int(detail.sum()),
                  detail_frames_pct=round(float(detail.mean() * 100), 2))
    result['matching'] = result['drop_db'] >= 27 and width is not None and width <= 650
    return result


def measure(path, duration, rate, channels):
    """Analyze repeated active excerpts without sample-rate conversion or downmix."""
    result = {'classification': 'Insufficient spectral evidence', 'sections': [], 'errors': []}
    if np is None:
        result['errors'].append({'type': 'Failed spectral analysis', 'message': 'NumPy is unavailable'})
        return result
    if not (duration > 0 and 32000 <= rate <= 384000 and 1 <= channels <= 8):
        return result
    length = min(EXCERPT_SECONDS, duration)
    positions = sorted({round(min(max(0, duration - length), duration * f), 3) for f in POSITIONS})
    excerpts = []
    candidates = []
    for position in positions:
        cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-v', 'error', '-threads', '1',
               '-ss', str(position), '-i', str(path), '-t', str(length), '-map', '0:a:0',
               '-vn', '-sn', '-dn', '-threads', '1', '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1']
        try:
            decoded = run_command(cmd, capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as exc:
            state = ('FFmpeg timeout' if isinstance(exc, subprocess.TimeoutExpired)
                     else 'Permission error' if isinstance(exc, PermissionError) else 'Failed spectral analysis')
            result['errors'].append({'type': state, 'position_s': position, 'command': cmd,
                                     'exception': type(exc).__name__, 'message': str(exc)})
            continue
        if decoded.returncode or not decoded.stdout or len(decoded.stdout) % (channels * 4):
            result['errors'].append({'type': 'Failed spectral analysis', 'position_s': position, 'command': cmd,
                                     'returncode': decoded.returncode,
                                     'stderr': decoded.stderr.decode(errors='replace').strip(),
                                     'message': 'Excerpt did not yield usable PCM'})
            continue
        measured = _frames(decoded.stdout, rate, channels)
        if measured is None:
            continue
        bands, power, bins = measured
        active = _active(bands)
        if active.sum() >= 6:
            excerpts.append((position, bands, power, bins, active))
            candidates.append(_candidates(bands, active))
    result['sampled_sections'] = len(positions)
    result['active_sections'] = len(excerpts)
    if not excerpts:
        return result
    scores = []
    for i in range(115, 204):
        local = [max((score for score, bin_index in section if abs(i-bin_index) <= 1), default=0)
                 for section in candidates]
        support = sum(s >= 14 for s in local)
        if support >= max(1, math.ceil(len(excerpts) * .3)):
            scores.append((support, statistics.median(s for s in local if s), i))
    result['wide_sections'] = sum(_wide(excerpt) for excerpt in excerpts)
    if len(excerpts) < 3:
        return result

    # Distinct transitions can coexist. Measure the strongest step and any
    # other well-supported restricted edge before assigning a hard cutoff.
    scores.sort(key=_edge_weight, reverse=True)
    result['candidate_edges'] = [[i * BAND_HZ, n, round(drop, 1)] for n, drop, i in scores[:10]]
    estimates = []
    while scores and len(estimates) < 4:
        strongest = scores[0]
        neighbors = [hit[2] for hit in scores if abs(hit[2] - strongest[2]) <= 4
                     and _edge_weight(hit) >= _edge_weight(strongest) - 2.5]
        edge = round(statistics.median(neighbors) - .5) * BAND_HZ
        evidence = _summarize(excerpts, edge)
        evidence['classification'] = classify({**result, **evidence})
        estimates.append(evidence)
        scores = [hit for hit in scores if abs(hit[2] - strongest[2]) >= 7]
    if estimates:
        # Favor affirmative hard-cutoff evidence. A lower shelf takes
        # precedence over a normal encoder edge near the top of the band.
        rank = {'Hard spectral cutoff': 4, 'Partial spectral shelving': 3,
                'Intermittent high-frequency content': 2, 'Insufficient spectral evidence': 1}
        best = max(estimates, key=lambda hit: rank.get(hit['classification'], 0))
        result.update(best)
    else:
        result['classification'] = classify(result)
    return result


def _edge_weight(hit):
    support, drop, _ = hit
    return drop + 1.5 * support


def _wide(excerpt):
    _, bands, _, _, active = excerpt
    if bands.shape[-1] < 196:
        return False
    profile = bands[active]
    threshold = np.maximum(-100, _db(np.median(profile[:, 60:100], axis=-1)) - 45)
    occupied = (_db(profile[:, 187:196]) > threshold[:, None]).sum(axis=-1) >= 5
    return bool(occupied.sum() >= max(4, .08 * len(profile)))


def _summarize(excerpts, edge):
    sections = [{'position_s': position, **evidence}
                for position, bands, power, bins, active in excerpts
                if (evidence := _evidence(bands, power, bins, active, edge))]
    result = {'edge_hz': edge, 'sections': sections}
    if sections:
        keys = ('below_dbfs', 'above_dbfs', 'noise_floor_dbfs', 'upper_p95_dbfs', 'drop_db',
                'occupied_bins_pct', 'structured_bins_pct')
        result.update({key: round(statistics.median(row[key] for row in sections), 2) for key in keys})
        widths = [row['transition_hz'] for row in sections if row['transition_hz'] is not None]
        result.update(transition_hz=statistics.median(widths) if widths else None,
                      matching=sum(row['matching'] for row in sections),
                      detail_frames_pct=round(100 * sum(row['detail_frames'] for row in sections)
                                              / sum(row['active_frames'] for row in sections), 2),
                      detail_sections=sum(row['detail_frames'] >= 4 for row in sections))
    return result


def classify(result):
    edge = result.get('edge_hz')
    measured = len(result['sections'])
    active = result['active_sections']
    if edge and measured >= 3 and edge <= 19300:
        detail = result['detail_frames_pct']
        recurring = result['detail_sections'] >= max(3, math.ceil(measured * .4))
        if recurring and (detail >= 9 or result['structured_bins_pct'] >= 4):
            return 'Partial spectral shelving'
        # A few distinct brighter sections can be hidden by track-wide
        # medians. Treat concentrated broadband information as intermittent.
        rich_sections = sum(row['structured_bins_pct'] >= 8 for row in result['sections'])
        residual_only = rich_sections < 2 and (
            detail <= 6 or detail <= 8 and result['above_dbfs'] <= -110 and result['structured_bins_pct'] < 2.5)
        if (measured >= max(4, math.ceil(active * .55))
                and result['matching'] >= max(4, math.ceil(measured * .70))
                and result['above_dbfs'] <= -94 and result['drop_db'] >= 34 and residual_only
                and result['structured_bins_pct'] < 3.5):
            return 'Hard spectral cutoff'
        if result['detail_sections']:
            return 'Intermittent high-frequency content'
        return 'Insufficient spectral evidence'
    if result['wide_sections'] >= max(2, math.ceil(active * .4)):
        return 'Healthy high-frequency bandwidth'
    if result['wide_sections']:
        return 'Intermittent high-frequency content'
    return 'Gradual natural roll-off'
