"""Discover provenance and verify an upgrade in private staging."""
import csv
import json
from pathlib import Path
import re
import shutil
from subprocess import TimeoutExpired

import soulseek_dj_sync as sync
from overnight_library import digest
import overnight_timing as timing
from overnight_selection import title_with_version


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
            published = (sync.published_audio_quality(path) if audit['audio_source'] in
                         ('soulseek_native', *sync.EXTRACTED_MP3_SOURCES) else None)
            bitrate_review = sync.cached_bitrate_review(path)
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
    issue, score = sync.assess(item, candidate, require_extended=False, tolerance=tolerance,
                               compare_release=True)
    if not issue:
        original = sync.source_title(sync.credit_info(item))
        remaster = r'\b(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?\b'
        if re.findall(remaster, original.casefold()) != re.findall(remaster, candidate.matched_title.casefold()):
            issue = 'Remaster identity differs from the reference'
    candidate.score = score if not issue else 0
    return issue or sync.advertised_quality(candidate)


def release_mismatch(original, *proposals):
    requested = sync.release_form(original)
    short = {'7-inch', 'radio edit'}
    long = {'12-inch', 'extended mix', 'club mix'}
    for title in proposals:
        offered = sync.release_form(title)
        if (requested in short and offered in long) or (requested in long and offered in short):
            return f'Release labels differ: {requested} and {offered}'
    return ''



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
        raise sync.AudioIntegrityFailure('Incomplete or unexpected audio file in transfer staging')
    original = check_original(track)
    embedded = sync.confirm_downloaded_identity(track['item'], candidate, incoming, compare_release=True)
    title = sync.soulseek_title(track['item'])
    proposed = candidate.matched_title or Path(candidate.filename).stem
    version_issue = release_mismatch(title, proposed, title_with_version(embedded or {}))
    original_path = Path(track['path'])
    original_hash = digest(original_path)
    preset = cfg.get('quality_preset')
    quality = sync.analyze_audio(incoming, policy='soulseek', preset=preset,
                                 expected_bytes=candidate.size, expected_duration=candidate.seconds)
    if quality['status'] == 'FAIL' or quality.get('upconversion') or not quality.get('decoded_duration'):
        error = (sync.AudioIntegrityFailure if set(quality['codes']) & {'decode', 'truncation', 'transfer_size', 'probe'}
                 else ValueError)
        raise error(quality['reason'])
    measured_kbps = sync.verify_soulseek_source(incoming, quality)
    metadata = {**quality['metadata'], 'duration': quality['decoded_duration']}
    if measured_kbps is not None:
        metadata['kbps'] = measured_kbps
    candidate.seconds = metadata['duration']
    issue = assess({**track['item'], 'seconds': original['duration']}, candidate, tolerance)
    if issue:
        # A trusted filename/artist may omit the older release's form. Keep a
        # distinct arrangement eligible for alternate review, never as a replacement.
        has_release_label = sync.release_form(title) or sync.release_form(candidate.matched_title)
        if not has_release_label or not any(label in issue for label in ('shorter than reference', 'longer than reference')):
            raise ValueError('Decoded audio: ' + issue)
        version_issue = version_issue or ('Decoded duration differs from the requested release. ' + issue)
    source_pcm = sync.pcm_sha256(incoming, 24)
    if source_pcm and any(attempt.get('verification', {}).get('source_pcm') == source_pcm
                          for attempt in track.get('attempts', ())):
        raise ValueError('Duplicate audio: decoded PCM matches a previously compared candidate')

    work.mkdir(parents=True, exist_ok=True)
    source = work / ('candidate' + incoming.suffix.lower())
    source.with_suffix('.mp3').unlink(missing_ok=True)
    shutil.copy2(incoming, source)
    item = track['item']
    measurements = [quality]
    result, staged = sync.handle_audio(source, measurements=measurements, cfg={**cfg, 'keep_lossless_sources': True},
                                      item_name='Overnight staging', artist=item['artist'],
                                      title=item['title'], uri=item['uri'],
                                      credits_json=sync.credits_payload(item), media_id=item.get('media_id'), analysis=quality)
    with sync.db() as db:
        event = db.execute('SELECT status,reason,cutoff_hz,spectrum_db FROM events WHERE source_file=? '
                           'ORDER BY id DESC LIMIT 1', (str(source.resolve()),)).fetchone()
    if result != 'success' or event is None:
        raise ValueError(event['reason'] if event else 'Audio verification failed')
    baseline = sync.analyze_audio(original_path, preset=preset)
    replacement = sync.analyze_audio(staged, preset=preset)
    if replacement['status'] == 'FAIL' or not replacement.get('decoded_duration'):
        raise ValueError(replacement['reason'])
    original_meta = {**original, 'duration': baseline.get('decoded_duration') or original['duration'],
                     'cutoff_hz': baseline.get('cutoff_hz')}
    if measurements[-1].get('encoding'):
        replacement['encoding'] = measurements[-1]['encoding']
    replacement_meta = measured_metadata(replacement)
    quality_level, quality_reason = sync.audio_quality.compare_quality(baseline, replacement, source=quality)
    improved_quality = quality_level in ('Strong improvement', 'Likely improvement')
    comparison = timing.compare(original_path, staged, original_meta, replacement_meta)
    final_timing = comparison
    correction = None
    original_pcm = None
    same_audio = False
    for compared_path, compared_meta in ((incoming, metadata), (staged, replacement_meta)):
        if (compared_meta['sample_rate'] != original_meta['sample_rate'] or
                compared_meta['channels'] != original_meta['channels'] or
                abs(compared_meta['duration'] - original_meta['duration']) >= .001):
            continue
        original_pcm = original_pcm or sync.pcm_sha256(original_path, 24)
        compared_pcm = source_pcm if compared_path == incoming else sync.pcm_sha256(compared_path, 24)
        if original_pcm and original_pcm == compared_pcm:
            same_audio = True
            break
    if same_audio:
        quality_level, quality_reason = 'No demonstrated improvement', 'Decoded PCM is identical to the existing file'
        improved_quality = False
    if improved_quality and not version_issue and comparison.get('correction_possible'):
        corrected, corrected_analysis, correction = verify_correction(
            original_path, original_meta, source, quality, baseline, staged, work, preset)
        if corrected is not None:
            staged, replacement = corrected, corrected_analysis
            replacement_meta = measured_metadata(replacement)
            quality_level, quality_reason = sync.audio_quality.compare_quality(baseline, replacement, source=quality)
            final_timing = {**correction, 'status': 'Compatible after verified timing correction'}
        else:
            final_timing = {**comparison, 'reason': correction['reason']}

    aligned = final_timing['status'] in ('Verified compatible', 'Compatible after verified timing correction')
    improved = improved_quality and aligned and not version_issue
    substantial = max(sync.quality_rank(quality), sync.quality_rank(replacement)) >= 2
    applicable = improved and original_path.suffix.lower() == '.mp3' and not substantial
    blocked = (version_issue or (final_timing['reason'] if not aligned else '')
               or (quality_reason if not improved_quality else '')
               or ('Candidate has a substantial audio warning' if substantial else '')
               or ('Same-path application requires an MP3 original' if original_path.suffix.lower() != '.mp3' else ''))
    alternate = improved_quality and not substantial
    decision = ('Better quality found — ready for approval' if applicable else
                'Different mix/version — keep separately' if version_issue and alternate else
                'Likely improvement — review required' if alternate else
                'Candidate worse than existing — rejected' if quality_level == 'Worse candidate' else
                'Search candidate does not qualify for approval')
    details = [decision, quality_reason, final_timing['reason']]
    if version_issue:
        details.append(version_issue)
    if not aligned:
        details.append(timing_description(comparison))
    if substantial:
        details.append('Candidate has a substantial audio warning')
    if original_path.suffix.lower() != '.mp3':
        details.append('The staged MP3 is available for review. Same-path application requires an MP3 original')
    if event['status'] != 'PASS_BASIC_SCREEN':
        details.append('Candidate warnings: ' + event['reason'])
    alignment_note = '. '.join(details)
    check_original(track)
    if digest(original_path) != original_hash:
        raise ValueError('Original changed during verification')
    return {'staged': str(staged), 'original_hash': original_hash, 'staged_hash': digest(staged),
            'original': original_meta, 'candidate': metadata, 'replacement': replacement_meta,
            'quality': event['reason'], 'replacement_status': replacement['status'],
            'improved': improved, 'applicable': applicable, 'safe': applicable,
            'approval_blocker': blocked, 'alternate': alternate, 'source_pcm': source_pcm,
            'version_issue': version_issue,
            'aligned': aligned, 'alignment': alignment_note, 'share': sync.candidate_detail(candidate),
            'identity': {'score': candidate.score, 'title': candidate.matched_title,
                         'artist_evidence': candidate.artist_evidence},
            'decision': decision, 'timing_alignment': final_timing, 'initial_timing': comparison,
            'timing_correction': correction,
            'quality_comparison': {'assessment': quality_level, 'reason': quality_reason,
                                   'original': quality_evidence(baseline), 'source': quality_evidence(quality),
                                   'replacement': quality_evidence(replacement)}}


