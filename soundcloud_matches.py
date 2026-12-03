"""SoundCloud discovery using the Finder's saved plans, cache, and matcher."""
from pathlib import Path
import re
import time
import uuid

from artist_credits import artist_variants, matching_credit_keys, normalize
from song_titles import _song_key
import soundcloud_support as soundcloud
import spotify_source as spotify
import youtube_extended as finder


PLATFORMS = ('youtube', 'spotify')
BLOCKED = {'private', 'needs_auth', 'subscriber_only', 'premium_only', 'unavailable'}
PLAN_PREFIX = 'soundcloud-'
FINDER_DIRECTORY = 'YouTube Updater'


def candidate_id(candidate):
    return candidate.get('video_id') if candidate.get('platform') == 'youtube' else candidate.get('id')


def candidate_url(candidate):
    ident = candidate_id(candidate)
    if candidate.get('platform') == 'youtube' and re.fullmatch(r'[A-Za-z0-9_-]{11}', ident or ''):
        return 'https://www.youtube.com/watch?v=' + ident
    if candidate.get('platform') == 'spotify' and re.fullmatch(r'[A-Za-z0-9]{22}', ident or ''):
        return 'https://open.spotify.com/track/' + ident
    raise finder.PlanError('This match has no valid public platform link')


def rank(candidate):
    delta = candidate['duration_delta']
    return (candidate['relation'] != 'Equivalent', candidate['rating'] != 'Strong',
            abs(delta) if delta is not None else float('inf'), finder.candidate_rank(candidate))


def best_match(row, platform):
    if row.get('keep_original'):
        return {}
    matches = [item for item in row['candidates'] if item['platform'] == platform and finder.candidate_is_eligible(item)]
    selected = row.get('preferred', {}).get(platform)
    if selected:
        return next((item for item in matches if candidate_id(item) == selected), {})
    return min((item for item in matches if item['relation'] == 'Equivalent' and item['verified']),
               key=rank, default={})


def _queries(identity):
    artists = artist_variants(identity)
    title = _song_key(identity['title'], identity['remixers'])
    if not artists or not title:
        return []
    lead = normalize(artists[0])
    versions = identity.get('version_credits', ())
    version = ' '.join(normalize(f'{name} {kind}') for kind, name in versions)
    anchors = [lead, *(normalize(artist) for artist in artists[1:])]
    if len(anchors) == 1 and not identity['structured_artists']:
        parts = matching_credit_keys(artists)
        if len(parts) > 1:
            anchors.append(min(parts, key=lambda part: (lead.find(part), part)))
    queries = [f'{anchor} {title} {version}'.strip() for anchor in dict.fromkeys(anchors)]
    if version:
        queries.append(f'{lead} {title}')
    return queries[:2]


def _match(row, entry, platform):
    candidate = finder._candidate(row['identity'], row, {**entry, 'platform': platform},
                                  check_duration=False, cross_platform=True)
    return {**candidate, 'platform': platform} if candidate['eligible'] else None


def _youtube_matches(api, cache, row, query, cancel):
    found = cache.get(api, 'search', {'part': 'snippet', 'type': 'video', 'maxResults': 10, 'q': query}, cancel)
    for ident in dict.fromkeys(hit.get('video_id') for hit in found['items']):
        if not ident:
            continue
        hint = api.peek_video(ident) if getattr(api, 'read_only_finder', False) else None
        if hint:
            preview = finder._candidate(row['identity'], row, finder._metadata(hint),
                                        check_duration=False, cross_platform=True)
            if not preview['title_match'] or finder.is_youtube_music_video(preview):
                continue
        video = finder._videos(api, [ident], cancel, cache=cache).get(ident)
        if not video or not video['available']:
            continue
        match = _match(row, video, 'youtube')
        if not match and not finder.is_youtube_music_video(video) and getattr(api, 'read_only_finder', False):
            preliminary = finder.video_identity(video)
            if finder._needs_credits(video, preliminary):
                detail = cache.get(api, 'credits', {'id': ident}, cancel)
                if detail['items']:
                    match = _match(row, detail['items'][0], 'youtube')
        if match:
            yield match


def _row(index, entry):
    entry = entry if isinstance(entry, dict) else {}
    title = soundcloud._text(entry.get('title')) or 'Unavailable SoundCloud track'
    row = {'index': index, 'playlist_item_id': str(index), 'title': title,
           'video_id': None, 'seconds': 0, 'decision': None, 'candidates': [], 'state': 'PENDING',
           'searches': {}, 'preferred': {}}
    try:
        if entry.get('availability') not in BLOCKED:
            row['lookup'] = soundcloud.public_url(soundcloud._entry_url(entry))
            if not soundcloud.is_soundcloud_track(row['lookup']):
                raise ValueError('Expected a SoundCloud track link')
            ident = str(entry.get('id') or '')
            if ident.isdecimal():
                row['soundcloud_id_hint'] = ident
            return row
    except ValueError:
        pass
    row.update(state='UNAVAILABLE', available=False)
    return row


