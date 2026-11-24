"""Read and replace front-cover frames without rewriting audio or other tags."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
from contextlib import closing
import sqlite3
import tempfile

from overnight_library import copy_range
from soulseek_dj_sync import filename_credits, probe, quality_identity
from dj_sync_runtime import run_command

MAX_TAG = 32 * 1024 * 1024
MAX_IMAGE = 10 * 1024 * 1024
ENCODINGS = ('latin1', 'utf-16', 'utf-16-be', 'utf-8')
TEXT_FIELDS = {
    b'TP1': 'artist', b'TPE1': 'artist', b'TT2': 'title', b'TIT2': 'title',
    b'TAL': 'album', b'TALB': 'album', b'TPB': 'label', b'TPUB': 'label',
    b'TRC': 'isrc', b'TSRC': 'isrc',
}


@dataclass
class Track:
    path: Path
    identity: str
    artist: str
    title: str
    album: str
    label: str
    isrc: str
    has_cover: bool
    release_id: str = ''
    source_url: str = ''


def _size(data, syncsafe):
    if not syncsafe:
        return int.from_bytes(data, 'big')
    if any(byte >= 128 for byte in data):
        raise ValueError('Invalid ID3 tag size')
    size = 0
    for byte in data:
        size = (size << 7) | byte
    return size


def _size_bytes(size, syncsafe, width):
    if not syncsafe:
        return size.to_bytes(width, 'big')
    return bytes((size >> (7 * shift)) & 127 for shift in reversed(range(width)))


def _read_tag(stream):
    header = stream.read(10)
    if not header.startswith(b'ID3'):
        return b'ID3\x03\x00\x00', 0, []
    if len(header) != 10 or header[3] not in (2, 3, 4) or header[4:6] != b'\0\0':
        raise ValueError('This ID3 tag uses features that require a different tag editor')
    version = header[3]
    size = _size(header[6:], True)
    if size > MAX_TAG:
        raise ValueError('ID3 tag exceeds the 32 MiB limit')
    body = stream.read(size)
    if len(body) != size:
        raise ValueError('Incomplete ID3 tag')
    id_width, size_width, header_width = (3, 3, 6) if version == 2 else (4, 4, 10)
    frames = []
    offset = 0
    while offset < size and body[offset]:
        frame_header = body[offset:offset + header_width]
        frame_id = frame_header[:id_width]
        if len(frame_header) != header_width or not re.fullmatch(rb'[A-Z0-9]+', frame_id):
            raise ValueError('Invalid ID3 frame header')
        frame_size = _size(frame_header[id_width:id_width + size_width], version == 4)
        end = offset + header_width + frame_size
        if end > size:
            raise ValueError('Incomplete ID3 frame')
        frames.append((frame_id, frame_header, body[offset + header_width:end]))
        offset = end
    if any(body[offset:]):
        raise ValueError('Unexpected data after the ID3 frames')
    if stream.read(3) == b'ID3':
        raise ValueError('Multiple leading ID3 tags require a different tag editor')
    return header[:6], 10 + size, frames


def _picture(frame):
    frame_id, header, data = frame
    if frame_id not in (b'PIC', b'APIC'):
        return None
    if (frame_id == b'APIC' and header[-1]) or not data or data[0] >= len(ENCODINGS):
        raise ValueError('Unsupported embedded picture frame')
    encoding = data[0]
    if frame_id == b'PIC':
        cursor = 4
    else:
        cursor = data.find(b'\0', 1) + 1
        if cursor < 2:
            raise ValueError('Invalid embedded picture format')
    if cursor >= len(data):
        raise ValueError('Incomplete embedded picture frame')
    picture_type = data[cursor]
    width = 2 if encoding in (1, 2) else 1
    for offset in range(cursor + 1, len(data), width):
        if data[offset:offset + width] == b'\0' * width:
            return picture_type, data[offset + width:]
    raise ValueError('Incomplete embedded picture description')


def inspect_track(path):
    identity = quality_identity(path)
    artist, title = filename_credits(path)
    fields = {}
    with path.open('rb') as stream:
        _, _, frames = _read_tag(stream)
        if stream.seek(0, os.SEEK_END) >= 128:
            stream.seek(-128, os.SEEK_END)
            legacy = stream.read(128)
            if legacy.startswith(b'TAG'):
                for name, offset in (('title', 3), ('artist', 33), ('album', 63)):
                    fields[name] = legacy[offset:offset + 30].decode('latin1').strip('\x00 ')
    for frame_id, header, data in frames:
        name = TEXT_FIELDS.get(frame_id)
        if frame_id in (b'TXX', b'TXXX') and data and data[0] < len(ENCODINGS) and (len(header) == 6 or not header[-1]):
            desc, _, value = data[1:].decode(ENCODINGS[data[0]], errors='replace').partition('\0')
            if desc.strip().casefold() in ('musicbrainz album id', 'musicbrainz release id'):
                fields['release_id'] = value.strip('\0 ').lower()
        if name and data and data[0] < len(ENCODINGS) and (len(header) == 6 or not header[-1]):
            value = data[1:].decode(ENCODINGS[data[0]], errors='replace').split('\0')[0].strip()
            if value:
                fields[name] = value
    pictures = [_picture(frame) for frame in frames]
    if quality_identity(path) != identity:
        raise ValueError('MP3 changed during the scan')
    return Track(path, identity, fields.get('artist') or artist, fields.get('title') or title,
                 fields.get('album', ''), fields.get('label', ''), fields.get('isrc', ''),
                 any(pic and pic[1] for pic in pictures), fields.get('release_id', ''))


def enrich_tracks(tracks, database):
    """Use completed download credits for missing or filename-derived tags."""
    if not database or not Path(database).is_file():
        return
    by_path = {str(track.path): track for track in tracks}
    try:
        with closing(sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
            for row in db.execute(
                'SELECT output_file,source_artist,source_title,source_ref FROM events '
                "WHERE output_file IS NOT NULL AND status IN ('PASS_BASIC_SCREEN','REVIEW_SPECTRUM',"
                "'EXTENDED_UPGRADED','EXTENDED_DOWNLOADED','NORMAL_FALLBACK','EXTENDED_EXISTING') ORDER BY id DESC"
            ):
                path, artist, title, url = row
                track = by_path.pop(path, None)
                if not track:
                    continue
                stem_artist, stem_title = filename_credits(track.path)
                if artist and (not track.artist or track.artist == stem_artist):
                    track.artist = artist
                # The filename may carry a version the download's source title
                # omitted. Keep that version evidence.
                if title and (not track.title or track.title == stem_title and not stem_artist):
                    track.title = title
                track.source_url = url or ''
                if not by_path:
                    break
    except sqlite3.Error:
        return


def existing_image(track):
    if quality_identity(track.path) != track.identity:
        raise ValueError('MP3 changed. Rescan the folder before reviewing this track.')
    with track.path.open('rb') as stream:
        _, _, frames = _read_tag(stream)
    pictures = [pic for frame in frames if (pic := _picture(frame)) and pic[1]]
    return next((data for kind, data in pictures if kind == 3), pictures[0][1] if pictures else b'')


def _image_format(data):
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return b'PNG', b'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return b'JPG', b'image/jpeg'
    return None


def image_preview(data, *, fit=True):
    if not data:
        return b''
    if len(data) > MAX_IMAGE:
        raise ValueError('Image exceeds the 10 MiB limit')
    args = ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-max_pixels', '25000000',
            '-f', 'image2pipe', '-i', 'pipe:0', '-frames:v', '1']
    if fit:
        args += ['-vf', "scale='min(225,iw)':'min(225,ih)':force_original_aspect_ratio=decrease"]
    result = run_command(args + ['-c:v', 'png', '-f', 'image2pipe', 'pipe:1'],
                         input=data, capture_output=True, timeout=15)
    if result.returncode or not result.stdout.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('Could not read the image')
    return result.stdout


def local_image(path):
    with Path(path).open('rb') as stream:
        data = stream.read(MAX_IMAGE + 1)
    return proposed_image(data)


def proposed_image(data):
    if not _image_format(data):
        raise ValueError('Select a JPEG or PNG image')
    return data, image_preview(data)


def replace_cover(track, image, *, backup_dir=None):
    """Atomically publish the approved image with all other file bytes intact."""
    kind = _image_format(image)
    if not kind or len(image) > MAX_IMAGE:
        raise ValueError('Replacement must be a JPEG or PNG within 10 MiB')
    image_preview(image)
    path = track.path

    def check_identity():
        if path.resolve() != path or quality_identity(path) != track.identity:
            raise ValueError('MP3 changed. Rescan before approving replacement.')

    check_identity()
    audio = probe(path, timeout=15)
    if audio['codec'] != 'mp3' or audio['container'] != 'mp3':
        raise ValueError('Expected an MP3 file, but detected '
                         f"{audio['codec'] or 'unknown audio'} in {audio['container'] or 'an unknown container'}")
    fd, name = tempfile.mkstemp(prefix='.dj-artwork-', suffix='.tmp', dir=path.parent)
    pending = Path(name)
    try:
        with os.fdopen(fd, 'wb') as out, path.open('rb') as original:
            header, end, frames = _read_tag(original)
            version = header[3]
            pictures = [_picture(frame) for frame in frames]
            front_type = 3 if any(pic and pic[0] == 3 for pic in pictures) else 0
            kept = []
            for frame, picture in zip(frames, pictures):
                if picture and picture[0] == front_type:
                    continue
                kept.extend(frame[1:])
            fmt, mime = kind
            frame_id = b'PIC' if version == 2 else b'APIC'
            payload = b'\0' + (fmt if version == 2 else mime + b'\0') + b'\x03\0' + image
            size = _size_bytes(len(payload), version == 4, 3 if version == 2 else 4)
            kept.extend((frame_id + size + (b'' if version == 2 else b'\0\0'), payload))
            size = sum(map(len, kept))
            padding = max(0, end - 10 - size)
            if size + padding > MAX_TAG:
                raise ValueError('Updated ID3 tag exceeds the 32 MiB limit')
            out.write(header + _size_bytes(size + padding, True, 4))
            for part in kept:
                out.write(part)
            out.write(b'\0' * padding)
            copy_range(original, out, end, os.fstat(original.fileno()).st_size)
            shutil.copystat(path, pending)
            out.flush()
            os.fsync(out.fileno())
        check_identity()
        with pending.open('rb') as prepared:
            _, _, verified = _read_tag(prepared)
            if not any(_picture(frame) == (3, image) for frame in verified):
                raise ValueError('The embedded front cover could not be verified')
        if backup_dir is not None:
            backup_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.tags-', dir=backup_dir) as staging:
                stage = Path(staging)
                with path.open('rb') as original, (stage / 'original.id3').open('wb') as backup:
                    copy_range(original, backup, 0, end)
                    backup.flush()
                    os.fsync(backup.fileno())
                with (stage / 'track.json').open('w', encoding='utf-8') as manifest:
                    json.dump({'path': str(path), 'identity': track.identity, 'audio_offset': end}, manifest)
                    manifest.flush()
                    os.fsync(manifest.fileno())
                stage.rename(stage.with_name('tags-' + stage.name.removeprefix('.tags-')))
        check_identity()
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)
