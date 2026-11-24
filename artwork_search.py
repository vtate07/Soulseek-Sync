"""Cached, rate-limited discovery for the Artwork Review queue."""

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import json
from pathlib import Path
import sqlite3
import threading
import time
from urllib.error import HTTPError

import artwork_discovery as discovery
import licensed_release_art
from youtube_api import AuthorizationError, QuotaError, UpdaterCancelled, YouTubeAPIError


class SearchPaused(Exception):
    pass


MISS = object()


class SearchCache:
    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / 'discovery.sqlite3'
        with self.connection() as db:
            db.execute('CREATE TABLE IF NOT EXISTS results '
                       '(source TEXT, query TEXT, expires REAL, value TEXT, PRIMARY KEY (source, query))')
            db.execute('CREATE TABLE IF NOT EXISTS preferences (name TEXT PRIMARY KEY, value INTEGER)')
            db.execute('DELETE FROM results WHERE expires <= ?', (time.time(),))
        self.lock = threading.Lock()

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            yield db

    def setting(self, name, default=False):
        with self.connection() as db:
            row = db.execute('SELECT value FROM preferences WHERE name = ?', (name,)).fetchone()
        return row[0] if row else default

    def set_setting(self, name, value):
        with self.connection() as db:
            db.execute('INSERT OR REPLACE INTO preferences VALUES (?, ?)', (name, value))

    def get(self, source, query):
        with self.connection() as db:
            db.execute('DELETE FROM results WHERE expires <= ?', (time.time(),))
            row = db.execute('SELECT value FROM results WHERE source = ? AND query = ? AND expires > ?',
                             (source, query, time.time())).fetchone()
        return json.loads(row[0]) if row else MISS

    def put(self, source, query, value, cancelled, *, days=7):
        with self.lock:
            if not cancelled.is_set():
                with self.connection() as db:
                    db.execute('INSERT OR REPLACE INTO results VALUES (?, ?, ?, ?)',
                               (source, query, time.time() + days * 86400, json.dumps(value)))

    def clear_youtube(self):
        with self.lock, self.connection() as db:
            db.execute("DELETE FROM results WHERE source IN ('youtube', 'youtube-gallery-v1', 'hint-cover-v2')")


@dataclass
class Lookup:
    status: str = ''
    candidates: list = field(default_factory=list)
    videos: list = field(default_factory=list)
    issues: list = field(default_factory=list)
    trace: list = field(default_factory=list)
    editions: list = field(default_factory=list)

    @property
    def retryable(self):
        return any(retry for _, _, retry in self.issues)


class SourceError(Exception):
    def __init__(self, source, message, *, retryable=False):
        self.source, self.retryable = source, retryable
        super().__init__(message)


class RequestScheduler:
    """One process-wide paced queue with separate service cooldowns."""
    def __init__(self):
        self.lock = threading.Lock()
        self.next = {}

    def read(self, source, url, limit, cancelled, trace):
        archive = source == 'Cover Art Archive'
        spacing = .25 if archive else 1.2
        with self.lock:
            for attempt in range(2):
                delay = max(0, self.next.get(source, 0) - time.monotonic())
                if delay > 5:
                    trace(source, url, f'Deferred for {delay:.0f}s')
                    raise SourceError(source, 'Request deferred until Retry-After elapses', retryable=True)
                if cancelled.wait(delay):
                    raise UpdaterCancelled('Artwork discovery cancelled')
                self.next[source] = time.monotonic() + spacing
                try:
                    data = discovery._catalog_read(url, limit, archive=archive)
                except HTTPError as exc:
                    code = exc.code
                    trace(source, url, f'HTTP {code}')
                    retry = exc.headers.get('Retry-After', '') if exc.headers else ''
                    exc.close()
                    if code == 404:
                        return None
                    if code in (401, 403):
                        raise SourceError(source, f'Access or configuration error (HTTP {code})') from None
                    if code in (429, 502, 503, 504):
                        try:
                            wait = int(retry) if retry.isdigit() else parsedate_to_datetime(retry).timestamp() - time.time()
                        except (ValueError, TypeError, OverflowError):
                            wait = 10 if code == 429 else 1.5 * (attempt + 1)
                        self.next[source] = max(self.next[source], time.monotonic() + wait)
                        if attempt == 0 and wait <= 5:
                            continue
                        reason = 'Rate limited' if code == 429 else 'Service unavailable'
                        raise SourceError(source, f'{reason} (HTTP {code})', retryable=True) from None
                    raise SourceError(source, f'HTTP {code}') from None
                except (OSError, HTTPException) as exc:
                    trace(source, url, f'Network error: {exc}')
                    if attempt == 0:
                        self.next[source] = max(self.next[source], time.monotonic() + 1.5)
                        continue
                    raise SourceError(source, f'Network error: {exc}', retryable=True) from None
                trace(source, url, 'HTTP 200')
                return data


REQUESTS = RequestScheduler()


