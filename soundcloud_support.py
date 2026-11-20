"""Metadata-only SoundCloud adapter; no engine, downloads, or login side effects.

Short links are provisional matches for either mode. The metadata APIs validate
their resolved type. Unknown performer credits stay blank rather than treating a
label/uploader as an artist. All flat entries receive a fresh metadata extraction.
"""

import json
import math
import re
from urllib.parse import urlsplit, urlunsplit

from artist_credits import credit_info, candidate_identity
import dj_sync_runtime as runtime


_WEB = {'soundcloud.com', 'www.soundcloud.com', 'm.soundcloud.com'}
_SHORT = {'on.soundcloud.com', 'soundcloud.app.goo.gl'}
_API = {'api.soundcloud.com', 'api-v2.soundcloud.com'}
_RESERVED = {'tracks', 'albums', 'sets', 'reposts', 'likes', 'spotlight',
             'comments', 'popular-tracks', 'followers', 'following'}
_ROOTS = {'discover', 'search', 'you', 'stream', 'upload', 'stations',
          'charts', 'settings', 'terms-of-use', 'pages', 'jobs', 'go'}
_SLUG = r'[\w-]+'
_VERSION = re.compile(r'\b(?:extended|12\s*-?\s*inch|full\s+length|remix|rework|bootleg|vip|dub|'
                      r'(?:radio|original|club)\s+(?:mix|edit)|short\s+edit|live|instrumental|acappella|a\s+cappella)\b', re.I)


def _parts(value):
    if not isinstance(value, str) or not value or re.search(r'[\s\\\x00-\x1f\x7f]', value):
        return None
    try:
        parts = urlsplit(value)
        if (parts.scheme.lower() not in {'http', 'https'} or parts.username is not None
                or parts.password is not None or parts.port is not None
                or parts.hostname not in _WEB | _SHORT | _API):
            return None
        return parts
    except ValueError:
        return None


def _kind(value):
    parts = _parts(value)
    if parts is None:
        return ''
    if '//' in parts.path:
        return ''
    path = parts.path.strip('/')
    if parts.hostname in _SHORT:
        return 'short' if re.fullmatch(r'[A-Za-z0-9_-]+', path) else ''
    if parts.hostname in _API:
        return 'track' if re.fullmatch(r'tracks/(?:soundcloud%3[Aa]tracks%3[Aa])?[0-9]+', path) else ''
    segments = path.split('/')
    if not segments or segments[0].lower() in _ROOTS:
        return ''
    if not re.fullmatch(_SLUG, segments[0]):
        return ''
    if (len(segments) in (3, 4) and segments[1] == 'sets'
            and re.fullmatch(r'[:\w-]+', segments[2])
            and (len(segments) == 3 or re.fullmatch(r's-[A-Za-z0-9_-]+', segments[3]))):
        return 'playlist'
    if (len(segments) in (2, 3) and segments[1].lower() not in _RESERVED
            and re.fullmatch(_SLUG, segments[1])
            and (len(segments) == 2 or re.fullmatch(r's-[A-Za-z0-9_-]+', segments[2]))):
        return 'track'
    return ''


def is_soundcloud_url(value):
    """Whether this is a supported SoundCloud track, set, or short URL."""
    return bool(_kind(value))


def is_soundcloud_playlist(value):
    """Accept set URLs and provisional short links, never artist collections."""
    return _kind(value) in {'playlist', 'short'}


def is_soundcloud_track(value):
    """Accept individual tracks (including numeric API URLs) or short links."""
    return _kind(value) in {'track', 'short'}


