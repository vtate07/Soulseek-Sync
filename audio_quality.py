"""Read-only audio measurements and verification decisions."""
from __future__ import annotations

import array
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading

from dj_sync_runtime import run_command
from spectrum_cutoff import DEFAULT_CUTOFF_HZ, measure_spectrum, sustained_ceiling

VERSION = 7
SCAN_EXTENSIONS = frozenset({
    '.mp3', '.flac', '.wav', '.wave', '.aif', '.aiff', '.aifc',
    '.m4a', '.aac', '.ogg', '.opus', '.alac', '.wma', '.mp2', '.wv',
    '.mp4', '.webm', '.mka',
})
RAIL = 0.999
FLAT_STEP = 0.0003
# Near-rail %, plateau %, minimum repeat events and occupied one-second sections.
CLIPPING_WARNING = (0.15, 0.025, 4, 2)
SUBSTANTIAL_CLIPPING = (1.0, 0.25, 12, 3)
WEAK_HIGH_BAND_DB = -28
PRESETS = {
    'Lenient': (SUBSTANTIAL_CLIPPING, -45),
    'Balanced': ((0.4, 0.10, 8, 2), -30),
    'Strict': (CLIPPING_WARNING, WEAK_HIGH_BAND_DB),
}
DEFAULT_PRESET = 'Strict'

MP3_RECOVERY_MAX_ERRORS = 2
MP3_LENGTH_TOLERANCE = 0.15  # Allows normal MPEG frame count and gapless padding differences.
MP3_PACKET_ERROR = re.compile(
    r'^\[(?:mp3|mp3float) @ [^]]+\]\s+(?:header missing|big_values too big|invalid block type|overread)\b', re.I)
MP3_ERROR_WRAPPER = re.compile(
    r'^(?:\[[^]]+\]\s*)*(?:Error submitting packet to decoder|Error while decoding stream #\d+:\d+)'
    r': Invalid data found when processing input$', re.I)


def preset_name(value):
    return value if isinstance(value, str) and value in PRESETS else DEFAULT_PRESET

