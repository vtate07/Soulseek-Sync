"""Discover provenance and verify an upgrade in private staging."""
import csv
import json
from pathlib import Path
import re
import shutil
from subprocess import TimeoutExpired

import soulseek_dj_sync as sync
from overnight_library import alignment, digest


YOUTUBE = 'youtube_opus_q0'
UPGRADE = 'overnight_soulseek'
PROVENANCE_STATES = ('PASS_BASIC_SCREEN', 'REVIEW_SPECTRUM', 'UPGRADED', 'EXTENDED_UPGRADED')


def eligible_tracks(cfg):
    sync.ensure_tables()
    with sync.db() as db:
        rows = [dict(row) for row in db.execute(
            'SELECT * FROM events WHERE output_file IS NOT NULL ORDER BY id DESC')]
        selections = [dict(row) for row in db.execute('SELECT * FROM playlist_selections')]
        checks = {row['path']: row['fingerprint'] for row in db.execute(
            "SELECT path,fingerprint FROM extended_smart_checks WHERE status='UPGRADED'")}
    # The exported quality audit can retain older provenance if the active
    # database was relocated or rebuilt. The live audit has precedence.
    try:
        with (sync.REPORT_DIR / 'latest_quality_report.csv').open(encoding='utf-8-sig', newline='') as stream:
            rows.extend(row for row in csv.DictReader(stream) if row.get('output_file') and
                        {'audio_source', 'status', 'source_artist', 'source_title', 'source_ref'} <= row.keys())
    except (OSError, UnicodeError, csv.Error):
        pass
    custom_files = {row['output_file'] for row in rows if str(row.get('custom_playlist_destination')) == '1'}
    names = {p['url']: p['name'] for p in cfg['playlists']}
    # Saved URLs can have multiple destination-specific selection keys.
    memberships = {}
    for selection in selections:
        url = selection['playlist_url']
        name = names.get(url)
        if name is None and url.startswith('destination:'):
            folder = Path(selection['output_file']).parent
            name = next((p['name'] for p in cfg['playlists']
                         if sync.destination_playlist(p, folder)['_selection_key'] == url), None)
        if name:
            memberships.setdefault(selection['output_file'], set()).add(name)
    root = Path(cfg['output_dir']).expanduser().resolve()
    by_path = {}
    for row in rows:
        path = row['output_file']
        if row.get('item_name') and row['status'] in (*PROVENANCE_STATES, 'NORMAL_FALLBACK', 'EXTENDED_DOWNLOADED'):
            memberships.setdefault(path, set()).add(row['item_name'])
        legacy_fallback = ('YouTube Opus -> MP3 quality 0 (VBR);' in (row.get('reason') or '')
                           or (row.get('reason') or '').startswith('Manual YouTube replacement ('))
        if legacy_fallback and not row['audio_source'] and row['status'] in (*PROVENANCE_STATES, 'NORMAL_FALLBACK'):
            row['audio_source'] = YOUTUBE
        if row['status'] not in PROVENANCE_STATES and not legacy_fallback:
            continue
        # Playlist summaries and passive scans can carry no provenance. A published
        # Soulseek replacement has a known audit source or an actual source file.
        if (not row['audio_source'] and row['status'] in ('PASS_BASIC_SCREEN', 'REVIEW_SPECTRUM')
                and (not row.get('source_file') or row['source_file'] == path)):
            continue
        by_path.setdefault(path, row)
    eligible = []
    for filename, audit in by_path.items():
        if audit['audio_source'] != YOUTUBE or filename in custom_files:
            continue
        path = Path(filename)
        try:
            if path.resolve() != path or not path.is_file() or path.suffix.lower() != '.mp3':
                continue
            signature = sync.fingerprint(path)
            if checks.get(filename) == signature:
                continue
        except OSError:
            continue
        if not (audit['source_artist'] and audit['source_title']):
            continue
        playlists = memberships.get(filename, set())
        for name in names.values():
            if root / sync.slug(name) in path.parents:
                playlists.add(name)
        item = {'artist': audit['source_artist'], 'title': audit['source_title'],
                'uri': audit['source_ref'] or '', 'media_id': audit.get('media_id'), 'seconds': 0}
        try:
            payload = json.loads(audit.get('credits_json') or '{}')
            for key in ('artists', 'featured_artists', 'remixers'):
                value = payload.get(key)
                if isinstance(value, list) and all(isinstance(name, str) for name in value):
                    item[key] = value
        except (AttributeError, ValueError):
            pass
        eligible.append({'path': filename, 'fingerprint': signature,
                         'item': item, 'playlists': sorted(playlists), 'source': YOUTUBE})
    return sorted(eligible, key=lambda row: (row['item']['artist'].casefold(), row['item']['title'].casefold(), row['path']))


