"""Read-only source snapshots for the playlist download comparison."""

import csv
from dataclasses import dataclass
import math
from pathlib import Path
import re
from urllib.parse import urlsplit

import dj_sync_runtime as runtime
from library_filenames import split_filename
import soundcloud_support as soundcloud
import spotify_source as spotify
from youtube_extended import FinderRequestError, video_identity
from youtube_extended_gui import playlist_url as youtube_playlist_url
from youtube_finder import YtDlpReader


@dataclass(frozen=True)
class Snapshot:
    title: str
    tracks: list
    url: str = ''
    warnings: tuple = ()


def seconds(value):
    if isinstance(value, str) and ':' in value:
        try:
            value = sum(float(part) * 60 ** index for index, part in enumerate(reversed(value.split(':'))))
        except ValueError:
            return 0
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return value if math.isfinite(value) and value > 0 else 0


def playlist_source(value):
    value = value.strip()
    ident = spotify.playlist_id(value)
    if ident:
        return 'Spotify', 'https://open.spotify.com/playlist/' + ident
    if soundcloud.is_soundcloud_playlist(value):
        # Retain the original fetch URL separately from the stable settings key.
        parts = urlsplit(value)
        host = 'soundcloud.com' if parts.hostname in soundcloud._WEB else parts.hostname
        return 'SoundCloud', f'https://{host}/' + '/'.join(parts.path.strip('/').split('/')[:3])
    try:
        return 'YouTube', youtube_playlist_url(value)
    except ValueError:
        raise ValueError('Enter a Spotify, YouTube, or SoundCloud playlist URL, or import a CSV/M3U track list.') from None


def track_source(value, engine):
    value = value.strip()
    ident = spotify.track_id(value)
    if ident:
        return 'Spotify', 'https://open.spotify.com/track/' + ident
    if soundcloud.is_soundcloud_track(value):
        return 'SoundCloud', value
    parts = urlsplit(value)
    if (parts.scheme in ('http', 'https') and parts.netloc.lower() in
            {'youtu.be', 'www.youtu.be', 'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com'}):
        ident = engine.youtube_id(value)
        if re.fullmatch(r'[\w-]{11}', ident, flags=re.ASCII):
            return 'YouTube', 'https://www.youtube.com/watch?v=' + ident
    raise ValueError('Enter a Spotify, YouTube, or SoundCloud track URL.')


def _unavailable(entry, reason):
    return {**entry, 'title': entry.get('title') or entry.get('name') or 'Unavailable track', 'issue': reason}


def _original(track, raw):
    return {**track, 'original_title': raw.get('title') or raw.get('name') or track.get('title', ''),
            'original_artist': raw.get('artist') if isinstance(raw.get('artist'), str) else track.get('artist', '')}


def _youtube_track(engine, entry):
    track = engine.playlist_track(entry, enrich=False)
    identity = video_identity({**entry, 'channel': entry.get('channel') or entry.get('uploader')})
    # The finder also detects contradictions between the display title and music credits.
    if identity['source_conflict'] or identity['track_conflict']:
        track['uncertain'] = 'YouTube display title and music metadata disagree'
    if identity['artists']:
        track.update(artist=track['artist'] or ' & '.join(identity['artists']), artists=identity['artists'],
                     structured_artists=identity['structured_artists'])
    track['remixers'] = identity['remixers']
    if entry.get('version'):
        track['version'] = entry['version']
    return _original(track, entry)


def _spotify_track(engine, entry):
    entry = entry if isinstance(entry, dict) else {}
    title, artists, duration, usable = spotify.track_metadata(entry)
    ident = str(entry.get('id') or '')
    uri = (entry.get('external_urls') or {}).get('spotify') or ''
    track = dict(title=title, artist=', '.join(artists), artists=artists, seconds=duration, uri=uri)
    if not usable or entry.get('is_playable') is False or entry.get('restrictions'):
        return _unavailable(track, 'Spotify entry is unavailable or has no usable song metadata')
    if re.fullmatch(r'[A-Za-z0-9]{22}', ident):
        track.update(engine.playlist_track({**entry, 'provider': 'spotify'}))
        track['uri'] = uri or track['uri']
    else:
        track['provider'] = 'spotify'  # Local Spotify entries may have no catalog ID.
    return _original(track, entry)


