"""Read-only extended discovery and explicitly selected playlist operations.

The injected API is the only network boundary. Discovery never writes to YouTube.
JSON journals contain no credentials.
"""

from collections import deque
import contextlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlparse
import uuid

from artist_credits import artist_key, artist_variants, credit_info, matching_credit_keys, normalize
from song_titles import (
    RADIO_LABEL, clean_title, is_music_video, youtube_audio_preference, youtube_song_title,
    _BRACKETS, _EXPLICIT_EXTENDED, _EXTENDED, _ORIGINAL_MIX,
    _STANDARD_MIX, _TITLE_SEPARATOR, _UNSAFE, _has_original_mix, _release_title,
    _song_key, _title_parts, _version_suffix,
)

_copy_owner = threading.local()
FINISHED_STATES = {'MATCHES', 'NO_MATCH', 'ALREADY_EXTENDED', 'ALREADY_PRESENT', 'UNAVAILABLE'}
DEFAULT_MIN_DURATION_INCREASE = 10
MAX_DURATION_INCREASE = 480
_DURATION_IDENTITY_REQUIRED = 'Artist and version must be confirmed for this duration match'
_REMASTER = re.compile(r'\b(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?\b', re.I)


class PlanError(RuntimeError):
    pass


class FinderRequestError(PlanError):
    messages = {
        'budget': 'Request limit reached for this scan run. Progress is saved. Use Resume Scan to continue with a new local budget.',
        'http_429': 'YouTube returned HTTP 429 (too many requests). Wait before using Resume Scan.',
        'http_403': 'YouTube returned HTTP 403 (access forbidden). Check that the playlist is publicly accessible before resuming.',
        'timeout': 'yt-dlp metadata request timed out. Check your connection and use Resume Scan.',
        'network': 'yt-dlp could not connect to YouTube. Check your connection and use Resume Scan.',
        'server': 'YouTube returned a temporary server error. Wait before using Resume Scan.',
        'tool': 'yt-dlp could not start. Check the executable in Tool Paths, then use Resume Scan.',
        'authentication': 'YouTube requires authentication for this content. Use a publicly accessible playlist.',
        'unavailable': 'YouTube reports that this content is unavailable. Check the public playlist URL.',
        'extractor': 'yt-dlp could not extract usable YouTube metadata. Check or update yt-dlp, then use Resume Scan.',
    }

    def __init__(self, category):
        self.category = category
        super().__init__(self.messages[category])


class PlanStale(PlanError):
    pass


class RecoveryRequired(PlanError):
    def __init__(self, message, *, retry_insert=False):
        super().__init__(message)
        self.retry_insert = retry_insert


class CopyInProgress(PlanError):
    pass


class _Cancelled(Exception):
    pass


def playlist_id(value):
    """Accept a playlist ID or an actual YouTube playlist URL, never other hosts."""
    value = str(value).strip()
    valid_id = r'(?:(?:PL|UU|FL|RD|LL|OLAK5uy_)[A-Za-z0-9_-]{8,142}|WL|LL)'
    if re.fullmatch(valid_id, value):
        return value
    parsed = urlparse(value)
    try:
        port = parsed.port
    except ValueError as error:
        raise PlanError('Invalid YouTube playlist URL port') from error
    if (parsed.scheme not in ('https', 'http') or parsed.hostname not in
            ('youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com')
            or parsed.username or parsed.password or port not in (None, 80, 443)
            or parsed.path.rstrip('/') != '/playlist'):
        raise PlanError('Expected a YouTube playlist URL or playlist ID')
    ids = parse_qs(parsed.query).get('list', [])
    if len(ids) != 1 or not re.fullmatch(valid_id, ids[0]):
        raise PlanError('Invalid YouTube playlist ID')
    return ids[0]