class ChannelPeaks:
    def __init__(self, rate):
        self.rate = rate
        self.minimum_flat = max(8, math.ceil(rate * 0.00015))
        self.peak = 0.0
        self.near = self.longest = self.flat = 0
        self.run = self.flat_run = self.frames = 0
        self.events = self.flat_samples = 0
        self.sections = set()
        self.previous = self.flat_start = 0.0

    def add(self, samples):
        high, low = max(samples), min(samples)
        self.peak = max(self.peak, high, -low)
        offset = self.frames
        self.frames += len(samples)
        if high < RAIL and low > -RAIL:
            self.run = self.flat_run = 0
            return
        for index, sample in enumerate(samples, offset):
            if abs(sample) < RAIL:
                self.run = self.flat_run = 0
                continue
            self.near += 1
            contiguous = self.run and (sample > 0) == (self.previous > 0)
            self.run = self.run + 1 if contiguous else 1
            if (contiguous and abs(sample - self.previous) <= FLAT_STEP
                    and abs(sample - self.flat_start) <= FLAT_STEP):
                self.flat_run += 1
            else:
                self.flat_run = 1
                self.flat_start = sample
            self.previous = sample
            self.longest = max(self.longest, self.run)
            self.flat = max(self.flat, self.flat_run)
            if self.flat_run == self.minimum_flat:
                self.events += 1
                self.flat_samples += self.minimum_flat
                self.sections.add((index + 1 - self.minimum_flat) // self.rate)
            elif self.flat_run > self.minimum_flat:
                self.flat_samples += 1
            if self.flat_run >= self.minimum_flat:
                self.sections.add(index // self.rate)

    def report(self, frames):
        row = dict(peak=round(self.peak, 6), near_full_scale_percent=round(100 * self.near / frames, 5),
                   longest_near_full_scale=self.longest, longest_flat_top=self.flat,
                   flat_top_percent=round(100 * self.flat_samples / frames, 5),
                   flat_top_events=self.events, flat_top_sections=len(self.sections))
        row['clipping'] = 'substantial' if clipping_matches(row, SUBSTANTIAL_CLIPPING) else (
            'possible' if clipping_matches(row, CLIPPING_WARNING) else 'none')
        return row


def clipping_matches(peak, limits):
    rail, flat, events, sections = limits
    return (peak['near_full_scale_percent'] >= rail and peak.get('flat_top_percent', 0) >= flat
            and peak.get('flat_top_events', 0) >= events and peak.get('flat_top_sections', 0) >= sections)


def source_quality(evidence):
    """Label measured bandwidth without guessing an encoder or source bitrate."""
    if evidence.get('upconversion'):
        return 'Confirmed lower-quality transcode'
    ceiling = evidence.get('spectral_ceiling')
    band = evidence.get('high_band_db')
    if ceiling and ceiling['edge_hz'] <= 17000:
        if band is not None and band <= -40:
            return 'Suspected lower-bitrate source or substantial filtering'
        return 'Persistent bandwidth limitation'
    if ceiling:
        return 'Persistent bandwidth limitation'
    if (evidence.get('cutoff_hz') or 0) >= DEFAULT_CUTOFF_HZ or band is not None and band > -35:
        return 'Broad high-frequency support'
    return 'Source quality inconclusive'


def quality_indicators(evidence, *, preset=DEFAULT_PRESET):
    cutoff, band = evidence.get('cutoff_hz'), evidence.get('high_band_db')
    clipping, weak_band = PRESETS[preset]
    warnings, information = {}, []
    spectrum = ''
    if cutoff is None or not math.isfinite(cutoff) or cutoff <= 0:
        spectrum = 'Spectral extent inconclusive'
    elif cutoff < DEFAULT_CUTOFF_HZ:
        spectrum = f'Consistent sharp cutoff near {cutoff / 1000:.1f} kHz; filtering or a transcode is possible'
    if spectrum:
        if preset == 'Strict' or (band is not None and band <= weak_band):
            warnings['spectrum'] = spectrum
        else:
            information.append(spectrum)
    if band is not None and band <= weak_band:
        warnings['high_band'] = f'Weak high band ({band:.1f} dB relative to 11–15.5 kHz)'
    ceiling = evidence.get('spectral_ceiling')
    if ceiling:
        warnings['sustained_ceiling'] = (
            f"Sustained near-{ceiling['edge_hz'] / 1000:.1f} kHz ceiling in "
            f"{ceiling['matching']} of {ceiling['sampled']} excerpts "
            f"(median {ceiling['drop_db']:.0f} dB drop). Possible lossy transcode or intentional filtering")
    severe = False
    for n, peak in enumerate(evidence.get('channel_peaks', ()), 1):
        code = f'clip_{n}'
        if clipping_matches(peak, clipping):
            widespread = clipping_matches(peak, SUBSTANTIAL_CLIPPING)
            severe |= widespread
            warnings[code] = (
                f"Channel {n}: {'Repeated severe flat-topping' if widespread else 'Repeated flat-topping'} "
                f"across {peak['flat_top_sections']} one-second sections ({peak['flat_top_events']} events; "
                f"{peak['flat_top_percent']:.2f}% of samples in flat tops, "
                f"{peak['near_full_scale_percent']:.2f}% near full scale)")
        elif peak['peak'] >= RAIL:
            information.append(f"Channel {n}: peak {peak['peak']:.3f}; no repeated flat-topping")
    return warnings, information, severe



def decoder_diagnostics(stream):
    """Count packet diagnostics without double-counting FFmpeg wrapper messages."""
    tail = ''
    packet_errors = wrapper_errors = other_errors = 0
    for line in stream:
        line = line.strip()
        if not line:
            continue
        tail = (tail + '\n' + line)[-800:]
        if MP3_PACKET_ERROR.match(line):
            packet_errors += 1
        elif MP3_ERROR_WRAPPER.match(line):
            wrapper_errors += 1
        else:
            other_errors += 1
    unexpected = other_errors > 0 or (wrapper_errors > 0 and packet_errors == 0)
    return tail.strip(), max(packet_errors, wrapper_errors), unexpected


def decode(path, metadata, *, strict=True):
    """Stream native-rate float PCM through a pipe with bounded storage."""
    rate, channels = metadata['sample_rate'], metadata['channels']
    peaks = [ChannelPeaks(rate) for _ in range(channels)]
    frames = 0
    malformed = False
    reader_error = None
    read_fd, write_fd = os.pipe()

    def consume():
        nonlocal frames, malformed, reader_error
        # Keep draining on an analysis error so FFmpeg can exit normally.
        with os.fdopen(read_fd, 'rb') as pcm:
            while chunk := pcm.read(8192 * channels * 4):
                if reader_error:
                    continue
                try:
                    if len(chunk) % (channels * 4):
                        malformed = True
                        break
                    samples = array.array('f')
                    samples.frombytes(chunk)
                    if sys.byteorder != 'little':
                        samples.byteswap()
                    for index, peak in enumerate(peaks):
                        peak.add(samples[index::channels])
                    frames += len(samples) // channels
                except Exception as exc:
                    reader_error = exc

    worker = threading.Thread(target=consume, daemon=True)
    worker.start()
    command = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'repeat+error']
    if strict:
        command += ['-xerror', '-err_detect', 'crccheck+explode']
    command += ['-i', str(path), '-map', '0:a:0', '-vn', '-sn', '-dn', '-ar', str(rate),
                '-ac', str(channels), '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1']
    try:
        with os.fdopen(write_fd, 'wb') as output, tempfile.TemporaryFile(mode='w+t', errors='replace') as log:
            proc = run_command(command, stdout=output, stderr=log, timeout=180)
            log.seek(0)
            errors, packet_errors, unexpected = decoder_diagnostics(log)
    finally:
        worker.join()
    if reader_error:
        raise RuntimeError(f'PCM analysis failed: {reader_error}')
    completed = proc.returncode == 0 and not malformed and bool(frames)
    if not completed:
        errors = errors or 'Decoder did not produce a complete audio stream'
    return dict(decoded_samples_per_channel=frames, decoded_duration=frames / rate,
                decode_error=errors, decode_completed=completed, mp3_packet_errors=packet_errors,
                unexpected_decode_errors=unexpected,
                channel_peaks=[peak.report(frames) for peak in peaks] if frames else [])


def mp3_declared_duration(path, rate):
    """Read a standard Xing/Info frame count, independent of bitrate estimates."""
    with path.open('rb') as stream:
        tag = stream.read(10)
        if tag[:3] == b'ID3' and len(tag) == 10 and not any(b & 128 for b in tag[6:10]):
            size = sum(value << (7 * shift) for shift, value in enumerate(reversed(tag[6:10])))
            stream.seek(10 + size + (10 if tag[3] == 4 and tag[5] & 16 else 0))
        else:
            stream.seek(0)
        frame = stream.read(64)
    if len(frame) < 40 or frame[0] != 255 or frame[1] & 0xe6 != 0xe2:
        return None
    version = (frame[1] >> 3) & 3
    if version == 1:
        return None
    mono = frame[3] >> 6 == 3
    start = 4 + ((17 if mono else 32) if version == 3 else (9 if mono else 17))
    for offset in (start, start + 2):
        if frame[offset:offset + 4] in (b'Xing', b'Info') and frame[offset + 7] & 1:
            count = int.from_bytes(frame[offset + 8:offset + 12], 'big')
            if count:
                return count * (1152 if version == 3 else 576) / rate
    return None


def flac_declared_duration(path):
    """Return the sample count in a native FLAC STREAMINFO block."""
    with path.open('rb') as stream:
        header = stream.read(42)
    if len(header) != 42 or header[:4] != b'fLaC' or header[4] & 0x7f or header[5:8] != b'\0\0\x22':
        return None
    audio_format = int.from_bytes(header[18:26], 'big')
    count = audio_format & ((1 << 36) - 1)
    rate = audio_format >> 44
    return count / rate if count and rate else None


def pcm_declared_duration(path, metadata):
    """Read normal RIFF/WAVE data size or AIFF COMM frame count when available."""
    with path.open('rb') as stream:
        header = stream.read(12)
        riff = header[:4] in (b'RIFF', b'RIFX') and header[8:] == b'WAVE'
        aiff = header[:4] == b'FORM' and header[8:] in (b'AIFF', b'AIFC')
        if not (riff or aiff):
            return None
        order = 'little' if header[:4] == b'RIFF' else 'big'
        align = None
        for _ in range(256):
            chunk = stream.read(8)
            if len(chunk) != 8:
                return None
            tag, size = chunk[:4], int.from_bytes(chunk[4:], order)
            end = stream.tell() + size + (size & 1)
            if riff and tag == b'fmt ' and size >= 16:
                body = stream.read(16)
                align = int.from_bytes(body[12:14], order)
            elif riff and tag == b'data':
                if align and size not in (0, 0xffffffff) and size % align == 0:
                    return size // align / metadata['sample_rate']
                return None
            elif aiff and tag == b'COMM' and size >= 18:
                frames = int.from_bytes(stream.read(6)[2:6], order)
                return frames / metadata['sample_rate'] if frames else None
            stream.seek(end)
    return None


def measure(path, metadata):
    rate, channels = metadata['sample_rate'], metadata['channels']
    if not (8000 <= rate <= 384000 and 1 <= channels <= 32):
        return {'unsupported': f'Unsupported decoded layout ({rate} Hz, {channels} channels)'}
    measured = decode(path, metadata)
    if metadata['codec'] == 'mp3':
        measured['mp3_frame_duration'] = mp3_declared_duration(path, rate)
        if measured['decode_error']:
            try:
                normal = decode(path, metadata, strict=False)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                measured.update(normal_decode_completed=False, normal_decode_error=str(exc))
                return measured
            measured.update(strict_decoded_duration=measured['decoded_duration'],
                            strict_decoded_samples_per_channel=measured['decoded_samples_per_channel'],
                            decoded_duration=normal['decoded_duration'],
                            decoded_samples_per_channel=normal['decoded_samples_per_channel'],
                            channel_peaks=normal['channel_peaks'],
                            normal_decode_completed=normal['decode_completed'],
                            normal_decode_error=normal['decode_error'],
                            normal_mp3_packet_errors=normal['mp3_packet_errors'],
                            normal_unexpected_decode_errors=normal['unexpected_decode_errors'])
            if not (normal['decode_completed'] and not normal['unexpected_decode_errors']
                    and 0 < normal['mp3_packet_errors'] <= MP3_RECOVERY_MAX_ERRORS):
                return measured
    elif measured['decode_error']:
        return measured
    elif metadata['codec'] == 'flac' and metadata.get('container') == 'flac':
        measured['flac_sample_duration'] = flac_declared_duration(path)
    elif metadata['codec'].startswith('pcm_'):
        measured['pcm_declared_duration'] = pcm_declared_duration(path, metadata)
    segments = [] if rate >= 44100 and measured['decoded_duration'] >= 10 else None
    cutoff, hf = (measure_spectrum(path, measured['decoded_duration'], ceiling_segments=segments)
                  if channels <= 2 else (None, None))
    if segments:
        measured.update(ceiling_segments=segments, spectral_ceiling=sustained_ceiling(segments))
    measured.update(cutoff_hz=cutoff, high_band_db=hf)
    return measured


def result(status, codes, reasons, evidence):
    return {**evidence, 'status': status, 'codes': codes, 'reason': '; '.join(reasons),
            'source_quality': source_quality(evidence)}


def mp3_recovery(evidence, expected_duration):
    if not evidence.get('normal_decode_completed'):
        detail = evidence.get('normal_decode_error')
        return False, 'Normal-tolerance decode did not complete' + (f': {detail}' if detail else '')
    packets = evidence['normal_mp3_packet_errors']
    if evidence['normal_unexpected_decode_errors'] or not packets:
        return False, 'Normal-tolerance decode could not isolate the MP3 packet errors'
    if packets > MP3_RECOVERY_MAX_ERRORS:
        return False, f'Normal-tolerance decode encountered {packets} MP3 packet errors'
    declared = evidence.get('mp3_frame_duration')
    if declared:
        reference, tolerance, kind = declared, MP3_LENGTH_TOLERANCE, 'Xing/Info frame count'
    elif expected_duration and math.isfinite(expected_duration) and expected_duration > 0:
        # Whole-second track metadata may be rounded.
        tolerance = 0.65 if expected_duration == round(expected_duration) else MP3_LENGTH_TOLERANCE
        reference, kind = expected_duration, 'expected track length'
    else:
        return False, 'No independent duration reference to establish a complete decode'
    rate = evidence['metadata']['sample_rate']
    decoded = evidence['decoded_samples_per_channel']
    expected = round(reference * rate)
    if abs(decoded - expected) > round(tolerance * rate):
        return False, (f'Normal-tolerance decode produced {decoded / rate:.2f}s ({decoded:,} samples per channel) '
                       f'vs {reference:.2f}s from {kind}')
    count = f'{packets} MP3 packet error' + ('s' if packets != 1 else '')
    return True, (f'Normal-tolerance decode completed with {count} and no significant length loss '
                  f'({decoded / rate:.2f}s decoded vs {reference:.2f}s from {kind}). A local glitch is possible')


def assess(evidence, *, policy_error=None, expected_duration=None, preset=None):
    failures, warnings = {}, {}
    if expected_duration is None:
        expected_duration = evidence.get('expected_duration')
    preset = preset_name(preset)
    evidence = {**evidence, 'severity': 'none', 'information': [], 'preset': preset,
                'expected_duration': expected_duration}
    meta = evidence['metadata']
    if policy_error:
        failures['format_policy'] = policy_error
    if evidence.get('unsupported'):
        failures['layout'] = evidence['unsupported']
    recovered = False
    if evidence.get('decode_error'):
        if 'normal_decode_completed' in evidence:
            recovered, detail = mp3_recovery(evidence, expected_duration)
            if recovered:
                warnings['decode_recovered'] = detail
            else:
                failures['decode'] = detail + '. Strict decode also failed: ' + evidence['decode_error']
        else:
            failures['decode'] = 'Strict decode failed: ' + evidence['decode_error']
    decoded = evidence.get('decoded_duration')
    if decoded is not None and (not evidence.get('decode_error') or recovered):
        evidence.update(duration_reference=None, duration_reference_kind=None)
        declared = meta.get('stream_duration') or meta.get('declared_duration') or meta.get('duration')
        rate = meta['sample_rate']
        # Native FLAC STREAMINFO and Xing/Info declare a sample/frame count.
        if evidence.get('flac_sample_duration'):
            reference = evidence['flac_sample_duration']
            tolerance = max(0.10, 8192 / rate)
            kind = 'FLAC sample count'
        elif evidence.get('mp3_frame_duration'):
            reference = evidence['mp3_frame_duration']
            tolerance = max(MP3_LENGTH_TOLERANCE, 4 * 1152 / rate)
            kind = 'MP3 Xing/Info frame count'
        elif evidence.get('pcm_declared_duration'):
            reference = evidence['pcm_declared_duration']
            tolerance = max(0.02, 1 / rate)
            kind = 'PCM header sample count'
        else:
            reference, tolerance, kind = None, None, None
        if reference:
            evidence.update(duration_reference=reference, duration_reference_kind=kind)
            if reference - decoded > tolerance:
                failures['truncation'] = f'Decoded {decoded:.2f}s of {reference:.2f}s declared by {kind}'
            elif decoded - reference > tolerance:
                warnings['duration'] = f'Decoded {decoded:.2f}s, longer than the {reference:.2f}s {kind}'
        elif declared and abs(declared - decoded) > max(0.5, declared * 0.02):
            warnings['duration'] = f'Decoded {decoded:.2f}s versus {declared:.2f}s reported by the container'
        if expected_duration and abs(expected_duration - decoded) > max(3, expected_duration * 0.03):
            warnings['expected_duration'] = f'Decoded {decoded:.2f}s versus {expected_duration:.2f}s expected'
        if not (reference or declared or expected_duration or evidence.get('transfer_size_verified')):
            warnings['duration_unavailable'] = f'Decoded {decoded:.2f}s with no independent length reference'
        quality, information, severe = quality_indicators(evidence, preset=preset)
        warnings.update(quality)
        evidence['information'] = information
        if evidence.get('native_low_bitrate'):
            warnings['low_bitrate'] = (f"Playable MP3 reports {evidence['native_low_bitrate']:.0f} kbps; "
                                       'below the preferred Soulseek bitrate')
            severe = True
        if evidence.get('upconversion'):
            warnings['upconversion'] = evidence['upconversion']
        evidence['severity'] = 'substantial' if severe or recovered else 'moderate' if warnings else 'none'
    if failures or warnings:
        return result('FAIL' if failures else 'REVIEW', [*failures, *warnings],
                      [*failures.values(), *warnings.values()], evidence)
    return result('PASS', [], [f'Decoded {decoded:.2f}s cleanly. Encoding history unverified.'], evidence)


def is_lossless_codec(codec):
    return codec in ('flac', 'alac', 'ape', 'tta', 'tak', 'shorten', 'wmalossless', 'mlp', 'truehd', 'mp4als') or bool(
        re.fullmatch(r'pcm_[suf](?:8|16|24|32|64)(?:le|be)?(?:_planar)?', codec))


def compare_quality(original, candidate, *, source=None):
    """Assess improvement using the deliverable and, when known, its source."""
    source = candidate if source is None else source
    if any(value.get('status') == 'FAIL' or value.get('decode_error') or value.get('upconversion')
           for value in (source, candidate)):
        return 'Worse candidate', 'Candidate failed integrity or confirmed-transcode checks'
    if not all(value.get('decoded_duration') for value in (original, source, candidate)):
        return 'Uncertain', 'Complete decoded measurements are unavailable'
    ceiling = original.get('spectral_ceiling')
    before = ceiling['edge_hz'] if ceiling else original.get('cutoff_hz')
    after = candidate.get('cutoff_hz')
    old_band, new_band = original.get('high_band_db'), candidate.get('high_band_db')
    new_clip = any(clipping_matches(peak, CLIPPING_WARNING)
                   for value in (source, candidate) for peak in value.get('channel_peaks', ()))
    if new_clip:
        return 'Worse candidate', 'Candidate has repeated flat-topping'
    if (candidate.get('native_low_bitrate') or (before and after and after < before - 750)
            or (old_band is not None and new_band is not None and new_band < old_band - 18)):
        return 'Worse candidate', 'Candidate has substantially reduced bandwidth or high-band energy'
    if source.get('spectral_ceiling') or candidate.get('spectral_ceiling'):
        return 'Uncertain', 'Candidate shows a sustained ceiling that may reflect filtering or a transcode'
    broader = (after is not None and after >= DEFAULT_CUTOFF_HZ and
               old_band is not None and new_band is not None and new_band - old_band >= 12)
    if broader and before and before < DEFAULT_CUTOFF_HZ and after - before >= 1500:
        return 'Strong improvement', 'Broader audio bandwidth with substantially stronger high-band support'
    original_meta = original.get('metadata', {})
    source_meta = source.get('metadata', {})
    source_extent = source.get('cutoff_hz')
    source_band = source.get('high_band_db')
    credible_lossless = (
        is_lossless_codec(source_meta.get('codec') or '')
        and source_band is not None and source_band > -35
        and (source_extent is None or source_extent >= DEFAULT_CUTOFF_HZ)
        and (after is None or after >= DEFAULT_CUTOFF_HZ)
        and new_band is not None and new_band > -35
        and (old_band is None or min(source_band, new_band) >= old_band - 6)
    )
    if credible_lossless and original_meta.get('codec') in ('mp3', 'aac', 'opus'):
        return ('Likely improvement', 'Credible lossless source and prepared MP3 show high-band support '
                'without evidence of bandwidth loss. Confirm the recording and timing separately.')
    if ('decode_recovered' in original.get('codes', ())
            and (before is None or after is not None and after >= before - 500)
            and (old_band is None or new_band is not None and new_band >= old_band - 6)):
        return 'Strong improvement', 'Strict decoding succeeded with comparable bandwidth'
    severe_before = any(clipping_matches(peak, SUBSTANTIAL_CLIPPING) for peak in original.get('channel_peaks', ()))
    if (severe_before and before and after and after >= before - 500
            and old_band is not None and new_band is not None and new_band >= old_band - 6):
        return 'Strong improvement', 'Repeated severe flat-topping cleared with comparable bandwidth'
    if before is None or after is None:
        return 'Uncertain', 'Spectral extent is inconclusive and the available evidence does not establish a gain'
    return 'No demonstrated improvement', 'Bandwidth, decoding, and clipping measurements show no material gain'


def quality_gain(original, candidate):
    """Return the evidence for a measurable gain, if established."""
    assessment, evidence = compare_quality(original, candidate)
    return evidence if assessment in ('Strong improvement', 'Likely improvement') else None


def csv_row(path, result):
    meta = result.get('metadata', {})
    return dict(path=str(path), file_identity=result.get('file_identity', ''),
                analyzer_version=VERSION, cutoff_target_hz=DEFAULT_CUTOFF_HZ, severity=result.get('severity'),
                status=result['status'], reason=result['reason'], last_resort=bool(result.get('last_resort')),
                information='; '.join(result.get('information', ())),
                codes=','.join(result['codes']), container=meta.get('container'), codec=meta.get('codec'),
                sample_rate=meta.get('sample_rate'), channels=meta.get('channels'), bitrate_kbps=meta.get('kbps'),
                declared_duration=meta.get('declared_duration'), expected_duration=result.get('expected_duration'),
                duration_reference=result.get('duration_reference'),
                duration_reference_kind=result.get('duration_reference_kind'),
                decoded_duration=result.get('decoded_duration'),
                decoded_samples_per_channel=result.get('decoded_samples_per_channel'),
                cutoff_hz=result.get('cutoff_hz'), high_band_db=result.get('high_band_db'),
                source_quality=result.get('source_quality'),
                spectral_ceiling=json.dumps(result.get('spectral_ceiling')),
                ceiling_segments=json.dumps(result.get('ceiling_segments', [])),
                decode_error=result.get('decode_error'), strict_decoded_duration=result.get('strict_decoded_duration'),
                strict_decoded_samples_per_channel=result.get('strict_decoded_samples_per_channel'),
                normal_decode_completed=result.get('normal_decode_completed'),
                normal_mp3_packet_errors=result.get('normal_mp3_packet_errors'),
                normal_decode_error=result.get('normal_decode_error'), channel_peaks=json.dumps(result.get('channel_peaks', [])))
