"""Verify MP3 counterparts before retiring their non-MP3 sources."""

from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unicodedata

import dj_sync_runtime as runtime
from duplicate_references import find_references, mixxx_databases, path_key

RATE = 32000
MAX_PADDING = .085
TIMING_TOLERANCE = .001
# These fields describe the container, encoder, or transport rather than the recording.
TECHNICAL_TAGS = {
    'encoder', 'encoder_options', 'major_brand', 'minor_version', 'compatible_brands',
    'handler_name', 'vendor_id', 'language', 'encoded_by', 'encoding_tool',
}
TAG_ALIASES = {'year': 'date', 'tracknumber': 'track', 'discnumber': 'disc',
               'albumartist': 'album_artist', 'description': 'comment'}


def name_key(value):
    return unicodedata.normalize('NFC', value).casefold()


def identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f'Expected a regular file: {path}')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def candidates(paths):
    groups = defaultdict(list)
    for path in paths:
        if path.suffix.casefold() == '.mp3':
            groups[path.parent, name_key(path.stem)].append(path)
    return groups


def is_mp3(metadata):
    return metadata['codec'] == 'mp3' and metadata['container'] == 'mp3'


def require_source(path, metadata):
    if path.suffix.casefold() == '.mp3' or metadata['codec'] == 'mp3' or metadata['container'] == 'mp3':
        raise ValueError('MP3 protection: this source must never be removed.')
    if (not metadata['codec'] or metadata.get('audio_streams', 1) != 1
            or metadata.get('other_streams', 0)):
        raise ValueError('The source has unknown audio or additional streams that could be lost.')


def normalized_tags(metadata):
    return {TAG_ALIASES.get(key, key): value.strip()
            for key, value in metadata.get('tags', {}).items() if key not in TECHNICAL_TAGS and value.strip()}


def artwork_hashes(engine, path, metadata):
    streams = metadata.get('artwork_streams', ())
    if not streams:
        return []
    maps = [part for index in streams for part in ('-map', f'0:{index}')]
    result = engine.run_command(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', str(path),
                                 *maps, '-c', 'copy', '-f', 'streamhash', '-hash', 'sha256', '-'],
                                capture_output=True, text=True, timeout=40)
    hashes = [line.partition('SHA256=')[2] for line in result.stdout.splitlines() if 'SHA256=' in line]
    if result.returncode or result.stderr or len(hashes) != len(streams):
        raise ValueError('Could not verify embedded artwork.')
    return sorted(hashes)


def verify_chapters(before, after):
    original, converted = before.get('chapters', ()), after.get('chapters', ())
    if not original:
        return
    def chapter_key(chapter):
        return (float(chapter['start_time']), float(chapter['end_time']),
                sorted(chapter.get('tags', {}).items()))

    if len(original) != len(converted) or any(
            left.get('tags', {}) != right.get('tags', {}) or
            any(abs(float(left[key]) - float(right[key])) > .001 for key in ('start_time', 'end_time'))
            for left, right in zip(sorted(original, key=chapter_key), sorted(converted, key=chapter_key))):
        raise ValueError('MP3 does not preserve the source chapter markers and labels.')


def verify_metadata(engine, source, destination, before, after):
    verify_chapters(before, after)
    output_tags = normalized_tags(after)
    changed = [key for key, value in normalized_tags(before).items() if output_tags.get(key) != value]
    if changed:
        raise ValueError('MP3 does not preserve source tags: ' + ', '.join(sorted(changed)))
    # The destination may have extra artwork added independently.
    output_art = artwork_hashes(engine, destination, after) if before.get('artwork_streams') else []
    for artwork in artwork_hashes(engine, source, before):
        if artwork not in output_art:
            raise ValueError('MP3 does not preserve embedded artwork.')
        output_art.remove(artwork)