def _resolve(row, api, cache):
    key = {'url': row['lookup']}
    metadata = cache.read('soundcloudTrack', key)
    if metadata is None:
        try:
            raw = api.soundcloud_metadata(row['lookup'])
            if raw.get('availability') in BLOCKED:
                raise ValueError('SoundCloud track unavailable')
            metadata = soundcloud.track_metadata(row['lookup'], extractor=lambda _: raw)
            hint = row.get('soundcloud_id_hint')
            if hint and metadata['id'] != 'soundcloud:' + hint:
                raise ValueError('SoundCloud returned a different track')
        except finder.FinderRequestError as exc:
            if exc.category == 'budget':
                raise
            if exc.category == 'http_429':
                raise finder.PlanError('SoundCloud rate limited the request. Wait before resuming.') from exc
            if exc.category not in {'authentication', 'unavailable'}:
                raise finder.PlanError('SoundCloud metadata request failed. Resume Scan when it is available.') from exc
            row.update(state='UNAVAILABLE', available=False)
            return
        except ValueError:
            row.update(state='UNAVAILABLE', available=False)
            return
        metadata.pop('source_url', None)
        cache._remember('soundcloudTrack', key, metadata)
        cache.flush()
    row.update(metadata, available=True)
    row['identity'] = finder.video_identity(metadata)


def scan_playlist(api, url, directory, *, limit, plan_path, cancel, progress, spotify_client_id, limit_from_end):
    url = soundcloud.public_url(url)
    tail = bool(limit and limit_from_end)
    if plan_path and Path(plan_path).exists():
        plan = finder.load_plan(plan_path)
        if (plan['source'].get('url') != url or plan['limit'] != limit or plan['limit_from_end'] != tail):
            raise finder.PlanError('Resume URL and track count must match the saved SoundCloud scan')
    else:
        path = plan_path or Path(directory) / (PLAN_PREFIX + uuid.uuid4().hex + '.json')
        plan = {'schema': 1, 'path': str(path), 'data_dir': str(directory),
                'source': {'provider': 'soundcloud', 'id': url, 'url': url},
                'limit': limit, 'limit_from_end': tail, 'snapshot_complete': False,
                'rows': [], 'phase': 'snapshot', 'journal': {}}
        finder.save_plan(plan)
    cache = finder._Cache(directory)
    if getattr(api, 'read_only_finder', False):
        api.use_cache(cache)
    failures = {}
    spotify_headers = None
    spotify_requests = 0
    last_spotify = 0.0

    def spotify_matches(row, query):
        nonlocal spotify_headers, spotify_requests, last_spotify
        params = {'q': query, 'client': spotify_client_id}
        hits = cache.read('spotifyTracks', params)
        if hits is None:
            if spotify_headers is None:
                spotify_headers = spotify.authorize(spotify_client_id, cancel)
            if spotify_requests >= 180:
                raise finder.PlanError('Spotify request limit reached for this run. Resume Scan to continue.')
            delay = .5 - (time.monotonic() - last_spotify)
            if delay > 0:
                cancel.wait(delay) if cancel is not None else time.sleep(delay)
            finder._check(cancel)
            last_spotify = time.monotonic()
            spotify_requests += 1
            hits = spotify.search_tracks(query, spotify_headers)
            cache._remember('spotifyTracks', params, hits)
            cache.flush()
        return (candidate for hit in hits if (candidate := _match(row, hit, 'spotify')))

    try:
        plan['messages'] = []
        finder._check(cancel)
        if not plan['snapshot_complete']:
            finder._event(plan, progress, message='Reading the public SoundCloud playlist')
            try:
                title, entries = soundcloud.playlist_snapshot(
                    url, limit, limit_from_end=tail, extractor=api.soundcloud_metadata)
            except (finder.FinderRequestError, ValueError) as exc:
                detail = ' Check the public link and resume the scan.'
                if isinstance(exc, finder.FinderRequestError) and exc.category == 'http_429':
                    detail = ' SoundCloud rate limited the request. Wait before resuming.'
                elif isinstance(exc, ValueError):
                    detail = f' {exc}'
                raise finder.PlanError('SoundCloud playlist could not be read.' + detail) from exc
            plan['source']['title'] = title
            plan.update(rows=[_row(index, entry) for index, entry in enumerate(entries)], snapshot_complete=True)
            finder.save_plan(plan)
        plan['phase'] = 'search'
        completed = {}
        total = len(plan['rows'])
        for row in plan['rows']:
            finder._check(cancel)
            if row['state'] == 'UNAVAILABLE':
                continue
            finder._event(plan, progress, current=row['index'], total=total)
            if not row.get('available'):
                _resolve(row, api, cache)
                if row['state'] == 'UNAVAILABLE':
                    finder.save_plan(plan)
                    continue
            queries = _queries(row['identity'])
            for platform in PLATFORMS:
                if platform in failures or row['searches'].get(platform) in {'Matches', 'No Match', 'Missing Artist'}:
                    continue
                if not queries:
                    row['searches'][platform] = 'Missing Artist'
                    continue
                if platform == 'spotify' and not spotify_client_id:
                    row['searches'][platform] = 'Spotify Sign-in Needed'
                    continue
                key = row['id'], platform
                if key in completed:
                    candidates = completed[key]
                else:
                    candidates = {}
                    try:
                        for query in queries:
                            found = (_youtube_matches(api, cache, row, query, cancel) if platform == 'youtube'
                                     else spotify_matches(row, query))
                            for candidate in found:
                                candidates[candidate_id(candidate)] = candidate
                            if any(item['rating'] == 'Strong' for item in candidates.values()):
                                break
                        if (platform == 'youtube' and not row['identity']['extended'] and not row['identity']['short_edit']
                                and not any(item['relation'] == 'Longer version' for item in candidates.values())):
                            for candidate in _youtube_matches(api, cache, row, queries[0] + ' extended mix', cancel):
                                candidates[candidate_id(candidate)] = candidate
                    except finder.PlanError as exc:
                        failures[platform] = str(exc)
                    else:
                        completed[key] = list(candidates.values())
                    candidates = list(candidates.values())
                old = {candidate_id(c): c for c in row['candidates'] if c['platform'] == platform}
                old.update((candidate_id(c), c) for c in candidates)
                row['candidates'] = [c for c in row['candidates'] if c['platform'] != platform] + sorted(old.values(), key=rank)
                equivalent = any(c['relation'] == 'Equivalent' and c['verified'] for c in old.values())
                row['searches'][platform] = ('Search Paused' if platform in failures else
                                            'Matches' if equivalent else 'No Match')
                if platform not in failures:
                    completed[key] = list(old.values())
            row['state'] = ('PENDING' if any(row['searches'].get(p) in (None, 'Search Paused') for p in PLATFORMS)
                            else 'MATCHES' if row['candidates'] else 'NO_MATCH')
            finder.save_plan(plan)
            finder._event(plan, progress, index=row['index'], total=total, title=row['title'], status=row['state'])
        finder._check(cancel)
        plan['messages'] = list(failures.values())
        if not spotify_client_id:
            plan['messages'].append('Add a Spotify Client ID and use Resume Scan to search Spotify.')
        plan['phase'] = 'paused' if failures else 'review'
    except Exception as exc:
        if isinstance(exc, finder._Cancelled) or type(exc).__name__ == 'UpdaterCancelled':
            plan['phase'] = 'cancelled'
        else:
            plan['phase'] = 'error'
            plan['messages'] = [str(exc)] if isinstance(exc, finder.PlanError) else ['SoundCloud scan interrupted. Resume Scan to retry.']
    finder.save_plan(plan)
    return plan


