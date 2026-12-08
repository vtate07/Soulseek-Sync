"""Credential-free yt-dlp metadata adapter for the existing discovery workflow.

Only GET-shaped discovery operations exist; no media or playlist write methods.
"""
import json
import re
import subprocess
import time

from youtube_extended import FinderRequestError, PlanError, _CREDIT_FIELDS, _check, _metadata, _view_count, playlist_id
import dj_sync_runtime as runtime


def _failure(stderr):
    # stderr is used solely to classify failures. It may contain sensitive URLs.
    detail = (stderr or '').lower()
    if re.search(r'(?:http(?:\s*error)?|response(?: code)?|status(?: code)?)\s*[:=]?\s*429\b', detail):
        return 'http_429'
    if re.search(r'(?:http(?:\s*error)?|response(?: code)?|status(?: code)?)\s*[:=]?\s*403\b', detail):
        return 'http_403'
    if re.search(r'sign in|log in|login required|authentication required|use --cookies|members.only', detail):
        return 'authentication'
    if re.search(r'private video|video (?:is )?(?:unavailable|private)|playlist does not exist|has been removed|'
                 r'not available in your country|not available from your location|geo.restrict|'
                 r'this video is not available|(?:track|sound) (?:is )?(?:unavailable|private)|account.*terminated|'
                 r'http(?: error)?\s*:?\s*(?:404|410)\b', detail):
        return 'unavailable'
    if re.search(r'http(?: error)?\s*:?\s*5\d\d\b', detail):
        return 'server'
    if re.search(r'timed? out|timeout', detail):
        return 'timeout'
    if re.search(r'connection (?:reset|refused|aborted)|network is unreachable|'
                 r'temporary failure in name resolution|name or service not known|'
                 r'nodename nor servname provided|remote end closed', detail):
        return 'network'
    return 'extractor'


