"""Public YouTube recording discovery and links to independent release sources."""

from dataclasses import dataclass, replace
from html import unescape
import json
import os
import re
from urllib import parse, request
from urllib.error import HTTPError

from artist_credits import matching_credit_keys, normalize
from artwork_tags import MAX_IMAGE, Track, image_preview, proposed_image
from song_titles import VIDEO_WORDS, _title_parts
from youtube_api import (AuthorizationError, QuotaError, UpdaterCancelled, YouTubeAPI,
                         YouTubeAPIError, load_settings)
from youtube_extended_gui import video_url

VIDEO_ID = re.compile(r'[A-Za-z0-9_-]{11}')
YOUTUBE_HOSTS = {'www.youtube.com', 'youtube.com', 'm.youtube.com', 'music.youtube.com'}
THUMBNAIL_HOSTS = {'i.ytimg.com', 'i9.ytimg.com', 'img.youtube.com'}
VERSION = re.compile(r'\b(?:extended|radio|club mix|original mix|remaster\w*|live|demo|'
                     r'sped up|slowed|instrumental|acoustic|bootleg|vip|edit|remix)\b', re.I)


@dataclass(frozen=True)
class Video:
    id: str
    title: str
    channel: str
    thumbnail: str
    description: str = ''
    duration: str = ''
    large_thumbnail: str = ''


def video_id(url):
    parts = parse.urlsplit(url.strip())
    host = parts.netloc.lower()
    ident = ''
    if parts.scheme in ('https', 'http'):
        path = parts.path.strip('/').split('/')
        if host == 'youtu.be' and len(path) == 1:
            ident = path[0]
        elif host == 'www.youtube-nocookie.com' and len(path) == 2 and path[0] == 'embed':
            ident = path[1]
        elif host in YOUTUBE_HOSTS:
            if parts.path == '/watch':
                ids = parse.parse_qs(parts.query).get('v', [])
                ident = ids[0] if len(ids) == 1 else ''
            elif len(path) == 2 and path[0] in ('shorts', 'live', 'embed'):
                ident = path[1]
    if not VIDEO_ID.fullmatch(ident):
        raise ValueError('Paste a YouTube video URL.')
    return ident


def api_key(data_dir):
    return (os.environ.get('YOUTUBE_API_KEY') or
            load_settings(data_dir)['api_key']).strip()


def youtube_query(track):
    title = re.sub(r'\s*(?:\(original mix\)|\[original mix\]|[- ]original mix)\s*$', '',
                   tidy_title(track.title), flags=re.I)
    return normalize(f'{track.artist} {title}')


def youtube_search_url(track, query=''):
    return 'https://www.youtube.com/results?' + parse.urlencode({'search_query': query or youtube_query(track)})


def display_duration(value):
    match = re.fullmatch(r'PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', value or '')
    if not match or not any(match.groups()):
        return ''
    hours, minutes, seconds = (int(x or 0) for x in match.groups())
    return f'{hours}:{minutes:02d}:{seconds:02d}' if hours else f'{minutes}:{seconds:02d}'


def _from_api(ident, snippet, *, decode=False, duration=''):
    thumbnails = snippet.get('thumbnails', {})
    thumbnail = next((thumbnails[key]['url'] for key in ('default', 'medium', 'high')
                      if key in thumbnails), '')
    title, channel = snippet.get('title', ''), snippet.get('channelTitle', '')
    if decode:
        title, channel = unescape(title), unescape(channel)
    return Video(ident, title, channel, thumbnail, snippet.get('description', ''), display_duration(duration),
                 thumbnails.get('medium', {}).get('url', ''))


