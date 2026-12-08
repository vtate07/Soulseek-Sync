"""Conservative recording checks for the standard download pipeline."""

from collections import defaultdict
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import time
import zlib
from threading import Event

import dj_sync_runtime as runtime
import playlist_downloads as audit
from duplicate_scan import BASE_EXTENSIONS, FILE_HASH, PCM_HASH
from song_titles import youtube_song_title


@contextmanager
def download_session(directory):
    """Serialize check-and-publish across app processes, including dissimilar source IDs."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(directory / 'download-session.sqlite3', timeout=.25)) as db:
        while True:
            runtime.check_cancelled()
            try:
                db.execute('BEGIN IMMEDIATE')
            except sqlite3.OperationalError as error:
                if 'locked' not in str(error).lower():
                    raise
            else:
                break
        try:
            yield
        finally:
            db.rollback()


def compatible_versions(left, right):
    # An ordinary release and an explicitly marked original mix can agree.
    return set(left) - {'original mix'} == set(right) - {'original mix'}


def stamp(path):
    try:
        metadata = path.stat()
    except OSError:
        return None
    return metadata.st_mtime_ns, metadata.st_ctime_ns


def cached_audio_ids(database, path):
    """Read exact audio fingerprints only when the cached file identity still agrees."""
    if not database.is_file() or not path.is_file():
        return set()
    try:
        stat = path.stat()
        identity = ':'.join(map(str, (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)))
        with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            rows = db.execute('SELECT method,version,payload FROM duplicate_measurements '
                              'WHERE path=? AND identity=? AND method IN (?,?)',
                              (str(path), identity, FILE_HASH, PCM_HASH))
            return {(method, version, zlib.decompress(payload)) for method, version, payload in rows}
    except (sqlite3.Error, OSError, zlib.error):
        return set()


class LibraryIndex:
    def __init__(self, roots, directory, database, progress=print):
        self.store = audit.AuditStore(directory / 'playlist-download-checks.sqlite3')
        self.duplicates = directory / 'duplicates.sqlite3'
        self.database = database
        self.roots = tuple(sorted({Path(root).expanduser().resolve() for root in roots}, key=lambda p: len(p.parts)))
        self.progress = progress
        self.refresh()

    def refresh(self):
        self.files = []
        self.stamps = {}
        self.decisions = defaultdict(set)
        with self.store.connect() as db:
            for key, identity in db.execute('SELECT track,fingerprint FROM decisions WHERE confirmed=1'):
                self.decisions[key].add(identity)
            db.execute('CREATE TABLE IF NOT EXISTS publications (path TEXT PRIMARY KEY, identity TEXT, track TEXT)')
            publications = db.execute('SELECT path,identity,track FROM publications').fetchall()
        for root in self.roots:
            if any(parent in self.stamps for parent in root.parents):
                continue
            self.stamps[root] = stamp(root)
            if not root.is_dir():
                self.progress(f'Library folder unavailable: {root}')
                continue
            scan = audit.scan_library(root, None, True, self.store, self.database, Event(), lambda _: None,
                                      on_directory=lambda path: self.stamps.update({path: stamp(path)}),
                                      extensions=BASE_EXTENSIONS)
            self.files.extend(scan.files)
            for warning in scan.warnings:
                self.progress(warning)
        by_path = {file.path: file for file in self.files}
        stale = []
        for value, identity, raw in publications:
            path = Path(value)
            try:
                if self._publication_identity(path) != identity:
                    stale.append((value,))
                    continue
            except OSError:
                stale.append((value,))
                continue
            track = audit._json_dict(raw)
            # Include exact source provenance for current publications, also
            # when a custom destination lies outside the music library.
            by_path[path] = self._entry(path, track, indexed=by_path.get(path))
        self.files = list(by_path.values())
        self.index = audit._index(self.files)
        if stale:
            with self.store.connect() as db:
                db.executemany('DELETE FROM publications WHERE path=?', stale)
        self.scanned_at = time.monotonic()

    @staticmethod
    def _publication_identity(path):
        info = path.stat()
        return ':'.join(map(str, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)))

    def add(self, path, track, *, extended=False):
        """Index a successful publication, including for a waiting download job."""
        path = Path(path).resolve()
        if not path.is_file():
            return
        data = {**track, 'version': 'extended mix', 'seconds': 0} if extended else track
        keys = ('artist', 'artists', 'featured_artists', 'title', 'seconds', 'uri', 'media_id', 'version', 'remixers')
        data = {key: data[key] for key in keys if key in data}
        with self.store.connect() as db:
            db.execute('INSERT OR REPLACE INTO publications VALUES (?,?,?)',
                       (str(path), self._publication_identity(path), json.dumps(data)))
        self._insert(self._entry(path, data))
        if path.parent in self.stamps:
            self.stamps[path.parent] = stamp(path.parent)

    def _entry(self, path, track, *, indexed=None):
        identity = ':'.join(map(str, audit.fingerprint(path)))
        evidence = self.evidence(track, 'Current download')
        if indexed:
            return audit.LocalFile(path, identity, indexed.seconds, (*indexed.evidence, evidence), indexed.error)
        return audit.LocalFile(path, identity, audit.seconds(track.get('seconds')), (evidence,))

    def _insert(self, file):
        # Changed previous entries are rejected by the live file identity check.
        titles, links, identities = self.index
        number = len(self.files)
        self.files.append(file)
        for item in file.evidence:
            for variant in audit._variants(item):
                if variant.core:
                    titles[variant.core].append((number, variant))
            for link in (item.media_id, item.uri):
                if link:
                    links[link].add(number)
        links[str(file.path)].add(number)
        identities[file.fingerprint].add(number)

    @staticmethod
    def evidence(track, source='Playlist'):
        return audit._evidence(source, {**track, 'title': youtube_song_title(track.get('title') or '')})

    def check(self, track):
        if time.monotonic() - self.scanned_at >= 60 or any(stamp(path) != value for path, value in self.stamps.items()):
            self.refresh()
        expected = self.evidence(track)
        if not expected.core:
            return None, None
        titles, links, identities = self.index
        matched = defaultdict(list)
        for variant in audit._variants(expected):
            for number, local in titles[variant.core]:
                matched[number].append((variant, local))
        linked = links[expected.media_id] | links[expected.uri]
        manual = self.decisions[audit.track_key(track, expected)]
        confirmed = {number for identity in manual for number in identities[identity]}
        local_ref = track.get('local_ref')
        audio_ids = cached_audio_ids(self.duplicates, Path(local_ref).resolve()) if local_ref else set()
        possible = None
        for number in sorted(matched.keys() | linked | confirmed, key=lambda n: (n not in confirmed, n not in linked, n)):
            file = self.files[number]
            try:
                if ':'.join(map(str, audit.fingerprint(file.path))) != file.fingerprint:
                    continue
            except OSError:
                continue
            same_audio = (bool(audio_ids & cached_audio_ids(self.duplicates, file.path)) if audio_ids else False)
            if (number in confirmed or self._strong(track, expected, file, matched[number], number in linked)
                    or same_audio and any(compatible_versions(wanted.versions, local.versions)
                                          for wanted, local in matched[number])):
                return file.path, None
            if possible is None:
                # Explicitly different credit or version is a separate recording.
                for wanted, local in matched[number]:
                    artist = audit._artists(wanted, local, {})
                    if artist >= 0 and (compatible_versions(wanted.versions, local.versions)
                                        or not wanted.versions or not local.versions):
                        possible = file.path
                        break
                if number in linked:
                    possible = file.path
        return None, possible

    @staticmethod
    def _strong(track, expected, file, matches, linked):
        duration = audit.seconds(track.get('seconds'))
        comparable = bool(duration and file.seconds)
        if comparable and abs(duration - file.seconds) > min(7, max(3, duration * .02)):
            return False
        tags = [item for item in file.evidence if item.source == 'Audio tags']
        actual = [item for item in file.evidence if item.source in ('Audio tags', 'Filename', 'Current download')
                  and item.credits.primary and not item.inferred_split]
        if tags and any(item.credits.primary and item.core != expected.core and
                        not any(local.source == 'Audio tags' for _, local in matches) for item in tags):
            return False
        if any(item.versions and item.core in {expected.core, *(local.core for _, local in matches)}
               and not any(compatible_versions(wanted.versions, local.versions)
                           for wanted, local in matches if local.source == item.source)
               for item in actual):
            return False
        strong_sources = set()
        for wanted, local in matches:
            if not compatible_versions(wanted.versions, local.versions):
                continue
            if local.inferred_split and not (comparable and (linked or (wanted.versions and not wanted.inferred_split))):
                continue
            if audit._artists(wanted, local, {}) == 3:
                strong_sources.add(local.source)
        # History must either agree with the media itself or describe an in-session
        # publication. Contradictory tags and plausible stale references stay in review.
        corroborated = strong_sources & {'Audio tags', 'Filename', 'Current download'}
        return bool((corroborated and (comparable or linked or
                                       {'Audio tags', 'Filename'} <= strong_sources)) or
                    (linked and comparable and 'Download history' in strong_sources and not tags))
