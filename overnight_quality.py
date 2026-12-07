"""Measure the files in the chosen library and rank plausible upgrades."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from subprocess import SubprocessError

import spectrum_cutoff
import soulseek_dj_sync as sync
from duplicate_scan import BASE_EXTENSIONS
from library_filenames import read_history
from overnight_selection import identify_file

VERSION = 2
PRIORITY_NAMES = {4: 'Critical', 3: 'High', 2: 'Medium', 1: 'Low', 0: 'No automatic upgrade'}


def assessment(metadata, shelf, *, damaged=False, confirmed_transcode=False, source_kbps=None):
    declared = metadata.get('kbps') or 0
    codec = metadata.get('codec') or ''
    lossless = sync.audio_quality.is_lossless_codec(codec)
    if damaged:
        return 4, 'Corrupt or unreadable audio', 'High'
    if not codec:
        return 0, 'Audio codec unknown', 'Unknown'
    if confirmed_transcode:
        return 4, 'Confirmed previous lossy source', 'High'
    if shelf and shelf['edge_hz'] <= 17000:
        strong = shelf['drop_db'] >= 39 and shelf['stopband_db'] <= -47
        label = f"Persistent {shelf['edge_hz'] / 1000:.1f} kHz shelf"
        if strong:
            return 4 if lossless or declared >= 300 else 3, label, 'Strong shelf evidence'
        if lossless or (source_kbps or declared) > 192.5:
            return 2, label, 'Moderate shelf evidence'
    actual = source_kbps or declared
    if not lossless or source_kbps:
        if 0 < actual <= 96:
            return 4, f'{actual:.0f} kbps lossy source', 'Measured or declared audio rate'
        if 0 < actual <= 192.5:
            return 3, f'{actual:.0f} kbps lossy source', 'Measured or declared audio rate'
        if 0 < actual <= 240:
            return 2, f'{actual:.0f} kbps lossy source', 'Measured or declared audio rate'
        # A 250–256 kbps VBR MP3 with broad spectrum can be a high quality
        # encoding. Only queue it when additional evidence favors improvement.
        if source_kbps and actual <= 256:
            return 2, f'{actual:.0f} kbps documented source', 'Known source bitrate'
        if metadata.get('cbr') and actual <= 256.5:
            return 2, f'{actual:.0f} kbps constant rate', 'Measured packet rate'
    return 0, 'No convincing upgrade evidence', 'Unknown'


def inspect(path, cfg, version):
    identity = sync.quality_identity(path)
    with sync.db() as db:
        row = db.execute('SELECT payload FROM overnight_file_quality WHERE identity=? AND version=?',
                         (identity, version)).fetchone()
    if row:
        return json.loads(row['payload'])
    with sync.runtime.use_tools(cfg.get('tools', {})):
        tags = {}
        try:
            metadata = sync.probe(path, include_tags=True)
            tags = metadata.pop('tags', {})
        except ValueError as error:
            data = {'metadata': {}, 'tags': {}, 'damaged': True, 'diagnostic': str(error)}
        else:
            segments = []
            cutoff, db_level = (None, None)
            if not metadata.get('kbps'):
                try:
                    metadata['kbps'] = float(sync.measured_audio_bitrate(path))
                except (OSError, ValueError, SubprocessError):
                    pass
            if metadata['sample_rate'] >= 40000 and metadata['channels'] <= 2:
                cutoff, db_level = spectrum_cutoff.measure_spectrum(path, metadata['duration'], ceiling_segments=segments, moderate_ceiling=True)
            shelf = spectrum_cutoff.sustained_ceiling(segments)
            verification = sync.run_command(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-threads', '1',
                                               '-i', str(path), '-map', '0:a:0', '-f', 'null', '-'],
                                              capture_output=True, text=True, timeout=600)
            data = {'metadata': metadata, 'tags': tags, 'shelf': shelf, 'cutoff': cutoff, 'high_band_db': db_level,
                    'segments': segments, 'damaged': bool(verification.returncode),
                    'diagnostic': verification.stderr.strip()[-250:]}
            if metadata['codec'] == 'mp3' and 240 < metadata['kbps'] <= 257:
                try:
                    data['metadata']['cbr'] = sync.mp3_is_constant_rate(path)
                except (OSError, ValueError, SubprocessError):
                    pass
    if identity != sync.quality_identity(path):
        raise ValueError('File changed during quality scan')
    with sync.db() as db:
        db.execute('INSERT OR REPLACE INTO overnight_file_quality VALUES (?, ?, ?)',
                   (identity, version, json.dumps(data)))
    return data


def scan_library(cfg, *, progress=lambda *_: None, cancel=lambda: False):
    root = Path(cfg['output_dir']).expanduser().resolve()
    paths = sorted(p for p in root.rglob('*') if p.suffix.casefold() in BASE_EXTENSIONS
                   and p.is_file() and not p.is_symlink() and p.resolve() == p)
    sync.ensure_tables()
    with sync.db() as db:
        db.execute('CREATE TABLE IF NOT EXISTS overnight_file_quality '
                   '(identity TEXT PRIMARY KEY, version TEXT, payload TEXT)')
        manual = dict(db.execute('SELECT path,fingerprint FROM overnight_manual_replacements'))
        history_source = {row['output_file']: (row['audio_source'], row['source_ref'], row['input_bitrate'], row['input_codec'])
                          for row in db.execute("SELECT output_file,audio_source,source_ref,input_bitrate,input_codec "
                                                "FROM events WHERE audio_source IS NOT NULL AND "
                                                "status IN ('PASS_BASIC_SCREEN','REVIEW_SPECTRUM','UPGRADED') ORDER BY id")}
    with sync.runtime.use_tools(cfg.get('tools', {})):
        signature = []
        for tool in ('ffmpeg', 'ffprobe'):
            path = Path(sync.runtime.find_executable(tool, explicit=cfg.get('tools', {}).get(tool)))
            info = path.stat()
            signature.append((str(path), info.st_size, info.st_mtime_ns))
    version = json.dumps((VERSION, signature))
    history = read_history(sync.DATABASE, paths)
    names = {p['name'].casefold() for p in cfg.get('playlists', ())}
    members = [(p['name'], Path(p.get('output_dir') or root / sync.slug(p['name'])).expanduser().resolve())
               for p in cfg.get('playlists', ())]
    def check(path):
        if cancel():
            return {}
        prov, uri, _, _ = history_source.get(str(path), ('', '', 0, ''))
        data = None
        try:
            signature = sync.fingerprint(path)
            if manual.get(str(path)) == signature:
                return {'path': str(path), 'priority': 0, 'priority_evidence': 'Manually marked replaced'}
            data = inspect(path, cfg, version)
            metadata, tags = data['metadata'], data['tags']
            source_bitrate = None
            published = sync.published_audio_quality(path)
            if published:
                source = published['measurements'][0] if published['measurements'] else {}
                upstream = (source.get('encoding') or {}).get('source_kbps')
                upstream_codec = (source.get('metadata') or {}).get('codec')
                if upstream and upstream_codec and not sync.audio_quality.is_lossless_codec(upstream_codec):
                    source_bitrate = upstream
            level, reason, confidence = assessment(metadata, data.get('shelf'), damaged=data['damaged'],
                                                   source_kbps=source_bitrate)
            item = identify_file(path, root, tags, history.get(str(path), ('', '', '')), names)
            item.update(uri=uri or '', seconds=metadata.get('duration') or 0)
            return {'path': str(path), 'fingerprint': signature, 'item': item, 'priority': level,
                    'priority_evidence': reason, 'priority_name': PRIORITY_NAMES[level],
                    'priority_coverage': (data.get('shelf') or {}).get('matching', 0),
                    'priority_bandwidth': max(0, 19500 - (data.get('shelf') or {}).get('edge_hz', 19500)),
                    'current_format': path.suffix[1:].upper(), 'current_kbps': metadata.get('kbps'),
                    'current_duration': metadata.get('duration'), 'current_quality': reason,
                    'quality_confidence': confidence, 'estimated_source_kbps': source_bitrate,
                    'playlists': [name for name, folder in members if path.is_relative_to(folder)],
                    'source': prov, 'analysis': data, 'added': path.stat().st_mtime}
        except (OSError, ValueError, RuntimeError, SubprocessError) as error:
            return {'path': str(path), 'priority': 0, 'priority_evidence': str(error), 'analysis': data}
    rows = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        for i, row in enumerate(pool.map(check, paths), 1):
            if row:
                rows.append(row)
            if i % 8 == 0 or i == len(paths):
                progress(i, len(paths))
    return rows


def eligible_tracks(cfg, **kwargs):
    rows = scan_library(cfg, **kwargs)
    return sorted((t for t in rows if t['priority'] and 'item' in t),
                  key=lambda t: (-t['priority'], -t['priority_coverage'], -t['priority_bandwidth'], t['path'].casefold()))
