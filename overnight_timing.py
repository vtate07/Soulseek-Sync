"""Measure recording timing and prepare a final MP3 on the original timeline."""

import array
import math
import statistics
import subprocess
import sys

import soulseek_dj_sync as sync


RATE = 2000
MAX_OFFSET = 2.5
LENGTH_TOLERANCE = .010
OFFSET_TOLERANCE = .001
MIN_BLOCK_MATCH = .95
SILENCE_PEAK = .01


def decode(path, *, filters='', rate=None, floating=False):
    codec, fmt, kind = ('pcm_f32le', 'f32le', 'f') if floating else ('pcm_s16le', 's16le', 'h')
    command = ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', str(path), '-map', '0:a:0']
    if filters:
        command.extend(('-af', filters))
    if rate:
        command.extend(('-ar', str(rate)))
    result = sync.run_command([*command, '-c:a', codec, '-f', fmt, 'pipe:1'], capture_output=True, timeout=180)
    if result.returncode:
        raise ValueError('Strict waveform decode failed')
    samples = array.array(kind, result.stdout)
    if sys.byteorder != 'little':
        samples.byteswap()
    return samples


def similarity(a, b):
    aa, bb = sum(x*x for x in a), sum(y*y for y in b)
    quiet = len(a) * (32768 * .003)**2
    if max(aa, bb) < quiet:
        return None
    return sum(x*y for x, y in zip(a, b)) / math.sqrt(aa*bb) if aa and bb else 0.0