def assess(item, candidate, tolerance):
    issue, score = sync.assess(item, candidate, require_extended=False, tolerance=tolerance)
    if not issue:
        original = sync.source_title(sync.credit_info(item))
        proposed = candidate.matched_title
        if (sync.RADIO_LABEL.search(original) and not sync.RADIO_LABEL.search(proposed)
                and candidate.seconds and candidate.seconds - item['seconds'] > tolerance):
            issue = 'Longer candidate does not identify the requested short edit'
        remaster = r'\b(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?\b'
        if re.findall(remaster, original.casefold()) != re.findall(remaster, proposed.casefold()):
            issue = 'Remaster identity differs from the reference'
    candidate.score = score if not issue else 0
    return issue or sync.advertised_quality(candidate)


def check_original(track):
    path = Path(track['path'])
    sync.check_review_destination(path, track['fingerprint'])
    try:
        metadata = sync.probe(path, timeout=15)
    except TimeoutExpired as exc:
        raise ValueError('Timed out reading the original audio with FFprobe') from exc
    error = sync.validate_input(path, metadata, allow_vbr=True)
    if error:
        raise ValueError('Original audio: ' + error)
    return metadata


def verify(track, candidate, incoming, download_dir, work, cfg, tolerance):
    """Verify exact-share, integrity, identity and measurable quality gain."""
    incoming = Path(incoming)
    if (not incoming.is_absolute() or incoming.resolve() != incoming
            or not incoming.is_relative_to(download_dir.resolve())
            or not incoming.is_file() or incoming.suffix.lower() != candidate.extension
            or (candidate.size and incoming.stat().st_size != candidate.size)):
        raise ValueError('Incomplete or unexpected audio file in transfer staging')
    original = check_original(track)
    original_path = Path(track['path'])
    original_hash = digest(original_path)
    metadata = sync.probe(incoming)
    error = sync.validate_input(incoming, metadata)
    if error:
        raise ValueError(error)
    if candidate.seconds and abs(candidate.seconds - metadata['duration']) > 12:
        raise ValueError('Decoded duration differs from the advertised version')
    candidate.seconds = metadata['duration']
    issue = assess({**track['item'], 'seconds': original['duration']}, candidate, tolerance)
    if issue:
        raise ValueError('Decoded audio: ' + issue)
    if metadata['channels'] < original['channels']:
        raise ValueError('Replacement would lose stereo channels')
    decoded = sync.run_command(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', str(incoming),
                                '-map', '0:a:0', '-f', 'null', '-'], capture_output=True, text=True, timeout=180)
    if decoded.returncode:
        raise ValueError('File integrity check failed: ' + decoded.stderr.strip()[-250:])

    work.mkdir(parents=True, exist_ok=True)
    source = work / ('candidate' + incoming.suffix.lower())
    source.with_suffix('.mp3').unlink(missing_ok=True)
    shutil.copy2(incoming, source)
    item = track['item']
    result, staged = sync.handle_audio(source, cfg={**cfg, 'output_dir': str(work.parent / 'unused')},
                                      item_name='Overnight staging', artist=item['artist'],
                                      title=item['title'], uri=item['uri'], strict_cutoff=True,
                                      credits_json=sync.credits_payload(item), media_id=item.get('media_id'))
    with sync.db() as db:
        event = db.execute('SELECT status,reason,cutoff_hz,spectrum_db FROM events WHERE source_file=? '
                           'ORDER BY id DESC LIMIT 1', (str(source.resolve()),)).fetchone()
    if result != 'success' or event is None or event['status'] != 'PASS_BASIC_SCREEN':
        raise ValueError(event['reason'] if event else 'Audio verification failed')
    baseline = sync.estimate_cutoff(Path(track['path']), original['duration'])
    cutoff = event['cutoff_hz']
    if baseline is None or cutoff is None or cutoff - baseline < 500:
        before = f'{baseline:.0f} Hz' if baseline else 'unknown'
        after = f'{cutoff:.0f} Hz' if cutoff else 'unknown'
        raise ValueError(f'No measurable spectral improvement over the original ({before} → {after})')
    if event['spectrum_db'] is not None and event['spectrum_db'] < float(cfg.get('spectrum_cutoff_db', -28)):
        raise ValueError('Replacement has weak high-frequency support at the configured threshold')
    replacement = sync.probe(staged)
    safe, alignment_note = alignment(original_path, staged, original, replacement, work)
    check_original(track)
    if digest(original_path) != original_hash:
        raise ValueError('Original changed during verification')
    return {'staged': str(staged), 'original_hash': original_hash, 'staged_hash': digest(staged),
            'original': {**original, 'cutoff_hz': baseline}, 'candidate': metadata,
            'replacement': {**replacement, 'cutoff_hz': cutoff}, 'quality': event['reason'],
            'safe': safe, 'alignment': alignment_note}
