"""Audio alignment and recoverable, same-path MP3 publication."""
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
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


def apply_cross_format(track, checkpoint, original, staged, verified, action):
    """Publish an unreferenced recording beside its source and retain a private backup."""
    from duplicate_references import find_references

    target = original.with_suffix('.mp3')
    prepared = staged.parent / 'publication.mp3'
    backup = staged.parent / 'original-format-backup.bak'
    cfg = sync.config_load()
    if original.exists():
        root = Path(cfg['output_dir']).expanduser().resolve()
        references, warnings = find_references(original, root if original.is_relative_to(root) else original.parent, cfg)
        if references or warnings:
            raise ValueError('This file has DJ library references or unchecked references. Save an alternate for manual relinking.')
    if 'after_hash' not in action:
        sync.check_review_destination(original, track['fingerprint'])
        if not original.is_file() or target.exists() or target.is_symlink():
            raise ValueError('An existing MP3 would be overwritten. Choose Save Alternate.')
        if digest(original) != verified['original_hash'] or digest(staged) != verified['staged_hash']:
            raise ValueError('Original or staged audio changed since verification')
        verify_legacy_encoding(verified, staged)
        meta = sync.probe(original, include_tags=True)
        cmd = ['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', str(staged), '-i', str(original),
               '-map', '0:a:0', '-map_metadata', '1', '-map_chapters', '-1', '-c:a', 'copy']
        for index in meta['artwork_streams']:
            cmd += ['-map', f'1:{index}', '-c:v', 'copy']
        completed = sync.run_command([*cmd, str(prepared)], capture_output=True, text=True, timeout=60)
        if completed.returncode:
            raise RuntimeError('Could not preserve the original metadata or artwork')
        inspected = sync.probe(prepared, include_tags=True)
        if not inspected.get('artwork_streams') and meta.get('artwork_streams'):
            raise ValueError('Could not preserve artwork')
        if any(meta.get('tags', {}).get(key) and
               meta['tags'][key] != inspected.get('tags', {}).get(key)
               for key in ('artist', 'title', 'album', 'track', 'remixer', 'version')):
            raise ValueError('Could not preserve title, version, or album metadata')
        copied_pcm, staged_pcm = sync.pcm_sha256(prepared, 24), sync.pcm_sha256(staged, 24)
        if not copied_pcm or copied_pcm != staged_pcm:
            raise ValueError('Prepared replacement does not match verified audio')
        if backup.is_symlink():
            raise ValueError('Recoverable backup path changed.')
        atomic_copy(original, backup, mode_source=original)
        if digest(backup) != verified['original_hash'] or digest(original) != verified['original_hash']:
            raise ValueError('Original changed while creating the recoverable backup')
        action.update(after_hash=digest(prepared), backup=str(backup), target=str(target))
        checkpoint()
    if backup.is_symlink() or not backup.is_file() or digest(backup) != verified['original_hash']:
        raise ValueError('Recoverable original is unavailable.')
    if target.parent.resolve() != target.parent or target.is_symlink():
        raise ValueError('The destination changed.')
    if not target.exists():
        if not original.is_file() or digest(original) != verified['original_hash']:
            raise ValueError('The original changed before publication.')
        if digest(prepared) != action['after_hash']:
            raise ValueError('Prepared MP3 changed after verification.')
        with tempfile.NamedTemporaryFile(prefix='.dj-upgrade-', suffix='.mp3', dir=target.parent, delete=False) as temp:
            pending = Path(temp.name)
        try:
            shutil.copyfile(prepared, pending)
            sync.publish_new_download(pending, target)
        finally:
            pending.unlink(missing_ok=True)
    if digest(target) != action['after_hash']:
        raise ValueError('A different MP3 already exists in the destination.')
    try:
        if original.exists():
            if original.is_symlink() or digest(original) != verified['original_hash']:
                raise ValueError('Original changed after publication.')
            original.unlink()
        _record(track, action)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        if not original.exists() and not original.is_symlink():
            atomic_copy(backup, original)
        if original.is_file() and digest(target) == action['after_hash']:
            target.unlink()
        raise
    track.update(path=str(target), status='upgraded', reason='Applied verified upgrade with recoverable backup',
                 publication=action)
    track.pop('action')
    checkpoint()
    prepared.unlink(missing_ok=True)
    staged.unlink(missing_ok=True)


