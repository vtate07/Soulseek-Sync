"""Read-only local playlist comparison, evidence scoring and audit persistence."""

from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import csv
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
import tempfile

from artist_credits import artist_key, credit_info, matching_credit_keys, normalize, strip_track_prefix
import dj_sync_runtime as runtime
from library_filenames import (audio_paths, clean, fingerprint, infer_folder, normalize_title,
                               numbered_stem, read_tags, split_filename)
from playlist_download_sources import playlist_source, seconds
from song_titles import EXTENDED_LABEL, RADIO_LABEL, _has_original_mix, _title_parts, _version_suffix

DOWNLOADED = 'Downloaded'
REVIEW = 'Needs Review'
MISSING = 'Missing'
ELSEWHERE = 'Found Elsewhere'
EXTRA = 'Extra File'
STATUSES = (DOWNLOADED, REVIEW, MISSING, ELSEWHERE, EXTRA)

_HISTORY_STATUSES = ('PASS_BASIC_SCREEN', 'REVIEW_SPECTRUM', 'EXTENDED_UPGRADED', 'EXTENDED_DOWNLOADED',
                     'NORMAL_FALLBACK', 'EXTENDED_EXISTING', 'SOURCE_DOWNLOADED', 'SOURCE_EXISTING', 'SKIPPED_SOCKSEEK_INDEX')
_TAG_FIELDS = ('artist', 'title', 'album', 'duration', 'mix', 'version', 'remixer')
_BRACKET = re.compile(r'[\[(\{]([^\])}]+)[\])}]\s*$')
_LABEL = re.compile(r'(?:(?:.+\s+)?(?:mix|remix(?:ed)?|edit|bootleg|dub|rework|refix|flip|mashup|cover|'
                    r'demo|instrumental|acapella|a\s+cappella|acoustic|live|VIP\d*)(?:\s+by\s+.+)?|'
                    r'live\b.*|(?:sped[ -]up|slowed)(?:\s+.*)?|(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?|'
                    r'(?:(?!part\b|volume\b|vol\b).)+\s+version)', re.I)
_SIMPLE_TAIL = re.compile(r'\s+((?:club\s+(?:mix|edit)|dub\s+mix|remix|rework|bootleg|flip|VIP\d*|instrumental|'
                          r'live|acoustic|cover|demo|mashup|a\s+cappella|acapella|sped[ -]up|slowed)|'
                          r'(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?)$', re.I)
_DELIMITER = re.compile(r'\s+[-–—−|:]\s+|\s*[–—]\s*')
_UNKNOWN_ARTIST = {'', 'unknown', 'unknown artist', 'various', 'various artists'}
_UNKNOWN_TITLE = {'', 'unknown', 'unknown title', 'untitled track'}


def _label(value):
    if _has_original_mix(f'Song ({value})'):
        return 'original mix'
    if EXTENDED_LABEL.fullmatch(value):
        key = normalize(value)
        return key if key.startswith('extended ') and key != 'extended mix' else 'extended mix'
    if RADIO_LABEL.fullmatch(value):
        return normalize(value)
    if re.fullmatch(r'dub(?: mix)?', value, re.I):
        return 'dub mix'
    suffix = _version_suffix(value)
    if suffix and suffix[0] in {'remix', 'remixed', 'rework', 'bootleg', 'flip', 'dub', 'vip', 'instrumental'}:
        kind, credit = suffix
        return ' '.join(filter(None, (normalize(credit), 'remix' if kind == 'remixed' else kind)))
    if _LABEL.fullmatch(value):
        return normalize(value)
    return ''


def versioned_title(value, version='', remixers=()):
    """Keep explicit mix labels that the shared song key intentionally collapses."""
    value = normalize_title(value)
    labels = {_label(version) or normalize(version)} if version.strip() else set()
    while value:
        tail = _BRACKET.search(value)
        label = _label(tail[1].strip()) if tail else ''
        if not label:
            pieces = _DELIMITER.split(value)
            label = _label(pieces[-1]) if len(pieces) > 1 else ''
            if label:
                value = ' - '.join(pieces[:-1])
            else:
                tail = _SIMPLE_TAIL.search(value)
                label = _label(tail[1]) if tail else ''
                if not label:
                    break
                # Let shared parsing use known remixer names before splitting a bare Remix tail.
                if label in {'remix', 'rework', 'bootleg', 'flip', 'vip'} and remixers:
                    break
                value = value[:tail.start()]
        else:
            value = value[:tail.start()]
        labels.add(label)
        value = value.rstrip()
    if _has_original_mix(value):
        labels.add('original mix')
    if EXTENDED_LABEL.search(value) and _title_parts(value, remixers)[0] != normalize(value):
        labels.add('extended mix')
    if RADIO_LABEL.search(value) and _title_parts(value, remixers)[0] != normalize(value):
        labels.add('radio edit')
    core, named = _title_parts(value, remixers)
    for kind, name in named:
        labels.add(_label(' '.join(filter(None, (name, kind)))) or normalize(name + ' ' + kind))
    return core, tuple(sorted(labels))


