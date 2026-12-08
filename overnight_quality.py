"""Measure current library files and decide which qualify for an automatic upgrade."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import stat
from subprocess import SubprocessError, TimeoutExpired
import traceback

import overnight_decode as decode
import overnight_spectrum as spectrum
import soulseek_dj_sync as sync
from duplicate_references import mixxx_databases
from duplicate_scan import BASE_EXTENSIONS
from library_filenames import read_history
from overnight_selection import identify_file

VERSION = 5
DEFAULT_TARGET_KBPS = 224
PRIORITY_NAMES = {4: 'Critical', 3: 'High', 2: 'Medium', 1: 'Manual review', 0: 'No upgrade needed'}


def automatic_target(cfg):
    settings = cfg.get('overnight_upgrade')
    value = settings.get('effective_quality_kbps') if isinstance(settings, dict) else None
    return value if type(value) is int and 32 <= value <= 320 else DEFAULT_TARGET_KBPS


def missing_row(path, kind, message):
    return {'path': str(path), 'priority': 0, 'priority_name': kind, 'priority_evidence': message,
            'automatic_eligible': False, 'excluded': False, 'manual_request': False, 'playlists': [],
            'analysis': {'status': kind, 'issues': [decode.diagnostic(kind, message)]}}


def bitrate_metadata(path, metadata):
    """Prefer the audio stream or timed packets over an artwork-inclusive rate."""
    stream = metadata.get('stream_kbps', metadata.get('kbps')) or None
    packet = None
    if not sync.is_lossless_codec(metadata.get('codec') or '') or stream is None:
        try:
            packet = float(sync.measured_audio_bitrate(path))
        except (OSError, ValueError, SubprocessError):
            pass
    metadata.update(kbps=stream or packet, packet_kbps=packet,
                    bitrate_method='Audio stream' if stream else 'Audio packets' if packet else
                    'Unknown: FFprobe supplied no audio stream bitrate or timed packets')
    return metadata


def source_provenance(path, identity):
    """Read encoding facts associated with the current file identity."""
    with sync.db() as db:
        entry = db.execute('SELECT payload FROM published_audio_quality WHERE path=? AND identity=?',
                           (str(path), identity)).fetchone()
        cached = db.execute('SELECT payload FROM audio_measurements WHERE identity=? AND version=?',
                            (identity, sync.audio_quality.VERSION)).fetchone()
    evidence = json.loads(cached['payload']) if cached else {}
    if match := re.search(r'a scanned (\d+) kbps MP3', evidence.get('upconversion') or ''):
        return float(match[1])
    for measured in reversed(json.loads(entry['payload']).get('measurements', ())) if entry else ():
        encoding = measured.get('encoding') or {}
        if encoding.get('mode') == 'lossy source' and encoding.get('source_kbps'):
            return float(encoding['source_kbps'])
    return None


def analyze(path):
    result = {'metadata': {}, 'tags': {}, 'issues': [], 'spectrum': {}}
    try:
        with path.open('rb') as stream:
            stream.read(1)
    except OSError as exc:
        kind = ('Missing file' if isinstance(exc, FileNotFoundError)
                else 'Permission error' if isinstance(exc, PermissionError) else 'Audio file read failure')
        result['issues'].append(decode.diagnostic(kind, str(exc), error=exc))
        result['status'] = kind
        return result
    try:
        metadata = sync.probe(path, include_tags=True)
        result['tags'] = metadata.pop('tags', {})
    except (OSError, ValueError, SubprocessError, TypeError, KeyError, AttributeError) as exc:
        kind = ('Permission error' if isinstance(exc, PermissionError) or decode.PERMISSION.search(str(exc))
                else 'Unsupported codec' if 'unsupported' in str(exc).casefold()
                else 'FFprobe timeout' if isinstance(exc, TimeoutExpired) else 'FFprobe failure')
        result['issues'].append(decode.diagnostic(kind, str(exc), error=exc))
        # Tag parsing failure may leave the audio stream fully usable.
        try:
            metadata = sync.probe(path)
            metadata.pop('kbps', None)  # Without tags this may be the container rate.
        except (OSError, ValueError, SubprocessError, TypeError, KeyError, AttributeError) as fallback:
            result['issues'].append(decode.diagnostic('FFprobe fallback failure', str(fallback), error=fallback))
            metadata = {}
    result['metadata'] = metadata
    result['verification'] = verification = decode.verify(path, metadata)
    result['issues'].extend(verification['issues'])
    if verification['status'] == 'Verified corrupt audio':
        result['status'] = verification['status']
        return result
    if verification['normal'] and verification['normal']['completed']:
        if not all(metadata.get(k) for k in ('codec', 'channels', 'sample_rate')):
            result['issues'].append(decode.diagnostic('Missing metadata', 'Codec, channel count or sample rate unavailable'))
        else:
            bitrate_metadata(path, metadata)
            if not sync.is_lossless_codec(metadata['codec']) and not metadata.get('kbps'):
                result['issues'].append(decode.diagnostic('Missing metadata', 'No audio stream bitrate or timed packet rate'))
            try:
                measured = spectrum.measure(path, verification['normal']['decoded_seconds'],
                                            metadata['sample_rate'], metadata['channels'])
                result['issues'].extend(measured['errors'])
                result['spectrum'] = measured
            except Exception as exc:
                result['issues'].append(decode.diagnostic('Failed spectral analysis', str(exc), error=exc,
                                                          traceback=traceback.format_exc()))
    result['status'] = 'Analysis incomplete' if result['issues'] else verification['status']
    return result


def inspect(path, cfg, version, identity):
    with sync.db() as db:
        row = db.execute('SELECT payload FROM overnight_file_quality WHERE identity=? AND version=?',
                         (identity, version)).fetchone()
    if row:
        return json.loads(row['payload'])
    with sync.runtime.use_tools(cfg.get('tools', {})):
        data = analyze(path)
    if identity != sync.quality_identity(path):
        raise ValueError('File changed during quality scan')
    # Retry operational failures on the next scan.
    if not data['issues']:
        with sync.db() as db:
            db.execute('INSERT OR REPLACE INTO overnight_file_quality VALUES (?, ?, ?)',
                       (identity, version, json.dumps(data, allow_nan=False)))
    return data


def bandwidth_estimate(edge):
    """Conservative quality bands, calibrated on controlled encodes and library audio."""
    for upper_hz, kbps in ((16900, 128), (17800, 160), (18700, 192), (19300, 224)):
        if edge <= upper_hz:
            return kbps
    return None


def assessment(data, source_kbps, target):
    spectrum_data = data['spectrum']
    metadata = data['metadata']
    codec = metadata.get('codec') or ''
    lossless = sync.is_lossless_codec(codec)
    nominal = metadata.get('packet_kbps') or metadata.get('kbps')
    measured = nominal if not lossless else None
    edge = spectrum_data.get('edge_hz')
    classification = spectrum_data.get('classification')
    restricted = bandwidth_estimate(edge) if edge and classification == 'Hard spectral cutoff' else None
    estimates = [value for value in (source_kbps, measured, restricted) if value is not None and value > 0]
    effective = min(estimates, default=None)
    inflated = (source_kbps is not None or restricted is not None) and effective is not None and (
        lossless or bool(nominal and nominal >= effective + 30))
    spectral_reason = f'{classification} near {edge / 1000:.1f} kHz' if edge else classification
    if data['status'] == 'Verified corrupt audio':
        return 4, 'Verified corrupt audio · ' + data['verification']['reason'], 'Independent full decode', effective, inflated
    if data['status'] == 'Analysis incomplete':
        detail = ', '.join(dict.fromkeys(row['type'] for row in data['issues']))
        return 1, f'Analysis incomplete · {detail}', 'Incomplete', effective, False
    if effective is not None and round(effective) <= target:
        if source_kbps is not None and effective == source_kbps and inflated:
            confidence, reason = 'Documented source', f'Documented {effective:.0f} kbps lossy source'
        elif restricted is not None and effective == restricted and inflated:
            confidence, reason = 'Strong bandwidth evidence', f'{spectral_reason} · roughly {effective:.0f} kbps quality band'
        else:
            confidence, reason = 'Measured or declared audio rate', f'{effective:.0f} kbps lossy audio'
        return (3 if effective < 176 or inflated and round(effective) < target else 2,
                reason, confidence, effective, inflated)
    if classification in ('Partial spectral shelving', 'Intermittent high-frequency content',
                          'Insufficient spectral evidence') or restricted is not None:
        return 1, spectral_reason, 'Manual review', effective, inflated
    label = spectral_reason or 'No convincing upgrade evidence'
    if data['status'] == 'Decoded with recoverable warnings':
        label += ' · recovered decoder warnings'
    return 0, label, 'Measured spectral evidence', effective, inflated


def is_library_audio(path, root):
    # The converter and replacement workflow can have in-progress audio
    # beside library files. Their temporary paths are outside the inventory.
    return path.suffix.casefold() in BASE_EXTENSIONS and not any(
        part.startswith(('.dj-', '._')) for part in path.relative_to(root).parts)


def tracked_paths(root, filenames):
    for filename in filenames:
        if not filename:
            continue
        path = Path(filename)
        if path.is_absolute() and path.is_relative_to(root) and is_library_audio(path, root):
            yield path


def mixxx_references(cfg):
    for database in mixxx_databases(cfg, Path.home()):
        if database.is_file():
            try:
                uri = database.resolve().as_uri() + '?mode=ro&immutable=1'
                with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
                    yield from (path for (path,) in db.execute(
                        'SELECT t.location FROM track_locations t JOIN library l ON l.location=t.id '
                        'WHERE COALESCE(l.mixxx_deleted, 0)=0'))
            except (OSError, sqlite3.Error):
                continue


def scan_library(cfg, *, progress=lambda *_: None, cancel=lambda: False, reference_paths=()):
    root = Path(cfg['output_dir']).expanduser().resolve()
    paths = sorted(p for p in root.rglob('*') if is_library_audio(p, root)
                   and not p.is_symlink() and p.resolve() == p)
    target = automatic_target(cfg)
    sync.ensure_tables()
    with sync.db() as db:
        db.execute('CREATE TABLE IF NOT EXISTS overnight_file_quality '
                   '(identity TEXT PRIMARY KEY, version TEXT, payload TEXT)')
        replacements = dict(db.execute('SELECT path,fingerprint FROM overnight_manual_replacements'))
        history_source = {row['output_file']: (row['audio_source'], row['source_ref'])
                          for row in db.execute("SELECT output_file,audio_source,source_ref FROM events WHERE "
                                                "output_file IS NOT NULL AND status IN "
                                                "('PASS_BASIC_SCREEN','REVIEW_SPECTRUM','UPGRADED',"
                                                "'EXTENDED_UPGRADED','MISSING') ORDER BY id")}
        references = {row[0] for row in db.execute('SELECT output_file FROM playlist_selections UNION '
                                                   'SELECT path FROM published_audio_quality')}
    known = {}
    for source, records in (
            ('Download history', history_source), ('Marked as replaced', replacements),
            ('Saved selection or published file', references), ('Overnight request', reference_paths),
            ('Mixxx library', mixxx_references(cfg))):
        for path in tracked_paths(root, records):
            if source not in known.setdefault(path, []):
                known[path].append(source)
    with sync.runtime.use_tools(cfg.get('tools', {})):
        tools = []
        for tool in ('ffmpeg', 'ffprobe'):
            path = Path(sync.runtime.find_executable(tool, explicit=cfg.get('tools', {}).get(tool)))
            info = path.stat()
            tools.append((str(path), info.st_size, info.st_mtime_ns))
    version = json.dumps((VERSION, target, tools))
    history = read_history(sync.DATABASE, paths)
    names = {p['name'].casefold() for p in cfg.get('playlists', ())}
    members = [(p['name'], Path(p.get('output_dir') or root / sync.slug(p['name'])).expanduser().resolve())
               for p in cfg.get('playlists', ())]

    def check(path):
        if cancel():
            return None
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                return None
            identity = sync.quality_identity(path)
            signature = sync.fingerprint(path)
            data = inspect(path, cfg, version, identity)
            metadata, tags = data['metadata'], data['tags']
            source_bitrate = source_provenance(path, identity) if metadata else None
            level, reason, confidence, effective, inflated = assessment(data, source_bitrate, target)
            item = identify_file(path, root, tags, history.get(str(path), ('', '', '')), names)
            prov, uri = history_source.get(str(path), ('', ''))
            item.update(uri=uri or '', seconds=metadata.get('duration') or 0)
            spectral = data['spectrum']
            info = path.stat()
            if sync.quality_identity(path) != identity:
                raise ValueError('File changed during quality scan')
            excluded = replacements.get(str(path)) in (signature, identity)
            return {'path': str(path), 'fingerprint': signature, 'file_identity': identity, 'item': item,
                    'priority': level, 'priority_evidence': reason, 'priority_name': PRIORITY_NAMES[level],
                    'automatic_eligible': level >= 2, 'excluded': excluded, 'manual_request': False,
                    'exclusion_reason': 'Manually marked replaced' if excluded else '',
                    'priority_coverage': spectral.get('matching', 0),
                    'priority_bandwidth': max(0, 19500 - spectral.get('edge_hz', 19500)),
                    'current_format': (metadata.get('codec') or path.suffix[1:]).upper(),
                    'current_kbps': metadata.get('kbps'), 'current_duration': metadata.get('duration'),
                    'current_quality': reason, 'quality_confidence': confidence,
                    'estimated_source_kbps': effective, 'documented_source_kbps': source_bitrate,
                    'encoded_audio_kbps': metadata.get('packet_kbps') or metadata.get('kbps'),
                    'bitrate_method': metadata.get('bitrate_method', 'Unknown'),
                    'suspected_inflation': inflated, 'source': prov, 'analysis': data,
                    'playlists': [name for name, folder in members if path.is_relative_to(folder)],
                    'added': info.st_mtime}
        except FileNotFoundError as exc:
            row = missing_row(path, 'Stale library path' if path in known else 'Missing file', str(exc))
            row['reference_sources'] = known.get(path, [])
            return row
        except PermissionError as exc:
            return missing_row(path, 'Permission error', str(exc))
        except Exception as exc:
            result = missing_row(path, 'Analysis incomplete', str(exc))
            result['analysis']['issues'] = [decode.diagnostic('Internal analyzer exception', str(exc), error=exc,
                                                               traceback=traceback.format_exc())]
            return result

    rows = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        for i, row in enumerate(pool.map(check, paths), 1):
            if row:
                rows.append(row)
            if i % 8 == 0 or i == len(paths):
                progress(i, len(paths))
    if not cancel():
        for path in sorted(known.keys() - set(paths)):
            if not path.exists():
                row = missing_row(path, 'Stale library path', 'Previously recorded file is missing at this path')
                row['reference_sources'] = known[path]
                rows.append(row)
    return rows


def eligible_tracks(cfg, **kwargs):
    rows = scan_library(cfg, **kwargs)
    return sorted((t for t in rows if t['automatic_eligible'] and not t['excluded']),
                  key=lambda t: (-t['priority'], -t['priority_coverage'], -t['priority_bandwidth'], t['path'].casefold()))
