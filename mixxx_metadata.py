"""Normalize Mixxx metadata and timing in the source decoder's timebase."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import hashlib
import math
import os
from pathlib import Path
import re
import stat
import struct


# Chromatic key enum order in Mixxx 2.5.6's key protobuf.
CAMELOT = ('', '8B', '3B', '10B', '5B', '12B', '7B', '2B', '9B', '4B', '11B', '6B', '1B',
           '5A', '12A', '7A', '2A', '9A', '4A', '11A', '6A', '1A', '8A', '3A', '10A')
TEXT_FIELDS = {'title': 'Name', 'artist': 'Artist', 'album': 'Album', 'genre': 'Genre',
               'composer': 'Composer', 'grouping': 'Grouping', 'comment': 'Comments'}
MAX_HOT_CUES = 16
REKORDBOX_SUFFIXES = {'.mp3', '.m4a', '.mp4', '.wav', '.aif', '.aiff', '.flac', '.fla'}
SAMPLE_BYTES = 32768
XML_INVALID = re.compile(r'[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]')


@dataclass
class Track:
    source_id: int
    added: str
    path: str
    media: dict | None
    tags: dict
    bpm: float | None
    grid: dict
    marks: dict
    unsupported: list
    warnings: list[str]

    @property
    def label(self):
        return ' – '.join(filter(None, (self.tags.get('Artist'), self.tags.get('Name')))) or (
            Path(self.path).name or f'Mixxx track {self.source_id}')

    def as_source(self):
        return {key: getattr(self, key) for key in (
            'source_id', 'added', 'path', 'media', 'tags', 'bpm', 'grid', 'marks', 'unsupported')}


def file_stat(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def fingerprint(path, previous=None, *, resample=False):
    """Read three bounded windows when a file's stat signature changes."""
    path = Path(path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        raise OSError(f'Audio is not a readable, nonempty regular file: {path}')
    signature = file_stat(info)
    resolved = str(path.resolve(strict=True))
    if previous and previous['stat'] == signature and not resample:
        return {**previous, 'resolved': resolved}
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        if file_stat(os.fstat(stream.fileno())) != signature:
            raise OSError(f'Audio changed during inspection: {path}')
        offsets = {max(0, int((info.st_size - SAMPLE_BYTES) * proportion)) for proportion in (0, .5, 1)}
        for offset in sorted(offsets):
            stream.seek(offset)
            digest.update(stream.read(SAMPLE_BYTES))
        if file_stat(os.fstat(stream.fileno())) != signature or file_stat(path.stat()) != signature:
            raise OSError(f'Audio changed during inspection: {path}')
    return {'resolved': resolved, 'stat': signature, 'sample': digest.hexdigest()}


def content_signature(media):
    return (media['stat'][2], media['sample']) if media else None


def read_varint(data, start):
    value = 0
    for index in range(10):
        if start + index >= len(data):
            break
        byte = data[start + index]
        value |= (byte & 127) << (7 * index)
        if byte < 128 and (index < 9 or byte <= 1):
            return value, start + index + 1
    raise ValueError('Invalid protobuf integer')


def proto_fields(data):
    """The scalar wire types used by Mixxx's BeatGrid-2.0 record."""
    result, position = {}, 0
    while position < len(data):
        tag, position = read_varint(data, position)
        number, wire = divmod(tag, 8)
        if not number:
            raise ValueError('Invalid protobuf field number')
        if wire == 0:
            value, position = read_varint(data, position)
        else:
            size = {1: 8, 5: 4}.get(wire)
            if wire == 2:
                size, position = read_varint(data, position)
            if size is None or position + size > len(data):
                raise ValueError('Invalid protobuf field length')
            value = data[position:position + size]
            position += size
        result[number] = (wire, value)
    return result


def decode_fixed_grid(blob):
    grid = proto_fields(blob)
    bpm = proto_fields(grid[1][1])[1]
    anchor = proto_fields(grid[2][1])[1]
    if grid[1][0] != 2 or grid[2][0] != 2 or bpm[0] != 1 or anchor[0] != 0:
        raise ValueError('Invalid fixed grid fields')
    frame = anchor[1] & 0xffffffff
    if frame >= 0x80000000:
        frame -= 0x100000000
    return frame, struct.unpack('<d', bpm[1])[0]


def finite(value):
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def positive_int(value):
    try:
        number = int(str(value).split('/')[0])
    except (TypeError, ValueError):
        return None
    return number if 0 < number <= 2147483647 else None


def rgb(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    # Mixxx has used both RGB and opaque ARGB integers.
    if 0 <= value <= 0xffffff or 0xff000000 <= (value & 0xffffffff) <= 0xffffffff:
        return value & 0xffffff
    return None


def grid_from(row, rate, duration, warnings, unsupported):
    raw, kind = row['beats'], row['beats_version']
    if not raw:
        warnings.append('Missing beatgrid')
        return {'kind': 'missing'}
    signature = hashlib.sha256(raw if isinstance(raw, bytes) else str(raw).encode()).hexdigest()
    if kind in ('BeatGrid-1.0', 'BeatGrid-2.0') and rate:
        try:
            try:
                frame, bpm = decode_fixed_grid(raw)
            except (KeyError, TypeError, ValueError, struct.error):
                if kind != 'BeatGrid-1.0':
                    raise
                # Legacy blobs stored two native doubles. Intel and Apple Silicon Macs use little endian.
                bpm, frame = struct.unpack('<dd', raw)
            start = frame / rate
            if 0 < bpm <= 1000 and (duration is None or start < duration) and -60 <= start < math.inf:
                return {'kind': 'fixed', 'start': round(start, 9), 'bpm': round(bpm, 8),
                        'meter': '4/4', 'beat': 1}
        except (KeyError, TypeError, ValueError, struct.error):
            pass
        message = 'Suspicious timing: fixed beatgrid could not be decoded or is out of range'
    elif kind == 'BeatMap-1.0':
        message = 'Unsupported variable-tempo grid; omitted from XML'
    elif not rate:
        message = 'Suspicious timing: the grid has no usable Mixxx sample rate'
    else:
        message = f'Unsupported beatgrid format {kind or "(unknown)"}'
    warnings.append(message)
    unsupported.append(message)
    return {'kind': 'unsupported', 'format': str(kind or 'unknown'), 'digest': signature, 'rate': rate}


def marks_from(rows, rate, duration, warnings, unsupported):
    marks = {}
    duplicate_slots = {slot for slot, count in Counter(
        row['hotcue'] for row in rows if 0 <= row['hotcue'] < MAX_HOT_CUES).items() if count > 1}
    for row in rows:
        kind, slot = row['type'], row['hotcue']
        if kind == 8:  # Derived audible range, not an authored mark.
            continue
        if kind not in (1, 2, 4) or slot >= MAX_HOT_CUES or slot < -1 or (kind == 2 and slot != -1):
            description = {5: 'jump cue', 6: 'intro marker', 7: 'outro marker'}.get(kind, f'cue type {kind}, slot {slot}')
            unsupported.append(description)
            continue
        if slot in duplicate_slots:
            unsupported.append(f'Duplicate source marks in hot cue slot {slot + 1}')
            continue
        position, length = finite(row['position']), finite(row['length'])
        if not rate or position is None or position < 0 or (kind == 4 and (length is None or length <= 0)):
            warnings.append(f'Suspicious timing: cue record {row["id"]} has invalid position, length or sample rate')
            unsupported.append(f'Invalid cue record {row["id"]}')
            continue
        start = position / (2 * rate)
        end = (position + length) / (2 * rate) if kind == 4 else None
        if duration is not None and max(start, end or 0) > duration + 0.01:
            warnings.append(f'Suspicious timing: cue record {row["id"]} falls outside the audio duration')
            unsupported.append(f'Out-of-range cue record {row["id"]}')
            continue
        key = f'h{slot}' if slot >= 0 else f'm{row["id"]}'
        marks[key] = {'num': slot, 'type': 4 if kind == 4 else 0, 'start': round(start, 9),
                      'end': round(end, 9) if end is not None else None,
                      'label': XML_INVALID.sub('', row['label'] or ''), 'color': rgb(row['color'])}
    return marks


def normalize_track(row, cue_rows, previous_media=None):
    warnings, unsupported = [], []
    path = row['audio'] or ''
    media = None
    try:
        audio = Path(path)
        if not audio.is_absolute() or row['fs_deleted']:
            raise OSError('Mixxx marks this audio missing or has no absolute file path')
        media = fingerprint(audio, previous_media)
    except (OSError, ValueError, RuntimeError) as exc:
        warnings.append(f'Missing or unavailable audio: {exc}')
    tags = {}
    for source, field in TEXT_FIELDS.items():
        original = str(row[source] or '')
        clean = XML_INVALID.sub('', original)
        if clean != original:
            unsupported.append(f'Invalid XML characters in {field} were omitted')
        if clean:
            tags[field] = clean
    for source, field in (('year', 'Year'), ('tracknumber', 'TrackNumber'), ('bitrate', 'BitRate'),
                          ('samplerate', 'SampleRate')):
        value = positive_int(row[source])
        if value:
            tags[field] = value
    if row['album_artist'] and row['album_artist'] != row['artist']:
        unsupported.append('Separate Album Artist field')
    duration = finite(row['duration'])
    duration = duration if duration is not None and duration > 0 else None
    if duration is not None:
        tags['TotalTime'] = max(1, round(duration))
    if media:
        tags['Size'] = media['stat'][2]
    rate = tags.get('SampleRate')
    bpm = finite(row['bpm'])
    if bpm is not None and bpm > 1000:
        warnings.append('Suspicious timing: Mixxx BPM exceeds 1,000')
    bpm = round(bpm, 8) if bpm is not None and 0 < bpm <= 1000 else None
    key_id = positive_int(row['key_id'])
    key = CAMELOT[key_id] if key_id and key_id < len(CAMELOT) else XML_INVALID.sub('', row['key'] or '')
    if key:
        tags['Tonality'] = key
    rating = finite(row['rating'])
    if rating in range(6):
        tags['Rating'] = int(rating) * 51
    color = rgb(row['color'])
    if color is not None:
        tags['Colour'] = f'0x{color:06X}'
    grid = grid_from(row, rate, duration, warnings, unsupported)
    grid_bpm = grid.get('bpm')
    if any(value is not None and not 40 <= value <= 250 for value in (bpm, grid_bpm)):
        warnings.append('Unusual BPM: outside 40–250 BPM')
    if bpm is not None and grid_bpm is not None and abs(bpm - grid_bpm) > .1:
        warnings.append(f'Inconsistent BPM: track {bpm:g}, grid {grid_bpm:g}')
    suffix = Path(path).suffix.casefold()
    if suffix == '.mp3':
        warnings.append('MP3 decoder alignment is uncalibrated; verify cue and grid timing by ear')
    elif media and suffix not in REKORDBOX_SUFFIXES:
        warnings.append(f'{suffix or "This filename extension"} is outside Rekordbox 7’s listed audio formats')
        unsupported.append('File format compatibility in Rekordbox')
    marks = marks_from(cue_rows, rate, duration, warnings, unsupported)
    return Track(row['id'], str(row['datetime_added'] or ''), path, media, tags, bpm, grid,
                 marks, sorted(set(unsupported)), list(dict.fromkeys(warnings)))