class YtDlpReader:
    read_only_finder = True

    def __init__(self, *, executable='yt-dlp', limit=None, cancel=None, request_limit=180):
        self.executable, self.cancel = executable, cancel
        self.limit = limit or 5001
        self.playlist_tail = None
        self.remaining = request_limit
        self.credit_requests_left = 40
        self.full_reads = set()
        self.playlists, self.videos = {}, {}
        self.cache = None
        self.last_request = 0
        self.optional_failures = set()
        self.destination_details_left = 30
        self.destination_incomplete = False

    def _wait_until(self, deadline):
        while (delay := deadline - time.monotonic()) > 0:
            _check(self.cancel)
            time.sleep(min(0.05, delay))

    def _extract(self, target, *, flat=False, end=None, reserve=0):
        for attempt in range(2):
            _check(self.cancel)
            if self.remaining <= reserve:
                raise FinderRequestError('budget')
            try:
                return self._launch(target, flat=flat, end=end)
            except FinderRequestError as error:
                if (attempt or error.category not in {'timeout', 'network', 'server'}
                        or self.remaining <= reserve):
                    raise
                self._wait_until(time.monotonic() + 2)

    def soundcloud_metadata(self, url, *, playlist=False, end=None):
        return self._extract(url, flat=playlist, end=end)

    def playlist_snapshot(self, url):
        """Read the full ordered playlist before narrowing any Finder results."""
        return self._extract(url, flat=True)

    def destination_videos(self, ident):
        data = self.playlist_snapshot('https://www.youtube.com/playlist?list=' + playlist_id(ident))
        entries = data.get('entries')
        count = data.get('playlist_count')
        if not isinstance(entries, list) or not entries and type(count) is int and count > 0:
            raise FinderRequestError('extractor')
        self.destination_incomplete = type(count) is int and len(entries) < count
        videos = {}
        for entry in entries:
            _check(self.cancel)
            if isinstance(entry, dict) and (vid := self._remember(entry)):
                videos[vid] = _metadata(self.peek_video(vid))
                self.destination_incomplete |= not videos[vid]['available']
            else:
                self.destination_incomplete = True
        if self.cache:
            self.cache.flush()
        return videos.values()

    def destination_detail(self, ident):
        if self.destination_details_left and self.remaining > 40 and ident not in self.full_reads:
            self.destination_details_left -= 1
            try:
                return _metadata(self._watch(ident, reserve=40))
            except FinderRequestError:
                pass
        return None

    def track_snapshot(self, url):
        return self._extract(url)

    def _launch(self, target, *, flat, end):
        # The local budget counts real yt-dlp launches, including one bounded retry.
        self._wait_until(self.last_request + 0.5)
        _check(self.cancel)
        args = [self.executable, '--ignore-config', '--no-cache-dir', '--no-warnings',
                '--skip-download', '--dump-single-json', '--socket-timeout', '15',
                '--retries', '0', '--extractor-retries', '0', '--sleep-requests', '0.5']
        args += ['--flat-playlist'] if flat else ['--no-playlist']
        if end is not None:
            args += ['--playlist-end', str(end)]
        args += ['--', target]
        self.last_request = time.monotonic()
        try:
            launched = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, start_new_session=True)
        except OSError:
            raise FinderRequestError('tool') from None
        self.remaining -= 1
        with launched as process:
            deadline = time.monotonic() + 120
            try:
                while True:
                    _check(self.cancel)
                    if time.monotonic() >= deadline:
                        raise FinderRequestError('timeout')
                    try:
                        output, stderr = process.communicate(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                if process.returncode:
                    raise FinderRequestError(_failure(stderr))
                try:
                    result = json.loads(output)
                except (TypeError, ValueError):
                    raise FinderRequestError('extractor') from None
                if not isinstance(result, dict):
                    raise FinderRequestError('extractor')
                return result
            except BaseException:
                runtime.stop_process_tree(process)
                raise

    def use_cache(self, cache):
        self.cache = cache
        # Reuse per-video metadata already retrieved by older finder versions.
        legacy = {}
        for key, entry in list(cache.entries.items()):
            if not key.startswith(('["videos",', '["credits",')):
                continue
            for value in entry.get('value', {}).get('items', []):
                vid = value.get('video_id')
                if not isinstance(vid, str) or cache.read('finderVideo', {'id': vid}) is not None:
                    continue
                full = key.startswith('["credits",')
                priority = (full, entry['time'])
                if vid not in legacy or legacy[vid][0] < priority:
                    legacy[vid] = (priority, value)
        for vid, ((full, timestamp), value) in legacy.items():
            video = {'id': vid, 'snippet': {'title': value['title'],
                     'channelTitle': value.get('channel', ''), 'channelId': value.get('channel_id', ''),
                     **{field: value[field] for field in _CREDIT_FIELDS if field in value}},
                     'contentDetails': {'duration': f"PT{value['seconds']}S"},
                     'status': {'privacyStatus': 'public' if value['available'] else 'private'},
                     'statistics': {'viewCount': value.get('view_count')}}
            cache._remember('finderVideo', {'id': vid}, {'video': video, 'full': full}, timestamp=timestamp)

    def peek_video(self, vid):
        if vid not in self.videos and self.cache:
            entry = self.cache.read('finderVideo', {'id': vid})
            if entry:
                self.videos[vid] = entry['video']
                if entry['full']:
                    self.full_reads.add(vid)
        return self.videos.get(vid)

    def _store(self, vid, value, full):
        self.videos[vid] = value
        if full:
            self.full_reads.add(vid)
        if self.cache:
            self.cache._remember('finderVideo', {'id': vid}, {'video': value, 'full': full})

    def _remember(self, entry, *, full=False):
        vid = entry.get('id')
        if not isinstance(vid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{11}', vid):
            return None
        seconds = entry.get('duration')
        seconds = seconds if isinstance(seconds, (int, float)) and seconds > 0 else 0
        unavailable = entry.get('availability') in {'private', 'needs_auth', 'subscriber_only', 'premium_only'} or entry.get('title') in {'[Private video]', '[Deleted video]', 'Private video', 'Deleted video'}
        value = {'id': vid, 'snippet': {'title': entry.get('title') or '',
                 'channelTitle': entry.get('channel') or entry.get('uploader') or '',
                 'channelId': entry.get('channel_id') or ''},
                 'contentDetails': {'duration': f'PT{seconds}S'},
                 'status': {'privacyStatus': 'private' if unavailable else 'public'}}
        if unavailable:
            value['metadata_failure'] = ('authentication' if entry.get('availability') in {
                'needs_auth', 'subscriber_only', 'premium_only'} else 'unavailable')
        for key in _CREDIT_FIELDS:
            field = entry.get(key)
            if isinstance(field, str) and field.strip():
                value['snippet'][key] = field.strip()
            elif key not in ('artist', 'track', 'version') and isinstance(field, list):
                names = [name.strip() for name in field if isinstance(name, str) and name.strip()]
                if names:
                    value['snippet'][key] = names
        previous = self.peek_video(vid)
        views = _view_count(entry.get('view_count'))
        if previous:
            if not seconds and not unavailable and 'contentDetails' in previous:
                value['contentDetails'] = previous['contentDetails']
            for key in _CREDIT_FIELDS:
                if key in previous['snippet']:
                    value['snippet'].setdefault(key, previous['snippet'][key])
            if views is None:
                views = previous.get('statistics', {}).get('viewCount')
        value['statistics'] = {'viewCount': views}
        if vid in self.full_reads and not full and not unavailable:
            # Keep the richer record and use a fresh view count if present.
            if views != previous.get('statistics', {}).get('viewCount'):
                self._store(vid, {**previous, 'statistics': value['statistics']}, True)
        else:
            self._store(vid, value, full or unavailable)
        return vid

    def _watch(self, vid, *, reserve=0):
        try:
            result = self._extract('https://www.youtube.com/watch?v=' + vid, **({'reserve': reserve} if reserve else {}))
            title = result.get('title')
            if result.get('id') != vid or not isinstance(title, str) or not title.strip():
                raise FinderRequestError('extractor')
            self._remember(result, full=True)
        except FinderRequestError as error:
            if error.category not in {'authentication', 'unavailable'}:
                raise
            previous = self.peek_video(vid) or {'id': vid, 'snippet': {}}
            self._store(vid, {**previous, 'status': {'privacyStatus': 'private'},
                              'metadata_failure': error.category}, True)
        if self.cache:
            self.cache.flush()
        return self.videos[vid]

    def _playlist(self, ident):
        ident = playlist_id(ident)
        key = (ident, self.playlist_tail)
        if key not in self.playlists:
            data = self._extract('https://www.youtube.com/playlist?list=' + ident,
                                 flat=True, end=None if self.playlist_tail else self.limit)
            entries = []
            found = data.get('entries')
            if not isinstance(found, list):
                raise FinderRequestError('extractor')
            start = max(0, len(found) - self.playlist_tail) if self.playlist_tail else 0
            selection = found[start:] if self.playlist_tail else found[:self.limit]
            for index, entry in enumerate(selection, start):
                entry = entry if isinstance(entry, dict) else {}
                vid = self._remember(entry)
                entries.append({'id': f'{ident}:{index}',
                                'snippet': {'title': entry.get('title') or 'Unavailable video', 'position': index},
                                'contentDetails': {'videoId': vid}})
            self.playlists[key] = (data, entries)
            if self.cache:
                self.cache.flush()
        return self.playlists[key]

    def get(self, resource, params):
        _check(self.cancel)
        if resource == 'playlists':
            ident = playlist_id(params['id'])
            data, _ = self._playlist(ident)
            return {'items': [{'id': ident, 'snippet': {'title': data.get('title') or 'Playlist',
                                                       'channelId': data.get('channel_id') or ''}}]}
        if resource == 'playlistItems':
            _, entries = self._playlist(params['playlistId'])
            start, size = int(params.get('pageToken', 0)), params.get('maxResults', 50)
            result = {'items': entries[start:start + size]}
            if start + size < len(entries):
                result['nextPageToken'] = str(start + size)
            return result
        if resource == 'search':
            count = min(10, params.get('maxResults', 10))
            data = self._extract(f"ytsearch{count}:{params['q']}", flat=True, end=count)
            found = data.get('entries')
            if not isinstance(found, list):
                raise FinderRequestError('extractor')
            ids = [self._remember(e) for e in found[:count] if isinstance(e, dict)]
            return {'items': [{'id': {'videoId': vid}} for vid in ids if vid]}
        if resource == 'credits':
            vid = params['id']
            if not re.fullmatch(r'[A-Za-z0-9_-]{11}', vid):
                return {'items': []}
            value = self.peek_video(vid)
            if value and (vid in self.full_reads or value['status']['privacyStatus'] == 'private'):
                return {'items': [value]}
            if vid not in self.optional_failures:
                if self.credit_requests_left <= 0 or self.remaining <= 3:
                    return {'items': [], 'deferred': True}
                self.credit_requests_left -= 1
                try:
                    return {'items': [self._watch(vid, reserve=3)]}
                except FinderRequestError as error:
                    if error.category != 'extractor':
                        raise
                    self.optional_failures.add(vid)
            return {'items': [], 'deferred': True, 'failure': 'extractor'}
        if resource == 'videos':
            values = []
            for vid in dict.fromkeys(params['id'].split(',')):
                if not re.fullmatch(r'[A-Za-z0-9_-]{11}', vid):
                    continue
                value = self.peek_video(vid)
                if value is None or (vid not in self.full_reads
                        and value['contentDetails']['duration'] == 'PT0S' and value['status']['privacyStatus'] == 'public'):
                    value = self._watch(vid)
                if value:
                    values.append(value)
            return {'items': values}
        raise PlanError('Unsupported read-only discovery operation')