def search(track, key, *, cancel=None, query=''):
    api = YouTubeAPI(api_key=key, cancel=cancel) if cancel is not None else YouTubeAPI(api_key=key)
    primary = query.strip() or youtube_query(track)
    fallback = normalize(' '.join((track.artist, version_identity(track.title)[0])))
    queries = [primary]
    if not query and fallback and fallback != primary:
        queries.append(fallback)
    videos = {}
    for terms in queries:
        response = api.get('search', {'part': 'snippet', 'type': 'video', 'maxResults': 12, 'q': terms})
        for item in response.get('items', []):
            ident = item.get('id', {}).get('videoId', '')
            if VIDEO_ID.fullmatch(ident):
                videos.setdefault(ident, _from_api(ident, item['snippet'], decode=True))
        if (sum(plausible_video(track, video) for video in videos.values()) >= 2
                and any(match_hint(track, video)[0] for video in videos.values())):
            break
    if videos:
        try:
            details = api.get('videos', {'part': 'snippet,contentDetails', 'id': ','.join(videos)})
        except (QuotaError, AuthorizationError, UpdaterCancelled):
            raise
        except YouTubeAPIError:
            details = {}
        for item in details.get('items', []):
            if item['id'] in videos:
                videos[item['id']] = _from_api(item['id'], item['snippet'],
                                               duration=item.get('contentDetails', {}).get('duration'))
    ranked = sorted(videos.values(), key=lambda video: video_rank(track, video), reverse=True)
    return (ranked if query else [video for video in ranked if plausible_video(track, video)])[:12]


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _public_read(url, limit, accept=None):
    req = request.Request(url, headers={'User-Agent': 'Soulseek DJ Sync Artwork Review'})
    with request.build_opener(_NoRedirect()).open(req, timeout=10) as response:
        if accept and response.headers.get_content_type() not in accept:
            raise ValueError('The artwork URL must point directly to a JPEG or PNG.')
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Response exceeded the size limit')
    return data


def lookup_video(ident, key=''):
    url = video_url(ident)
    if key:
        try:
            response = YouTubeAPI(api_key=key).get('videos', {'part': 'snippet,contentDetails', 'id': ident})
            if response.get('items'):
                item = response['items'][0]
                return _from_api(ident, item['snippet'], duration=item.get('contentDetails', {}).get('duration'))
        except YouTubeAPIError:
            pass
    endpoint = 'https://www.youtube.com/oembed?' + parse.urlencode({'url': url, 'format': 'json'})
    try:
        result = json.loads(_public_read(endpoint, 256 * 1024))
        return Video(ident, result['title'], result['author_name'], result.get('thumbnail_url', ''))
    except (OSError, KeyError, ValueError):
        raise ValueError('YouTube preview is unavailable. Open the link on YouTube to check the video.') from None


def thumbnail_preview(video, *, large=False):
    source = (video.large_thumbnail if large else '') or video.thumbnail
    url = parse.urlsplit(source)
    if (url.scheme != 'https' or url.netloc not in THUMBNAIL_HOSTS or
            not url.path.startswith(f'/vi/{video.id}/')):
        return b''
    try:
        return image_preview(_public_read(source, MAX_IMAGE), fit=False)
    except (OSError, ValueError):
        return b''


def video_thumbnail_urls(video):
    """Return usable image URLs for the selected YouTube video."""
    if not VIDEO_ID.fullmatch(video.id):
        raise ValueError('Invalid selected YouTube video ID.')
    urls = []
    for source in (video.large_thumbnail, video.thumbnail):
        parts = parse.urlsplit(source)
        if (parts.scheme == 'https' and parts.netloc in THUMBNAIL_HOSTS
                and parts.path.startswith(f'/vi/{video.id}/')
                and parts.path.lower().endswith(('.jpg', '.jpeg', '.png'))
                and not parts.username and not parts.password and not parts.fragment and source not in urls):
            urls.append(source)
    if not urls:
        raise ValueError('The selected YouTube video has no usable thumbnail URL.')
    return urls


def video_thumbnail_image(video):
    """Read the selected video image for explicit Artwork Review approval."""
    for url in video_thumbnail_urls(video):
        try:
            return proposed_image(_public_read(url, MAX_IMAGE, {'image/jpeg', 'image/png', 'application/octet-stream'}))
        except (OSError, ValueError):
            continue
    raise ValueError('Could not load the selected video thumbnail. Open the video and try again.')


def release_image(url):
    """Read an explicitly authorized release image from a direct HTTPS URL."""
    parts = parse.urlsplit(url)
    host = (parts.hostname or '').lower().rstrip('.')
    youtube_domains = ('youtube.com', 'youtu.be', 'ytimg.com', 'googlevideo.com',
                       'youtube-nocookie.com', 'youtube.googleapis.com', 'ggpht.com')
    if any(host == domain or host.endswith('.' + domain) for domain in youtube_domains):
        raise ValueError('Choose an image from an independent release source.')
    if (parts.scheme != 'https' or '.' not in host or parts.username or parts.password
            or parts.port not in (None, 443) or not parts.path):
        raise ValueError('Enter a direct HTTPS address for the release image.')
    try:
        data = _public_read(url, MAX_IMAGE, {'image/jpeg', 'image/png'})
    except OSError:
        raise ValueError('Could not load the release image. Use a direct link or choose a local image.') from None
    return proposed_image(data)


