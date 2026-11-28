"""Audio alignment and recoverable, same-path MP3 publication."""
import array
import hashlib
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import soulseek_dj_sync as sync


def digest(path):
    checksum = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            checksum.update(block)
    return checksum.hexdigest()


def alignment(original, replacement, before, after, work):
    if (before['channels'] != after['channels'] or before['sample_rate'] != after['sample_rate']
            or abs(before['duration'] - after['duration']) > .05):
        return False, 'Duration, channel count or sample rate changed; check cues and beatgrids'
    channels = before['channels']
    temporary = [work / 'original.pcm.tmp', work / 'replacement.pcm.tmp']
    try:
        for path, target in zip((original, replacement), temporary):
            result = sync.run_command(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-y', '-i', str(path),
                                       '-map', '0:a:0', '-ar', '4000', '-c:a', 'pcm_s16le',
                                       '-f', 's16le', str(target)], capture_output=True, timeout=180)
            if result.returncode:
                return False, 'Audio alignment could not be measured'
        if abs(temporary[0].stat().st_size - temporary[1].stat().st_size) > 80 * channels:
            return False, 'Decoded lengths differ by more than 10 ms; check cues and beatgrids'
        checked = 0
        with temporary[0].open('rb') as left, temporary[1].open('rb') as right:
            while True:
                samples = [array.array('h', stream.read(8000 * channels)) for stream in (left, right)]
                if sys.byteorder == 'big':
                    for values in samples:
                        values.byteswap()
                count = min(map(len, samples))
                if count < 800 * channels:
                    break
                for channel in range(channels):
                    a, b = (values[channel:count:channels] for values in samples)
                    aa, bb = sum(x * x for x in a), sum(y * y for y in b)
                    if max(aa, bb) < len(a) * 30 ** 2:
                        continue
                    similarity = sum(x * y for x, y in zip(a, b)) / math.sqrt(aa * bb) if aa and bb else 0
                    if similarity < .995:
                        return False, 'Waveform alignment differs; check the edit, cues and beatgrids'
                    checked += 1
        if checked >= 3 * channels:
            return True, 'Decoded lengths and one-second waveform blocks agree at zero offset'
        return False, 'Insufficient audible samples to establish alignment'
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return False, f'Audio alignment could not be measured: {exc}'
    finally:
        for path in temporary:
            path.unlink(missing_ok=True)


def tag_bounds(path):
    """Find leading ID3v2 tags and trailing APEv2/ID3v1, preserving exact bytes."""
    size = path.stat().st_size
    start, end = 0, size
    with path.open('rb') as stream:
        while end - start >= 10:
            stream.seek(start)
            header = stream.read(10)
            if header[:3] != b'ID3':
                break
            if any(byte >= 128 for byte in header[6:10]):
                raise ValueError('Invalid ID3 tag size')
            start += 10 + sum(byte << shift for byte, shift in zip(header[6:10], (21, 14, 7, 0)))
            if header[3] == 4 and header[5] & 0x10:
                start += 10
        if end - start >= 128:
            stream.seek(end - 128)
            if stream.read(3) == b'TAG':
                end -= 128
        if end - start >= 32:
            stream.seek(end - 32)
            footer = stream.read(32)
            if footer[:8] == b'APETAGEX':
                flags = int.from_bytes(footer[20:24], 'little')
                tag_size = int.from_bytes(footer[12:16], 'little')
                if tag_size < 32:
                    raise ValueError('Invalid APE tag size')
                end -= tag_size + (32 if flags & (1 << 31) else 0)
        if end - start >= 9:
            stream.seek(end - 9)
            if stream.read(9) in (b'LYRICSEND', b'LYRICS200'):
                raise ValueError('This file has Lyrics3 metadata that cannot be preserved automatically')
    if start >= end or max(start, size - end) > 64 * 1024 * 1024:
        raise ValueError('Invalid or unusually large MP3 tags')
    return start, end


def copy_range(source, target, start, end):
    source.seek(start)
    remaining = end - start
    while remaining:
        chunk = source.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise OSError('MP3 changed while copying metadata')
        target.write(chunk)
        remaining -= len(chunk)


def preserve_tags(original, replacement, prepared, *, allow_vbr=False):
    old_start, old_end = tag_bounds(original)
    new_start, new_end = tag_bounds(replacement)
    with original.open('rb') as old, replacement.open('rb') as new, prepared.open('wb') as out:
        copy_range(old, out, 0, old_start)
        copy_range(new, out, new_start, new_end)
        copy_range(old, out, old_end, original.stat().st_size)
        out.flush()
        os.fsync(out.fileno())
    error = sync.validate_input(prepared, sync.probe(prepared), allow_vbr=allow_vbr)
    if error:
        raise ValueError(error)