def set_decision(plan, index, candidate=None, *, automatic=False):
    row = plan['rows'][index]
    if candidate is not None:
        platform = candidate['platform']
        selected = candidate_id(candidate)
        if not any(c['platform'] == platform and candidate_id(c) == selected and finder.candidate_is_eligible(c)
                   for c in row['candidates']):
            raise finder.PlanError('Select a candidate from this track')
        row['preferred'][platform] = selected
        row['download_preference'] = platform
    else:
        row['preferred'].clear()
        row.pop('download_preference', None)
    row['keep_original'] = candidate is None and not automatic
    row['decision_at'] = time.time()
    return finder.save_plan(plan)


def approved_matches(directory):
    """Read the latest explicit choices by SoundCloud track ID for local sync."""
    choices = {}
    for path in Path(directory).glob(PLAN_PREFIX + '*.json'):
        try:
            plan = finder.load_plan(path)
        except (ValueError, finder.PlanError):
            continue
        for row in plan['rows']:
            stamp = row.get('decision_at')
            if not row.get('id') or not isinstance(stamp, (int, float)):
                continue
            previous = choices.get(row['id'])
            if previous is None or stamp > previous['decision_at']:
                choices[row['id']] = row
    return {ident: best_match(row, row['download_preference'])
            for ident, row in choices.items() if row.get('download_preference') and not row.get('keep_original')}


def approved_target(item, choices):
    candidate = choices.get(str(item.get('id') or item.get('media_id') or ''))
    if not candidate:
        return None
    match = _match({'identity': finder.video_identity(item), **item}, candidate, candidate['platform'])
    if not match or match['relation'] not in {'Equivalent', 'Longer version'} or not match['verified']:
        return None
    try:
        url = candidate_url(match)
    except finder.PlanError:
        return None
    identity = match['identity']
    title = identity['title']
    # Keep the source's artist and version identity, including names that the
    # candidate displays in separate metadata fields.
    return {**item, 'title': title, 'seconds': match['seconds'],
            'remixers': list(dict.fromkeys([*finder._names_in(('remixers', 'remixer'), item), *identity['remixers']])),
            'matched_platform': match['platform'], 'matched_url': url,
            'matched_relation': match['relation'],
            **({'youtube_title': match['title']} if match['platform'] == 'youtube' else {})}