def _remixers(data):
    result = []
    for field in ('remixer', 'remixers', 'remix_artist', 'remix_artists'):
        value = data.get(field) or ()
        result.extend((value,) if isinstance(value, str) else value if isinstance(value, (list, tuple)) else ())
    return tuple(name for name in result if isinstance(name, str) and name)


@dataclass(frozen=True)
class Evidence:
    source: str
    artist: str
    title: str
    credits: object
    core: str
    versions: tuple
    media_id: str = ''
    uri: str = ''
    folders: tuple = ()
    inferred_split: bool = False


def _evidence(source, data, *, folders=(), inferred_split=False):
    title = data.get('title') or ''
    title = title if isinstance(title, str) else ''
    artist = data.get('artist') or ''
    if normalize(artist) in _UNKNOWN_ARTIST:
        artist = ''
    credits = credit_info({**data, 'title': title, 'artist': artist})
    if data.get('structured_artists') is False:
        credits = credit_info({'title': title, 'artist': artist, 'featured_artists': list(credits.featured)})
    version = data.get('version')
    core, versions = versioned_title(credits.title, version if isinstance(version, str) else '', _remixers(data))
    return Evidence(source, credits.full, title, credits, core, versions, data.get('media_id') or '',
                    data.get('uri') or data.get('source_url') or '', folders, inferred_split)


def _keys(credits, known=()):
    return (matching_credit_keys(credits.primary, structured=credits.structured, known=known) |
            matching_credit_keys(credits.featured, known=known))


def _artists(expected, evidence, aliases):
    left, right = expected.credits, evidence.credits
    if not left.primary:
        return 0
    known = (*left.primary, *left.featured, *right.primary, *right.featured)
    # Resolve display groups against structured names before testing explicit subsets.
    left_names = right.primary + right.featured if right.structured else ()
    right_names = left.primary + left.featured if left.structured else ()
    left_keys, right_keys = _keys(left, left_names), _keys(right, right_names)
    left_keys, right_keys = ({aliases.get(key, key) for key in group} for group in (left_keys, right_keys))
    if right_keys:
        if left_keys == right_keys or (normalize(left.full) == normalize(right.full)
                                      and not (left.featured or right.featured)):
            return 3
        return 1 if left_keys & right_keys else -1
    local_folders = matching_credit_keys(evidence.folders, known=known)
    local_folders = {aliases.get(key, key) for key in local_folders}
    if local_folders & left_keys:
        return 2 if len(left_keys) == 1 else 1
    return 0


def _filename_evidence(stem, source, folders, tagged_title=''):
    stem = clean(stem.replace('_-_', ' - '))
    artist, title = split_filename(stem, tagged_title)
    base = clean(numbered_stem(stem, tagged_title))
    if not artist:
        delimit = _DELIMITER.split(base, maxsplit=1)
        if len(delimit) == 2 and not _label(delimit[1]):
            artist, title = delimit
    if artist:
        yield _evidence(source, dict(artist=artist, title=title), inferred_split='_' in base and not _DELIMITER.search(base))
    if '_' in base and not _DELIMITER.search(base):
        # In an underscore-only name the boundary can be after several words.
        parts = [part for part in base.split('_') if part]
        for index in range(2 if artist else 1, min(7, len(parts))):
            yield _evidence(source, dict(artist=' '.join(parts[:index]), title=' '.join(parts[index:])),
                            inferred_split=True)
    # Keep a title-only reading when the filename contains an internal dash or a meaningful number.
    yield _evidence(source, dict(title=base), folders=folders)
    if base != stem and re.match(r'^\d+\s', stem):
        yield _evidence(source, dict(title=stem), folders=folders, inferred_split=True)
    elif base == stem and not tagged_title and re.match(r'^\d{1,3}\s', stem):
        numbered = strip_track_prefix(stem)
        if numbered != stem:
            yield from _filename_evidence(numbered, source, folders, numbered)


