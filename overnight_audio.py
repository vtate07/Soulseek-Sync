"""Discover provenance and verify an upgrade in private staging."""
import csv
import json
from pathlib import Path
import re
import shutil
from subprocess import TimeoutExpired

import soulseek_dj_sync as sync
from library_filenames import read_tags
from overnight_library import alignment, digest
from overnight_selection import title_with_version
from playlist_downloads import versioned_title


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
        if filename in custom_files and audit['audio_source'] != 'soulseek_native':
            continue
        path = Path(filename)
        try:
            if path.resolve() != path or not path.is_file() or path.suffix.lower() != '.mp3':
                continue
            signature = sync.fingerprint(path)
            if checks.get(filename) == signature:
                continue
            published = (sync.published_audio_quality(path, cfg) if audit['audio_source'] in
                         ('soulseek_native', *sync.EXTRACTED_MP3_SOURCES) else None)
            bitrate_review = sync.cached_bitrate_review(path, cfg)
            if not bitrate_review and published:
                bitrate_review = next((item for item in published['measurements']
                                       if item.get('spectral_ceiling') or item.get('upconversion')), None)
        except OSError:
            continue
        if audit['audio_source'] != YOUTUBE and not (bitrate_review or (
                published and (published['last_resort'] or published['rank'] >= 2))):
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
        severity = 0.0
        bandwidth = 0.0
        explanation = ''
        priority = 0
        if published:
            priority = published['rank'] + 1 if published['last_resort'] else 1
            explanation = published['reason']
            severity = max((peak.get('flat_top_percent', 0)
                            for result in published['measurements'] for peak in result.get('channel_peaks', ())),
                           default=0.0)
            bandwidth = max(0, max((sync.MIN_CUTOFF_HZ - result['cutoff_hz']
                             for result in published['measurements'] if result.get('cutoff_hz')), default=0))
        if bitrate_review:
            priority = max(priority, 3 + bool(bitrate_review.get('upconversion')))
            explanation = bitrate_review['reason']
            ceiling = bitrate_review.get('spectral_ceiling')
            if ceiling:
                bandwidth = max(0, sync.MIN_CUTOFF_HZ - ceiling['edge_hz'])
        eligible.append({'path': filename, 'fingerprint': signature, 'priority': priority,
                         'priority_evidence': explanation, 'priority_coverage': severity, 'priority_bandwidth': bandwidth,
                         'item': item, 'playlists': sorted(playlists), 'source': audit['audio_source']})
    return sorted(eligible, key=lambda row: (-row['priority'], -row['priority_coverage'], -row['priority_bandwidth'],
                                            row['item']['artist'].casefold(), row['item']['title'].casefold(), row['path']))


def assess(item, candidate, tolerance, *, manual=False):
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
        if manual:
            remixers = item.get('remixers') or ()
            if versioned_title(original, remixers=remixers)[1] != versioned_title(proposed, remixers=remixers)[1]:
                issue = 'Mix or edit label differs from the selected recording'
    candidate.score = score if not issue else 0
    return issue or sync.advertised_quality(candidate)