def decode(engine, path, raw, channels, np):
    with raw.open('wb') as out:
        result = engine.run_command(['ffmpeg', '-nostdin', '-v', 'error', '-xerror',
                                     '-err_detect', 'crccheck+explode', '-i', str(path), '-map', '0:a:0',
                                     '-ar', str(RATE), '-c:a', 'pcm_f32le', '-f', 'f32le', '-'],
                                    stdout=out, stderr=subprocess.PIPE, timeout=240)
    size = raw.stat().st_size
    if result.returncode or result.stderr or not size or size % (4 * channels):
        detail = result.stderr.decode(errors='replace').strip()[-220:]
        raise ValueError(f'Strict decode failed for {path.name}' + (f': {detail}' if detail else '.'))
    return np.memmap(raw, dtype='<f4', mode='r').reshape(-1, channels)


def alignment(a, b, np):
    """Find one bounded lag supported by independent excerpts."""
    limit, width = round(RATE * MAX_PADDING), RATE // 4
    lags = []
    for fraction in (.12, .28, .49, .67, .85):
        start = round((min(len(a), len(b)) - width - 2 * limit) * fraction) + limit
        left, right = a[start:start + width], b[start - limit:start + width + limit]
        if np.max(np.abs(left)) < .015:
            continue
        # Choose the more active channel for alignment. The full comparison checks both.
        channel = int(np.argmax(np.sum(left ** 2, axis=0)))
        left, right = left[:, channel], right[:, channel]
        size = 1 << (len(right) + width - 1).bit_length()
        cross = np.fft.irfft(np.fft.rfft(right, size) * np.fft.rfft(left[::-1], size), size)
        sums = np.concatenate(([0.], np.cumsum(right.astype('float64') ** 2)))
        powers = sums[width:] - sums[:-width]
        scores = cross[width - 1:len(right)] / np.sqrt(np.maximum(powers * np.dot(left, left), 1e-12))
        best = int(np.argmax(scores))
        # Prefer zero when virtually equivalent, including repetitive material.
        if scores[limit] >= .985 and scores[limit] >= scores[best] - .0005:
            best = limit
        if scores[best] >= .96:
            lags.append(best - limit)
    if len(lags) < 3 or max(lags) - min(lags) > round(RATE * TIMING_TOLERANCE):
        raise ValueError('Waveform excerpts do not establish a consistent recording and offset.')
    return round(float(np.median(lags)))


