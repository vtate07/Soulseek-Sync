"""Audio alignment and recoverable, same-path MP3 publication."""
import hashlib
import os
from pathlib import Path
import shutil
import tempfile

import soulseek_dj_sync as sync
import overnight_timing as timing


def digest(path):
    checksum = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            checksum.update(block)
    return checksum.hexdigest()


def alignment(original, replacement, before, after, work):
    measured = timing.compare(original, replacement, before, after, search_offset=False)
    return measured['status'] == 'Verified compatible', measured['reason']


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
        if old_start:
            copy_range(old, out, 0, old_start)
        else:
            copy_range(new, out, 0, new_start)
        copy_range(new, out, new_start, new_end)
        copy_range(old, out, old_end, original.stat().st_size)
        out.flush()
        os.fsync(out.fileno())
    error = sync.validate_input(prepared, sync.probe(prepared), allow_vbr=True)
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


def verify_legacy_encoding(verified, staged):
    evidence = verified.get('quality_comparison', {}).get('replacement', {})
    candidate = verified.get('candidate', {})
    codec = candidate.get('codec')
    if not codec or sync.is_lossless_codec(codec):
        return
    if evidence.get('encoding'):
        if evidence['encoding']['source_kbps'] < 319.9:
            raise ValueError('The staged lossy source is below the 320 kbps Soulseek minimum.')
        return
    if codec == 'mp3' and staged.name == 'candidate.mp3':
        sync.verify_soulseek_source(staged, {'metadata': sync.probe(staged)})
        return
    sources = [path for path in staged.parent.glob('candidate.*') if path != staged and not path.is_symlink()]
    if len(sources) != 1 or digest(staged) != verified['staged_hash']:
        raise ValueError('Cannot verify the original lossy source for this staged upgrade')
    source = sources[0]
    sync.verify_soulseek_source(source, {'metadata': sync.probe(source)})
    sync.verify_retained_conversion(source, staged)


def approval_blocker(track):
    verified = track.get('verified') or {}
    if track.get('status') != 'review':
        return 'Select a staged candidate in Review.'
    candidate = verified.get('candidate', {})
    rate = candidate.get('kbps')
    if rate and candidate.get('codec') in ('mp3', 'aac') and rate < 319.9:
        return 'The staged source is below the 320 kbps Soulseek minimum.'
    if verified.get('applicable') is not True or verified.get('aligned') is not True:
        return (verified.get('approval_blocker') or verified.get('alignment') or
                'Search again to verify the quality and timing of this candidate.')
    staged = verified.get('staged')
    if not staged or not Path(staged).is_file():
        return 'The staged MP3 is missing. Search again to refresh the comparison.'
    return ''


def save_alternate(track, destination):
    verified = track['verified']
    if not verified.get('alternate'):
        raise ValueError('A credible, intact alternate is required.')
    if not destination:
        raise ValueError('Choose a destination for the alternate.')
    target = Path(destination).expanduser()
    if target.suffix.casefold() != '.mp3' or target.parent.resolve() != target.parent:
        raise ValueError('Choose an MP3 destination in an existing folder.')
    staged = Path(verified['staged'])
    with tempfile.NamedTemporaryFile(prefix='.dj-alternate-', suffix='.mp3', dir=target.parent, delete=False) as f:
        pending = Path(f.name)
    try:
        shutil.copyfile(staged, pending)
        if digest(pending) != verified['staged_hash'] or staged.is_symlink():
            raise ValueError('The staged alternate changed. Search again.')
        verify_legacy_encoding(verified, staged)
        sync.publish_new_download(pending, target)
    finally:
        pending.unlink(missing_ok=True)
    return target


def apply(track, checkpoint):
    action = track.get('action') or {}
    if action.get('manual_approval') is not True or action.get('automatic'):
        raise ValueError('Apply Upgrade requires explicit manual approval.')
    if blocker := approval_blocker(track):
        raise ValueError(blocker)
    original = Path(track['path'])
    verified = track['verified']
    if verified.get('improved') is False:
        raise ValueError('Existing audio retained: the comparison did not verify a compatible improvement')
    if original.suffix.lower() != '.mp3' or verified.get('applicable') is False:
        raise ValueError(verified.get('alignment') or 'A compatible same-path MP3 replacement is unavailable')
    staged = Path(verified['staged'])
    prepared = staged.parent / 'publication.mp3'
    backup = staged.parent / 'original-backup.mp3'
    if original.resolve() != original:
        raise ValueError('Library path changed since verification')
    resuming = 'after_hash' in action
    if not resuming:
        sync.check_review_destination(original, track['fingerprint'])
        if digest(original) != verified['original_hash'] or digest(staged) != verified['staged_hash']:
            raise ValueError('Original or staged audio changed since verification')
        verify_legacy_encoding(verified, staged)
        preserve_tags(original, staged, prepared)
        safe, reason = alignment(original, prepared, verified['original'], sync.probe(prepared), prepared.parent)
        if not safe:
            track.update(reason=reason)
            verified.update(applicable=False, alignment=reason, approval_blocker=reason)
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
        if resuming:
            verify_legacy_encoding(verified, staged)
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
    encoding = verified.get('quality_comparison', {}).get('replacement', {}).get('encoding')
    if replacing and encoding:
        reason += '. ' + sync.encoding_description(encoding)
    sync.ensure_tables()
    with sync.db() as db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute('SELECT 1 FROM events WHERE output_file=? AND reason=?',
                          (str(original), reason)).fetchone():
            meta = verified.get('candidate', verified['replacement']) if replacing else verified['original']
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
                        input_bitrate=round(encoding['source_kbps'] if replacing and encoding else meta['kbps']),
                        cutoff_hz=verified['replacement' if replacing else 'original']['cutoff_hz'],
                        audio_source=source,
                        **(verified.get('timing', {}) if replacing else {}))
            db.execute('UPDATE playlist_selections SET fingerprint=? WHERE output_file=? AND fingerprint=?',
                       (current, str(original), action['previous']))