def _soundcloud_track(entry, reader):
    # Flat set entries often lack artist metadata or carry an API URL only.
    source = soundcloud._entry_url(entry)
    if entry.get('artist') or entry.get('artists') or re.search(r'\s[-–—|]\s', entry.get('title') or ''):
        try:
            return _original(soundcloud._track_fields(entry, source), entry)
        except ValueError:
            pass
    raw = reader.soundcloud_metadata(source)
    return _original(soundcloud.track_metadata(source, extractor=lambda _: raw), raw)


def _reader_error(error, provider):
    category = error.category
    if category in {'authentication', 'http_403'}:
        return f'{provider} requires sign-in or denied access. Try a publicly accessible link or import a CSV/M3U.'
    if category == 'unavailable':
        return f'{provider} reports this source is unavailable. Check the link or import a CSV/M3U.'
    if category == 'tool':
        return 'yt-dlp could not start. Check its executable in Tool Paths.'
    return (f'Could not read {provider} metadata ({category.replace("_", " ")}). '
            'Check the connection and yt-dlp, recheck, or import a CSV/M3U.')


def _ordered_entries(data, provider):
    entries = data.get('entries')
    if not isinstance(entries, list):
        raise ValueError(f'{provider} did not return an ordered playlist.')
    for field in ('playlist_count', 'n_entries'):
        count = data.get(field)
        if type(count) is int and len(entries) != count:
            raise ValueError(f'{provider} returned {len(entries)} of {count} entries. Recheck or import a CSV/M3U.')
    if any(isinstance(entry, dict) and type(entry.get('playlist_index')) is int
           and entry['playlist_index'] != position for position, entry in enumerate(entries, 1)):
        raise ValueError(f'{provider} returned a playlist with missing or out-of-order positions. Recheck or import a CSV/M3U.')
    return entries


def _spotify_credentials(settings):
    client = settings.get(spotify.CLIENT_ID_SETTING, '')
    if not client:
        raise ValueError('Spotify requires a Client ID and browser sign-in. Use Spotify Client ID or import a CSV/M3U.')
    return client


def read_playlist(value, engine, settings, cancel, progress, *, reader=None):
    provider, canonical = playlist_source(value)
    progress(f'Reading {provider} playlist…')
    if provider != 'Spotify' and reader is None:
        reader = _reader(settings, cancel)
    try:
        if provider == 'Spotify':
            title, entries = spotify.read_playlist(spotify.playlist_id(value), _spotify_credentials(settings),
                                                   None, cancel.is_set, complete=True)
        elif provider == 'SoundCloud':
            def extract(url, **kwargs):
                data = reader.soundcloud_metadata(url, **kwargs)
                _ordered_entries(data, provider)
                return data

            title, entries = soundcloud.playlist_snapshot(value, extractor=extract)
        else:
            data = reader.playlist_snapshot(canonical)
            title, entries = data.get('title') or 'YouTube playlist', _ordered_entries(data, provider)
    except FinderRequestError as error:
        raise ValueError(_reader_error(error, provider)) from None

    if not entries:
        raise ValueError(f'{provider} returned no playlist tracks. Verify access or import a CSV/M3U.')
    tracks, resolved = [], {}
    for position, entry in enumerate(entries, 1):
        runtime.check_cancelled()
        progress(f'Reading {provider} track {position:,} of {len(entries):,}…')
        entry = entry if isinstance(entry, dict) else {}
        key = entry.get('id')
        key = key if isinstance(key, (str, int)) else None
        if (not entry or entry.get('availability') in {'private', 'needs_auth', 'subscriber_only', 'premium_only'}
                or str(entry.get('title', '')).strip('[]').casefold() in {'private video', 'deleted video'}):
            track = _unavailable(entry, f'{provider} entry is private, removed, or unavailable')
        elif key and key in resolved:
            track = resolved[key]
        else:
            try:
                if provider == 'Spotify':
                    track = _spotify_track(engine, entry)
                elif provider == 'SoundCloud':
                    track = _soundcloud_track(entry, reader)
                else:
                    track = _youtube_track(engine, entry)
                    if not track.get('artist'):
                        track = _youtube_track(engine, {**entry, **reader.track_snapshot(track['uri'])})
            except FinderRequestError as error:
                if provider == 'YouTube' and error.category not in {'authentication', 'unavailable'}:
                    track = {**track, 'uncertain': _reader_error(error, provider)}
                else:
                    track = _unavailable(entry, _reader_error(error, provider))
            except (ValueError, TypeError, KeyError):
                track = _unavailable(entry, f'{provider} entry has no usable song metadata')
            if key:
                resolved[key] = track
        tracks.append({**track, 'source_url': track.get('source_url') or track.get('uri') or
                       entry.get('webpage_url') or entry.get('url') or '', 'position': position})
    unavailable = sum(bool(track.get('issue') or not track.get('artist')) for track in tracks)
    warnings = (f'{unavailable:,} source entries are unavailable or have incomplete artist metadata.',) if unavailable else ()
    return Snapshot(title, tracks, value, warnings)