class ArtworkSearch:
    def __init__(self, directory):
        self.cache = SearchCache(Path(directory))
        self.youtube_lock = threading.Lock()
        self.youtube_next = 0
        self.youtube_paused_until = self.cache.setting('youtube-cooldown', 0)
        self.previews = {}
        self.preview_lock = threading.Lock()

    @staticmethod
    def _wait(until, cancelled):
        if cancelled.wait(max(0, until - time.monotonic())):
            raise UpdaterCancelled('Artwork discovery cancelled')

    def cached_videos(self, track, query=''):
        cache_key = json.dumps([track.artist, track.title, track.label, query.strip()], ensure_ascii=False)
        entry = self.cache.get('youtube-gallery-v1', cache_key)
        return None if entry is MISS else [discovery.Video(**video) for video in entry]

    def video(self, track, key, cancelled, *, network=True, query=''):
        cache_key = json.dumps([track.artist, track.title, track.label, query.strip()], ensure_ascii=False)
        with self.youtube_lock:
            if cancelled.is_set():
                raise UpdaterCancelled('YouTube search cancelled')
            cached = self.cached_videos(track, query)
            if cached is not None:
                return cached
            if not network:
                return None
            if time.time() < self.youtube_paused_until:
                raise SearchPaused('YouTube quota or rate limit reached. Resume after the quota resets or the cooldown ends.')
            self._wait(self.youtube_next, cancelled)
            try:
                videos = discovery.search(track, key, cancel=cancelled, **({'query': query} if query else {}))
            except QuotaError as exc:
                if exc.status == 429 or exc.reason in ('rateLimitExceeded', 'userRateLimitExceeded'):
                    self.youtube_paused_until = time.time() + 60
                else:
                    try:
                        from zoneinfo import ZoneInfo
                        now = datetime.now(ZoneInfo('America/Los_Angeles'))
                        reset = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                        self.youtube_paused_until = reset.timestamp()
                    except (ImportError, KeyError):
                        self.youtube_paused_until = datetime.now(timezone.utc).timestamp() + 86400
                self.cache.set_setting('youtube-cooldown', self.youtube_paused_until)
                raise SearchPaused('YouTube quota or rate limit reached. Release-artwork search can continue.') from None
            finally:
                self.youtube_next = time.monotonic() + 1.0
            if cancelled.is_set():
                raise UpdaterCancelled('YouTube search cancelled')
            self.cache.put('youtube-gallery-v1', cache_key, [asdict(video) for video in videos],
                           cancelled, days=7 if videos else 1)
            return videos

    def metadata(self, source, url, cancelled, trace):
        entry = self.cache.get('metadata', url)
        if entry is not MISS:
            trace(source, url, 'Cached' if entry else 'Cached HTTP 404')
            return entry or {}
        data = REQUESTS.read(source, url, 2 * 1024 * 1024, cancelled, trace)
        try:
            result = json.loads(data) if data is not None else {}
            if not isinstance(result, dict):
                raise ValueError('Expected an object')
        except ValueError:
            raise SourceError(source, 'Invalid catalog response', retryable=True) from None
        self.cache.put('metadata', url, result, cancelled, days=7 if result else 1)
        return result

    def preview(self, cover, cancelled, trace):
        if cover.scope == 'publisher':
            return discovery.release_image(cover.reference)[1]
        if cover.source != discovery.CATALOG:
            return discovery.local_image(cover.reference)[1]
        key = cover.reference, cover.artwork_id
        with self.preview_lock:
            cached = self.previews.get(key)
        if cached is None:
            def read(url):
                data = REQUESTS.read('Cover Art Archive', url, discovery.MAX_IMAGE, cancelled, trace)
                if data is None:
                    raise HTTPError(url, 404, 'Image unavailable', None, None)
                return data
            try:
                image = discovery.catalog_artwork(cover, preview=True, read=read)
                if not image:
                    raise ValueError('Empty image')
            except (ValueError, OSError) as exc:
                raise SourceError('Cover Art Archive', f'Image download or decoding error: {exc}',
                                  retryable=True) from None
            with self.preview_lock:
                if len(self.previews) >= 128:
                    self.previews.pop(next(iter(self.previews)))
                self.previews[key] = image
            return image
        trace('Cover Art Archive', discovery.artwork_url(cover, thumbnail=True), 'Cached preview')
        return cached

    def lookup(self, track, hint, cancelled, *, progress=lambda source: None, extra_local=(), selected=False):
        result = Lookup()

        def trace(source, query, status):
            result.trace.append((source, query, status))

        def issue(exc):
            result.issues.append((exc.source, str(exc), exc.retryable))

        def read(source, url):
            progress(source)
            return self.metadata(source, url, cancelled, trace)

        def add(cover):
            try:
                progress('Cover Art Archive' if cover.source == discovery.CATALOG else cover.source)
                preview = self.preview(cover, cancelled, trace)
                if preview and all(existing != cover for existing, _ in result.candidates):
                    result.candidates.append((cover, preview))
            except SourceError as exc:
                issue(exc)
            except (OSError, ValueError) as exc:
                issue(SourceError(cover.source, f'Image download or decoding error: {exc}', retryable=True))

        local = None if selected else discovery.local_cover(track)
        for cover in [local, *extra_local]:
            if cover:
                add(cover)
        editions = []
        try:
            editions, result.status = discovery.match_editions(track, hint, read, cancelled)
        except SourceError as exc:
            issue(exc)
        result.editions = editions
        if selected and hint:
            editions = [edition for edition in editions
                        if discovery.normalize(edition.title) == discovery.normalize(hint)]
        if selected and discovery.RELEASE_ID.fullmatch(track.release_id):
            editions = [edition for edition in editions if edition.id == track.release_id]
        checked_groups = set()
        for edition in editions[:4]:
            if cancelled.is_set():
                raise UpdaterCancelled('Artwork discovery cancelled')
            before = len(result.candidates)
            try:
                for cover in discovery.archive_covers(edition, read):
                    add(cover)
            except SourceError as exc:
                issue(exc)
                if 'deferred' in str(exc):
                    break
            if len(result.candidates) == before and edition.group and edition.group not in checked_groups:
                checked_groups.add(edition.group)
                try:
                    for cover in discovery.archive_covers(edition, read, scope='release-group'):
                        add(cover)
                except SourceError as exc:
                    issue(exc)
            if len(result.candidates) >= 3:
                break
        if selected and not result.candidates and editions:
            try:
                for cover in licensed_release_art.candidates(editions[0], read, cancelled):
                    add(cover)
            except SourceError as exc:
                issue(exc)
        if selected:
            result.candidates.sort(key=lambda proposal: proposal[0].source != discovery.CATALOG)
        else:
            result.candidates.sort(key=lambda proposal: proposal[0].confidence != 'High')
        if result.candidates:
            result.status = 'Matching artwork found'
        elif editions:
            result.status = 'Matching release found, no artwork'
        if not result.candidates and result.issues:
            result.status = ('Temporary lookup failure' if result.retryable else 'Source error')
        return result

    def lookup_video(self, selection, library, cancelled):
        track = selection.track
        hint = selection.album
        # When the video only identifies a recording, use the single or the
        # independently tagged release, rather than a compilation fallback.
        if (not hint and not discovery.RELEASE_ID.fullmatch(track.release_id)
                and not discovery.valid_barcode(track.barcode)):
            hint = discovery.version_identity(track.title)[0]
        donor_album = hint or track.album
        donors = (*discovery.associated_flacs(track), *library)
        matching = []
        for cover in discovery.related_local_covers(track, donors):
            donor = next(item for item in donors if str(item.path) == cover.reference)
            if track.release_id and donor.release_id and donor.release_id != track.release_id:
                continue
            if track.barcode and donor.barcode and donor.barcode != track.barcode:
                continue
            same_id = bool((track.release_id and track.release_id == donor.release_id)
                           or (track.barcode and track.barcode == donor.barcode))
            if same_id or (donor_album and discovery.normalize(donor.album) == discovery.normalize(donor_album)):
                matching.append(cover)
        return self.lookup(track, hint, cancelled, extra_local=matching[:3], selected=True)

    def batch(self, tracks, *, key, cancelled, youtube_session, deliver, progress=lambda index, source: None,
              youtube_enabled=False, local_art=()):
        video_pause = ''
        for index, track in enumerate(tracks):
            if cancelled.is_set():
                break
            notes = []
            video_trace = []
            videos = None
            hint = ''
            if key and not youtube_session.is_set():
                try:
                    progress(index, 'YouTube')
                    videos = self.video(track, key, cancelled, network=not video_pause)
                    if videos:
                        video = videos[discovery.preferred_index(track, videos)]
                        video_trace.append(('YouTube', f'{track.artist} {track.title}', f'Matched {video.id}'))
                        if all(discovery.match_hint(track, video)):
                            hint = discovery.release_hint(track, video)
                except (SearchPaused, AuthorizationError) as exc:
                    video_pause = str(exc)
                except UpdaterCancelled:
                    break
                except YouTubeAPIError as exc:
                    notes.append(('YouTube', str(exc), exc.status is None or exc.status >= 500))
            elif not key:
                detail = ('API key missing' if youtube_enabled else 'Automatic video identification is disabled')
                notes.append(('YouTube', detail + '. Browser search is available.', False))
            if video_pause and videos is None:
                notes.append(('YouTube', video_pause, 'authorization' not in video_pause.lower()))
            try:
                result = self.lookup(track, hint, cancelled, progress=lambda source: progress(index, source),
                                     extra_local=discovery.related_local_covers(track, local_art))
            except UpdaterCancelled:
                break
            result.videos = videos
            result.issues.extend(notes)
            result.trace[:0] = video_trace
            if not cancelled.is_set():
                deliver(index, result)
