"""Verify audio independently of metadata extraction and spectral sampling."""
from pathlib import Path
import re
import subprocess

import audio_quality
from dj_sync_runtime import run_command

PERMISSION = re.compile(r'permission denied|operation not permitted', re.I)
UNSUPPORTED = re.compile(r'decoder.*(?:not found|not available)|unsupported codec|not implemented|encrypted', re.I)
INVALID_AUDIO = re.compile(r'invalid data|invalid frame|crc mismatch|header missing|error while decoding', re.I)


def diagnostic(kind, message, *, error=None, **fields):
    report = {'type': kind, 'message': message, **fields}
    if error is not None:
        report['exception'] = type(error).__name__
        if isinstance(error, subprocess.TimeoutExpired):
            report['command'] = error.cmd
            if error.stderr:
                report['stderr'] = (error.stderr.decode(errors='replace') if isinstance(error.stderr, bytes)
                                    else error.stderr)
    return report


def _decode(path, *, strict=False):
    # Count output samples through timestamps derived from sample count. Source
    # timestamps and estimated container duration can include tags or holes.
    cmd = ['ffmpeg', '-nostdin', '-v', 'repeat+error', '-threads', '1']
    if strict:
        cmd += ['-xerror', '-err_detect', 'crccheck+explode']
    cmd += ['-i', str(path), '-map', '0:a:0', '-vn', '-sn', '-dn', '-af', 'asetpts=N/SR/TB',
            '-progress', 'pipe:1', '-nostats', '-f', 'null', '-']
    proc = run_command(cmd, capture_output=True, text=True, errors='replace', timeout=600)
    end = [int(line.removeprefix('out_time_us=')) for line in proc.stdout.splitlines()
           if re.fullmatch(r'out_time_us=\d+', line)]
    return {'command': cmd, 'returncode': proc.returncode, 'stderr': proc.stderr.strip(),
            'decoded_seconds': end[-1] / 1e6 if end else 0.,
            'completed': proc.returncode == 0 and bool(end and end[-1] > 0)
            and 'progress=end' in proc.stdout.splitlines()}


def _declared_duration(path, metadata):
    codec = metadata.get('codec') or ''
    if codec == 'mp3' and metadata.get('sample_rate'):
        return audio_quality.mp3_declared_duration(path, metadata['sample_rate']), 'MP3 Xing/Info frame count'
    if codec == 'flac':
        return audio_quality.flac_declared_duration(path), 'FLAC STREAMINFO sample count'
    if codec.startswith('pcm_') and metadata.get('sample_rate'):
        return audio_quality.pcm_declared_duration(path, metadata), 'PCM header sample count'
    return None, None


def verify(path, metadata):
    """Only independent full decodes and reliable length evidence can establish damage."""
    report = {'status': 'Analysis incomplete', 'normal': None, 'strict': None, 'issues': []}
    try:
        normal = report['normal'] = _decode(path)
        decoded = normal['decoded_seconds']
        stderr = normal['stderr']
        declared, kind = _declared_duration(path, metadata)
        report.update(declared_seconds=declared, declaration=kind)
        gap = declared - decoded if declared else None
        # A partial MP3 frame, decoder delay, and ordinary encoder padding
        # must not elevate a playable file to serious corruption.
        short_by_native_count = gap is not None and gap > max(.35, min(1, declared * .015))
        if normal['completed'] and not stderr and not short_by_native_count:
            report['status'] = 'Decoded successfully'
            return report
        if PERMISSION.search(stderr):
            report['issues'].append(diagnostic('Permission error', stderr))
            return report
        if UNSUPPORTED.search(stderr):
            report['issues'].append(diagnostic('Unsupported codec', stderr))
            return report
        strict = report['strict'] = _decode(path, strict=True)
        _, packets, _ = audio_quality.decoder_diagnostics(stderr.splitlines())
        report['mp3_packet_errors'] = packets
        invalid_audio = bool(INVALID_AUDIO.search(stderr) and INVALID_AUDIO.search(strict['stderr']))
        # A native length deficit is meaningful after a completed decode or
        # when both decoders independently report invalid audio. An FFmpeg
        # setup failure can produce no samples from a healthy file.
        truncated = short_by_native_count and (normal['completed'] or decoded > 0 and invalid_audio)
        failed = (not normal['completed'] and not decoded and not strict['decoded_seconds']
                  and bool(metadata.get('codec')) and invalid_audio)
        suspected_length = metadata.get('stream_duration') or metadata.get('duration') or 0
        repeated_loss = (not declared and packets >= 12 and strict['returncode'] != 0
                         and suspected_length - decoded > max(.75, suspected_length * .015))
        if truncated or failed or repeated_loss:
            report['status'] = 'Verified corrupt audio'
            if truncated:
                report['reason'] = f'Decoded {decoded:.2f}s of {declared:.2f}s declared by {kind}'
            elif repeated_loss:
                report['reason'] = f'{packets} decoder packet errors and a substantial decoded length deficit'
            else:
                report['reason'] = 'Independent full-file decoder attempts could not decode the recognized audio stream'
        elif normal['completed']:
            report['status'] = 'Decoded with recoverable warnings'
            if declared:
                report['reason'] = f'{decoded:.2f}s decoded against {declared:.2f}s declared by {kind}'
            else:
                report['reason'] = f'Normal-tolerance decoding completed with {decoded:.2f}s of audio'
        else:
            report['issues'].append(diagnostic('FFmpeg decoding failure', stderr or 'No complete decoded audio',
                                               returncode=normal['returncode'], command=normal['command']))
    except FileNotFoundError as exc:
        state = 'Missing file' if not Path(path).exists() else 'FFmpeg decoding failure'
        report['issues'].append(diagnostic(state, str(exc), error=exc))
    except PermissionError as exc:
        report['issues'].append(diagnostic('Permission error', str(exc), error=exc))
    except subprocess.TimeoutExpired as exc:
        report['issues'].append(diagnostic('FFmpeg timeout', str(exc), error=exc))
    except (OSError, subprocess.SubprocessError) as exc:
        report['issues'].append(diagnostic('FFmpeg decoding failure', str(exc), error=exc))
    return report