def _version(title):
    return set(re.findall(VERSION, title.lower()))


def video_title(track, video):
    title = VIDEO_WORDS.sub('', video.title).strip()
    parts = re.split(r'\s+[-–—]\s+', title, maxsplit=1)
    if len(parts) == 2 and normalize(parts[0]) == normalize(track.artist):
        return parts[1], True
    return title, False


def match_hint(track, video):
    title, prefixed = video_title(track, video)
    artist, label = normalize(track.artist), normalize(track.label)
    topic = re.search(r'\s+-\s+Topic$', video.channel, re.I)
    channel = normalize(video.channel[:topic.start()] if topic else video.channel)
    artist_channel = bool(artist and artist == channel)
    label_channel = bool(label and label == channel)
    exact = bool((prefixed or artist_channel or label_channel) and version_identity(track.title)[0]
                 and version_identity(track.title) == version_identity(title))
    generated = 'auto-generated by youtube' in video.description.casefold()
    official = 3 if artist_channel and (topic or generated) else 2 if artist_channel or label_channel else 0
    return exact, official


def plausible_video(track, video):
    title, _ = video_title(track, video)
    wanted = version_identity(track.title)[0]
    actual = version_identity(title)[0]
    if re.search(r'\b(?:dj set|dj mix|full set|compilation|livestream|'
                 r'reaction|playlist|mega ?mix|continuous mix)\b', video.title, re.I) and wanted != actual:
        return False
    return bool(wanted and (wanted == actual or f' {wanted} ' in f' {actual} '))


def video_rank(track, video):
    exact, official = match_hint(track, video)
    return plausible_video(track, video), exact, official


def preferred_index(track, videos):
    return max(range(len(videos)), key=lambda index: video_rank(track, videos[index]))


def release_hint(track, video, *, use_local_album=True):
    """Use the structured album line on generated Art Tracks when available."""
    if video and 'auto-generated by youtube' in video.description.casefold():
        match = re.search(r'^.+\s+·\s+.+\n\s*([^\n]+)', video.description, re.M)
        if match and not match[1].lstrip().startswith(('℗', '©', 'Released on:')):
            return match[1].strip()
    return track.album if use_local_album else ''


@dataclass(frozen=True)
class VideoRelease:
    track: Track
    album: str


def selected_release(track, video):
    """Resolve the chosen recording before treating video metadata as release evidence."""
    exact, _ = match_hint(track, video)
    description = video.description
    generated = 'auto-generated by youtube' in description.casefold()
    title, _ = video_title(track, video)
    if generated and not exact:
        byline = re.search(r'^(.+?)\s+·\s+(.+)$', description, re.M)
        if byline:
            artist = normalize(track.artist)
            credited = {normalize(byline[2]), normalize(byline[2].replace(' · ', ' & '))}
            exact = (artist in credited and version_identity(track.title) ==
                     version_identity(byline[1]) == version_identity(title))
    if not exact:
        return None

    def field(pattern):
        match = re.search(pattern, description, re.I | re.M)
        return match[1].strip() if match else ''

    album = release_hint(track, video, use_local_album=False) or field(r'^\s*(?:album|release title)\s*:\s*(.+)$')
    label = field(r'^\s*(?:label\s*:\s*|℗\s*(?:\d{4}\s+)?)(.+)$')
    isrc = field(r'^\s*ISRC\s*:\s*([A-Z]{2}[- ]?[A-Z0-9]{3}[- ]?\d{2}[- ]?\d{5})\s*$')
    barcode = field(r'^\s*(?:UPC|EAN|barcode)\s*:\s*([0-9]{8,14})\s*$')
    release = field(r'https://musicbrainz\.org/release/(' + RELEASE_ID.pattern + r')\b')
    if isrc and known_isrc(track) and re.sub(r'[- ]', '', isrc).upper() != known_isrc(track):
        return None
    return VideoRelease(replace(track, album=album or track.album, label=label or track.label,
                                isrc=isrc or track.isrc, release_id=release or track.release_id,
                                barcode=barcode or track.barcode), album)


