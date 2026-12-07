"""Read-only library lookup for manual overnight requests."""
import json
from pathlib import Path
from subprocess import TimeoutExpired

from artist_credits import normalize, strip_track_prefix
from library_filenames import (audio_paths, identify, infer_folder, normalize_title,
                               read_history, read_tags)
from playlist_downloads import AuditStore, saved_folder, versioned_title
import soulseek_dj_sync as sync


MANUAL_REQUEST = 'Manual Upgrade Request'


def current_quality(path):
    published = sync.published_audio_quality(path)
    if published:
        status = 'LAST RESORT' if published['last_resort'] else 'REVIEW' if published['rank'] else 'PASS'
        measurements = published['measurements']
        return status, measurements[-1].get('metadata', {}) if measurements else {}
    with sync.db() as db:
        row = db.execute('SELECT payload FROM audio_measurements WHERE identity=? AND version=?',
                         (sync.quality_identity(path), sync.audio_quality.VERSION)).fetchone()
    if row:
        evidence = json.loads(row['payload'])
        status = 'FAIL' if evidence.get('probe_error') else sync.audio_quality.assess(evidence, preset=sync.config_load().get('quality_preset'))['status']
        return status, evidence.get('metadata', {})
    return 'Not analyzed', {}


def title_with_version(tags):
    title = normalize_title(tags.get('title', ''))
    version = normalize_title(tags.get('version') or tags.get('mix') or '')
    if title and version and versioned_title(title)[1] != versioned_title(title, version)[1]:
        return f'{title} ({version})'
    return title


def identify_file(path, root, tags, history, playlist_names):
    tagged_title = title_with_version(tags)
    stem = path.stem.replace('_-_', ' - ')
    normalized_path = path.with_stem(stem)
    artist, title, _, strong = identify(normalized_path, root, {**tags, 'title': tagged_title}, history)
    album = tags.get('album', '')
    folder = (infer_folder(normalized_path, album, root)
              or infer_folder(normalized_path, album, normalized_path.parent.parent))
    # A known artist resolves an underscore-only filename without guessing a
    # boundary between the words of a multiword artist name and song title.
    if '_' in stem and ' - ' not in stem and not tagged_title and not history[1]:
        known = tags.get('artist') or history[0] or folder
        if known and normalize(known) not in playlist_names:
            bare = strip_track_prefix(stem.replace('_', ' '))
            words = bare.split()
            count = next((i for i in range(1, len(words)) if normalize(' '.join(words[:i])) == normalize(known)), 0)
            artist, title = known, normalize_title(' '.join(words[count:]))
    artist = artist or folder
    if not strong and normalize(artist) in playlist_names:
        artist = ''
    return {'artist': artist, 'title': title, 'uri': '', 'seconds': 0}


class ManualLibrary:
    def __init__(self, cfg, staging, cancel):
        self.staging = staging
        self.cancel = cancel
        self.root = Path(cfg['output_dir']).expanduser().resolve()
        comparisons = sync.DATA / 'playlist-download-checks.sqlite3'
        store = AuditStore(comparisons) if comparisons.is_file() else None
        self.playlists = []
        for playlist in cfg['playlists']:
            name = playlist['name']
            try:
                folder = saved_folder(playlist, self.root, store, sync.DATABASE, sync.slug)
            except ValueError:
                folder = Path(playlist.get('output_dir') or self.root / sync.slug(name))
            self.playlists.append((name, folder.expanduser().resolve()))
        self.playlist_names = {normalize(value) for name, folder in self.playlists for value in (name, folder.name)}
        self.metadata = {}

    def files(self, query='', paths=(), playlist=None, *, progress=lambda _current, _total: None):
        errors = []
        targets = [Path(path).expanduser().resolve() for path in paths]
        if playlist is not None:
            targets = [self.playlists[playlist][1]]
        lookup = not targets
        if lookup:
            targets = [self.root, sync.DEST.resolve(), *(folder for _, folder in self.playlists)]
        found = {}
        for target in dict.fromkeys(targets):
            if not target.exists() and not lookup:
                errors.append(f'Unavailable: {target}')
            for path in audio_paths(target, self.cancel, onerror=None if lookup else errors.append):
                if not path.is_relative_to(self.staging):
                    found.setdefault(path, target if target.is_dir() else self.root)
        if lookup:
            with sync.db() as db:
                rows = db.execute('SELECT DISTINCT output_file FROM playlist_selections UNION '
                                  'SELECT DISTINCT output_file FROM events WHERE output_file IS NOT NULL '
                                  "AND item_name IS NOT 'Overnight staging'")
                for (filename,) in rows:
                    path = Path(filename)
                    if path.is_absolute() and path.resolve() == path and not path.is_relative_to(self.staging):
                        found.setdefault(path, self.root)
        found = {p: root for p, root in found.items()
                 if p.suffix.lower() in sync.AUDIO_EXTS and not p.name.startswith('.dj-') and p.is_file()}
        history = read_history(sync.DATABASE, found)
        terms = normalize(query.replace('_', ' ')).split()
        results = []
        for index, (path, root) in enumerate(found.items(), 1):
            if self.cancel.is_set():
                break
            if index == 1 or index % 25 == 0:
                progress(index, len(found))
            try:
                fingerprint = sync.fingerprint(path)
                saved_fingerprint, tags, probed = self.metadata.get(path, (None, {}, {}))
                if saved_fingerprint != fingerprint:
                    try:
                        tags = read_tags(path, with_duration=True)
                    except (OSError, RuntimeError, ValueError, TimeoutExpired):
                        tags = {}
                    probed = {}
                    self.metadata[path] = fingerprint, tags, probed
                item = identify_file(path, root, tags, history.get(str(path), ('', '', '')), self.playlist_names)
                haystack = normalize(' '.join((item['artist'], item['title'], path.stem)).replace('_', ' '))
                if not all(term in haystack for term in terms):
                    continue
                status, metadata = current_quality(path)
                if (not metadata or not metadata.get('kbps') or not metadata.get('duration')) and not probed:
                    try:
                        from overnight_quality import bitrate_metadata

                        probed = bitrate_metadata(path, sync.probe(path, timeout=12, include_tags=True))
                    except (OSError, RuntimeError, ValueError, TimeoutExpired):
                        pass
                    self.metadata[path] = fingerprint, tags, probed
                kbps = probed.get('kbps') or (metadata or {}).get('kbps')
                length = probed.get('duration') or (metadata or {}).get('duration')
                results.append({'path': str(path), 'fingerprint': fingerprint, 'item': item,
                                'playlists': sorted({name for name, folder in self.playlists
                                                     if path.is_relative_to(folder)}),
                                'current_format': path.suffix[1:].upper(),
                                'current_kbps': kbps, 'current_duration': length,
                                'bitrate_method': probed.get('bitrate_method') or
                                ('Cached stream measurement' if kbps else 'Unknown: no readable audio bitrate'),
                                'current_quality': status, 'manual_request': True})
            except OSError as exc:
                errors.append(str(exc))
        return results, errors