@dataclass
class LocalFile:
    path: Path
    fingerprint: str
    seconds: float
    evidence: tuple
    error: str = ''

    @property
    def detail(self):
        return next((item for item in self.evidence if item.artist and item.title), self.evidence[0])


@dataclass
class Candidate:
    file: LocalFile
    evidence: Evidence
    reason: str
    score: int
    strong: bool = False
    separate_version: bool = False
    manual: bool = False


@dataclass
class Row:
    status: str
    track: dict | None
    reason: str
    candidates: tuple = ()
    extra: LocalFile | None = None
    best: Candidate | None = None

    @property
    def file(self):
        return self.best.file if self.best else self.extra

    @property
    def local(self):
        return self.best.evidence if self.best else self.extra.detail if self.extra else None


@dataclass
class Scan:
    files: list
    folder: Path | None
    root: Path
    full: bool
    warnings: tuple = ()
    incomplete: bool = False


class AuditStore:
    """The cache and decisions live separately from both the library and download history."""

    def __init__(self, database):
        self.database = Path(database)

    @contextmanager
    def connect(self):
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS metadata (path TEXT PRIMARY KEY, fingerprint TEXT, tags TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS sources (id TEXT PRIMARY KEY, folder TEXT, listing TEXT)')
            db.execute('''CREATE TABLE IF NOT EXISTS decisions (
                          source TEXT, track TEXT, fingerprint TEXT, confirmed INTEGER,
                          PRIMARY KEY(source, track, fingerprint))''')
            yield db

    def folder(self, source):
        with self.connect() as db:
            row = db.execute('SELECT folder FROM sources WHERE id=?', (source,)).fetchone()
        return Path(row[0]) if row and row[0] else None

    def save_folder(self, source, folder):
        with self.connect() as db:
            db.execute('''INSERT INTO sources(id, folder) VALUES (?, ?)
                          ON CONFLICT(id) DO UPDATE SET folder=excluded.folder''', (source, str(folder)))

    def save_listing(self, source, snapshot):
        fields = ('artist', 'artists', 'featured_artists', 'original_artist', 'title', 'original_title',
                  'seconds', 'uri', 'source_url', 'issue', 'version', 'remixers', 'local_ref')
        listing = _digest([snapshot.title, [[item.get(key) for key in fields] for item in snapshot.tracks]])
        with self.connect() as db:
            row = db.execute('SELECT listing FROM sources WHERE id=?', (source,)).fetchone()
            db.execute('''INSERT INTO sources(id, listing) VALUES (?, ?)
                          ON CONFLICT(id) DO UPDATE SET listing=excluded.listing''', (source, listing))
        return 'Source changed' if row and row[0] and row[0] != listing else 'Source unchanged' if row and row[0] else 'First check'

    def decisions(self, source):
        with self.connect() as db:
            return {(track, file): bool(confirm) for track, file, confirm in db.execute(
                'SELECT track,fingerprint,confirmed FROM decisions WHERE source=?', (source,))}

    def decide(self, source, track, file, confirm):
        with self.connect() as db:
            if confirm:
                db.execute('DELETE FROM decisions WHERE source=? AND track=? AND confirmed=1', (source, track))
                # One physical file can have one affirmative manual identity in this source.
                db.execute('DELETE FROM decisions WHERE source=? AND fingerprint=? AND confirmed=1', (source, file))
            db.execute('''INSERT INTO decisions VALUES (?, ?, ?, ?)
                          ON CONFLICT(source,track,fingerprint) DO UPDATE SET confirmed=excluded.confirmed''',
                       (source, track, file, int(confirm)))


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def track_key(track, ident=None):
    ident = ident or _evidence('Playlist', track)
    return _digest([track.get('media_id') or track.get('uri') or track.get('source_url') or track.get('local_ref'),
                    sorted(_keys(ident.credits)), ident.core, ident.versions,
                    track.get('position') if track.get('issue') and not ident.uri else None])


def _json_dict(value):
    try:
        data = json.loads(value or '{}')
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _open_history(database):
    db = sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return db


def _history_events(db, *, reference='', name=''):
    columns = {row[1] for row in db.execute('PRAGMA table_info(events)')}
    if not {'id', 'output_file', 'status'} <= columns:
        return ()
    fields = ('source_ref', 'source_artist', 'source_title', 'source_file', 'source_playlist_url',
              'credits_json', 'media_id', 'reason', 'item_name', 'created_at')
    selected = ','.join(field if field in columns else 'NULL AS ' + field for field in fields)
    placeholders = ','.join('?' for _ in _HISTORY_STATUSES)
    filters, args = [], list(_HISTORY_STATUSES)
    if reference and 'source_playlist_url' in columns:
        filters.append('source_playlist_url=?')
        args.append(reference)
    if name and 'item_name' in columns:
        # Use name only for history recorded before source playlist URLs were stored.
        filters.append("(item_name=? COLLATE NOCASE AND COALESCE(source_playlist_url, '')='')"
                       if 'source_playlist_url' in columns else 'item_name=? COLLATE NOCASE')
        args.append(name)
    if (reference or name) and not filters:
        return ()
    where = ' AND (' + ' OR '.join(filters) + ')' if filters else ''
    return db.execute(f'SELECT output_file,status,{selected} FROM events WHERE output_file IS NOT NULL '
                      f'AND status IN ({placeholders}){where} ORDER BY id DESC', args)


def _history_paths(db, references):
    try:
        placeholders = ','.join('?' for _ in references)
        return db.execute(f'SELECT output_file FROM playlist_selections WHERE playlist_url IN ({placeholders}) '
                          'ORDER BY checked_at DESC', references).fetchall()
    except sqlite3.OperationalError as error:
        if 'no such table' not in str(error):
            raise
        return ()


def saved_folder(playlist, root, store, database, slug):
    url = playlist['url']
    reference = playlist_source(url)[1]
    remembered = store.folder(reference) if store else None
    if remembered:
        return remembered
    if playlist.get('output_dir'):
        return Path(playlist['output_dir']).expanduser()
    try:
        with closing(_open_history(database)) as db:
            fallback = None
            for row in _history_events(db, reference=reference, name=playlist['name']):
                path = Path(row['output_file']).expanduser()
                if path.is_file():
                    return path.parent
                if fallback is None and path.parent.is_dir():
                    fallback = path.parent
            for row in _history_paths(db, tuple(dict.fromkeys((url, reference)))):
                path = Path(row['output_file']).expanduser()
                if path.is_file():
                    return path.parent
                if fallback is None and path.parent.is_dir():
                    fallback = path.parent
            if fallback:
                return fallback
    except sqlite3.Error:
        # A new installation or busy history DB can still use the normal destination.
        if Path(database).exists():
            raise
    default = root / slug(playlist['name'])
    if not default.is_dir() and root.is_dir():
        # Older custom folders may predate both settings and recorded download paths.
        namesakes = (path for path in root.rglob(default.name) if path.is_dir() and not path.is_symlink())
        found = next(namesakes, None)
        if found is not None and next(namesakes, None) is None:
            return found
    return default


def _local_history(database, paths, cancel):
    if not Path(database).is_file():
        return {}, ()
    remaining = {str(path) for path in paths}
    history = defaultdict(list)
    try:
        with closing(_open_history(database)) as db:
            for row in _history_events(db):
                if cancel.is_set() or not remaining:
                    break
                path = row['output_file']
                if path not in remaining:
                    continue
                credits = _json_dict(row['credits_json'])
                if row['source_artist'] or row['source_title'] or row['media_id'] or credits.get('soulseek_path'):
                    history[path].append(dict(row))
                # The newest event and its preceding transfer event carry different evidence.
                if len(history[path]) >= 5:
                    remaining.remove(path)
    except sqlite3.Error as error:
        return history, (f'Download history could not be read: {error}',)
    return history, ()


def _history_evidence(rows, mtime):
    # An event written before a later replacement at the same path is stale.
    current = []
    for row in rows:
        try:
            recorded = datetime.fromisoformat(row.get('created_at') or '')
            if mtime > recorded.timestamp() + 3:
                continue
        except (ValueError, OSError, OverflowError):
            pass  # Older schemas may not have a timestamp.
        current.append(row)
    if not current:
        return
    first = current[0]
    ids = (first['media_id'], first['source_ref'])
    history_data = _json_dict(first['credits_json'])
    for row in current:
        if row is not first and (row['media_id'], row['source_ref']) != ids:
            continue
        data = _json_dict(row['credits_json'])
        remote = data.get('soulseek_path')
        historical = re.search(r'\bSoulseek:\s*([^\r\n]+)$', row.get('reason') or '')
        remote = remote or (historical[1].replace('\\', '/').partition('/')[2] if historical else '')
        if remote or row['source_file']:
            origin = remote or row['source_file']
            share = PurePosixPath(origin.replace('\\', '/'))
            folders = share.parts[:-1] if remote or '\\' in origin else ()
            yield from _filename_evidence(share.stem, 'Soulseek filename or folder' if folders else 'Original download filename', folders)
        if row['status'] in {'EXTENDED_UPGRADED', 'EXTENDED_DOWNLOADED', 'EXTENDED_EXISTING'}:
            history_data['selected_extended'] = True
        if data.get('matched_relation'):
            history_data['matched_relation'] = data['matched_relation']
    title = first['source_title'] or ''
    version = ''
    if ((history_data.get('selected_extended') or history_data.get('matched_relation') == 'extended')
            and not versioned_title(title)[1]):
        version = 'extended mix'
    yield _evidence('Download history', {**history_data, 'artist': first['source_artist'] or '', 'title': title,
                                         'media_id': ids[0], 'uri': ids[1], 'version': version})


def _folders(path, root, album):
    guessed = infer_folder(path, album, root)
    parents = tuple(parent.name for parent in path.parents if parent != root and parent.is_relative_to(root))
    # Exact source-artist agreement is still required before a folder has weight.
    return tuple(dict.fromkeys(filter(None, (*parents, guessed))))


def scan_library(root, folder, full, store, database, cancel, progress, *, metadata=None,
                 on_directory=None, extensions=None):
    root = root.expanduser().resolve()
    folder = folder.expanduser().resolve() if folder else None
    if not full and (folder is None or not folder.is_dir()):
        raise ValueError('Choose an existing download folder or select Full music library.')
    if full and not root.is_dir():
        raise ValueError(f'The music library folder is unavailable: {root}')
    errors, local_paths, library_paths = [], [], []
    progress('Finding local audio files…')
    options = {'on_directory': on_directory}
    if extensions is not None:
        options['extensions'] = extensions
    if folder and not full:
        local_paths = audio_paths(folder, cancel, onerror=errors.append, **options)
    if root.is_dir() and (full or root != folder):
        library_paths = audio_paths(root, cancel, onerror=errors.append,
                                    skip_directory=folder if folder and not full else None, **options)
    elif root != folder:
        errors.append(f'Music library folder is unavailable: {root}')
    runtime.check_cancelled()
    paths = list(dict.fromkeys(local_paths + library_paths))
    paths = [path for path in paths if not path.name.startswith('.dj-')]
    history, history_errors = _local_history(database, paths, cancel)
    files, unreadable = [], []
    with store.connect() as db:
        cached = {row[0]: (row[1], row[2]) for row in db.execute('SELECT path,fingerprint,tags FROM metadata')}
        pending = []
        for position, path in enumerate(paths, 1):
            runtime.check_cancelled()
            progress(f'Reading local file {position:,} of {len(paths):,}…')
            try:
                parts = fingerprint(path)
            except OSError as error:
                errors.append(f'{path}: {error}')
                continue
            identity = ':'.join(map(str, parts))
            cache_identity = '1:' + identity
            warning = ''
            hit = cached.get(str(path))
            try:
                if hit and hit[0] == cache_identity:
                    tags = _json_dict(hit[1])
                else:
                    tags = (metadata or read_tags)(path, with_duration=True)
                    pending.append((str(path), cache_identity, json.dumps(tags)))
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
                tags, warning = {}, str(error)
                unreadable.append(path)
            scope = folder if folder and path.is_relative_to(folder) else root
            folders = _folders(path, scope, tags.get('album', ''))
            evidence = []
            if normalize(tags.get('title')) not in _UNKNOWN_TITLE:
                version = tags.get('version') or tags.get('mix') or ''
                evidence.append(_evidence('Audio tags', {**tags, 'version': version}, folders=folders))
                if tags.get('mix') and tags.get('version') and tags['mix'] != tags['version']:
                    evidence.append(_evidence('Audio tags', {**tags, 'version': tags['mix']}, folders=folders))
            evidence.extend(_filename_evidence(path.stem, 'Filename', folders, tags.get('title', '')))
            if normalize(tags.get('artist')) not in _UNKNOWN_ARTIST and not tags.get('title'):
                evidence.extend(_evidence('Audio artist tag and filename', {**tags, 'title': item.title})
                                for item in tuple(evidence) if not item.artist)
            evidence.extend(_history_evidence(history.get(str(path), ()), parts[-1] / 1e9))
            files.append(LocalFile(path, identity, seconds(tags.get('duration')), tuple(evidence), warning))
        db.executemany('''INSERT INTO metadata VALUES (?, ?, ?) ON CONFLICT(path) DO UPDATE
                          SET fingerprint=excluded.fingerprint,tags=excluded.tags''', pending)
    warnings = list(history_errors)
    warnings.extend(str(error) for error in errors[:3])
    if len(errors) > 3:
        warnings.append(f'{len(errors) - 3:,} additional scan errors.')
    if unreadable:
        warnings.append(f'Audio metadata could not be read from {len(unreadable):,} files, including {unreadable[0].name}.')
    if full and folder and not folder.is_dir():
        warnings.append(f'The selected download folder is unavailable: {folder}')
    return Scan(files, folder, root, full, tuple(warnings), bool(errors or unreadable))


def _variants(evidence):
    yield evidence
    if len(evidence.versions) == 1 and evidence.versions[0] in {'remix', 'rework', 'bootleg', 'flip', 'vip', 'dub mix'}:
        # Bare "Song DJ Name Remix" is ambiguous. Keep the full reading and
        # consider a named credit only when the other evidence supplies a core title.
        words = evidence.core.split()
        for size in range(1, min(5, len(words) - 1) + 1):
            yield Evidence(evidence.source, evidence.artist, evidence.title, evidence.credits,
                           ' '.join(words[:-size]), (' '.join((*words[-size:], evidence.versions[0])),),
                           evidence.media_id, evidence.uri, evidence.folders, True)


def _match_file(track, expected, matched, file, aliases, linked=False):
    evidence = [(item, _artists(expected, item, aliases), version) for item, version in matched]
    if not evidence:
        item = next((entry for entry in file.evidence if entry.source == 'Download history'), file.detail)
        evidence = [(item, _artists(expected, item, aliases), expected.versions)]
    # A bare filename can borrow a tag's artist only after its title matches.
    compatible = [entry for entry in evidence if entry[1] > 0]
    known = compatible or evidence
    item, artist, version = max(known, key=lambda entry: (entry[1] > 1, entry[0].source == 'Audio tags',
                                                         not entry[0].inferred_split, entry[1]))
    labels = {value.versions for value, match, _ in evidence if value.versions and
              (match >= 0 or not value.inferred_split)}
    wanted = version or expected.versions
    same_source = linked or any((expected.media_id and expected.media_id == entry.media_id) or
                                (expected.uri and expected.uri == entry.uri) for entry in file.evidence)
    scope_reason = ('M3U points to this file' if linked else 'Same source track in download history' if same_source else
                    f'Artist and title agree using {item.source.lower()}' if artist >= 3 else
                    f'Title and artist folder agree using {item.source.lower()}')
    if labels and wanted in labels:
        # Show the source with the actual version evidence in the table.
        version_rows = [entry for entry in compatible if entry[0].versions == wanted]
        if version_rows and not item.versions:
            item = version_rows[0][0]
    duration = seconds(track.get('seconds'))
    difference = abs(duration - file.seconds) if duration and file.seconds else 0
    score = (100 if same_source else 0) + 10 * max(artist, 0) + (5 if same_source or item.source == 'Audio tags' else 0)
    if difference and difference <= min(5, duration * .05):
        score += 3
    if file.error:
        return Candidate(file, item, 'Audio metadata could not be read · ' + file.error, score)
    if track.get('uncertain'):
        return Candidate(file, item, track['uncertain'], score)
    if (artist < 2 and not same_source) or any(match < 0 and not value.inferred_split for value, match, _ in evidence):
        reason = ('Conflicting artist credits' if any(entry[1] < 0 for entry in evidence) else
                  'Artist credits only partially agree' if artist == 1 else 'Artist unknown')
        return Candidate(file, item, reason, score)
    matching_cores = {value.core for value, _, _ in evidence}
    if item.source != 'Audio tags' and matched and any(value.source == 'Audio tags' and value.credits.primary and
                                                       value.core not in matching_cores for value in file.evidence):
        return Candidate(file, item, 'Tagged title conflicts with the filename or download history', score)
    if len(labels) > 1:
        return Candidate(file, item, 'Conflicting mix/version evidence', score)
    if labels:
        local_version = next(iter(labels))
        if wanted and wanted != local_version:
            unknown_remixer = any(left != right and (left.endswith(' ' + right) or right.endswith(' ' + left))
                                   for left in wanted for right in local_version)
            reason = 'Version unknown' if unknown_remixer else 'Different mix/version'
            return Candidate(file, item, reason, score, separate_version=not unknown_remixer)
        if not wanted and local_version != ('original mix',):
            return Candidate(file, item, 'Playlist version unspecified · local file has an alternate version', score)
    elif wanted:
        return Candidate(file, item, 'Version unknown', score)
    if difference > max(12, duration * .08):
        return Candidate(file, item, f'Duration differs by {difference:.0f} seconds', score)
    if difference and difference <= min(5, duration * .05):
        scope_reason += ' · duration agrees'
    if artist == 2 and not item.artist:
        folder = next((name for name in item.folders if aliases.get(artist_key(name), artist_key(name)) in
                       {aliases.get(key, key) for key in _keys(expected.credits)}), '')
        item = replace(item, artist=folder)
    return Candidate(file, item, scope_reason, score, strong=True)


def _index(files):
    titles, links, identities = defaultdict(list), defaultdict(set), defaultdict(set)
    for index, file in enumerate(files):
        runtime.check_cancelled()
        identities[file.fingerprint].add(index)
        links[str(file.path)].add(index)
        for item in file.evidence:
            for variant in _variants(item):
                if variant.core:
                    titles[variant.core].append((index, variant))
            for link in (item.uri, item.media_id):
                if link:
                    links[link].add(index)
    return titles, links, identities


def _candidates(track, expected, key, files, index, aliases, decisions, manual):
    titles, links, identities = index
    matched = defaultdict(list)
    for variant in _variants(expected):
        for number, evidence in titles[variant.core]:
            matched[number].append((evidence, variant.versions))
    linked = links[track.get('local_ref')]
    related = links[expected.uri] | links[expected.media_id] | linked
    confirmed = manual.get(key)
    if confirmed:
        related |= identities[confirmed]
    candidates = []
    for number in matched.keys() | related:
        file = files[number]
        decision = decisions.get((key, file.fingerprint))
        if decision is False:
            continue
        evidence = matched.get(number, ())
        if decision is True:
            item = next((item for item, _ in evidence), file.detail)
            candidates.append(Candidate(file, item, 'Manually confirmed', 1000, strong=True, manual=True))
        elif not track.get('issue'):
            candidates.append(_match_file(track, expected, evidence, file, aliases, number in linked))
    candidates.sort(key=lambda item: (-item.manual, -item.strong, item.separate_version, -item.score, str(item.file.path)))
    return candidates


def _local_to(file, folder):
    return folder is not None and file.path.is_relative_to(folder)


def _best(candidates):
    """Return the best file and why competing evidence needs review."""
    top = candidates[0]
    if top.manual:
        return top, ''
    if not top.strong:
        reason = top.reason
        if len(candidates) > 1:
            reason += ' · multiple candidates'
        return top, reason
    competitors = [candidate for candidate in candidates[1:] if candidate.file.fingerprint != top.file.fingerprint and
                   not candidate.separate_version and not candidate.reason.startswith('Conflicting artist')]
    return top, 'Multiple plausible local files' if competitors else ''


def compare(snapshot, scan, decisions=None, *, aliases=None, include_extras=True, progress=lambda _: None):
    decisions = decisions or {}
    manual = {track: file for (track, file), confirmed in decisions.items() if confirmed}
    aliases = {artist_key(name): artist_key(alias) for name, alias in (aliases or {}).items()
               if isinstance(name, str) and isinstance(alias, str)}
    index = _index(scan.files)
    results, rows, claimed = {}, [], defaultdict(set)
    incomplete_source = False
    for position, track in enumerate(snapshot.tracks, 1):
        runtime.check_cancelled()
        progress(f'Comparing track {position:,} of {len(snapshot.tracks):,}…')
        identity = _evidence('Playlist', track)
        key = track_key(track, identity)
        if key in results:
            rows.append((key, track))
            continue
        unknown = track.get('issue') or track.get('uncertain') or not identity.credits.primary or not identity.core
        incomplete_source |= bool(unknown and not track.get('local_ref'))
        candidates = _candidates(track, identity, key, scan.files, index, aliases, decisions, manual)
        local = [candidate for candidate in candidates if scan.full or _local_to(candidate.file, scan.folder)]
        elsewhere = [candidate for candidate in candidates if not _local_to(candidate.file, scan.folder)] if not scan.full else []
        best = next((candidate for candidate in candidates if candidate.manual), None)
        if best:
            status = DOWNLOADED if scan.full or _local_to(best.file, scan.folder) else ELSEWHERE
            reason = best.reason
        elif local or elsewhere:
            best, review = _best(local or elsewhere)
            status = REVIEW if review else DOWNLOADED if local else ELSEWHERE
            reason = review or best.reason
            if status == ELSEWHERE:
                reason = 'Outside the selected folder · ' + reason
        elif unknown:
            status = REVIEW
            reason = track.get('issue') or track.get('uncertain') or 'Source artist or title is unknown'
        elif scan.incomplete:
            status, reason = REVIEW, 'Scan could not read all audio files or folders'
        else:
            status, reason = MISSING, 'No plausible audio file in the search scope'
        row = Row(status, track, reason, tuple(local + elsewhere), best=best)
        results[key] = row
        rows.append((key, track))
        if status in (DOWNLOADED, ELSEWHERE):
            claimed[best.file.fingerprint].add(key)
    for tracks in claimed.values():
        if len(tracks) < 2:
            continue
        for key in tracks:
            row = results[key]
            if not row.best.manual:
                row.status, row.reason = REVIEW, 'Same local file could match different playlist entries'
    protected = set()
    for row in results.values():
        if row.status == REVIEW:
            protected.update(item.file.path for item in row.candidates)
        elif row.best:
            protected.add(row.best.file.path)
    ordered = [Row(results[key].status, track, results[key].reason, results[key].candidates,
                   best=results[key].best) for key, track in rows]
    if include_extras:
        for file in scan.files:
            runtime.check_cancelled()
            if _local_to(file, scan.folder) and file.path not in protected:
                if incomplete_source or file.error:
                    ordered.append(Row(REVIEW, None, 'Could not verify this file against incomplete track metadata', extra=file))
                else:
                    ordered.append(Row(EXTRA, None, 'No corresponding entry in the playlist', extra=file))
    return ordered


def summary(rows):
    counts = Counter(row.status for row in rows)
    return {status: counts[status] for status in STATUSES}


def _detect(evidence):
    return ' / '.join(evidence.versions) if evidence else ''


def row_fields(row):
    track, local = row.track or {}, row.local
    return dict(status=row.status, position=track.get('position', ''), playlist_artist=track.get('artist', ''),
                playlist_title=track.get('title', ''), playlist_version=_detect(_evidence('Playlist', track)),
                playlist_seconds=track.get('seconds', ''), source_url=track.get('source_url', ''),
                original_artist=track.get('original_artist', ''), original_title=track.get('original_title', ''),
                filename=row.file.path.name if row.file else '', local_artist=local.artist if local else '',
                local_title=local.title if local else '', local_version=_detect(local),
                local_seconds=row.file.seconds if row.file else '', path=str(row.file.path) if row.file else '',
                reason=row.reason)


def _atomic_report(path, mode, write):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode, encoding='utf-8', newline='', dir=path.parent,
                                         prefix='.playlist-audit-', delete=False) as stream:
            temporary = Path(stream.name)
            write(stream)
        temporary.replace(path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def export_csv(path, rows):
    def write(stream):
        writer = csv.DictWriter(stream, fieldnames=list(row_fields(Row('', None, ''))))
        writer.writeheader()
        for row in rows:
            fields = row_fields(row)
            for name, value in fields.items():
                if isinstance(value, str) and value.startswith(('=', '+', '-', '@', '\t', '\r', '\n')):
                    fields[name] = "'" + value  # Keep spreadsheet imports as text.
            writer.writerow(fields)

    _atomic_report(path, 'w', write)


def save_results(path, snapshot, scan, rows, changed):
    data = {'saved_at': datetime.now(timezone.utc).isoformat(), 'source': asdict(snapshot),
            'download_folder': str(scan.folder) if scan.folder else None, 'library': str(scan.root),
            'full_library': scan.full, 'warnings': scan.warnings, 'source_change': changed, 'counts': summary(rows), 'rows': []}
    for row in rows:
        fields = row_fields(row)
        fields['candidates'] = [dict(path=str(candidate.file.path), artist=candidate.evidence.artist,
                                     title=candidate.evidence.title, version=_detect(candidate.evidence),
                                     seconds=candidate.file.seconds, evidence=candidate.evidence.source,
                                     reason=candidate.reason, manual=candidate.manual) for candidate in row.candidates]
        data['rows'].append(fields)
    _atomic_report(path, 'w', lambda stream: json.dump(data, stream, ensure_ascii=False, indent=2))
