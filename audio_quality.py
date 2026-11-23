"""Read-only audio measurements and verification decisions."""
from __future__ import annotations

import array
import json
import math
import os
import subprocess
import sys
import threading

from dj_sync_runtime import run_command
from spectrum_cutoff import measure_spectrum

VERSION = 1
SCAN_EXTENSIONS = frozenset({
    '.mp3', '.flac', '.wav', '.wave', '.aif', '.aiff', '.aifc',
    '.m4a', '.aac', '.ogg', '.opus', '.alac', '.wma', '.mp2', '.wv',
    '.mp4', '.webm', '.mka',
})
RAIL = 0.999
FLAT_STEP = 0.0003


class ChannelPeaks:
    def __init__(self):
        self.peak = 0.0
        self.near = self.longest = self.flat = 0
        self.run = self.flat_run = 0
        self.previous = 0.0

    def add(self, samples):
        high, low = max(samples), min(samples)
        self.peak = max(self.peak, high, -low)
        if high < RAIL and low > -RAIL:
            self.run = self.flat_run = 0
            self.previous = 0.0
            return
        for sample in samples:
            if abs(sample) < RAIL:
                self.run = self.flat_run = 0
            else:
                self.near += 1
                contiguous = self.run and (sample > 0) == (self.previous > 0)
                self.run = self.run + 1 if contiguous else 1
                self.flat_run = self.flat_run + 1 if contiguous and abs(sample - self.previous) <= FLAT_STEP else 1
                self.longest = max(self.longest, self.run)
                self.flat = max(self.flat, self.flat_run)
            self.previous = sample

    def report(self, frames, rate):
        fraction = self.near / frames
        level = 'substantial' if fraction >= 0.01 and self.flat >= 4 else (
            'possible' if self.flat >= max(8, math.ceil(rate * 0.0002))
            or (fraction >= 0.001 and self.longest >= 4) else 'none')
        return dict(peak=round(self.peak, 6), near_full_scale_percent=round(100 * fraction, 5),
                    longest_near_full_scale=self.longest, longest_flat_top=self.flat, clipping=level)


def decode(path, metadata):
    """Stream native-rate float PCM through a pipe with bounded storage."""
    rate, channels = metadata['sample_rate'], metadata['channels']
    peaks = [ChannelPeaks() for _ in range(channels)]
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
    command = ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-err_detect', 'crccheck+explode',
               '-i', str(path), '-map', '0:a:0', '-vn', '-sn', '-dn', '-ar', str(rate),
               '-ac', str(channels), '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1']
    try:
        with os.fdopen(write_fd, 'wb') as output:
            result = run_command(command, stdout=output, stderr=subprocess.PIPE, text=True, timeout=180)
    finally:
        worker.join()
    if reader_error:
        raise RuntimeError(f'PCM analysis failed: {reader_error}')
    errors = (result.stderr or '').strip()
    if result.returncode or malformed or not frames:
        errors = errors or 'Decoder did not produce a complete audio stream'
    return dict(decoded_samples_per_channel=frames, decoded_duration=frames / rate,
                decode_error=errors[-800:], channel_peaks=[peak.report(frames, rate) for peak in peaks] if frames else [])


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
    if measured['decode_error']:
        return measured
    duration = measured['decoded_duration']
    if metadata['codec'] == 'mp3':
        measured['mp3_frame_duration'] = mp3_declared_duration(path, rate)
    elif metadata['codec'] == 'flac' and metadata.get('container') == 'flac':
        measured['flac_sample_duration'] = flac_declared_duration(path)
    elif metadata['codec'].startswith('pcm_'):
        measured['pcm_declared_duration'] = pcm_declared_duration(path, metadata)
    cutoff, hf = measure_spectrum(path, duration) if channels <= 2 else (None, None)
    measured.update(cutoff_hz=cutoff, high_band_db=hf)
    return measured


def result(status, codes, reasons, evidence):
    return dict(status=status, codes=codes, reason='; '.join(reasons), **evidence)


def assess(evidence, *, high_band_threshold, policy_error=None, expected_duration=None):
    failures, warnings = {}, {}
    meta = evidence['metadata']
    if policy_error:
        failures['format_policy'] = policy_error
    if evidence.get('unsupported'):
        failures['layout'] = evidence['unsupported']
    if evidence.get('decode_error'):
        failures['decode'] = 'Strict decode failed: ' + evidence['decode_error']
    decoded = evidence.get('decoded_duration')
    if decoded is not None and not evidence.get('decode_error'):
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
            tolerance = max(0.15, 4 * 1152 / rate)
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
        cutoff = evidence.get('cutoff_hz')
        hf = evidence.get('high_band_db')
        if cutoff is None or not math.isfinite(cutoff) or cutoff <= 0:
            warnings['spectrum'] = 'Spectral extent inconclusive'
        elif cutoff < 18000:
            warnings['spectrum'] = f'Consistent sharp cutoff near {cutoff / 1000:.1f} kHz, consistent with filtering or a transcode'
        if hf is not None and hf < high_band_threshold:
            warnings['high_band'] = f'Weak high band ({hf:.1f} dB relative to 11–15.5 kHz)'
        for n, peak in enumerate(evidence.get('channel_peaks', ()), 1):
            if peak['clipping'] != 'none':
                warnings[f'clip_{n}'] = (f"Channel {n}: {peak['clipping']} clipping evidence, peak {peak['peak']:.3f}, "
                                         f"{peak['near_full_scale_percent']:.2f}% near full scale, "
                                         f"{peak['longest_flat_top']} consecutive flat-top samples")
    if failures or warnings:
        return result('FAIL' if failures else 'REVIEW', [*failures, *warnings],
                      [*failures.values(), *warnings.values()], evidence)
    return result('PASS', [], [f'Decoded {decoded:.2f}s cleanly with spectral support to about '
                               f'{evidence["cutoff_hz"] / 1000:.1f} kHz. Encoding history unverified.'], evidence)


def csv_row(path, result):
    meta = result.get('metadata', {})
    return dict(path=str(path), file_identity=result.get('file_identity', ''),
                analyzer_version=VERSION, status=result['status'], reason=result['reason'],
                codes=','.join(result['codes']), container=meta.get('container'), codec=meta.get('codec'),
                sample_rate=meta.get('sample_rate'), channels=meta.get('channels'), bitrate_kbps=meta.get('kbps'),
                declared_duration=meta.get('declared_duration'), duration_reference=result.get('duration_reference'),
                duration_reference_kind=result.get('duration_reference_kind'),
                decoded_duration=result.get('decoded_duration'),
                decoded_samples_per_channel=result.get('decoded_samples_per_channel'),
                cutoff_hz=result.get('cutoff_hz'), high_band_db=result.get('high_band_db'),
                decode_error=result.get('decode_error'), channel_peaks=json.dumps(result.get('channel_peaks', [])))