def apply(track, checkpoint):
    action = track.get('action') or {}
    if action.get('manual_approval') is not True or action.get('automatic'):
        raise ValueError('Apply Upgrade requires explicit manual approval.')
    original = Path(track['path'])
    verified = track.get('verified') or {}
    staged = Path(verified.get('staged') or '')
    if track['status'] != 'review':
        raise ValueError('Select a staged candidate in Review.')
    if verified.get('applicable') is False or verified.get('aligned') is False or verified.get('improved') is False:
        raise ValueError('Replacement needs a verified quality improvement and compatible cue timing.')
    if staged.suffix.lower() != '.mp3':
        raise ValueError('The staged replacement must be an MP3.')
    if staged.is_symlink() or not staged.is_file() or staged.resolve() == original:
        raise ValueError('The staged MP3 is missing or invalid.')
    prepared = staged.parent / 'publication.mp3'
    if original.resolve() != original:
        raise ValueError('Library path changed since verification')
    if original.suffix.lower() != '.mp3':
        return apply_cross_format(track, checkpoint, original, staged, verified, action)
    resuming = 'after_hash' in action
    backup = staged.parent / 'original-before-upgrade.bak'
    if not resuming:
        sync.check_review_destination(original, track['fingerprint'])
        if digest(original) != verified['original_hash'] or digest(staged) != verified['staged_hash']:
            raise ValueError('Original or staged audio changed since verification')
        verify_legacy_encoding(verified, staged)
        preserve_tags(original, staged, prepared)
        if backup.is_symlink():
            raise ValueError('Recoverable backup path changed.')
        atomic_copy(original, backup, mode_source=original)
        if digest(backup) != verified['original_hash'] or digest(original) != verified['original_hash']:
            raise ValueError('Could not establish an unchanged recoverable backup')
        action.update(after_hash=digest(prepared), backup=str(backup))
        checkpoint()
    current = digest(original)
    if current != action['after_hash']:
        if current != verified['original_hash'] or digest(prepared) != action['after_hash']:
            raise ValueError('Library file or prepared replacement changed since approval')
        if not backup.is_file():
            atomic_copy(original, backup, mode_source=original)
        if backup.is_symlink() or digest(backup) != verified['original_hash']:
            raise ValueError('Recoverable original is unavailable')
        action['backup'] = str(backup)
    try:
        if current != action['after_hash']:
            atomic_copy(prepared, original, mode_source=original, expected=current)
        if digest(original) != action['after_hash']:
            raise ValueError('Could not verify the published replacement')
        _record(track, action)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        if backup.is_file() and not backup.is_symlink() and digest(original) == action['after_hash']:
            atomic_copy(backup, original, mode_source=original, expected=action['after_hash'])
        raise
    track.update(status='upgraded', reason='Applied manually approved same-path MP3',
                 publication=action)
    track.pop('action')
    checkpoint()
    try:
        prepared.unlink(missing_ok=True)
        staged.unlink(missing_ok=True)
    except OSError as exc:
        track['reason'] += f'. Could not clear staging: {exc}'
        checkpoint()


def _record(track, action):
    original = Path(action.get('target') or track['path'])
    current = sync.fingerprint(original)
    item, verified = track['item'], track['verified']
    reason = 'Overnight quality upgrade ' + action['token']
    encoding = verified.get('quality_comparison', {}).get('replacement', {}).get('encoding')
    if encoding:
        reason += '. ' + sync.encoding_description(encoding)
    sync.ensure_tables()
    with sync.db() as db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute('SELECT 1 FROM events WHERE output_file=? AND reason=?',
                          (str(original), reason)).fetchone():
            meta = verified.get('candidate') or verified['replacement']
            from overnight_audio import UPGRADE
            status = ('REVIEW_SPECTRUM' if verified.get('replacement_status') in ('REVIEW', 'LAST RESORT')
                      else 'PASS_BASIC_SCREEN')
            sync.record(connection=db, output_file=str(original), source_file=verified['staged'],
                        source_artist=item['artist'], source_title=item['title'], source_ref=item['uri'],
                        media_id=item.get('media_id'), credits_json=sync.credits_payload(item),
                        status=status, reason=reason, input_codec=meta['codec'],
                        input_bitrate=round(encoding['source_kbps'] if encoding else meta['kbps']),
                        cutoff_hz=verified['replacement'].get('cutoff_hz'),
                        audio_source=UPGRADE,
                        **verified.get('timing', {}))
            db.execute('UPDATE playlist_selections SET fingerprint=?, output_file=? '
                       'WHERE output_file=? AND fingerprint=?',
                       (current, str(original), track['path'], action['previous']))