def overlaps(original, candidate, lag):
    """Check all common one-second blocks on each channel at the fixed lag."""
    left, right = max(0, -lag), max(0, lag)
    frames = min(len(original[0]) - left, len(candidate[0]) - right)
    checked = []
    for a, b in zip(original, candidate):
        for position in range(0, frames, RATE // 2):
            count = min(RATE // 2, frames - position)
            if count < RATE // 20:
                break
            score = similarity(a[left+position:left+position+count],
                               b[right+position:right+position+count])
            if score is not None:
                checked.append(score)
    minimum = min(checked, default=0)
    return len(checked) >= 3 * len(original) and minimum >= MIN_BLOCK_MATCH, minimum, len(checked)


def find_offset(original, candidate, limit):
    """Find independently supported lags across the track using a coarse and fine search."""
    shortest = min(len(original), len(candidate))
    length = RATE // 3
    if shortest < 3 * length:
        return []
    lags = []
    for fraction in (.08, .21, .35, .50, .65, .79, .92):
        start = round((shortest - length)*fraction)
        low, high = max(-limit, -start), min(limit, len(candidate)-start-length)
        reference = original[start:start+length:5]

        def score(lag):
            match = similarity(reference, candidate[start+lag:start+lag+length:5])
            return match if match is not None else -1.0

        coarse = [(score(lag), lag) for lag in range(low + low % 2, high + 1, 2)]
        _, best = max(coarse)
        peak, lag = max((score(lag), lag) for lag in range(max(low, best-2), min(high, best+2)+1))
        runner_up = max((value for value, other in coarse if abs(other-lag) > RATE*.012), default=-1)
        if peak >= .90 and peak - runner_up >= .04:
            lags.append({'position': start/RATE, 'offset': lag/RATE, 'correlation': peak})
    return lags


def edge_peak(path, start, end, sample_rate):
    if end <= start:
        return 0.0
    samples = decode(path, filters=f'atrim=start_sample={round(start*sample_rate)}:end_sample={round(end*sample_rate)}',
                     floating=True)
    if not all(map(math.isfinite, samples)):
        raise ValueError('Unmatched audio contains nonfinite samples')
    return max(map(abs, samples), default=0.0)


def compare(original, candidate, before, after, *, search_offset=True):
    """Measure file compatibility. Negative offset means candidate audio arrives earlier."""
    delta = after['duration'] - before['duration']
    result = {'status': 'Requires review', 'duration_delta': delta, 'offset': None,
              'original_sample_rate': before['sample_rate'], 'candidate_sample_rate': after['sample_rate'],
              'original_channels': before['channels'], 'candidate_channels': after['channels']}
    if before['channels'] != after['channels']:
        return {**result, 'reason': f"Channel count differs ({before['channels']} vs {after['channels']})"}
    try:
        channels = before['channels']
        band = 'highpass=f=45,lowpass=f=380'
        a, b = ([pcm[c::channels] for c in range(channels)] for pcm in
                (decode(original, filters=band, rate=RATE), decode(candidate, filters=band, rate=RATE)))
        old_len, new_len = len(a[0])/RATE, len(b[0])/RATE
        delta = new_len - old_len
        result['waveform_duration_delta'] = delta
        result['decoded_duration_original'] = old_len
        result['decoded_duration_candidate'] = new_len
        same_rate = before['sample_rate'] == after['sample_rate']
        matched, minimum, blocks = overlaps(a, b, 0)
        result.update(min_correlation=minimum, compared_blocks=blocks)
        if matched and abs(delta) <= LENGTH_TOLERANCE and same_rate:
            # Check local lag even when a small shift leaves low-frequency correlation high.
            # A zero-lag full pass also covers sparse and repetitive tracks.
            positions = find_offset(a[0], b[0], round(RATE*.015))
            if ((positions or minimum >= .995) and
                    all(abs(row['offset']) <= OFFSET_TOLERANCE for row in positions)):
                longer = original if delta < 0 else candidate
                tail = (edge_peak(longer, min(old_len, new_len), max(old_len, new_len), before['sample_rate'])
                        if abs(delta) > OFFSET_TOLERANCE else 0.0)
                if tail <= SILENCE_PEAK:
                    return {**result, 'status': 'Verified compatible', 'offset': 0.0, 'sections': positions,
                            'reason': 'Decoded waveform agrees at zero offset throughout the track'}
        if not search_offset:
            reason = (f'Decoded lengths differ by {abs(delta)*1000:.1f} ms' if abs(delta) > LENGTH_TOLERANCE
                      else 'Waveform did not verify at zero offset')
            if not same_rate:
                reason += f"; sample rates are {before['sample_rate']} and {after['sample_rate']} Hz"
            return {**result, 'reason': reason}
        sections = find_offset(a[0], b[0], round(RATE*MAX_OFFSET))
        result['sections'] = sections
        if len(sections) < 3 or sections[-1]['position'] - sections[0]['position'] < min(old_len, new_len)*.25:
            return {**result, 'reason': 'Insufficient consistent waveform matches across the track to establish an offset'}
        offsets = [row['offset'] for row in sections]
        if max(offsets)-min(offsets) > 2*OFFSET_TOLERANCE:
            return {**result, 'status': 'Incompatible recording/version',
                    'reason': 'Measured offset varies across the track, indicating drift or an edit'}
        offset = statistics.median(offsets)
        matched, minimum, blocks = overlaps(a, b, round(offset*RATE))
        result.update(offset=offset, min_correlation=minimum, compared_blocks=blocks)
        # Checking the unfiltered audio protects short or high-frequency material at the ends.
        spans = [
            ('original intro', original, 0, max(0, -offset), before['sample_rate']),
            ('candidate intro', candidate, 0, max(0, offset), after['sample_rate']),
            ('original ending', original, min(old_len, new_len-offset), old_len, before['sample_rate']),
            ('candidate ending', candidate, min(new_len, old_len+offset), new_len, after['sample_rate']),
        ]
        peaks = {label: edge_peak(path, start, end, rate) for label, path, start, end, rate in spans}
        result['unmatched_peak'] = peaks
        audible = [label for label, peak in peaks.items() if peak > SILENCE_PEAK]
        if audible:
            return {**result, 'reason': 'Unmatched audio contains signal in the ' + ' and '.join(audible)}
        if not matched:
            return {**result, 'reason': 'Parts of the waveform differ after accounting for the measured offset'}
        return {**result, 'correction_possible': True, 'reason': 'Consistent offset with silent unmatched audio'}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {**result, 'reason': f'Audio alignment could not be measured: {exc}'}


def encode_corrected(source, target, original, source_meta, timing):
    """Encode from the verified source, applying only the measured timeline correction."""
    rate = source_meta['sample_rate']
    offset_samples = round(timing['offset'] * rate)
    frames = round(original['duration'] * rate)
    filters = []
    if offset_samples > 0:
        filters.extend((f'atrim=start_sample={offset_samples}', 'asetpts=PTS-STARTPTS'))
    elif offset_samples < 0:
        filters.append(f'adelay={-offset_samples}S:all=1')
    filters += [f'apad=whole_len={frames}', f'atrim=end_sample={frames}']
    return sync.encode_mp3(source, target, sample_rate=original['sample_rate'], audio_filter=','.join(filters))