def validate_type(metadata, expected):
    """Reject wrong-provider/type results, including playlists in Single mode."""
    if expected not in {'track', 'playlist'}:
        raise ValueError('Expected SoundCloud track or playlist')
    if not isinstance(metadata, dict):
        raise ValueError('Invalid SoundCloud metadata')
    extractor = metadata.get('extractor') or metadata.get('extractor_key') or ''
    extractor = extractor.lower() if isinstance(extractor, str) else ''
    if expected == 'playlist':
        valid = (extractor in {'soundcloud:set', 'soundcloudset', 'soundcloud:playlist',
                               'soundcloudplaylist'}
                 and metadata.get('_type') == 'playlist'
                 and isinstance(metadata.get('entries'), list))
    else:
        valid = (extractor == 'soundcloud' and 'entries' not in metadata
                 and metadata.get('_type', 'video') == 'video')
    if not valid:
        raise ValueError('Resolved URL is not a SoundCloud ' + expected)
    return metadata


def _fetch(url, *, playlist=False, limit=None, runner=None):
    args = ['yt-dlp', '--ignore-config', '--skip-download', '--dump-single-json', '--no-warnings']
    if playlist:
        args += ['--flat-playlist', '--ignore-errors']
        if limit is not None:
            args += ['--playlist-end', str(limit)]
    else:
        args += ['--no-playlist']
    result = (runtime.run_command if runner is None else runner)(
        [*args, '--', url], capture_output=True, text=True, timeout=90, check=True)
    try:
        metadata = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise ValueError('Invalid SoundCloud metadata JSON') from exc
    return validate_type(metadata, 'playlist' if playlist else 'track')


def playlist_entries(url, limit=None, runner=None, *, limit_from_end=False):
    """Return flat dictionaries, skipping unavailable/null entries, in order.

    The fetch URL is used verbatim, including private tokens. No credentials are
    added. Non-positive/non-integer limits are rejected rather than unbounded.
    """
    _, entries = playlist_snapshot(url, limit, runner, limit_from_end=limit_from_end)
    return [dict(entry) for entry in entries if isinstance(entry, dict)]


def playlist_snapshot(url, limit=None, runner=None, *, limit_from_end=False, extractor=None):
    """Return a playlist title and ordered entries, including unavailable slots."""
    if not is_soundcloud_playlist(url):
        raise ValueError('Not a supported SoundCloud playlist URL')
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError('SoundCloud playlist limit must be a positive integer')
    tail = limit if limit_from_end else None
    end = None if tail else limit
    metadata = (_fetch(url, playlist=True, limit=end, runner=runner) if extractor is None else
                validate_type(extractor(url, playlist=True, end=end), 'playlist'))
    entries = metadata['entries']
    count = metadata.get('playlist_count')
    if type(count) is int and len(entries) < (min(count, end) if end else count):
        raise ValueError('SoundCloud returned only part of the playlist. Resume Scan to retry.')
    if limit is not None:
        entries = entries[-limit:] if tail else entries[:limit]
    return _text(metadata.get('title')) or 'SoundCloud playlist', entries


def _text(value):
    return value.strip() if isinstance(value, str) else ''


def _entry_url(entry):
    if isinstance(entry, str):
        return entry
    if not isinstance(entry, dict):
        raise ValueError('Expected SoundCloud URL or flat entry')
    if 'entries' in entry or entry.get('_type') == 'playlist':
        raise ValueError('Expected one SoundCloud track, not a playlist')
    # A transparent set entry's URL can contain a secret token absent from its
    # public webpage URL. Never replace it with a less usable canonical URL.
    for key in ('source_url', 'url', 'webpage_url', 'permalink_url'):
        value = entry.get(key)
        if is_soundcloud_track(value):
            return value
    extractor = entry.get('ie_key') or entry.get('extractor_key') or entry.get('extractor')
    identifier = str(entry.get('id', ''))
    if extractor in {'Soundcloud', 'soundcloud'} and re.fullmatch(r'[0-9]+', identifier):
        return 'https://api-v2.soundcloud.com/tracks/' + identifier
    raise ValueError('Flat entry has no usable SoundCloud track URL')