def compare_waveforms(engine, source, destination, channels):
    """Compare every aligned half-second block while allowing MP3 coding noise."""
    try:
        import numpy as np
    except ImportError as exc:
        raise ValueError('Waveform verification requires NumPy from requirements-duplicates.txt.') from exc
    with tempfile.TemporaryDirectory(prefix='dj-sync-waveform-') as folder:
        a = decode(engine, source, Path(folder) / 'source.pcm', channels, np)
        b = decode(engine, destination, Path(folder) / 'mp3.pcm', channels, np)
        if min(len(a), len(b)) < RATE or abs(len(a) - len(b)) > RATE * MAX_PADDING:
            raise ValueError('The decoded durations differ beyond MP3 padding tolerance.')
        lag = alignment(a, b, np)
        left, right = max(0, -lag), max(0, lag)
        overlap = min(len(a) - left, len(b) - right)
        edges = (a[:left], b[:right], a[left+overlap:], b[right+overlap:])
        if any(np.max(np.abs(edge), initial=0) > .012 for edge in edges):
            raise ValueError('Unmatched start or end samples contain audible material.')
        checked, minimum = 0, 1.
        for start in range(0, overlap, RATE // 2):
            end = min(start + RATE // 2, overlap)
            x, y = a[left+start:left+end], b[right+start:right+end]
            if not np.isfinite(x).all() or not np.isfinite(y).all():
                raise ValueError('Decoded audio contains nonfinite samples.')
            xp, yp = np.mean(x*x, axis=0), np.mean(y*y, axis=0)
            active = np.maximum(xp, yp) >= .0015**2
            if not active.any():
                continue
            correlation = np.mean(x*y, axis=0) / np.sqrt(np.maximum(xp*yp, 1e-16))
            error = np.mean((x-y)**2, axis=0) / np.maximum(xp, 1e-16)
            minimum = min(minimum, float(correlation[active].min()))
            if minimum < .97 or np.any(error[active] > .065):
                raise ValueError(f'Waveform differs around {start/RATE:.2f} seconds.')
            if len(x) >= RATE // 8:
                check_band_energy(x, y, start, np)
            checked += 1
        if checked < 3:
            raise ValueError('Too little audible material to verify the recording.')
        return dict(offset_seconds=lag/RATE, source_seconds=len(a)/RATE, mp3_seconds=len(b)/RATE,
                    min_correlation=minimum, compared_blocks=checked)


def check_band_energy(x, y, start, np):
    """Reject large spectral losses that a bass-dominated correlation can miss."""
    window = np.hanning(len(x))[:, None]
    frequencies = np.fft.rfftfreq(len(x), 1/RATE)
    energy = [abs(np.fft.rfft(s * window, axis=0)) ** 2 for s in (x, y)]
    for low, high in ((400, 2000), (2000, 5000), (5000, 10000), (10000, 15000)):
        band = (frequencies >= low) & (frequencies < high)
        a, b = (np.sum(e[band], axis=0) * 2 / (len(x)*np.sum(window**2)) for e in energy)
        if np.any((np.maximum(a, b) >= .004**2) & (np.minimum(a, b) < np.maximum(a, b) * .22)):
            raise ValueError(f'Substantial spectral difference around {start/RATE:.2f} seconds.')


@dataclass(frozen=True)
class VerifiedPair:
    source: Path
    mp3: Path
    source_identity: tuple
    mp3_identity: tuple
    bitrate: int
    timing: dict
    mixxx_timing_compatible: bool


def verify(engine, source, destination):
    before_id, after_id = identity(source), identity(destination)
    before = engine.probe(source, include_tags=True)
    require_source(source, before)
    after = engine.probe(destination, include_tags=True)
    if destination.suffix.casefold() != '.mp3' or not is_mp3(after):
        raise ValueError('The counterpart is not a native MP3.')
    for meta in (before, after):
        if not 1 <= meta['duration'] <= 7200:
            raise ValueError('The audio duration is outside the supported verification range.')
    if before['channels'] != after['channels'] or not 1 <= before['channels'] <= 2:
        raise ValueError('Channel layout differs or is unsupported.')
    want, rate, _ = engine.mp3_encoding_settings(source, before)
    measured = float(engine.measured_audio_bitrate(destination))
    if (after['sample_rate'] != rate or abs(measured - want) > .6
            or not engine.mp3_is_constant_rate(destination, full=True)):
        raise ValueError(f'MP3 does not meet the {want} kbps CBR / {rate} Hz conversion policy '
                         f'(measured {measured:.1f} kbps / {after["sample_rate"]} Hz).')
    timing = compare_waveforms(engine, source, destination, before['channels'])
    verify_metadata(engine, source, destination, before, after)
    if before_id != identity(source) or after_id != identity(destination):
        raise ValueError('A file changed during verification.')
    compatible = (before['sample_rate'] == after['sample_rate']
                  and abs(timing['offset_seconds']) <= TIMING_TOLERANCE
                  and abs(timing['source_seconds'] - timing['mp3_seconds']) <= .010)
    return VerifiedPair(source, destination, before_id, after_id, want, timing, compatible)


def mixxx_closed():
    try:
        result = subprocess.run(['/bin/ps', '-ax', '-o', 'comm='], capture_output=True, text=True, timeout=5)
    except PermissionError:
        result = None
    if result and result.returncode == 0 and result.stdout.strip():
        return not any(Path(command.strip()).name.casefold() in ('mixxx', 'mixxx.exe')
                       for command in result.stdout.splitlines())
    if sys.platform != 'darwin':
        raise ValueError('Could not determine whether Mixxx is closed.')
    script = """ObjC.import('AppKit');
JSON.stringify(ObjC.deepUnwrap($.NSWorkspace.sharedWorkspace.runningApplications.valueForKey('bundleIdentifier')));
"""
    result = subprocess.run(['/usr/bin/osascript', '-l', 'JavaScript', '-e', script],
                            capture_output=True, text=True, timeout=5)
    apps = json.loads(result.stdout) if result.returncode == 0 else []
    if 'com.apple.finder' not in apps:
        raise ValueError('Could not confirm Mixxx is closed from the macOS session.')
    return not any(isinstance(app, str) and app.casefold().startswith('org.mixxx.') for app in apps)


def require_mixxx_closed():
    if not mixxx_closed():
        raise ValueError('Close Mixxx before moving files in its library.')


def databases(config):
    found = []
    settings = config.get('mixxx_rekordbox', {})
    configured = Path(settings['database']).expanduser() if settings.get('database') else None
    for path in mixxx_databases(config, Path.home()):
        try:
            found.append(path.resolve(strict=True))
        except FileNotFoundError:
            if path == configured:
                raise ValueError(f'The configured Mixxx database is missing: {path}')
    return sorted(set(found))


def connect(path, mode='ro'):
    return sqlite3.connect(path.as_uri() + f'?mode={mode}', uri=True, timeout=3)


def migration_in(db, pair, path):
    source_key, mp3_key = path_key(pair.source), path_key(pair.mp3)
    sources, destinations = [], []
    for loc, name in db.execute('SELECT id, location FROM track_locations'):
        if name and path_key(name) == source_key:
            sources.append(loc)
        if name and path_key(name) == mp3_key:
            destinations.append(loc)
    if not sources:
        # An untracked source can be retired even when its MP3 already has a track.
        return None
    if destinations:
        raise ValueError(f'Mixxx already has an entry for the MP3 in {path}. Both entries were retained.')
    if len(sources) != 1:
        raise ValueError(f'Mixxx has ambiguous locations for this source in {path}.')
    if not pair.mixxx_timing_compatible:
        raise ValueError('Mixxx timing is unsafe to migrate. Sample rate, lag or decoded length differs.')
    version = db.execute("SELECT value FROM settings WHERE name='mixxx.schema.version'").fetchone()
    if version is None or str(version[0]) != '39':
        raise ValueError(f'Mixxx schema is unsupported for in-place migration: {path}')
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' "
                  "AND lower(tbl_name) IN ('track_locations', 'library')").fetchone():
        raise ValueError(f'Mixxx schema has triggers on the migration tables: {path}')
    required = {'id', 'location', 'directory', 'filename', 'filesize', 'fs_deleted', 'needs_verification'}
    if not required <= {row[1] for row in db.execute('PRAGMA table_info(track_locations)')}:
        raise ValueError(f'Mixxx track location columns are incompatible: {path}')
    tracks = db.execute('SELECT id, samplerate, channels FROM library WHERE location=?', sources).fetchall()
    if len(tracks) != 1:
        raise ValueError('The source location does not have exactly one Mixxx track identity.')
    track, sample_rate, channels = tracks[0]
    return sources[0], track, sample_rate, channels


def external_references(pair, root, config):
    refs, warnings = find_references(pair.source, root, config, include_mixxx=False)
    if refs or warnings:
        raise ValueError('Other DJ references require review: ' + '; '.join(refs + warnings))


def migration_plan(pair, paths, engine):
    plan = []
    for path in paths:
        with closing(connect(path)) as db:
            entry = migration_in(db, pair, path)
            if entry:
                plan.append((path, *entry))
    if len(plan) > 1:
        raise ValueError('The source is tracked by multiple Mixxx databases.')
    if plan:
        _, _, _, sample_rate, channels = plan[0]
        meta = engine.probe(pair.source)
        if sample_rate not in (0, None, meta['sample_rate']) or channels not in (0, None, meta['channels']):
            raise ValueError('Mixxx stored sample rate or channel count disagrees with the source.')
    return plan


def verified_backup(path, folder):
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix='mixxx-before-mp3-', suffix='.sqlite', dir=folder,
                                     delete=False) as file:
        backup = Path(file.name)
    with closing(connect(path)) as original, closing(sqlite3.connect(backup)) as out:
        original.backup(out)
        if out.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError(f'Mixxx backup failed integrity verification: {backup}')
        if list(original.iterdump()) != list(out.iterdump()):
            raise ValueError(f'Mixxx backup does not match its source: {backup}')
    return backup