def release_links(track, video, release=''):
    """Find release pages for review. These links confer no image reuse rights."""
    artist = track.artist or (video.channel.removesuffix(' - Topic') if video else '')
    query = ' '.join(filter(None, (artist, release.strip() or track.title)))
    links = []
    try:
        source_url = parse.urlsplit(track.source_url)
    except ValueError:
        source_url = parse.urlsplit('')
    host = source_url.hostname or ''
    if (source_url.scheme == 'https' and not source_url.username and not source_url.password and
            (host in {'soundcloud.com', 'www.soundcloud.com'} or host.endswith('.bandcamp.com'))):
        links.append(('Original download source · ' + host, track.source_url))
    if video:
        for match in re.findall(r'https://[\w.-]+\.bandcamp\.com/(?:album|track)/[\w-]+', video.description):
            if match not in {url for _, url in links}:
                links.append((f'Video description · {parse.urlsplit(match).netloc}', match))
    links.append(('Bandcamp release search',
                  'https://bandcamp.com/search?' + parse.urlencode({'q': query})))
    isrc = re.sub(r'[\s-]', '', track.isrc).upper()
    mb_query = query
    if re.fullmatch(r'[A-Z]{2}[A-Z0-9]{3}\d{7}', isrc):
        mb_query = 'isrc:' + isrc
    elif not release.strip():
        mb_query = ' '.join(filter(None, (artist, track.title)))
    links.append(('MusicBrainz / Cover Art Archive (optional)',
                  'https://musicbrainz.org/search?' + parse.urlencode({
                      'query': mb_query, 'type': 'release' if release.strip() and not mb_query.startswith('isrc:')
                      else 'recording', 'method': 'advanced' if mb_query.startswith('isrc:') else 'indexed',
                  })))
    return links


# MusicBrainz identifies the recording and edition. Cover Art Archive provides
# the front image for that edition, with reuse permission reviewed separately.
RELEASE_ID = re.compile(r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}')
CATALOG = 'MusicBrainz / Cover Art Archive'


@dataclass(frozen=True)
class Cover:
    release: str
    source: str
    confidence: str
    evidence: str
    reference: str
    artwork_id: str = ''
    extension: str = 'jpg'
    scope: str = 'release'


def track_key(track):
    return json.dumps([track.artist, track.title, track.album, track.label, track.isrc],
                      ensure_ascii=False, separators=(',', ':'))


def local_cover(track):
    for extension in ('.png', '.jpg', '.jpeg', '.PNG', '.JPG', '.JPEG'):
        path = track.path.with_suffix(extension)
        if not path.is_symlink() and path.is_file():
            return Cover(track.album or track.title, 'Track-side image', 'Medium',
                         'Image filename matches this MP3. Check the release and permissions.', str(path))
    return None


def _quoted(value):
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _mb_url(entity, query):
    return 'https://musicbrainz.org/ws/2/' + entity + '?' + parse.urlencode(
        {'query': query, 'fmt': 'json', 'limit': 15})


def known_isrc(track):
    value = re.sub(r'[\s-]', '', track.isrc).upper()
    return value if re.fullmatch(r'[A-Z]{2}[A-Z0-9]{3}\d{7}', value) else ''


def valid_barcode(value):
    return bool(re.fullmatch(r'[0-9]{8,14}', value))


def tidy_title(value):
    value = re.sub(r'\s*[\[(]?\b(?:www\.)?[\w.-]+\.(?:com|net|org)\b[\])]?$',
                   '', value.strip(), flags=re.I).strip()
    if '_' in value:
        match = re.search(r'[ _]+_(?=[^_]+(?:mix|edit|flip|remix|feat|bootleg|VIP)\b)', value, re.I)
        if match:
            value = value[:match.start()] + ' (' + value[match.end():].rstrip('_ )') + ')'
        value = value.replace('_', ' ')
    return VIDEO_WORDS.sub('', value).strip()