def public_url(value):
    """Validate a public SoundCloud reference and omit its tracking parameters."""
    kind = _kind(value)
    parts = _parts(value)
    if not kind or (kind == 'playlist' and len(parts.path.strip('/').split('/')) != 3) or (
            kind == 'track' and parts.hostname in _WEB and len(parts.path.strip('/').split('/')) != 2):
        raise ValueError('Enter a public SoundCloud playlist or track URL')
    return urlunsplit(('https', parts.hostname, parts.path.rstrip('/'), '', ''))


def track_metadata(entry_or_url, runner=None, *, extractor=None):
    """Resolve one track into stable provider identity and conservative credits.

    Numeric extractor IDs are required (no title/hash identity fallback). The
    public canonical URI excludes query/share tokens; source_url retains them.
    Uploader alone is not safe performer evidence, so title-only items can be
    downloaded directly but must not trigger an artist-specific Soulseek query.
    """
    source = _entry_url(entry_or_url)
    if not is_soundcloud_track(source):
        raise ValueError('Not a supported SoundCloud track URL')
    metadata = (_fetch(source, runner=runner) if extractor is None else
                validate_type(extractor(source), 'track'))
    return _track_fields(metadata, source)


def _track_fields(metadata, source):
    identifier = str(metadata.get('id', ''))
    if not re.fullmatch(r'[0-9]+', identifier):
        raise ValueError('SoundCloud metadata requires a numeric track ID')
    canonical = metadata.get('webpage_url') or metadata.get('permalink_url')
    parts = _parts(canonical)
    if not is_soundcloud_track(canonical) or parts.hostname not in _WEB:
        raise ValueError('SoundCloud metadata requires a canonical track webpage URL')
    canonical = urlunsplit(('https', 'soundcloud.com',
                            '/' + '/'.join(parts.path.strip('/').split('/')[:2]), '', ''))
    track, display = _text(metadata.get('track')), _text(metadata.get('title'))
    use_display = not track or track == display or bool(_VERSION.search(display) and not _VERSION.search(track))
    title = display if use_display else track
    if not title:
        raise ValueError('SoundCloud track has no title')
    raw = {'artist': metadata.get('artist'), 'artists': metadata.get('artists'),
           'featured_artists': metadata.get('featured_artists'), 'title': title}
    title = re.sub(r'^(?:[\[(](?:premiere|free download|out now)[\])]\s*|'
                   r'(?:premiere|free download|out now)\s*:\s*)+', '', title, flags=re.I)
    raw['title'] = title
    parts = re.split(r'\s+[-−|:]\s+|\s*[–—]\s*', title, maxsplit=1)
    if use_display and len(parts) == 2 and all(part.strip() for part in parts):
        prefix, remainder = parts
        credits = credit_info({**raw, 'title': remainder})
        if not credits.primary:
            raw['artist'] = prefix.strip()
            raw['title'] = remainder.strip()
        elif candidate_identity(credits, prefix.replace('/', ' ').replace('\\', ' ') + ' - Metadata.mp3', '').artist_ok:
            raw['title'] = remainder.strip()
            features = credit_info({'artist': prefix, 'artists': raw['artists']}).featured
            supplied = raw['featured_artists'] if isinstance(raw['featured_artists'], list) else []
            raw['featured_artists'] = supplied + list(features)
    credits = credit_info(raw)
    try:
        seconds = float(metadata.get('duration') or 0)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError('Invalid SoundCloud duration') from exc
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError('Invalid SoundCloud duration')
    result = {'uri': canonical, 'source_url': source, 'id': 'soundcloud:' + identifier,
            'provider': 'soundcloud', 'artist': credits.full,
            'artists': list(credits.primary), 'featured_artists': list(credits.featured),
            'title': credits.title, 'seconds': seconds}
    if credits.primary and (not credits.structured or len(credits.primary) == 1):
        result['structured_artists'] = False
    for key in ('remixer', 'remixers', 'remix_artist', 'remix_artists', 'version'):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            result[key] = value.strip()
        elif key != 'version' and isinstance(value, list):
            result[key] = [name for name in value if isinstance(name, str) and name.strip()]
    return result