def atomic_copy(source, target, *, mode_source=None, expected=None):
    fd, filename = tempfile.mkstemp(prefix='.dj-overnight-', suffix='.tmp', dir=target.parent)
    pending = Path(filename)
    try:
        with os.fdopen(fd, 'wb') as out, source.open('rb') as incoming:
            shutil.copyfileobj(incoming, out)
            out.flush()
            os.fsync(out.fileno())
        if mode_source:
            shutil.copymode(mode_source, pending)
        if expected and (target.resolve() != target or digest(target) != expected):
            raise ValueError('Library file changed while preparing publication')
        pending.replace(target)
        if os.name == 'posix':
            directory = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        pending.unlink(missing_ok=True)


def apply(track, checkpoint):
    original = Path(track['path'])
    verified = track['verified']
    if verified.get('improved') is False:
        raise ValueError('Existing audio retained: the comparison did not verify a compatible improvement')
    if original.suffix.lower() != '.mp3' or verified.get('applicable') is False:
        raise ValueError(verified.get('alignment') or 'A compatible same-path MP3 replacement is unavailable')
    staged = Path(verified['staged'])
    action = track['action']
    prepared = staged.parent / 'publication.mp3'
    backup = staged.parent / 'original-backup.mp3'
    if original.resolve() != original:
        raise ValueError('Library path changed since verification')
    if 'after_hash' not in action:
        sync.check_review_destination(original, track['fingerprint'])
        if digest(original) != verified['original_hash'] or digest(staged) != verified['staged_hash']:
            raise ValueError('Original or staged audio changed since verification')
        preserve_tags(original, staged, prepared)
        if action.get('automatic') or track.get('manual_request'):
            safe, reason = alignment(original, prepared, verified['original'], sync.probe(prepared), prepared.parent)
            if not safe:
                track.update(reason=reason)
                if track.get('manual_request'):
                    verified.update(applicable=False, alignment=reason)
                track.pop('action')
                checkpoint()
                prepared.unlink(missing_ok=True)
                return
        if not backup.exists():
            atomic_copy(original, backup)
        if digest(backup) != verified['original_hash']:
            raise ValueError('Backup does not match the original audio')
        action.update(after_hash=digest(prepared), backup=str(backup))
        checkpoint()
    current = digest(original)
    if current != action['after_hash']:
        if current != verified['original_hash'] or digest(prepared) != action['after_hash']:
            raise ValueError('Library file or prepared replacement changed since approval')
        if digest(backup) != verified['original_hash']:
            raise ValueError('Original backup is missing or changed')
        atomic_copy(prepared, original, mode_source=original, expected=current)
    _record(track, action, replacing=True)
    track.update(status='upgraded', reason='Applied verified same-path MP3; original backup retained',
                 publication=action)
    track.pop('action')
    checkpoint()
    prepared.unlink(missing_ok=True)


def rollback(track, checkpoint):
    original = Path(track['path'])
    published = track['publication']
    backup = Path(published['backup'])
    before = track['verified']['original_hash']
    if original.resolve() != original or digest(backup) != before:
        raise ValueError('Library path or rollback copy changed')
    current = digest(original)
    if current != before:
        if current != published['after_hash']:
            raise ValueError('Library file changed after upgrade')
        atomic_copy(backup, original, mode_source=original, expected=current)
    _record(track, track['action'], replacing=False)
    track.update(status='rolled back', reason='Original MP3 restored from backup',
                 fingerprint=sync.fingerprint(original))
    track.pop('action')
    checkpoint()


def _record(track, action, *, replacing):
    original = Path(track['path'])
    current = sync.fingerprint(original)
    item, verified = track['item'], track['verified']
    reason = ('Overnight quality upgrade' if replacing else 'Overnight rollback') + ' ' + action['token']
    sync.ensure_tables()
    with sync.db() as db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute('SELECT 1 FROM events WHERE output_file=? AND reason=?',
                          (str(original), reason)).fetchone():
            meta = verified['replacement' if replacing else 'original']
            from overnight_audio import UPGRADE, YOUTUBE
            status = 'PASS_BASIC_SCREEN'
            source = UPGRADE if replacing else YOUTUBE
            if track.get('manual_request'):
                source = UPGRADE if replacing else track.get('source')
                if not replacing and not source:
                    status = 'OVERNIGHT_ROLLBACK'
                elif (verified.get('replacement_status') if replacing else track.get('current_quality')) in (
                        'REVIEW', 'LAST RESORT'):
                    status = 'REVIEW_SPECTRUM'
            sync.record(connection=db, output_file=str(original), source_file=verified['staged'],
                        source_artist=item['artist'], source_title=item['title'], source_ref=item['uri'],
                        media_id=item.get('media_id'), credits_json=sync.credits_payload(item),
                        status=status, reason=reason, input_codec=meta['codec'],
                        input_bitrate=round(meta['kbps']), cutoff_hz=meta['cutoff_hz'],
                        audio_source=source,
                        **(verified.get('timing', {}) if replacing else {}))
            db.execute('UPDATE playlist_selections SET fingerprint=? WHERE output_file=? AND fingerprint=?',
                       (current, str(original), action['previous']))