def version_identity(title):
    title = tidy_title(title)
    bare = re.sub(r'\s*[\[(]\s*(?:feat(?:uring)?\.?|ft\.?)\s+[^\])]+[\])]', '', title, flags=re.I)
    core, named = _title_parts(bare)
    flags = _version(title) - {'original mix'}
    if flags & {'remaster', 'remastered'}:
        flags.update(re.findall(r'\b(?:19|20)\d{2}\b', title))
    return core, frozenset((kind, normalize(name)) for kind, name in named), frozenset(flags)


def recording_urls(track):
    isrc = known_isrc(track)
    if isrc:
        yield _mb_url('recording', 'isrc:' + isrc)
    core, _, _ = version_identity(track.title)
    artist = query_artist(track.artist)
    if core and artist:
        yield _mb_url('recording', f'recording:{_quoted(core)} AND artist:{_quoted(artist)}')


def query_artist(artist):
    artist = re.split(r'\s+feat\.?\s+|\s*[;,&]\s*|\s+_\s+', artist, maxsplit=1, flags=re.I)[0]
    return re.sub(r'\s+remix$', '', artist, flags=re.I).strip()


def recording_url(track):
    return next(recording_urls(track), '')


def recording_match(track, item, *, isrc=False):
    credits = item.get('artist-credit') or []
    names = tuple(c.get('name') or (c.get('artist') or {}).get('name') or '' for c in credits)
    joint = ''.join(name + (credit.get('joinphrase') or '') for name, credit in zip(names, credits))
    local = track.artist.replace(' _ ', ' & ')
    local = re.split(r'\s+feat\.?\s+', local, maxsplit=1, flags=re.I)[0]
    artist_match = bool(normalize(local) and (
        normalize(local) == normalize(joint) or
        matching_credit_keys((local,), known=names, allow_ambiguous=True) ==
        matching_credit_keys(names, structured=True)))
    core, named, flags = version_identity(track.title)
    other_core, other_named, other_flags = version_identity(item.get('title') or '')
    version_match = (named, flags) == (other_named, other_flags)
    # An exact ISRC identifies the recording when only the file supplies a
    # generic mix annotation. Opposing or missing named remix credits still fail.
    version_match |= isrc and named == other_named and not other_flags and flags <= {'extended'}
    return artist_match and bool(core) and core == other_core and version_match and not item.get('video')


@dataclass(frozen=True)
class Edition:
    id: str
    title: str
    group: str
    confidence: str


def recording_releases(track, response, hinted_release='', *, isrc=False):
    album, hint, label = map(normalize, (track.album, hinted_release, track.label))
    releases = {}
    matching = [item for item in response.get('recordings', []) if recording_match(track, item, isrc=isrc)]
    for item in matching:
        for release in item.get('releases', []):
            ident, name = release.get('id', ''), release.get('title', '')
            status = (release.get('status') or '').casefold()
            if not RELEASE_ID.fullmatch(ident) or not name or (status and status != 'official'):
                continue
            group = release.get('release-group') or {}
            group_id = group.get('id', '')
            kinds = {str(kind).lower() for kind in group.get('secondary-types', [])}
            wrong_context = bool(kinds & {'dj-mix', 'mixtape/street', 'compilation'})
            if wrong_context and normalize(name) not in (album, hint):
                continue
            # A group image is useful for the same named release, not for a
            # compilation or a documented alternate edition.
            if (not RELEASE_ID.fullmatch(group_id) or normalize(group.get('title')) != normalize(name)
                    or wrong_context
                    or release.get('disambiguation')):
                group_id = ''
            labels = {normalize(info['label'].get('name')) for info in release.get('label-info', [])
                      if info.get('label')}
            rank = (bool(album and album == normalize(name)), bool(hint and hint == normalize(name)),
                    bool(label and label in labels), normalize(name) == version_identity(track.title)[0],
                    status == 'official')
            releases[ident] = (rank, release.get('date') or '9999', name, group_id)
    if not releases:
        return []
    ordered = sorted(releases, key=lambda ident: (*(-int(m) for m in releases[ident][0]), releases[ident][1], ident))
    top = releases[ordered[0]][0]
    unique = sum(entry[0] == top for entry in releases.values()) == 1
    exhaustive = response.get('count', 0) <= len(response.get('recordings', []))
    return [Edition(ident, name, group, 'High' if ident == ordered[0] and exhaustive and unique and
                    len(matching) == 1 and rank[0] and rank[-1] else 'Medium')
            for ident in ordered for rank, _, name, group in [releases[ident]]]