def _atomic(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(value, handle, ensure_ascii=True, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def save_plan(plan, path=None):
    destination = path or plan.get('path')
    if not destination:
        raise PlanError('A plan path is required')
    plan['path'] = str(Path(destination).resolve())
    if not getattr(_copy_owner, 'active', False):
        with _copy_lock(plan.get('data_dir') or Path(plan['path']).parent):
            if Path(plan['path']).exists():
                with Path(plan['path']).open(encoding='utf-8') as stream:
                    previous = json.load(stream)
                if previous.get('journal') and previous['journal'] != plan.get('journal'):
                    raise PlanError('Copy progress changed in another window; reload the saved plan')
            _atomic(plan['path'], plan)
        return plan
    _atomic(plan['path'], plan)
    return plan


def load_plan(path):
    try:
        with open(path, encoding='utf-8') as handle:
            plan = json.load(handle)
    except (OSError, ValueError) as error:
        raise PlanError('Cannot read saved playlist plan; load an intact plan or scan again') from error
    if (not isinstance(plan, dict) or plan.get('schema') != 1 or not isinstance(plan.get('rows'), list)
            or not isinstance(plan.get('source'), dict) or not isinstance(plan.get('journal'), dict)):
        raise PlanError('Unsupported playlist plan')
    provider = plan['source'].get('provider')
    if provider == 'soundcloud':
        import soundcloud_support as soundcloud
        if (not soundcloud.is_soundcloud_playlist(plan['source'].get('url')) or plan['journal']
                or soundcloud.public_url(plan['source']['url']) != plan['source']['url']):
            raise PlanError('Invalid SoundCloud scan source')
    elif provider == 'spotify':
        if not re.fullmatch(r'[A-Za-z0-9]{22}', plan['source'].get('id', '')):
            raise PlanError('Invalid Spotify playlist ID in saved plan')
    else:
        playlist_id(plan['source'].get('id', ''))
    _validate_duration_increase(plan.get('min_duration_increase', DEFAULT_MIN_DURATION_INCREASE))
    if provider != 'soundcloud' and len(plan['rows']) > 5000:
        raise PlanError('Playlist plans support at most 5000 entries')
    # Incomplete scan rows are recoverable, but never infer a finished snapshot.
    plan['snapshot_complete'] = plan.get('snapshot_complete') is True
    for index, row in enumerate(plan['rows']):
        if isinstance(row, dict) and not plan['journal']:
            if 'video_id' not in row:
                plan['snapshot_complete'] = False
            defaults = {'index': index, 'title': '', 'video_id': None,
                        'state': 'PENDING', 'decision': None, 'candidates': []}
            incomplete = any(key not in row or row[key] is None for key in
                             ('title', 'state', 'candidates'))
            for key, default in defaults.items():
                if key not in row or (row[key] is None and key in ('title', 'state', 'candidates')):
                    row[key] = default
            if (incomplete or not isinstance(row.get('available'), bool) or
                    not isinstance(row.get('seconds'), (int, float)) or
                    row['state'] not in FINISHED_STATES | {'PENDING'}):
                row['state'] = 'PENDING'
                row.pop('available', None)  # Refresh incomplete metadata before discovery.
                if incomplete:
                    for key in ('finder_search_complete', 'finder_queries_done', 'finder_identity_ready'):
                        row.pop(key, None)
            if not row.get('playlist_item_id'):
                plan['snapshot_complete'] = False
        if (not isinstance(row, dict) or row.get('index') != index or not isinstance(row.get('candidates'), list)
                or not isinstance(row.get('title'), str) or not isinstance(row.get('state'), str)
                or 'decision' not in row or 'video_id' not in row):
            raise PlanError('Invalid playlist occurrence in saved plan')
        for candidate in row['candidates']:
            if (not isinstance(candidate, dict)
                    or not isinstance(candidate.get('id' if provider == 'soundcloud' and
                                                   candidate.get('platform') == 'spotify' else 'video_id'), str)
                    or not isinstance(candidate.get('title'), str)
                    or candidate.get('rating') not in ('Strong', 'Review', 'Rejected')
                    or not isinstance(candidate.get('eligible'), bool)):
                raise PlanError('Invalid candidate in saved plan')
    plan['path'] = str(Path(path).resolve())
    plan.setdefault('data_dir', str(Path(path).resolve().parent))
    return plan


def _event(plan, progress, **event):
    if progress:
        progress({'phase': plan['phase'], 'index': None, 'title': '',
                  'status': '', 'message': '', 'path': plan['path'], **event})


def _check(cancel):
    if cancel is not None and (cancel.is_set() if hasattr(cancel, 'is_set') else cancel()):
        raise _Cancelled()


def _get(api, resource, params, cancel=None):
    _check(cancel)
    return api.get(resource, params)


def _pages(api, resource, params, cancel=None, limit=None, *, tail=None):
    items, seen = deque(maxlen=tail) if tail else [], set()
    params = {**params, 'maxResults': min(50, limit) if limit else 50}
    while True:
        if limit:
            params['maxResults'] = min(50, limit - len(items))
        response = _get(api, resource, params, cancel)
        items.extend(response.get('items', []))
        if limit and len(items) >= limit:
            return items[:limit]
        token = response.get('nextPageToken')
        if not token:
            return list(items)
        if token in seen:
            raise PlanError('YouTube pagination loop detected')
        seen.add(token)
        params['pageToken'] = token


def _playlist(api, source_id, cancel=None):
    items = _get(api, 'playlists', {'part': 'snippet,status,contentDetails',
                                  'id': source_id}, cancel).get('items', [])
    if len(items) != 1 or items[0].get('id') != source_id:
        raise PlanError('Playlist is unavailable')
    return items[0]


def _items(api, source_id, cancel=None, limit=None, *, limit_from_end=False):
    tail = limit if limit_from_end else None
    items = _pages(api, 'playlistItems', {'part': 'snippet,contentDetails,status',
                                        'playlistId': source_id}, cancel,
                   limit=None if tail else limit or 5001, tail=tail)
    if len(items) > 5000:
        raise PlanError('Playlist exceeds 5000 entries. Enter a smaller track count.')
    ids = [item.get('id') for item in items if isinstance(item, dict)]
    if len(ids) != len(items) or any(not ident for ident in ids) or len(set(ids)) != len(ids):
        raise PlanError('Playlist occurrence IDs are missing or inconsistent; retry the read')
    return items


def _video_id(item):
    return (item.get('contentDetails', {}).get('videoId') or
            item.get('snippet', {}).get('resourceId', {}).get('videoId'))


def _seconds(value):
    match = re.fullmatch(r'P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?', value or '')
    if not match or not any(match.groups()):
        return 0
    return sum(float(v or 0) * scale for v, scale in zip(match.groups(), (86400, 3600, 60, 1)))


def _metadata(video):
    snippet, status = video.get('snippet', {}), video.get('status', {})
    seconds = _seconds(video.get('contentDetails', {}).get('duration'))
    return {**{key: snippet[key] for key in _CREDIT_FIELDS if key in snippet},
            **({'metadata_failure': video['metadata_failure']} if 'metadata_failure' in video else {}),
            'video_id': video.get('id'), 'title': snippet.get('title', ''),
            'channel': snippet.get('channelTitle', ''), 'channel_id': snippet.get('channelId', ''),
            'view_count': _view_count((video.get('statistics') or {}).get('viewCount')),
            'seconds': seconds,
            'available': bool(video.get('id') and snippet.get('title') and seconds > 0
                              and status.get('privacyStatus') in ('public', 'unlisted')
                              and status.get('uploadStatus', 'processed') == 'processed')}


class _Cache:
    def __init__(self, directory):
        self.path = Path(directory) / 'cache.json'
        try:
            with self.path.open(encoding='utf-8') as handle:
                self.entries = json.load(handle)
        except (OSError, ValueError):
            self.entries = {}
        loaded = self.entries
        if not isinstance(self.entries, dict):
            self.entries = {}
        self.entries = {key: value for key, value in self.entries.items() if isinstance(value, dict)
                        and isinstance(value.get('time'), (int, float))
                        and 0 <= time.time() - value['time'] < 14 * 86400}
        for key in list(self.entries):
            if not key.startswith('["search",'):
                continue
            try:
                _, params = json.loads(key)
            except ValueError:
                continue
            if not isinstance(params, dict):
                continue
            canonical = self._key('search', params)
            if canonical != key:
                entry = self.entries.pop(key)
                if entry['time'] > self.entries.get(canonical, {}).get('time', 0):
                    self.entries[canonical] = entry
        if self.entries != loaded and self.path.exists():
            _atomic(self.path, self.entries)

    def _key(self, resource, params):
        if resource == 'search' and isinstance(params.get('q'), str):
            params = {**params, 'q': ' '.join(params['q'].casefold().split())}
        return json.dumps([resource, params], sort_keys=True)

    def _remember(self, resource, params, value, *, timestamp=None):
        self.entries[self._key(resource, params)] = {
            'time': time.time() if timestamp is None else timestamp, 'value': value}

    def flush(self):
        _atomic(self.path, self.entries)

    def read(self, resource, params):
        entry = self.entries.get(self._key(resource, params), {})
        return entry.get('value')

    def get(self, api, resource, params, cancel):
        _check(cancel)
        value = self.read(resource, params)
        if value is not None:
            return value
        response = _get(api, resource, params, cancel)
        # Only discovery fields are retained, not arbitrary API/client attributes.
        if resource in ('videos', 'credits'):
            value = {'items': [_metadata(v) for v in response.get('items', [])]}
        else:
            value = {'items': [{'video_id': v.get('id', {}).get('videoId')}
                               for v in response.get('items', [])]}
        if response.get('deferred'):
            if response.get('failure'):
                value['failure'] = response['failure']
            return value
        self._remember(resource, params, value)
        self.flush()
        return value


def _videos(api, ids, cancel=None, cache=None):
    result = {}
    ids = list(dict.fromkeys(value for value in ids if value))
    part = 'snippet,contentDetails,status'
    if not getattr(api, 'read_only_finder', False):
        part += ',statistics'
    for start in range(0, len(ids), 50):
        params = {'part': part, 'id': ','.join(ids[start:start + 50])}
        if cache:
            rows = cache.get(api, 'videos', params, cancel).get('items', [])
        else:
            rows = [_metadata(v) for v in _get(api, 'videos', params, cancel).get('items', [])]
        result.update((row['video_id'], row) for row in rows)
    return result


_CREDIT_FIELDS = ('artist', 'artists', 'track', 'featured_artists',
                  'remixer', 'remixers', 'remix_artist', 'remix_artists', 'version')


def _names_in(fields, data):
    names = []
    for field in fields:
        value = data.get(field)
        if isinstance(value, str):
            names.append(value)
        elif isinstance(value, (list, tuple)):
            names.extend(name for name in value if isinstance(name, str))
    return tuple(dict.fromkeys(name.strip() for name in names if name.strip()))


def _display_parts(title, track, known):
    parts = _TITLE_SEPARATOR.split(title, maxsplit=1)
    if len(parts) != 2:
        return '', title
    prefix, remainder = parts
    suffix = _version_suffix(remainder)
    known_keys = matching_credit_keys(known)
    track_key = _song_key(track, known)
    if (suffix == ('', '') or
            (suffix and suffix[0] not in ('', 'mix') and not _TITLE_SEPARATOR.search(remainder)
             and artist_key(prefix) not in known_keys) or
            (track_key and _song_key(title, known) == track_key)):
        return '', title
    return prefix, remainder


def video_identity(video, expected_artists=(), expected_remixers=()):
    """Read artist, guest, track and named-version evidence from the video."""
    display, track = youtube_song_title(video.get('title') or ''), video.get('track') or ''
    track = youtube_song_title(track) if isinstance(track, str) else ''
    tagged = credit_info({**video, 'title': track, 'featured_artists': list(_names_in(('featured_artists',), video))})
    remixers = _names_in(('remixer', 'remixers', 'remix_artist', 'remix_artists'), video)
    prefix, title = _display_parts(display, track, remixers + tagged.primary + tuple(expected_artists))
    written = credit_info({'artist': prefix, 'title': title})
    channel = video.get('channel') or ''
    topic = re.sub(r'\s+-\s+Topic$', '', channel, flags=re.I)
    topic = topic if topic != channel else ''
    features = list(dict.fromkeys((*tagged.featured, *written.featured)))
    guests = set(map(artist_key, features))
    primary = [name for name in tagged.primary if artist_key(name) not in guests]
    title_artists = [name for name in written.primary if artist_key(name) not in guests]
    known = tagged.primary + tagged.featured + remixers + tuple(expected_remixers)
    byline = re.fullmatch(r'(.+)\s+by\s+(.+)', written.title, re.I)
    by_matches = bool(byline and artist_key(byline[2]) in matching_credit_keys(known))
    title = byline[1] if by_matches else written.title
    credit_source = 'Music metadata' if primary else ''
    if not primary and title_artists:
        primary, credit_source = title_artists, 'Video title'
    if not primary and topic and artist_key(topic) not in guests:
        primary, credit_source = [topic], 'Topic channel'

    labels = [label for label in (title, tagged.title, video.get('version')) if isinstance(label, str) and label]
    versions = set().union(*(_title_parts(label, known)[1] for label in labels))
    metadata_version = video.get('version')
    if isinstance(metadata_version, str) and (suffix := _version_suffix(metadata_version)) and suffix[0]:
        versions.add(suffix)
    names = known + tuple(name for _, name in versions if name)
    structured = video.get('structured_artists', tagged.structured)
    tagged_keys = matching_credit_keys(tagged.primary, structured=structured)
    corroborating = names + tuple(features)
    explicit_keys = matching_credit_keys(title_artists, known=corroborating)
    topic_keys = matching_credit_keys((topic,), known=corroborating + tuple(title_artists))
    primary_keys = matching_credit_keys(primary, structured=bool(structured and tagged_keys))
    ambiguous_agreement = (not structured and
        matching_credit_keys(title_artists, known=corroborating, allow_ambiguous=True) ==
        matching_credit_keys(tagged.primary, allow_ambiguous=True))
    conflict = bool(not by_matches and not ambiguous_agreement and explicit_keys and tagged_keys
                    and explicit_keys.isdisjoint(tagged_keys))
    conflict |= bool(topic_keys and primary_keys and topic_keys.isdisjoint(
        primary_keys | matching_credit_keys(features, known=corroborating)))
    display_key, track_key = _song_key(title, names), _song_key(tagged.title, names)
    return {'artists': primary, 'featured_artists': features, 'title': title,
            'title_artists': title_artists, 'structured_artists': bool(structured and tagged_keys),
            'track_title': tagged.title,
            'credit_source': credit_source, 'source_conflict': conflict,
            'track_conflict': bool(display_key and track_key and display_key != track_key),
            'version': ' / '.join(' '.join(part for part in (name, kind) if part)
                                  for kind, name in sorted(versions)),
            'version_credits': [list(version) for version in sorted(versions)], 'remixers': list(remixers),
            'extended': any(_EXTENDED.search(label) for label in labels),
            'explicit_extended': any(_EXPLICIT_EXTENDED.search(label) for label in labels),
            'original_mix': (_has_original_mix(title) or _has_original_mix(tagged.title)
                             or bool(isinstance(metadata_version, str)
                                     and _ORIGINAL_MIX.fullmatch(metadata_version.strip()))),
            'short_edit': any(RADIO_LABEL.search(label) for label in labels)}


def _needs_credits(video, identity):
    return (video.get('available') and identity.get('credit_source') != 'Library'
            and (identity.get('credit_source') != 'Music metadata'
                 or identity.get('source_conflict') or identity.get('track_conflict')))


def _can_resolve_candidate(candidate):
    if not candidate['title_match']:
        return False
    reason = candidate['reason']
    return (candidate['eligible'] or reason in {'Requested version credit is missing', 'Named mix credit is missing'}
            or (reason == _DURATION_IDENTITY_REQUIRED and (
                not candidate['artist_credit'] or candidate['identity']['source_conflict']
                or candidate['identity']['track_conflict']))
            or (reason == 'Conflicting primary artist credit' and
                (not candidate['artist_credit'] or candidate['identity']['source_conflict'])))


def _needs_candidate_credits(candidate):
    if not _can_resolve_candidate(candidate) or candidate['rating'] == 'Strong':
        return False
    if not candidate['eligible']:
        return True
    identity = candidate['identity']
    return not candidate.get('verified') and (
        not identity['artists'] or identity['source_conflict'] or identity['track_conflict'])


def _identity(row, resolver):
    if resolver:
        resolved = resolver(row['video_id'])
        if resolved and credit_info(resolved).primary:
            identity = video_identity({**row, **{key: resolved[key] for key in _CREDIT_FIELDS
                                                 if key in resolved},
                                       'track': resolved.get('title') or row.get('track')})
            if not identity['source_conflict'] or video_identity(row)['credit_source'] != 'Music metadata':
                return {**identity, 'credit_source': 'Library'}
    return video_identity(row)


def _unsafe_added(identity, title):
    source = normalize(credit_info(identity).title)
    if any(f' {normalize(label)} ' not in f' {source} ' for label in _UNSAFE.findall(title)):
        return True
    source_labels = {normalize(fragment) for fragment in _BRACKETS.findall(credit_info(identity).title)}
    return any(_UNSAFE.search(fragment) and normalize(fragment) not in source_labels
               for fragment in _BRACKETS.findall(title))


def _version_evidence(identity, known=()):
    explicit = identity.get('remixers', ())
    versions = {tuple(version) for version in identity.get('version_credits', ())}
    versions.update(_title_parts(identity['title'], (*explicit, *known))[1])
    result = {}
    for kind, name in versions:
        kind = 'remix' if kind == 'remixed' else normalize(kind)
        result.setdefault(kind, set()).update(matching_credit_keys((name,), known=explicit))
    if explicit:
        remix_kinds = result.keys() & {'remix', 'rework', 'bootleg', 'vip', 'dub', 'mix'}
        if len(remix_kinds) <= 1:
            kind = next(iter(remix_kinds), 'remix')
            result.setdefault(kind, set()).update(map(artist_key, explicit))
    return result


def _artist_evidence(expected, proposed):
    original, candidate = credit_info(expected), credit_info(proposed)
    original_structured = expected.get('structured_artists', original.structured)
    candidate_structured = proposed.get('structured_artists', candidate.structured)
    original_known = original.primary if original_structured else ()
    candidate_known = candidate.primary if candidate_structured else ()
    featured = original.featured + candidate.featured
    known = original_known + candidate_known + featured
    original_keys = matching_credit_keys(original.primary, structured=original_structured, known=known)
    candidate_keys = matching_credit_keys(candidate.primary, structured=candidate_structured, known=known)
    written_keys = matching_credit_keys(proposed.get('title_artists', ()), known=known)
    guest_keys = matching_credit_keys(original.featured, known=known) - original_keys
    overlap = original_keys & ((candidate_keys | written_keys) - guest_keys)
    if not overlap and original_keys and candidate_keys:
        # A raw "A and B" display can agree with "B & A" without allowing
        # a single fragment of an ambiguous name to prove a match.
        ambiguous_original = matching_credit_keys(original.primary, structured=original_structured,
                                                  known=known, allow_ambiguous=True)
        ambiguous_candidate = matching_credit_keys(candidate.primary, structured=candidate_structured,
                                                   known=known, allow_ambiguous=True)
        if ambiguous_original == ambiguous_candidate:
            original_keys, overlap = ambiguous_original, ambiguous_original
    return original_keys, candidate_keys, overlap, guest_keys


def _candidate(identity, source, video, *, check_duration=True, original_version=False,
               min_duration_increase=DEFAULT_MIN_DURATION_INCREASE, cross_platform=False, allow_music_video=False):
    original = credit_info(identity)
    expected_versions = _version_evidence(identity)
    known_remixers = {*identity.get('remixers', ()),
                     *(name for _, name in identity.get('version_credits', ()) if name),
                     *(name for names in expected_versions.values() for name in names)}
    proposed = video_identity(video, original.primary, known_remixers)
    candidate = credit_info(proposed)
    proposed_versions = _version_evidence(proposed, known_remixers)
    title_key = _song_key(original.title, known_remixers)
    compare_title = candidate.title
    proposed_key = _song_key(compare_title, (*known_remixers, *proposed['remixers']))
    title_match = bool(title_key and title_key == proposed_key)
    expected, credited, overlap, guests = _artist_evidence(identity, proposed)
    remix_keys = expected_versions.get('remix', set())
    if expected - remix_keys:
        expected, overlap, credited = expected - remix_keys, overlap - remix_keys, credited - remix_keys

    result = {**video, 'identity': proposed, 'artist_credit': ' & '.join(candidate.primary),
              'rating': 'Rejected', 'eligible': False, 'verified': False,
              'score': 0, 'title_match': title_match}
    if not allow_music_video and is_youtube_music_video(video):
        return {**result, 'reason': 'Upload is labeled as a music video'}
    explicit = proposed['explicit_extended']
    delta = 0
    if check_duration:
        if not video['available'] or not video['seconds'] or not source.get('seconds'):
            return {**result, 'reason': 'Video unavailable or duration missing'}
        delta = video['seconds'] - source['seconds']
        if delta <= 0:
            return {**result, 'reason': 'Replacement must be longer than the original'}
        if not 120 <= video['seconds'] <= 1200 or delta > MAX_DURATION_INCREASE:
            return {**result, 'reason': 'Duration is outside the plausible range'}
        if delta < min_duration_increase and not explicit:
            return {**result, 'reason': f'Duration increase is below {min_duration_increase} seconds'}

    reason = ''
    if _unsafe_added(identity, compare_title) or (cross_platform and _unsafe_added(proposed, original.title)):
        reason = 'Loop, compilation, performance, or changed-speed version'
    elif not title_match:
        reason = 'Core song title differs'
    elif not overlap and (expected and credited or guests & credited):
        reason = 'Conflicting primary artist credit'
        if credited <= guests and proposed['credit_source'] == 'Video title':
            result['artist_credit'] = ''
    elif proposed['short_edit'] and not (cross_platform or original_version and identity['short_edit']):
        reason = 'Candidate is labeled as a short edit'
    elif expected_versions and not proposed_versions:
        reason = 'Requested version credit is missing'
    elif expected_versions.keys() != proposed_versions.keys():
        reason = 'Requested version differs from the candidate version'

    weak_version = False
    for kind in expected_versions.keys() & proposed_versions.keys():
        expected_names, proposed_names = expected_versions[kind], proposed_versions[kind]
        if expected_names == proposed_names:
            continue
        if expected_names and proposed_names:
            reason = reason or 'Named remix/remixer differs from the existing track'
        elif kind == 'remix' and expected_names and expected_names <= matching_credit_keys(
                candidate.primary + candidate.featured, known=known_remixers):
            weak_version = True
        else:
            reason = reason or 'Named mix credit is missing'
    if reason:
        return {**result, 'reason': reason}

    # Only confirmed identity can justify a short duration difference or
    # a longer upload with no extended label.
    conflicting = any(item.get('source_conflict') or item.get('track_conflict')
                      for item in (identity, proposed))
    original_features = matching_credit_keys(original.featured, known=known_remixers)
    candidate_features = matching_credit_keys(candidate.featured, known=known_remixers)
    conflicting_features = bool(original_features and candidate_features - original_features - set(known_remixers))
    credit_agreement = bool(overlap and (overlap == expected or len(overlap) >= 2
                           or identity.get('structured_artists') or expected_versions))
    established = credit_agreement and not (conflicting or conflicting_features or weak_version)
    if cross_platform:
        if not overlap or conflicting or not video.get('available'):
            return {**result, 'reason': 'Available track and matching primary artist required'}
        original_seconds, seconds = source.get('seconds'), video.get('seconds')
        delta = seconds - original_seconds if seconds and original_seconds else None
        if delta is None:
            relation = 'Duration unknown'
        elif proposed['short_edit'] != identity['short_edit']:
            relation = 'Short edit' if proposed['short_edit'] else 'Different edit'
        elif _REMASTER.findall(original.title.casefold()) != _REMASTER.findall(compare_title.casefold()):
            relation = 'Different master'
        elif abs(delta) <= 3 and (identity['original_mix'] and proposed['explicit_extended'] or
                                  proposed['original_mix'] and identity['explicit_extended']):
            relation = 'Different mix label'
        elif abs(delta) <= 3:
            relation = 'Equivalent'
        else:
            relation = 'Longer version' if delta > 0 else 'Shorter version'
        strong = established and relation == 'Equivalent'
        reason = ('Song, artist, version and duration agree' if strong else
                  'Check artist or version credits' if relation == 'Equivalent' else relation)
        return {**result, 'eligible': True, 'verified': established,
                'rating': 'Strong' if strong else 'Review', 'reason': reason,
                'relation': relation, 'duration_delta': delta}
    longer = delta >= min_duration_increase
    if check_duration and not established and (not longer or not (proposed['extended'] or explicit)):
        return {**result, 'reason': _DURATION_IDENTITY_REQUIRED}
    written_keys = matching_credit_keys(proposed['title_artists'], known=candidate.primary)
    corroborated = (proposed['credit_source'] == 'Music metadata' and
                    not re.search(rf'\b{_STANDARD_MIX}\b', compare_title, re.I) and
                    bool(overlap & credited & written_keys) and
                    title_key == _song_key(proposed['track_title'], known_remixers))
    score = 40 + (20 if overlap else 0) + (5 if overlap and overlap == expected else 0)
    longer_original_mix = longer and proposed['original_mix']
    if proposed['extended'] or (check_duration and explicit) or longer_original_mix:
        score += 20
    elif corroborated:
        score += 15
    if explicit and longer:
        score += 3
    elif explicit and delta > 0:
        score += 1
    score += 5 if expected_versions and not weak_version else 0
    score -= 10 if conflicting or conflicting_features or weak_version else 0
    strong = established and score >= 80
    if strong:
        reason = ('Song, artist, version and longer duration agree' if longer else
                  'Song, artist and version agree')
    elif conflicting or conflicting_features:
        reason = 'Artist credits or track metadata disagree for this title'
    elif not overlap:
        reason = 'Song title and duration match. Primary artist is unconfirmed'
    elif weak_version:
        reason = 'Remixer appears in the credits. Verify the requested mix'
    elif not credit_agreement:
        reason = 'Song title matches. Only part of the artist credit is confirmed'
    else:
        reason = 'Song and artist match. Verify the longer version'
    return {**result, 'eligible': True, 'verified': established,
            'rating': 'Strong' if strong else 'Review', 'reason': reason, 'score': score}


def _view_count(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,20}', value):
        return int(value)
    return None


def is_youtube_music_video(candidate):
    return candidate.get('platform') != 'spotify' and (
        is_music_video(candidate.get('title'), candidate.get('version'))
        or is_music_video(candidate.get('track')))


def candidate_is_eligible(candidate):
    return (candidate.get('eligible') is True and candidate.get('rating') in ('Strong', 'Review')
            and not is_youtube_music_video(candidate))


def candidate_rank(candidate):
    if not candidate_is_eligible(candidate):
        return (2, 0, 0, 0)
    score = candidate.get('score', 0)
    views = _view_count(candidate.get('view_count'))
    preferred = candidate.get('platform') != 'spotify' and youtube_audio_preference(
        candidate.get('title'), candidate.get('channel'))
    return (0 if candidate.get('rating') == 'Strong' else 1, -preferred,
            -(views if views is not None else -1), -score)


def replacement_is_longer(row, candidate):
    original, replacement = row.get('seconds'), candidate.get('seconds')
    return (type(original) in (int, float) and type(replacement) in (int, float)
            and 0 < original < replacement)


def replacement_choice(row, *, use_recommendations=False):
    if row.get('keep_original'):
        return None
    decision = row.get('decision')
    if decision:
        approved = next((c for c in row['candidates'] if c['video_id'] == decision), None)
        if approved is not None and (is_youtube_music_video(approved) or not replacement_is_longer(row, approved)):
            return None
        return decision
    if not use_recommendations:
        return None
    candidate = min((c for c in row['candidates'] if c.get('title_match') is not False
                     and candidate_is_eligible(c)
                     and replacement_is_longer(row, c)),
                    key=candidate_rank, default={})
    return candidate.get('video_id')


def _find_original(api, cache, row, cancel):
    identity = row['identity']
    artist = artist_variants(identity)
    lead = f"{artist[0]} - {identity['title']}" if artist else identity['title']
    checked = set()
    for query in (lead, lead + ' official audio'):
        found = cache.get(api, 'search', {'part': 'snippet', 'type': 'video',
                                         'maxResults': 10, 'q': query}, cancel)
        matches = []
        for hit in found['items']:
            vid = hit.get('video_id')
            if not vid or vid in checked:
                continue
            checked.add(vid)
            flat = api.peek_video(vid) if getattr(api, 'read_only_finder', False) else None
            if flat:
                hint = _metadata(flat)
                if hint['seconds'] and abs(hint['seconds'] - row['seconds']) > 12:
                    continue
                preliminary = _candidate(identity, row, hint, check_duration=False, original_version=True)
                if not _can_resolve_candidate(preliminary):
                    continue
            video = _videos(api, [vid], cancel).get(vid)
            if video and video['available'] and abs(video['seconds'] - row['seconds']) <= 12:
                match = _candidate(identity, row, video, check_duration=False, original_version=True)
                if match['verified'] and match['identity']['extended'] == identity['extended']:
                    matches.append(match)
        if matches:
            return min(matches, key=lambda item: (abs(item['seconds'] - row['seconds']),
                                                   candidate_rank(item)))['video_id']
    return None


def _validate_duration_increase(value):
    if type(value) is not int or not 1 <= value <= MAX_DURATION_INCREASE:
        raise PlanError(f'Minimum duration increase must be a whole number from 1 to {MAX_DURATION_INCREASE}')


def scan_playlist(api, playlist_url, data_dir, *, limit=None, plan_path=None,
                  cancel=None, progress=None, identity_resolver=None, spotify_client_id='',
                  limit_from_end=False, min_duration_increase=None, destination_id=None,
                  force_full_rescan=None, prefer_extended=None):
    import spotify_source
    from youtube_api import YouTubeAPIError
    import youtube_playlist_matches as destination
    from soundcloud_support import is_soundcloud_playlist
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5000):
        raise PlanError('Limit must be a positive integer no greater than 5000')
    if is_soundcloud_playlist(playlist_url):
        import soundcloud_matches
        return soundcloud_matches.scan_playlist(api, playlist_url, Path(data_dir).resolve(), limit=limit,
                                                plan_path=plan_path, cancel=cancel, progress=progress,
                                                spotify_client_id=spotify_client_id, limit_from_end=limit_from_end)
    spotify_id = spotify_source.playlist_id(playlist_url)
    source_id = spotify_id or playlist_id(playlist_url)
    provider = {'provider': 'spotify'} if spotify_id else {}
    destination_id = playlist_id(destination_id) if destination_id and spotify_id else None
    limit_from_end = bool(limit and limit_from_end)
    if min_duration_increase is not None:
        _validate_duration_increase(min_duration_increase)
    data_dir = str(Path(data_dir).resolve())
    if plan_path and Path(plan_path).exists():
        plan = load_plan(plan_path)
        saved_increase = plan.get('min_duration_increase', DEFAULT_MIN_DURATION_INCREASE)
        if min_duration_increase is not None and min_duration_increase != saved_increase:
            raise PlanError('Minimum duration increase differs from the saved scan. Start a new scan to change it.')
        min_duration_increase = saved_increase
        if (plan['source']['id'] != source_id or plan.get('limit') != limit
                or plan.get('limit_from_end', False) != limit_from_end
                or plan['source'].get('provider') != provider.get('provider')):
            raise PlanError('Resume URL/limit does not match saved plan')
        if plan.get('journal'):
            raise PlanError('Cannot rescan after copy has started')
        if (destination_id and destination_id != plan.get('destination_id') or
                force_full_rescan is not None and force_full_rescan != plan.get('force_full_rescan', False) or
                prefer_extended is not None and prefer_extended != plan.get('prefer_extended', False)):
            raise PlanError('Destination scan settings changed. Start a new scan to apply them.')
    else:
        if min_duration_increase is None:
            min_duration_increase = DEFAULT_MIN_DURATION_INCREASE
        plan = {'schema': 1, 'path': str(Path(plan_path or Path(data_dir) / ('extended-' + uuid.uuid4().hex + '.json')).resolve()),
                'data_dir': data_dir, 'phase': 'snapshot', 'limit': limit, 'limit_from_end': limit_from_end,
                'min_duration_increase': min_duration_increase,
                'created_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                'source': {'id': source_id, **provider}, 'rows': [], 'snapshot_complete': False,
                'skip_unavailable': False, 'journal': {},
                'destination_id': destination_id, 'force_full_rescan': bool(force_full_rescan),
                'prefer_extended': bool(prefer_extended),
                'notes': [f"Scan includes only the {'last' if limit_from_end else 'first'} {limit} playlist entries."]
                if limit else []}
        save_plan(plan)
    cache = _Cache(data_dir)
    finder = getattr(api, 'read_only_finder', False)
    if finder:
        api.use_cache(cache)
        api.playlist_tail = limit if limit_from_end else None

    def detailed(video):
        response = _get(api, 'credits', {'id': video['video_id']}, cancel)
        if response.get('failure'):
            plan['notice'] = 'optional_extractor'
        items = response.get('items', [])
        if not items:
            return video
        detail = _metadata(items[0])
        if detail['view_count'] is None:
            detail['view_count'] = video.get('view_count')
        return {**video, **detail, 'title': detail['title'] or video['title']}

    try:
        plan.pop('failure', None)
        if finder:
            _event(plan, progress, message='Reading playlist metadata')
        if spotify_id and not plan.get('snapshot_complete'):
            title, tracks = spotify_source.read_playlist(
                source_id, spotify_client_id, limit, cancel, limit_from_end=limit_from_end,
                **({'complete': True} if plan.get('destination_id') else {}))
            if limit and not limit_from_end:
                tracks = tracks[:limit]
            if len(tracks) > 5000:
                raise PlanError('Playlist exceeds 5000 entries. Enter a smaller track count.')
            plan['source'] = {'id': source_id, 'title': title, **provider}
            for index, track in enumerate(tracks):
                title, artists, seconds, available = spotify_source.track_metadata(track)
                plan['rows'].append({'index': index, 'playlist_item_id': f'{source_id}:{index}',
                                     'spotify_track_id': track.get('id') if available else None,
                                     'video_id': None, 'title': title, 'track': title, 'artists': artists,
                                     'seconds': seconds, 'available': available, 'decision': None,
                                     'state': 'PENDING', 'candidates': [], 'identity': video_identity({
                                         'title': title, 'track': title, 'artists': artists})})
            plan['snapshot_complete'] = True
            save_plan(plan)
        elif not plan.get('snapshot_complete'):
            source = _playlist(api, source_id, cancel)
            selected = _items(api, source_id, cancel, limit=limit, limit_from_end=limit_from_end)
            plan['source'] = {'id': source_id, 'title': source.get('snippet', {}).get('title', 'Playlist'),
                              'channel_id': source.get('snippet', {}).get('channelId', ''),
                              'snapshot_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
            plan['rows'] = [{'index': index, 'playlist_item_id': item.get('id'),
                             'source_position': item.get('snippet', {}).get('position', index),
                             'video_id': _video_id(item), 'title': item.get('snippet', {}).get('title', ''),
                             'state': 'PENDING', 'decision': None, 'candidates': []}
                            for index, item in enumerate(selected)]
            plan['snapshot_complete'] = True
            plan['phase'] = 'metadata'
            save_plan(plan)  # Occurrences and unavailable placeholders precede discovery.
            _event(plan, progress, message='Source snapshot saved')
        pending = [row for row in plan['rows'] if 'available' not in row]
        for start in range(0, len(pending), 50):
            batch = pending[start:start + 50]
            metadata = {} if finder else _videos(api, [row['video_id'] for row in batch], cancel)
            for row in batch:
                vid = row['video_id']
                if finder:
                    metadata = _videos(api, [vid], cancel)
                video = metadata.get(vid)
                if video:
                    row.update({**video, 'title': video['title'] or row['title']})
                else:
                    row.update(available=False, seconds=0)
            save_plan(plan)
            _event(plan, progress, message='Original durations saved')
        target = plan.get('destination_id')
        if spotify_id and target and plan.get('destination_check') != 'checked':
            _event(plan, progress, message='Checking existing entries in the destination playlist')
            try:
                videos = destination.snapshot(api, target, cancel)
            except (PlanError, YouTubeAPIError, OSError, RuntimeError) as error:
                if type(error).__name__ == 'UpdaterCancelled':
                    raise
                plan['destination_check'] = 'unavailable'
                _event(plan, progress, destination_unavailable=True)
            else:
                lookup = destination.Destination(videos)
                mappings = destination.saved_mappings(data_dir, plan['path'])
                destination_updates = []
                for row in plan['rows']:
                    _check(cancel)
                    if not row['available']:
                        continue
                    mapped = mappings[row.get('spotify_track_id')]
                    matches = lookup.matches(row, mapped, want_extended=plan['prefer_extended'],
                                             minimum=min_duration_increase)
                    if hasattr(api, 'destination_detail') and not any(
                            status in {'equivalent', 'extended'} for status, _ in matches):
                        for status, video in matches:
                            if (status == 'possible' and not video.get('metadata_failure') and
                                    (not video['seconds'] or not credit_info(video_identity(video)).primary)):
                                detail = api.destination_detail(video['video_id'])
                                if detail:
                                    lookup.add(detail)
                        matches = lookup.matches(row, mapped, want_extended=plan['prefer_extended'],
                                                 minimum=min_duration_increase)
                    accepted = [(status, video) for status, video in matches if status in {'equivalent', 'extended'}]
                    update = {}
                    if accepted:
                        status, video = min(accepted, key=lambda pair: (
                            (pair[0] != 'extended') if plan['prefer_extended'] else (pair[0] != 'equivalent'),
                            abs(pair[1]['seconds'] - row['seconds'])))
                        update['destination_match'] = {**video, 'relation': status}
                        if not plan['force_full_rescan'] and row['state'] == 'PENDING':
                            update.update(state='ALREADY_PRESENT', video_id=video['video_id'])
                    possible = [video for status, video in matches if status == 'possible']
                    if possible:
                        update['possible_existing'] = possible
                    destination_updates.append((row, update))
                # Cancellation can save the plan. Publish the matches only once the comparison finishes.
                for row, update in destination_updates:
                    row.update(update)
                plan['destination_check'] = 'checked'
                plan['destination_incomplete'] = bool(getattr(api, 'destination_incomplete', False))
            save_plan(plan)
        plan['phase'] = 'search'
        total = len(plan['rows'])
        for row in plan['rows']:
            _check(cancel)
            if row['state'] != 'PENDING':
                continue
            _event(plan, progress, current=row['index'], total=total)
            if spotify_id and row['available'] and not row.get('spotify_original_checked'):
                row['video_id'] = _find_original(api, cache, row, cancel)
                row['spotify_original_checked'] = True
                save_plan(plan)
            if row['available'] and not spotify_id:
                cached_identity = next((other.get('identity') for other in plan['rows']
                                        if other['video_id'] == row['video_id'] and other.get('identity')
                                        and (other['state'] != 'PENDING' or other.get('finder_identity_ready'))), None)
                row['identity'] = row.get('identity') or cached_identity or _identity(row, identity_resolver)
                identity = row['identity']
                ambiguous = (not credit_info(identity).primary or identity.get('source_conflict')
                             or identity.get('track_conflict')
                             or any(not names for names in _version_evidence(identity).values()))
                if (finder and not cached_identity and ambiguous and _needs_credits(row, identity)
                        and not identity.get('extended')):
                    row.update(detailed(row))
                    row['identity'] = _identity(row, identity_resolver)
                if finder:
                    row['finder_identity_ready'] = True
            if not row['available']:
                row['state'] = 'UNAVAILABLE'
            elif row['identity'].get('extended') or any(_EXTENDED.search(label) for label in (
                    row['identity']['title'], row.get('track') or '')):
                row['state'] = 'ALREADY_EXTENDED' if row['video_id'] else 'UNAVAILABLE'
            else:
                identity = row['identity']
                artists = artist_variants(identity)
                title = clean_title(_release_title(identity['title']))
                lead = f'{artists[0]} - {title}' if artists else title
                queries = [f'{lead} Extended Mix 12 Inch Full Length',
                           f'{lead} Original Mix', f'{lead} Club Mix']
                positions = {candidate['video_id']: i for i, candidate in enumerate(row['candidates'])}
                seen = {candidate['video_id'] for candidate in row['candidates']
                        if not candidate.get('pending_enrichment')}
                done = row.setdefault('finder_queries_done', []) if finder else []
                credit_checks_left = 2
                if finder and row.get('finder_search_complete'):
                    queries = []
                for query in dict.fromkeys(queries):
                    _check(cancel)
                    if query in done:
                        continue
                    found = cache.get(api, 'search', {'part': 'snippet', 'type': 'video',
                                                     'maxResults': 10, 'q': query}, cancel)
                    ids = list(dict.fromkeys(v['video_id'] for v in found['items'] if v.get('video_id')
                                             and v['video_id'] not in seen and v['video_id'] != row['video_id']))
                    videos = {} if finder else _videos(api, ids, cancel, cache)
                    for vid in ids:
                        seen.add(vid)
                        candidate = None
                        if finder:
                            flat = api.peek_video(vid)
                            if flat and flat.get('status', {}).get('privacyStatus') == 'public':
                                hint = _metadata(flat)
                                if not hint['seconds']:
                                    preflight = _candidate(identity, row, hint, check_duration=False)
                                    if not _can_resolve_candidate(preflight):
                                        videos[vid] = hint
                                        candidate = preflight
                            if vid not in videos:
                                videos.update(_videos(api, [vid], cancel))
                        video = videos.get(vid)
                        if not video:
                            continue
                        candidate = candidate or _candidate(identity, row, video,
                                                            min_duration_increase=min_duration_increase)
                        if vid not in positions:
                            positions[vid] = len(row['candidates'])
                            row['candidates'].append(candidate)
                        else:
                            row['candidates'][positions[vid]] = candidate
                        if finder and credit_checks_left and _needs_candidate_credits(candidate):
                            credit_checks_left -= 1
                            candidate['pending_enrichment'] = True
                            row['candidates'][positions[vid]] = _candidate(
                                identity, row, detailed(video), min_duration_increase=min_duration_increase)
                    row['candidates'].sort(key=candidate_rank)
                    positions = {candidate['video_id']: i for i, candidate in enumerate(row['candidates'])}
                    if finder:
                        done.append(query)
                        if any(candidate['rating'] == 'Strong' and candidate_is_eligible(candidate)
                               for candidate in row['candidates']):
                            row['finder_search_complete'] = True
                    save_plan(plan)
                    _event(plan, progress, index=row['index'], total=total, status='Reviewing search results')
                    if finder and row.get('finder_search_complete'):
                        break
                row['state'] = ('MATCHES' if any(candidate_is_eligible(c) for c in row['candidates'])
                                else 'NO_MATCH' if row['video_id'] else 'UNAVAILABLE')
            if spotify_id and row['state'] == 'UNAVAILABLE':
                row['metadata_failure'] = 'spotify_unmatched' if row['available'] else 'spotify_unsupported'
            save_plan(plan)
            _event(plan, progress, index=row['index'], total=total, title=row['title'], status=row['state'])
        _check(cancel)
        plan['phase'] = 'review'
        save_plan(plan)
        _event(plan, progress, message='Review candidates; recommendations are not approvals')
        return plan
    except Exception as error:
        if isinstance(error, _Cancelled) or type(error).__name__ == 'UpdaterCancelled':
            plan['phase'] = 'cancelled'
            save_plan(plan)
            _event(plan, progress, message='Scan cancelled; plan saved')
            return plan
        plan['phase'] = 'quota' if type(error).__name__ == 'QuotaError' else 'error'
        if isinstance(error, FinderRequestError):
            plan['failure'] = error.category
            if error.category == 'budget':
                plan['phase'] = 'budget'
        save_plan(plan)
        _event(plan, progress, message=str(error))
        raise


def set_decision(plan, index, video_id=None, *, automatic=False):
    if plan.get('journal'):
        raise PlanError('Decisions cannot change after a copy starts')
    row = plan['rows'][index]
    if video_id is not None and not any(c['video_id'] == video_id and candidate_is_eligible(c)
                                        and replacement_is_longer(row, c) for c in row['candidates']):
        raise PlanError('Only eligible reviewed candidates longer than the original may be approved')
    row['decision'] = video_id
    row['keep_original'] = video_id is None and not automatic
    save_plan(plan)
    return plan


@contextlib.contextmanager
def _copy_lock(directory):
    path = Path(directory)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = path / 'operations.sqlite3'
    handle = sqlite3.connect(db, timeout=0)
    os.chmod(db, 0o600)
    previous_owner = getattr(_copy_owner, 'active', False)
    try:
        try:
            handle.execute('BEGIN EXCLUSIVE')
        except sqlite3.OperationalError as error:
            raise CopyInProgress('Another playlist copy is in progress') from error
        _copy_owner.active = True
        yield
    finally:
        _copy_owner.active = previous_owner
        handle.rollback()
        handle.close()


def _certain_failure(error):
    status = getattr(error, 'status', None)
    if type(error).__name__ == 'AuthorizationError' and status is None and not getattr(error, 'uncertain', False):
        return True  # Missing/refresh-failed credentials are rejected before the write request.
    return (isinstance(status, int) and 400 <= status < 500
            and status != 408 and not getattr(error, 'uncertain', False))


def _post(api, plan, resource, body, params, intent, cancel):
    _check(cancel)
    plan['journal']['intent'] = intent
    save_plan(plan)
    try:
        response = api.post(resource, body, params)
    except Exception as error:
        if _certain_failure(error) or type(error).__name__ == 'UpdaterCancelled':
            plan['journal']['intent'] = None
            save_plan(plan)
        raise
    if not response.get('id'):
        raise RecoveryRequired('Write response has no ID; reconcile before retrying')
    return response


def _owned_destination(api, plan, destination_id, channels, cancel):
    if destination_id == plan['source']['id']:
        raise RecoveryRequired('Destination must never be the original playlist')
    destination = _playlist(api, destination_id, cancel)
    snippet = destination.get('snippet', {})
    if (not re.fullmatch(r'Soulseek-DJ-Sync operation: [0-9a-f]{32}', plan['journal'].get('marker', '')) or
            snippet.get('channelId') not in channels or
            plan['journal']['marker'] not in snippet.get('description', '').splitlines() or
            destination.get('status', {}).get('privacyStatus') != 'private'):
        raise RecoveryRequired('Destination ownership, exact operation marker, or privacy changed')
    return destination


def create_copy(api, plan, *, cancel=None, progress=None, retry_uncertain=False, use_recommendations=False):
    if plan['source'].get('provider') == 'soundcloud':
        raise PlanError('SoundCloud matches are saved for local review and sync')
    directory = str(Path(plan['data_dir']).resolve())
    with _copy_lock(directory):
        # Reload under the lock so two processes cannot use stale in-memory journals.
        disk = load_plan(plan['path'])
        if disk.get('journal'):
            plan.clear()
            plan.update(disk)
            plan['data_dir'] = directory
        try:
            return _create_copy(api, plan, cancel, progress, retry_uncertain, use_recommendations)
        except Exception as error:
            if isinstance(error, _Cancelled) or type(error).__name__ == 'UpdaterCancelled':
                plan['phase'] = 'cancelled'
                save_plan(plan)
                _event(plan, progress, message='Copy cancelled; journal saved')
                return _result(plan, 'cancelled')
            save_plan(plan)
            _event(plan, progress, message=str(error))
            raise


def _result(plan, state):
    destination_id = plan.get('journal', {}).get('destination_id')
    return {'destination_id': destination_id, 'url': 'https://www.youtube.com/playlist?list=' + destination_id
            if destination_id else '', 'state': state}


def _validate_replacement(plan, row, decision, fresh, *, refresh_source):
    reference = row
    identity = row['identity']
    if refresh_source:
        original = fresh.get(row['video_id'])
        if not original or not original['available']:
            raise PlanStale('Approved source video is no longer available; scan again')
        reference = {**row, **original}
        identity = _identity(reference, lambda video_id: row['identity'])
    approved = next(c for c in row['candidates'] if c['video_id'] == decision)
    replacement = fresh[decision]
    if approved['title'] == replacement['title']:
        replacement = {**{key: approved[key] for key in _CREDIT_FIELDS if key in approved}, **replacement}
    if not _candidate(identity, reference, replacement, min_duration_increase=plan.get(
            'min_duration_increase', DEFAULT_MIN_DURATION_INCREASE))['eligible']:
        raise PlanError('Approved candidate metadata no longer matches')


def edit_playlist(api, plan, mode, destination_id=None, *, cancel=None, progress=None, retry_uncertain=False):
    """Apply a saved scan to an owned playlist, with resumable item writes."""
    if plan['source'].get('provider') == 'soundcloud':
        raise PlanError('SoundCloud matches are saved for local review and sync')
    directory = str(Path(plan['data_dir']).resolve())
    with _copy_lock(directory):
        skip_unavailable = plan.get('skip_unavailable', False)
        disk = load_plan(plan['path'])
        plan.clear()
        plan.update(disk, data_dir=directory)
        if not disk.get('journal'):
            plan['skip_unavailable'] = skip_unavailable
        try:
            return _edit_playlist(api, plan, mode, destination_id, cancel, progress, retry_uncertain)
        except Exception as error:
            if not isinstance(error, _Cancelled) and type(error).__name__ != 'UpdaterCancelled':
                raise
            if plan.get('journal'):
                plan['phase'] = 'cancelled'
                save_plan(plan)
            return _result(plan, 'cancelled')


def _playlist_pairs(api, playlist, cancel):
    return [[item['id'], _video_id(item)] for item in _items(api, playlist, cancel)]


def _edit_changes(plan, mode, baseline):
    rows = plan['rows']
    selected = baseline
    if mode == 'replace':
        limit = plan.get('limit')
        if limit:
            selected = baseline[-limit:] if plan.get('limit_from_end') else baseline[:limit]
        if len(selected) != len(rows):
            raise PlanStale('Source playlist changed. Scan it again before replacing tracks.')
    offset = len(baseline) - len(selected) if plan.get('limit_from_end') else 0
    changes = []
    for index, row in enumerate(rows):
        decision = replacement_choice(row, use_recommendations=True)
        if decision and not any(c['video_id'] == decision and candidate_is_eligible(c)
                                for c in row['candidates']):
            raise PlanError('Saved approval is not an eligible candidate')
        if mode == 'replace':
            occurrence, video = selected[index]
            saved_id = row['playlist_item_id']
            synthetic = saved_id == f"{plan['source']['id']}:{row.get('source_position', index)}"
            if ((row['video_id'] and row['video_id'] != video) or (not synthetic and saved_id != occurrence)
                    or (synthetic and row.get('source_position', offset + index) != offset + index)):
                raise PlanStale('Source playlist changed. Scan it again before replacing tracks.')
            if decision and decision != video:
                changes.append({'row': index, 'video_id': decision, 'position': offset + index})
        elif decision or (row.get('available') and row['video_id']):
            changes.append({'row': index, 'video_id': decision or row['video_id']})
    return changes


def _edit_playlist(api, plan, mode, destination_id, cancel, progress, retry_uncertain):
    if not plan.get('snapshot_complete') or any(row['state'] not in FINISHED_STATES for row in plan['rows']):
        raise PlanError('Finish the scan before editing a playlist')
    source = plan['source']['id']
    spotify = plan['source'].get('provider') == 'spotify'
    if mode == 'replace' and not spotify:
        target = source
    elif mode == 'append' and destination_id:
        target = playlist_id(destination_id)
        if target == source:
            raise PlanError('Choose a different YouTube playlist to add tracks to')
    else:
        raise PlanError('Choose a YouTube playlist for this action')
    journal = plan['journal']
    if journal and (journal.get('mode') != mode or journal.get('destination_id') != target):
        raise PlanError('Resume the original playlist action or start a new scan')
    channels = {item['id'] for item in _pages(api, 'channels', {'part': 'id', 'mine': True}, cancel)}
    if _playlist(api, target, cancel).get('snippet', {}).get('channelId') not in channels:
        raise PlanError('Connect Google with the YouTube channel that owns the target playlist')
    actual = _playlist_pairs(api, target, cancel)
    baseline = journal['baseline'] if journal else actual
    planned = _edit_changes(plan, mode, baseline)
    changes = journal.get('changes', planned)
    planned_iter = iter(planned)
    if not isinstance(changes, list) or not all(any(saved == change for saved in planned_iter) for change in changes):
        raise RecoveryRequired('Saved playlist edits no longer match the scan results')
    if mode == 'append' and not journal:
        from youtube_playlist_matches import append_changes
        baseline_videos = _videos(api, [video for _, video in baseline], cancel)
        fresh = _videos(api, [change['video_id'] for change in changes], cancel)
        changes = append_changes(baseline, changes, baseline_videos, fresh)
    if not changes and mode != 'append':
        raise PlanError('There are no tracks to replace')
    if (mode == 'append' and len(baseline) + len(changes) > 5000
            or mode == 'replace' and len(baseline) >= 5000):
        raise PlanError('The target playlist needs space for the new entries before it can be edited')
    completed = journal.get('completed', [])
    if len(completed) > len(changes):
        raise RecoveryRequired('Saved playlist edit has inconsistent progress')
    pending = changes[len(completed):]
    rows = plan['rows']
    fresh = _videos(api, [change['video_id'] for change in pending] +
                    [rows[change['row']]['video_id'] for change in pending
                     if not spotify and replacement_choice(rows[change['row']], use_recommendations=True)], cancel)
    for change in pending:
        video = change['video_id']
        if not fresh.get(video, {}).get('available'):
            raise PlanError('A selected video is no longer available')
        row = rows[change['row']]
        if replacement_choice(row, use_recommendations=True) == video:
            _validate_replacement(plan, row, video, fresh, refresh_source=not spotify)
    if not journal:
        journal.update(mode=mode, destination_id=target, baseline=baseline, completed=completed, changes=changes,
                       intent=None, staged_id=None)
        plan['phase'] = 'edit'
        save_plan(plan)
    expected = list(baseline)
    for change, inserted in zip(changes, completed):
        if mode == 'replace':
            expected[change['position']] = inserted
        else:
            expected.append(inserted)
    if not pending and not _same_playlist_items(mode, actual, expected):
        raise RecoveryRequired('The target playlist changed outside this operation')
    for change in pending:
        _check(cancel)
        if mode == 'append' and change['video_id'] in {video for _, video in expected}:
            raise RecoveryRequired('A video is already in the destination. Start a new scan before adding tracks.')
        inserted = _apply_playlist_change(api, plan, expected, actual, change, cancel, retry_uncertain)
        if mode == 'replace':
            expected[change['position']] = inserted
        else:
            expected.append(inserted)
        completed.append(inserted)
        journal.update(intent=None, staged_id=None)
        save_plan(plan)
        _event(plan, progress, index=change['row'], status='REPLACED' if mode == 'replace' else 'ADDED')
        actual = expected.copy()
        retry_uncertain = False
    plan['phase'] = 'complete'
    save_plan(plan)
    return {**_result(plan, 'complete'), 'count': len(completed)}


def _same_playlist_items(mode, actual, expected):
    return actual == expected if mode == 'replace' else sorted(actual) == sorted(expected)


def _apply_playlist_change(api, plan, expected, actual, change, cancel, retry_uncertain):
    journal = plan['journal']
    mode, target, video = journal['mode'], journal['destination_id'], change['video_id']
    position = change.get('position')
    staged = journal.get('staged_id')
    intent = journal.get('intent')
    if not staged and intent:
        expected_ids = {pair[0] for pair in expected}
        new = [pair for pair in actual if pair[0] not in expected_ids]
        if len(new) == 1 and new[0][1] == video:
            staged = new[0][0]
        elif _same_playlist_items(mode, actual, expected):
            if not retry_uncertain:
                raise RecoveryRequired('Insertion outcome is uncertain. Confirm retry if the item is absent.',
                                       retry_insert=True)
        else:
            raise RecoveryRequired('The target playlist changed during the insertion')
    if not staged:
        if not _same_playlist_items(mode, actual, expected):
            raise RecoveryRequired('The target playlist changed outside this operation')
        if mode == 'append':
            copies = _pages(api, 'playlistItems', {'part': 'contentDetails', 'playlistId': target, 'videoId': video},
                            cancel)
            if any(_video_id(item) == video for item in copies):
                raise RecoveryRequired('The video was added to the destination outside this operation. Start a new scan.')
        snippet = {'playlistId': target, 'resourceId': {'kind': 'youtube#video', 'videoId': video}}
        if mode == 'replace':
            snippet['position'] = position
        response = _post(api, plan, 'playlistItems', {'snippet': snippet}, {'part': 'snippet'},
                         {'kind': 'insert', 'video_id': video}, cancel)
        staged = response['id']
        journal.update(intent=None, staged_id=staged)
        save_plan(plan)
        if mode == 'append':
            return [staged, video]
        actual = _playlist_pairs(api, target, cancel)
    inserted = [staged, video]
    after_insert = list(expected)
    if mode == 'append':
        if not _same_playlist_items(mode, actual, after_insert + [inserted]):
            raise RecoveryRequired('The target playlist changed during the insertion')
        return inserted
    original_id = expected[position][0]
    after_insert.insert(position, inserted)
    after_delete = after_insert[:position + 1] + after_insert[position + 2:]
    if intent and intent.get('kind') == 'delete' and actual == after_delete:
        return inserted
    if actual != after_insert:
        raise RecoveryRequired('The replacement is not in the expected position. The original was kept.')
    _check(cancel)
    journal.update(staged_id=staged, intent={'kind': 'delete', 'item_id': original_id})
    save_plan(plan)
    api.delete_playlist_item(original_id)
    return inserted


def _create_copy(api, plan, cancel, progress, retry_uncertain, use_recommendations):
    if (not plan.get('snapshot_complete') or
            any(r.get('state') not in FINISHED_STATES for r in plan['rows'])):
        raise PlanError('Finish scanning before creating a copy')
    journal = plan['journal']
    if journal.get('mode') in {'replace', 'append'}:
        raise PlanError('Resume the saved playlist edit using its original action')
    title = plan.get('copy_title') or plan['source']['title'][:139] + ' - Extended'
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 150:
        raise PlanError('New playlist title must contain 1 to 150 characters')
    spotify = plan['source'].get('provider') == 'spotify'
    if not journal and not spotify:
        source_id = plan['source']['id']
        current = _items(api, source_id, cancel, limit=plan.get('limit'),
                         limit_from_end=plan.get('limit_from_end', False))
        expected = [(r['playlist_item_id'], r['video_id']) for r in plan['rows']]
        finder_snapshot = all(r['playlist_item_id'] == f"{source_id}:{r.get('source_position', r['index'])}"
                              for r in plan['rows'])
        if finder_snapshot:
            matches = len(current) == len(expected) and all(
                _video_id(item) == row['video_id'] or (
                    row['video_id'] is None and not row.get('available'))
                for item, row in zip(current, plan['rows']))
        else:
            matches = [(i.get('id'), _video_id(i)) for i in current] == expected
        if not matches:
            raise PlanStale('Source playlist changed; scan again before creating a copy')
    elif journal and not re.fullmatch(r'Soulseek-DJ-Sync operation: [0-9a-f]{32}', journal.get('marker', '')):
        raise RecoveryRequired('Saved copy operation marker is invalid')
    if journal:
        use_recommendations = journal.get('use_recommendations', False)
    sequence, decisions = [], []
    for row in plan['rows']:
        decision = replacement_choice(row, use_recommendations=use_recommendations)
        decisions.append(decision)
        if decision is not None:
            if not any(c['video_id'] == decision and candidate_is_eligible(c)
                       for c in row['candidates']):
                raise PlanError('Saved approval is not an eligible candidate')
            sequence.append(decision)
        elif row.get('available') and row['video_id']:
            sequence.append(row['video_id'])
    if journal and journal['sequence'] != sequence:
        raise RecoveryRequired('Saved copy no longer matches the eligible tracks. Start a new scan and copy.')
    completed_count = len(journal.get('completed', []))
    pending_sequence = sequence[completed_count:]
    fresh = _videos(api, pending_sequence + ([] if journal else [row['video_id'] for row in plan['rows']]), cancel)
    remaining = set(pending_sequence)
    for row, decision in zip(plan['rows'], decisions):
        chosen = decision or row['video_id']
        if chosen not in remaining:
            continue
        if not fresh.get(chosen, {}).get('available'):
            raise PlanError('Selected video is no longer available; no substitution was made')
        if decision:
            _validate_replacement(plan, row, decision, fresh, refresh_source=not journal and not spotify)
    channels = {item['id'] for item in _pages(api, 'channels', {'part': 'id', 'mine': True}, cancel)}
    if not channels:
        raise PlanError('No authenticated YouTube channel is available')
    if not journal:
        journal.update(marker='Soulseek-DJ-Sync operation: ' + uuid.uuid4().hex,
                       destination_id=None, completed=[], intent=None, sequence=sequence,
                       use_recommendations=use_recommendations)
        save_plan(plan)
    plan['phase'] = 'copy'
    if not journal['destination_id']:
        if journal.get('intent'):
            matches = [item for item in _pages(api, 'playlists', {'part': 'snippet,status', 'mine': True}, cancel)
                       if journal['marker'] in item.get('snippet', {}).get('description', '').splitlines()]
            if len(matches) != 1:
                raise RecoveryRequired('Uncertain playlist creation: expected exactly one owned playlist with the operation marker')
            journal['destination_id'] = matches[0]['id']
            journal['intent'] = None
            save_plan(plan)
        else:
            response = _post(api, plan, 'playlists',
                              {'snippet': {'title': title.strip(),
                                          'description': journal['marker']},
                              'status': {'privacyStatus': 'private'}},
                             {'part': 'snippet,status'}, {'kind': 'create'}, cancel)
            journal['destination_id'] = response['id']
            journal['intent'] = None
            save_plan(plan)  # Persist the result before observing cancellation.
    destination_id = journal['destination_id']
    _check(cancel)
    _owned_destination(api, plan, destination_id, channels, cancel)
    actual = _items(api, destination_id, cancel)
    completed = journal['completed']
    if len(actual) < len(completed) or any(
            item.get('id') != saved['item_id'] or _video_id(item) != saved['video_id']
            for item, saved in zip(actual, completed)):
        raise RecoveryRequired('Destination completed prefix was externally changed')
    intent = journal.get('intent')
    if len(actual) > len(completed):
        if (not intent or intent.get('kind') != 'insert' or len(actual) != len(completed) + 1
                or _video_id(actual[-1]) != sequence[len(completed)]):
            raise RecoveryRequired('Destination contains unexpected external entries')
        completed.append({'item_id': actual[-1]['id'], 'video_id': _video_id(actual[-1])})
        journal['intent'] = None
        save_plan(plan)
    elif intent:
        if not retry_uncertain:
            raise RecoveryRequired('Insertion outcome is uncertain; confirm retry explicitly if the item is absent', retry_insert=True)
        journal['intent'] = None
        save_plan(plan)
    while len(completed) < len(sequence):
        index = len(completed)
        response = _post(api, plan, 'playlistItems',
                         {'snippet': {'playlistId': destination_id, 'position': index,
                                      'resourceId': {'kind': 'youtube#video', 'videoId': sequence[index]}}},
                         {'part': 'snippet'}, {'kind': 'insert', 'index': index, 'video_id': sequence[index]}, cancel)
        completed.append({'item_id': response['id'], 'video_id': sequence[index]})
        journal['intent'] = None
        save_plan(plan)
        _event(plan, progress, index=index, status='COPIED', message='Copied playlist occurrence')
        _check(cancel)
    plan['phase'] = 'complete'
    save_plan(plan)
    _event(plan, progress, message='Private playlist copy complete')
    return _result(plan, 'complete')
