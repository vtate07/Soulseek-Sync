"""Read playlist metadata with Spotify's desktop PKCE flow."""
import base64
import hashlib
import json
import re
import secrets
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen


CLIENT_ID_SETTING = 'spotify_client_id'


def playlist_id(value):
    return _resource_id(value, 'playlist')


def track_id(value):
    return _resource_id(value, 'track')


def _resource_id(value, kind):
    value = str(value or '').strip()
    parts = urlsplit(value)
    if parts.scheme == 'https' and parts.netloc.lower() == 'open.spotify.com':
        match = re.fullmatch(rf'/(?:intl-[a-z-]+/)?{kind}/([A-Za-z0-9]{{22}})/?', parts.path)
    else:
        match = re.fullmatch(rf'spotify:{kind}:([A-Za-z0-9]{{22}})', value)
    return match[1] if match else None


def track_metadata(track):
    track = track if isinstance(track, dict) else {}
    title = track.get('name') or 'Unavailable Spotify track'
    artists = [artist['name'] for artist in track.get('artists') or []
               if isinstance(artist, dict) and artist.get('name')]
    duration = track.get('duration_ms')
    seconds = duration / 1000 if type(duration) is int and duration > 0 else 0
    available = bool(track.get('type') == 'track' and artists and seconds and track.get('name'))
    return title, artists, seconds, available


def _json(url, *, data=None, headers=None):
    from youtube_extended import PlanError
    try:
        with urlopen(Request(url, data=data, headers=headers or {}), timeout=20) as response:
            return json.load(response)
    except (URLError, ValueError, TimeoutError) as exc:
        status = getattr(exc, 'code', None)
        retry = exc.headers.get('Retry-After', '') if status == 429 and exc.headers else ''
        if status is not None:
            exc.close()
        if status == 429:
            delay = f' after {retry} seconds' if retry.isdecimal() else ' later'
            raise PlanError(f'Spotify rate limit reached. Resume Scan{delay}.') from None
        if status == 403 and '/playlists/' in url:
            raise PlanError('Spotify denied playlist access. Sign in as the owner or a collaborator.') from None
        suffix = f' (HTTP {status})' if status else ''
        raise PlanError(f'Spotify request failed{suffix}. Check your connection and Spotify app settings.') from None


def authorize(client_id, cancel, *, scope=''):
    from youtube_extended import PlanError, _check

    client_id = client_id.strip()
    if not re.fullmatch(r'[a-fA-F0-9]{32}', client_id):
        raise PlanError('Enter the client ID from your Spotify developer app.')
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    result = {}

    class Callback(BaseHTTPRequestHandler):
        timeout = 3

        def do_GET(self):
            path = urlsplit(self.path)
            params = parse_qs(path.query)
            if path.path != '/callback' or not secrets.compare_digest(params.get('state', [''])[0], state):
                self.send_error(400)
                return
            result['code'] = params.get('code', [None])[0]
            message = b'Return to Soulseek DJ Sync to continue.'
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.end_headers()
            self.wfile.write(message)

        def log_message(self, *args):
            pass

    redirect = 'http://127.0.0.1:8765/callback'
    try:
        server = HTTPServer(('127.0.0.1', 8765), Callback)
    except OSError:
        raise PlanError('Spotify sign-in port 8765 is busy. Close the other sign-in and retry.') from None
    with server:
        server.timeout = 0.25
        _check(cancel)
        webbrowser.open('https://accounts.spotify.com/authorize?' + urlencode({
            'client_id': client_id, 'response_type': 'code', 'redirect_uri': redirect,
            'scope': scope,
            'state': state, 'code_challenge_method': 'S256', 'code_challenge': challenge,
        }))
        deadline = time.monotonic() + 180
        while not result and time.monotonic() < deadline:
            _check(cancel)
            server.handle_request()
    if not result.get('code'):
        raise PlanError('Spotify sign-in was declined or timed out.')
    _check(cancel)
    token = _json('https://accounts.spotify.com/api/token', data=urlencode({
        'grant_type': 'authorization_code', 'client_id': client_id, 'redirect_uri': redirect,
        'code': result['code'], 'code_verifier': verifier,
    }).encode()).get('access_token')
    if not token:
        raise PlanError('Spotify did not issue an access token.')
    return {'Authorization': f'Bearer {token}'}


def read_playlist(ident, client_id, limit, cancel, *, limit_from_end=False, complete=False):
    from youtube_extended import PlanError, _check

    headers = authorize(client_id, cancel, scope='playlist-read-private playlist-read-collaborative')
    base = f'https://api.spotify.com/v1/playlists/{ident}'
    title = _json(base + '?fields=name', headers=headers).get('name') or 'Spotify playlist'
    tail = limit if limit_from_end else None
    entries = deque(maxlen=tail) if tail else []
    maximum = None if complete else limit or 5001
    offset = 0
    total = None
    while maximum is None or tail or offset < maximum:
        _check(cancel)
        query = urlencode({'limit': 50 if maximum is None or tail else min(50, maximum - offset),
                           'offset': offset})
        page = _json(f'{base}/items?{query}', headers=headers)
        items = page.get('items')
        if not isinstance(items, list) or (not items and page.get('next')):
            raise PlanError('Spotify returned an incomplete playlist page.')
        if complete:
            page_total = page.get('total')
            if (page.get('offset', offset) != offset or
                    (total is not None and page_total != total)):
                raise PlanError('Spotify playlist changed or returned out-of-order pages. Recheck Playlist to retry.')
            total = page_total
        entries.extend(entry.get('item', entry.get('track')) if isinstance(entry, dict) else None
                       for entry in items)
        offset += len(items)
        if not page.get('next'):
            break
    if complete and type(total) is int and offset != total:
        raise PlanError(f'Spotify returned only {offset} of {total} playlist entries. Recheck Playlist to retry.')
    if not complete and len(entries) > 5000:
        raise PlanError('Playlist exceeds 5000 entries. Enter a track count and scan again.')
    return title, list(entries)[:maximum]


def read_track(ident, client_id, cancel):
    from youtube_extended import _check

    headers = authorize(client_id, cancel)
    _check(cancel)
    return _json(f'https://api.spotify.com/v1/tracks/{ident}', headers=headers)


def search_tracks(query, headers):
    from youtube_extended import PlanError

    response = _json('https://api.spotify.com/v1/search?' + urlencode({
        'q': query, 'type': 'track', 'limit': 10,
    }), headers=headers)
    items = (response.get('tracks') or {}).get('items')
    if not isinstance(items, list):
        raise PlanError('Spotify returned an incomplete track search. Resume Scan to retry.')
    tracks = []
    for track in items:
        if (not isinstance(track, dict) or track.get('type') != 'track'
                or track.get('is_playable') is False or track.get('restrictions')
                or not re.fullmatch(r'[A-Za-z0-9]{22}', str(track.get('id') or ''))):
            continue
        artists = [a['name'] for a in (track.get('artists') or []) if isinstance(a, dict) and a.get('name')]
        title = track.get('name')
        duration = track.get('duration_ms')
        if title and artists:
            tracks.append({'id': track['id'], 'title': title, 'track': title, 'artists': artists,
                           'seconds': duration / 1000 if type(duration) is int and duration > 0 else 0,
                           'available': True})
    return tracks