class _ArchiveRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = parse.urlsplit(newurl)
        host = parts.hostname or ''
        if ((host == 'archive.org' or host.endswith('.archive.org'))
                and not parts.username and not parts.password and parts.port in (None, 443)
                and parts.scheme in ('https', 'http')):
            secure = parse.urlunsplit(parts._replace(scheme='https'))
            return super().redirect_request(req, fp, code, msg, headers, secure)
        return None


def _catalog_read(url, limit, *, archive=False):
    opener = request.build_opener(_ArchiveRedirect() if archive else _NoRedirect())
    req = request.Request(url, headers={'User-Agent': 'SoulseekDJSync/1.1 (Artwork Review; non-commercial desktop client)',
                                        'Accept': 'application/json' if limit < MAX_IMAGE else 'image/*'})
    with opener.open(req, timeout=10) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Release source response exceeded the size limit')
    return data


def release_search_urls(track, hint):
    if track.release_id and RELEASE_ID.fullmatch(track.release_id):
        yield f'https://musicbrainz.org/ws/2/release/{track.release_id}?inc=recordings+artist-credits+release-groups&fmt=json'
    if valid_barcode(track.barcode):
        yield _mb_url('release', 'barcode:' + track.barcode)
    artist = query_artist(track.artist)
    names = [hint or track.album or version_identity(track.title)[0]]
    for name in names:
        if name and artist and normalize(name) not in {'soulseek', 'unknown', 'unknown album'}:
            yield _mb_url('release', f'release:{_quoted(name)} AND artist:{_quoted(artist)}')


def _release_recordings(release):
    for medium in release.get('media', []):
        for track in medium.get('tracks', []):
            recording = track.get('recording') or {}
            yield {**recording, 'title': track.get('title') or recording.get('title'),
                   'artist-credit': track.get('artist-credit') or recording.get('artist-credit')
                   or release.get('artist-credit', []), 'releases': [release]}


def match_editions(track, hint, read, cancelled):
    rejected = False
    direct = (bool(track.release_id and RELEASE_ID.fullmatch(track.release_id))
              or valid_barcode(track.barcode))
    queries = list(recording_urls(track))
    for url in (() if direct else queries):
        if cancelled.is_set():
            return [], ''
        payload = read('MusicBrainz', url)
        isrc = bool(known_isrc(track) and url == queries[0])
        editions = recording_releases(track, payload, hint, isrc=isrc)
        if editions and (not hint or any(normalize(e.title) == normalize(hint) for e in editions)):
            return editions, ''
        rejected |= any(version_identity(row.get('title') or '')[0] == version_identity(track.title)[0]
                        for row in payload.get('recordings', []))
    for url in release_search_urls(track, hint):
        payload = read('MusicBrainz', url)
        hits = payload.get('releases')
        if hits is None:
            references = [payload]
        else:
            target = normalize(hint or track.album or version_identity(track.title)[0])
            references = []
            for row in hits:
                if ((normalize(row.get('title')) == target or
                     track.barcode and track.barcode == row.get('barcode'))
                        and RELEASE_ID.fullmatch(row.get('id', ''))):
                    references.append(row)
            references = references[:2]
        for ref in references:
            if cancelled.is_set():
                return [], ''
            release = ref
            if not RELEASE_ID.fullmatch(ref.get('id', '')):
                continue
            if 'media' not in release or not any(m.get('tracks') for m in release['media']):
                release = read('MusicBrainz', f'https://musicbrainz.org/ws/2/release/{ref["id"]}'
                               '?inc=recordings+artist-credits+release-groups&fmt=json')
            editions = recording_releases(track, {'recordings': list(_release_recordings(release))}, hint)
            if editions:
                return [Edition(e.id, e.title, e.group, 'Medium') for e in editions], ''
            rejected = True
    if rejected:
        return [], 'Rejected: artist or mix/version confidence too low'
    return [], 'No matching release' if queries or track.release_id else 'Track identity incomplete'