@contextmanager
def migration(pair, plan, paths, backup_dir):
    if paths:
        require_mixxx_closed()
    if not plan:
        yield {}
        return
    path, loc, track, *_ = plan[0]
    with closing(connect(path, 'rw')) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if migration_in(db, pair, path) != tuple(plan[0][1:]):
            raise ValueError('Mixxx references changed during migration.')
        backup = verified_backup(path, backup_dir)
        updated = db.execute('''UPDATE track_locations SET location=?, directory=?, filename=?, filesize=?,
                                fs_deleted=0, needs_verification=0 WHERE id=?''',
                             (str(pair.mp3), str(pair.mp3.parent), pair.mp3.name, pair.mp3_identity[2], loc))
        location = db.execute('SELECT location FROM track_locations WHERE id=?', (loc,)).fetchone()
        link = db.execute('SELECT location FROM library WHERE id=?', (track,)).fetchone()
        if updated.rowcount != 1 or location != (str(pair.mp3),) or link != (loc,):
            raise ValueError('Could not verify the updated Mixxx track location.')
        yield {'database': str(path), 'track_id': track, 'location_id': loc, 'backup': str(backup)}
        require_mixxx_closed()


def trash_source(engine, pair, *, source_id):
    """The only removal entry point. Refuse MP3s by suffix and probed content."""
    if pair.source.suffix.casefold() == '.mp3':
        raise ValueError('MP3 protection: refusing to pass an MP3 path to Trash.')
    require_source(pair.source, engine.probe(pair.source))
    if (pair.mp3.suffix.casefold() != '.mp3' or identity(pair.mp3) != pair.mp3_identity
            or identity(pair.source) != source_id):
        raise ValueError('A verified file changed before Trash.')
    return runtime.move_to_trash(pair.source)