def measured_metadata(analysis):
    return {**analysis['metadata'], 'duration': analysis['decoded_duration'],
            'cutoff_hz': analysis.get('cutoff_hz')}


def quality_evidence(analysis):
    fields = ('status', 'reason', 'codes', 'severity', 'preset', 'cutoff_hz', 'spectral_ceiling', 'ceiling_segments',
              'high_band_db', 'channel_peaks', 'decode_error', 'decoded_duration', 'upconversion',
              'transfer_size_verified', 'encoding', 'source_quality')
    return {key: analysis[key] for key in fields if key in analysis}


def timing_description(comparison):
    delta = comparison['duration_delta']
    offset = comparison.get('offset')
    length = ('Decoded durations match' if abs(delta) < .0005 else
              f"Candidate is {abs(delta)*1000:.1f} ms {'shorter' if delta < 0 else 'longer'}")
    if not offset:
        return length
    return f"{length}, with audio arriving {abs(offset)*1000:.1f} ms {'earlier' if offset < 0 else 'later'}"


def verify_correction(original, original_meta, source, quality, baseline, staged, work, preset):
    source_meta = measured_metadata(quality)
    correction = timing.compare(original, source, original_meta, source_meta)
    if correction['status'] != 'Verified compatible' and not correction.get('correction_possible'):
        return None, None, {**correction, 'reason': 'Source timing correction withheld. ' + correction['reason']}
    corrected = work / 'candidate-timing.mp3'
    try:
        if correction.get('correction_possible'):
            encoding = timing.encode_corrected(source, corrected, original_meta, source_meta, correction)
        else:
            encoding = sync.encode_mp3(source, corrected, sample_rate=original_meta['sample_rate'])
        analysis = sync.analyze_audio(corrected, policy='extracted', preset=preset,
                                      expected_duration=original_meta['duration'])
        assessment, reason = sync.audio_quality.compare_quality(baseline, analysis, source=quality)
        if assessment not in ('Strong improvement', 'Likely improvement'):
            raise ValueError(reason)
        verified = timing.compare(original, corrected, original_meta, measured_metadata(analysis), search_offset=False)
        if verified['status'] != 'Verified compatible':
            raise ValueError(verified['reason'])
        if encoding:
            analysis['encoding'] = encoding
        return corrected, analysis, {**verified, 'applied_offset': correction['offset'],
                                     'original_staged': str(staged)}
    except (OSError, ValueError, RuntimeError, TimeoutExpired) as exc:
        corrected.unlink(missing_ok=True)
        return None, None, {**correction, 'reason': f'Timing correction failed verification. {exc}'}