def archive_covers(edition, read, *, scope='release'):
    ident = edition.id if scope == 'release' else edition.group
    payload = read('Cover Art Archive', f'https://coverartarchive.org/{scope}/{ident}')
    backing = RELEASE_ID.search(payload.get('release', '')) if scope == 'release-group' else None
    if scope == 'release-group' and not backing:
        return []
    reference = backing.group() if backing else ident
    return [Cover(edition.title, CATALOG, edition.confidence if scope == 'release' else 'Medium',
                  ('Matched official edition' if edition.confidence == 'High' else 'Verify the release edition')
                  if scope == 'release' else 'Release-group cover. Check the edition.',
                  reference, str(image['id']), extension, scope)
            for image in payload.get('images', [])
            if image.get('front') and image.get('approved') and re.fullmatch(r'\d+', str(image.get('id', '')))
            and (extension := parse.urlsplit(image.get('image', '')).path.rpartition('.')[2].lower())
            in ('jpg', 'jpeg', 'png')]


def artwork_url(cover, *, thumbnail=False):
    if (not RELEASE_ID.fullmatch(cover.reference) or not re.fullmatch(r'\d+', cover.artwork_id)
            or cover.extension not in ('jpg', 'jpeg', 'png')):
        raise ValueError('Invalid Cover Art Archive image')
    stem = f'https://coverartarchive.org/release/{cover.reference}/{cover.artwork_id}'
    return stem + ('-250.jpg' if thumbnail else '.' + cover.extension)


def catalog_artwork(cover, *, preview, read=None):
    if read is None:
        read = lambda url: _catalog_read(url, MAX_IMAGE, archive=True)
    if preview:
        try:
            return image_preview(read(artwork_url(cover, thumbnail=True)))
        except HTTPError as exc:
            if exc.code != 404:
                raise
    image, thumbnail = proposed_image(read(artwork_url(cover)))
    return thumbnail if preview else image


def related_local_covers(track, library):
    wanted = version_identity(track.title)
    artist = matching_credit_keys((track.artist,), allow_ambiguous=True)
    for other in library:
        if other.path == track.path or not other.has_cover:
            continue
        other_artist = matching_credit_keys((other.artist,), allow_ambiguous=True)
        same_edition = ((RELEASE_ID.fullmatch(track.release_id) and track.release_id == other.release_id)
                        or (valid_barcode(track.barcode) and track.barcode == other.barcode))
        same_recording = bool(artist and artist == other_artist and wanted == version_identity(other.title))
        # Reuse same-album art only with a shared credited artist and a
        # non-generic album tag that is not just the other track's title.
        album = normalize(track.album)
        same_album = (album and album == normalize(other.album) and artist & other_artist
                      and album != version_identity(other.title)[0]
                      and album not in {'soulseek', 'unknown album'})
        if same_edition or same_recording or same_album:
            source = 'Library FLAC cover' if other.path.suffix.lower() == '.flac' else 'Library MP3 cover'
            evidence = ('Matching release identifier' if same_edition else 'Matching recording in your library'
                        if same_recording else 'Matching tagged album in your library')
            yield Cover(other.album or other.title, source, 'Medium',
                        evidence, str(other.path))


def local_image(reference):
    if reference.lower().endswith('.mp3'):
        from artwork_tags import existing_image, inspect_track
        from pathlib import Path
        return proposed_image(existing_image(inspect_track(Path(reference))))
    if reference.lower().endswith('.flac'):
        from artwork_tags import flac_picture, read_flac
        return proposed_image(flac_picture(read_flac(reference)))
    from artwork_tags import local_image as image_file
    return image_file(reference)


def associated_flacs(track):
    from pathlib import Path
    from artwork_tags import inspect_flac

    paths = [track.path.with_suffix('.flac'), track.path.with_suffix('.FLAC')]
    if track.source_file:
        paths.insert(0, Path(track.source_file).expanduser())
    seen = set()
    for path in paths:
        if path.suffix.lower() != '.flac' or path.is_symlink() or not path.is_file():
            continue
        path = path.resolve()
        if path not in seen:
            seen.add(path)
            try:
                yield inspect_flac(path)
            except (OSError, ValueError):
                continue


def proposal_image(cover, *, shown=b''):
    """Load an embeddable proposal and recheck changeable sources."""
    if cover.source == CATALOG:
        return catalog_artwork(cover, preview=False)
    if cover.scope == 'publisher':
        image, preview = release_image(cover.reference)
    else:
        image, preview = local_image(cover.reference)
    if shown and preview != shown:
        raise ValueError('The selected image changed. Review it again.')
    return image