def retire(engine, pair, root, config, backup_dir):
    external_references(pair, root, config)
    paths = databases(config)
    plan = migration_plan(pair, paths, engine)
    runtime.check_cancelled()
    if identity(pair.source) != pair.source_identity or identity(pair.mp3) != pair.mp3_identity:
        raise ValueError('A verified file changed before removal.')
    # A separate link lets us restore the original if Trash or the DB commit fails.
    recovery_dir = Path(tempfile.mkdtemp(prefix='.dj-mp3-recovery-', dir=pair.source.parent))
    recovery = recovery_dir / pair.source.name
    completed = False
    try:
        os.link(pair.source, recovery, follow_symlinks=False)
        source_id = identity(pair.source)
        if source_id[:4] != pair.source_identity[:4] or identity(recovery) != source_id:
            raise ValueError('The source changed while preparing recovery.')
        try:
            with migration(pair, plan, paths, backup_dir) as migrated:
                trash = trash_source(engine, pair, source_id=source_id)
                if not trash or os.path.lexists(pair.source) or identity(pair.mp3) != pair.mp3_identity:
                    raise ValueError('Could not confirm Trash and the active MP3.')
                if identity(Path(trash))[:4] != source_id[:4]:
                    raise ValueError('Could not verify the original at its resulting Trash location.')
            completed = True
        except BaseException:
            if not os.path.lexists(pair.source):
                os.link(recovery, pair.source, follow_symlinks=False)
            if identity(pair.source)[:4] != source_id[:4]:
                raise RuntimeError(f'The original could not be restored safely. Recovery copy: {recovery}')
            raise
    finally:
        if completed or not os.path.lexists(recovery) or (
                os.path.lexists(pair.source) and os.path.samestat(pair.source.lstat(), recovery.lstat())):
            recovery.unlink(missing_ok=True)
            recovery_dir.rmdir()
    return {'trash': str(trash), 'mixxx': migrated}