def _reader(settings, cancel):
    return YtDlpReader(executable=runtime.find_executable('yt-dlp', explicit=settings.get('tools', {}).get('yt-dlp')),
                       cancel=cancel.is_set, request_limit=math.inf)


def read_single(artist, title, url, engine, settings, cancel, *, reader=None):
    if not url:
        if not artist.strip() or not title.strip():
            raise ValueError('Enter an artist and song title, or a supported track URL.')
        return Snapshot(title, [dict(artist=artist.strip(), title=title.strip(), position=1)])
    provider, canonical = track_source(url, engine)
    if provider != 'Spotify' and reader is None:
        reader = _reader(settings, cancel)
    try:
        if provider == 'Spotify':
            entry = spotify.read_track(spotify.track_id(canonical), _spotify_credentials(settings), cancel.is_set)
            track = _spotify_track(engine, entry)
        elif provider == 'SoundCloud':
            track = _soundcloud_track(url, reader)
        else:
            track = _youtube_track(engine, reader.track_snapshot(canonical))
    except FinderRequestError as error:
        raise ValueError(_reader_error(error, provider)) from None
    return Snapshot(track['title'], [{**track, 'source_url': track.get('source_url') or url, 'position': 1}], url)


def _csv_tracks(stream):
    rows = csv.DictReader(stream)
    fields = {name.strip().casefold().replace(' ', '_'): name for name in (rows.fieldnames or ())}
    if not {'title', 'track', 'track_name', 'playlist_title'} & fields.keys():
        raise ValueError('CSV needs a Title, Track, or Track Name column. Artist, Duration, and URL are optional.')
    for row in rows:
        runtime.check_cancelled()

        def value(*names):
            return next((row[fields[name]].strip() for name in names if name in fields and row.get(fields[name])), '')

        duration = seconds(value('duration', 'seconds', 'duration_seconds', 'playlist_seconds'))
        yield dict(artist=value('artist', 'artists', 'artist_name', 'playlist_artist'),
                   title=value('title', 'track', 'track_name', 'playlist_title'),
                   seconds=duration or seconds(value('duration_ms')) / 1000,
                   source_url=value('url', 'source_url', 'track_url', 'uri'), version=value('version', 'mix', 'playlist_version'))


def _m3u_tracks(stream, folder):
    label, duration = '', 0
    for line in stream:
        runtime.check_cancelled()
        line = line.strip()
        if line.upper().startswith('#EXTINF:'):
            timing, _, label = line[8:].partition(',')
            duration = seconds(timing.split(maxsplit=1)[0]) if timing.strip() else 0
        elif line and not line.startswith('#'):
            remote = line.startswith(('http://', 'https://', 'spotify:'))
            path = '' if remote else str((folder / line).resolve())
            artist, title = split_filename(label or Path(line).stem)
            yield dict(artist=artist, title=title, seconds=duration, source_url=line if remote else '',
                       local_ref=path, original_title=label or title)
            label, duration = '', 0


def import_tracks(path):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        if path.suffix.casefold() == '.csv':
            entries = list(_csv_tracks(stream))
        elif path.suffix.casefold() in {'.m3u', '.m3u8'}:
            entries = list(_m3u_tracks(stream, path.parent))
        else:
            raise ValueError('Choose a CSV, M3U, or M3U8 track list.')
    if not entries:
        raise ValueError('The imported list contains no tracks.')
    tracks = [{**entry, 'position': index} if entry['title'] else
              {**_unavailable(entry, 'Imported entry has no title'), 'position': index}
              for index, entry in enumerate(entries, 1)]
    return Snapshot(path.stem, tracks)