def confirm_manual_tags(item, incoming):
    tags = read_tags(incoming, with_duration=True)
    artist, title = tags.get('artist', ''), title_with_version(tags)
    credits = sync.credit_info(item)
    if artist and sync.nrm(artist) not in ('unknown', 'unknown artist', 'various artists'):
        if not sync.candidate_identity(credits, 'Track.mp3', '', artist).artist_ok:
            raise ValueError('Embedded artist differs from the selected recording')
    if title and sync.nrm(title) not in ('unknown', 'unknown title', 'untitled track'):
        remixers = item.get('remixers') or ()
        core, labels = versioned_title(sync.source_title(credits), remixers=remixers)
        candidate_core, candidate_labels = versioned_title(title, remixers=remixers)
        if core != candidate_core or (candidate_labels and candidate_labels != labels):
            raise ValueError('Embedded title or version differs from the selected recording')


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
    manual = track.get('manual_request', False)
    sync.confirm_advertised_artist(track['item'], candidate, incoming)
    if manual:
        confirm_manual_tags(track['item'], incoming)
    original_path = Path(track['path'])
    original_hash = digest(original_path)
    quality = sync.analyze_audio(incoming, cfg=cfg, policy='soulseek',
                                 expected_bytes=candidate.size, expected_duration=candidate.seconds)
    if quality['status'] == 'FAIL' or quality.get('upconversion') or not quality.get('decoded_duration'):
        raise ValueError(quality['reason'])
    metadata = {**quality['metadata'], 'duration': quality['decoded_duration']}
    candidate.seconds = metadata['duration']
    issue = assess({**track['item'], 'seconds': original['duration']}, candidate, tolerance, manual=manual)
    if issue:
        raise ValueError('Decoded audio: ' + issue)
    if metadata['channels'] < original['channels']:
        raise ValueError('Replacement would lose stereo channels')

    work.mkdir(parents=True, exist_ok=True)
    source = work / ('candidate' + incoming.suffix.lower())
    source.with_suffix('.mp3').unlink(missing_ok=True)
    shutil.copy2(incoming, source)
    item = track['item']
    result, staged = sync.handle_audio(source, cfg={**cfg, 'keep_lossless_sources': True},
                                      item_name='Overnight staging', artist=item['artist'],
                                      title=item['title'], uri=item['uri'], strict_cutoff=True,
                                      credits_json=sync.credits_payload(item), media_id=item.get('media_id'), analysis=quality)
    with sync.db() as db:
        event = db.execute('SELECT status,reason,cutoff_hz,spectrum_db FROM events WHERE source_file=? '
                           'ORDER BY id DESC LIMIT 1', (str(source.resolve()),)).fetchone()
    if result != 'success' or event is None:
        raise ValueError(event['reason'] if event else 'Audio verification failed')
    baseline = sync.analyze_audio(original_path, cfg=cfg)
    replacement = sync.analyze_audio(staged, cfg=cfg)
    if replacement['status'] == 'FAIL' or not replacement.get('decoded_duration'):
        raise ValueError(replacement['reason'])
    original_meta = {**original, 'duration': baseline.get('decoded_duration') or original['duration'],
                     'cutoff_hz': baseline.get('cutoff_hz')}
    replacement_meta = {**replacement['metadata'], 'duration': replacement.get('decoded_duration'),
                        'cutoff_hz': replacement.get('cutoff_hz')}
    gain = sync.audio_quality.quality_gain(baseline, replacement, cfg.get('quality_preset'))
    aligned, alignment_note = alignment(original_path, staged, original_meta, replacement_meta, work)
    if not gain:
        alignment_note = 'Existing audio retained: comparison did not demonstrate a quality gain. ' + alignment_note
    elif aligned:
        alignment_note = gain + '. ' + alignment_note
    if event['status'] != 'PASS_BASIC_SCREEN':
        alignment_note += ' Candidate warnings: ' + event['reason']
    # Alignment is required even for manual same-path replacement of compared audio.
    improved = bool(gain and aligned)
    applicable = improved and original_path.suffix.lower() == '.mp3'
    if manual and applicable and max(sync.quality_rank(quality), sync.quality_rank(replacement)) >= 2:
        applicable = False
        alignment_note += ' The candidate has a substantial audio warning and is available for review.'
    if original_path.suffix.lower() != '.mp3':
        alignment_note += ' The staged 320 kbps MP3 is available for review. The original format and path are preserved.'
    advisory_codes = {'spectrum', 'high_band'}
    safe = (applicable and sync.quality_rank(quality) < 2 and sync.quality_rank(replacement) < 2
            and (set(quality['codes']) | set(replacement['codes'])) <= advisory_codes)
    check_original(track)
    if digest(original_path) != original_hash:
        raise ValueError('Original changed during verification')
    return {'staged': str(staged), 'original_hash': original_hash, 'staged_hash': digest(staged),
            'original': original_meta, 'candidate': metadata, 'replacement': replacement_meta,
            'quality': event['reason'], 'replacement_status': replacement['status'],
            'improved': improved, 'applicable': applicable, 'safe': safe,
            'aligned': aligned, 'alignment': alignment_note}
