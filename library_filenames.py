"""Read-only filename proposals and journaled, no-clobber sibling renames."""

from __future__ import annotations

from collections import Counter
from contextlib import closing
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
import unicodedata

from artist_credits import normalize
from artwork_discovery import version_identity
from dj_sync_runtime import run_command
from song_titles import _version_suffix
from soulseek_dj_sync import quality_identity


AUDIO = {'.mp3', '.flac', '.wav', '.wave', '.aif', '.aiff', '.m4a', '.aac', '.ogg', '.opus', '.wma'}
GENERIC = set('bass bassline house music downloads download compilation compilations dubstep techno tracks audio mp3 flac various'.split())
GENERIC.update({'updated mixxx', 'mixxx', 'soulseek', 'various artists', 'unknown artist', 'unknown', 'untitled', 'tech tunes'})
JUNK = re.compile(r'\s*[\[(]\s*(?:digital media|flac|mp3|wav|aiff|lossless|web(?:-?dl)?|vinyl rip|'
                  r'\d{2,4}\s*(?:kbps|kbit/s)|\d{2}bit(?:\s+\d+(?:\.\d+)?\s*khz)?|'
                  r'(?:www\.)?[\w.-]+\.(?:com|net|org|ru))\s*[\])]', re.I)
SITE = re.compile(r'\s+(?:(?:www\.)[\w.-]+\.[a-z]{2,}|[\w.-]+\.(?:com|net|org|ru))\s*$', re.I)
NUMBER = re.compile(r'^\s*(?:\d{1,3}\s+of\s+\d{1,3}\s*[-._]\s*|\d{1,3}\s*[-.]\s+|\d{1,3}[._](?=\D)|0\d{1,2}\s+)', re.I)
SEP = re.compile(r'\s+[-–—]\s+')
VARIANT = re.compile(r'\b(?:mix|remix|edit|version|bootleg|vip|instrumental|dub|remaster(?:ed)?|'
                     r'rework|flip|refix|a\s*cappella|live|demo)\b', re.I)
EXPLICIT_TAIL = re.compile(r'\s+((?:(?:original|extended|radio|club|dub|single|instrumental|alternate|'
                           r'clean|explicit|acoustic|live)\s+)(?:mix|edit|version)|VIP|Instrumental)$', re.I)
INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED = re.compile(r'^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', re.I)
RENAME_LOCK = threading.Lock()


@dataclass
class Proposal:
    path: Path
    name: str
    identity: str
    evidence: str
    referenced: bool
    safe_default: bool
    issue: str = ''


def clean(value):
    previous = None
    while value != previous:
        previous = value
        value = SITE.sub('', JUNK.sub('', value)).strip()
    return ' '.join(value.split())


def numbered_stem(stem, tagged_title=''):
    if tagged_title and normalize(stem) == normalize(tagged_title):
        return stem
    return NUMBER.sub('', stem, count=1).strip()


def normalize_title(value):
    value = clean(value.replace('_', ' '))
    if not value:
        return ''
    pieces = SEP.split(value)
    if len(pieces) > 1 and is_version(pieces[-1]):
        value = ' - '.join(pieces[:-1]) + f' ({pieces[-1]})'
    value = re.sub(r'\[([^\[\]]+)\]', lambda m: '(' + m[1].strip() + ')' if is_version(m[1]) else m[0], value)
    tail = EXPLICIT_TAIL.search(value)
    if tail:
        value = value[:tail.start()] + f' ({tail[1]})'
    return value.strip()


def is_version(value):
    return bool(VARIANT.search(value) and (_version_suffix(value) is not None or
                re.search(r'\b(?:version|bootleg|vip|instrumental|flip|refix|live|demo)$', value, re.I)))


def split_filename(stem, tagged_title=''):
    stem = clean(numbered_stem(stem, tagged_title))
    if tagged_title and normalize(normalize_title(stem)) == normalize(normalize_title(tagged_title)):
        return '', normalize_title(stem)
    parts = SEP.split(stem, maxsplit=1)
    if len(parts) == 2 and not is_version(parts[1]):
        return clean(parts[0].replace('_', ' ')), normalize_title(parts[1])
    if len(parts) == 2:
        rest = SEP.split(parts[1], maxsplit=1)
        if len(rest) == 2 and is_version(rest[1]):
            return clean(parts[0].replace('_', ' ')), normalize_title(parts[1])
        return '', normalize_title(stem)
    if '_' in stem and not stem.startswith('_'):
        artist, title = stem.split('_', 1)
        if title and not is_version(title.replace('_', ' ')):
            return clean(artist), normalize_title(title)
        if title and EXPLICIT_TAIL.search(title.replace('_', ' ')):
            return clean(artist), normalize_title(title)
    return '', normalize_title(stem)


def infer_folder(path, album, root):
    parent = path.parent
    if (parent != root and parent.parent != root and parent.parent != parent and
            ((album and normalize(album) == normalize(parent.name)) or NUMBER.match(path.stem))):
        parent = parent.parent
    candidate = clean(parent.name.replace('_', ' '))
    key = normalize(candidate)
    if not key or key in GENERIC or len(key) < 2 or key.isdigit() or re.search(
            r'\b(?:playlist|collection|compilation|downloads?|disc\s*\d+|cd\s*\d+|'
            r'unknown|various|music|backup|library|best of|essential|bootlegs|singles)\b', key):
        return ''
    return candidate


def read_tags(path, *, with_duration=False):
    fields = 'format_tags=artist,title,album'
    if with_duration:
        fields += (',version,mix,remixer:format=duration:stream=duration,codec_type:'
                   'stream_tags=artist,title,album,version,mix,remixer')
    result = run_command(['ffprobe', '-v', 'error', '-show_entries', fields,
                          '-of', 'json', str(path)], capture_output=True, text=True, timeout=12)
    if result.returncode:
        if with_duration:
            raise ValueError('Could not read audio metadata')
        return {}
    data = json.loads(result.stdout)
    container = data.get('format') or {}
    tags = dict(container.get('tags') or {})
    if with_duration:
        stream = next((item for item in data.get('streams', []) if item.get('codec_type') == 'audio'), None)
        if stream is None:
            raise ValueError('No readable audio stream')
        tags = {**(stream.get('tags') or {}), **tags}
        tags['duration'] = container.get('duration') or stream.get('duration') or ''
    return {key.casefold(): clean(value) for key, value in tags.items() if isinstance(value, str)}


def read_history(database, paths):
    remaining = set(map(str, paths))
    result = {}
    if database and Path(database).is_file():
        try:
            with closing(sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
                for path, artist, title, source in db.execute(
                        "SELECT output_file, source_artist, source_title, source_file FROM events WHERE "
                        "status IN ('PASS_BASIC_SCREEN','REVIEW_SPECTRUM','EXTENDED_UPGRADED',"
                        "'EXTENDED_DOWNLOADED','NORMAL_FALLBACK','EXTENDED_EXISTING') ORDER BY id DESC"):
                    if path in remaining:
                        result[path] = (artist or '', title or '', source or '')
                        remaining.remove(path)
                    if not remaining:
                        break
        except sqlite3.Error:
            pass
    return result


def safe_name(artist, title, extension):
    artist = INVALID.sub(lambda m: {'/': '∕', ':': '꞉', '?': '？'}.get(m[0], ' '), artist)
    title = INVALID.sub(lambda m: {'/': '∕', ':': '꞉', '?': '？'}.get(m[0], ' '), title)
    return f'{" ".join(artist.split())} - {" ".join(title.split()).rstrip(". ")}{extension}'


def identify(path, root, metadata, history):
    local_artist, local_title, album = (metadata.get(k, '') for k in ('artist', 'title', 'album'))
    source_artist, source_title, source_path = history
    filename_artist, filename_title = split_filename(path.stem, local_title)
    raw_artist = local_artist or source_artist
    if normalize(raw_artist) in GENERIC:
        raw_artist = source_artist if normalize(source_artist) not in GENERIC else ''
    original_artist = infer_folder(Path(source_path), album, Path(source_path).parent.parent) if source_path else ''
    artist = raw_artist or filename_artist or original_artist or infer_folder(path, album, root)
    artist = re.sub(r'\s*;\s*', ' & ', clean(artist))
    title = normalize_title(local_title or source_title) or filename_title
    # Preserve explicit version evidence from the filename only when the base
    # title agrees and the tags do not already specify a different version.
    if local_title:
        base, named, flags = version_identity(title)
        file_base, _, _ = version_identity(filename_title)
        if (base == file_base and not (named or flags)
                and not re.search(r'\([^()]+\)$', title)
                and any(is_version(label) for label in re.findall(r'\(([^()]+)\)', filename_title))):
            title = filename_title
    evidence = ('Audio tags' if local_artist and local_title else 'Download history' if source_artist or source_title
                else 'Filename' if filename_artist else 'Folder inference · review' if artist else 'Artist unknown · edit filename')
    return artist, title, evidence, bool(raw_artist or filename_artist)


def propose(path, root, metadata, history, references):
    artist, title, evidence, strong_identity = identify(path, root, metadata, history)
    referenced = path_key(path) in references
    name = safe_name(artist, title, path.suffix) if artist and title else ''
    return Proposal(path, name, quality_identity(path), evidence, referenced,
                    bool(name and name != path.name and strong_identity and not referenced))


def mixxx_databases(home=None):
    home = Path(home) if home else Path.home()
    bases = [home / '.mixxx', home / '.local/share/mixxx', home / '.config/mixxx',
             home / 'Library/Application Support/Mixxx', home / 'Library/Containers/org.mixxx.mixxx/Data/Library/Application Support/Mixxx']
    bases.extend(Path(os.environ[key]) / 'Mixxx' for key in ('LOCALAPPDATA', 'APPDATA', 'XDG_DATA_HOME') if os.environ.get(key))
    return [base / 'mixxxdb.sqlite' for base in bases if (base / 'mixxxdb.sqlite').is_file()]


def path_key(path):
    return unicodedata.normalize('NFC', str(Path(path).expanduser().resolve())).casefold()


def mixxx_references(databases):
    references, errors = set(), []
    for filename in databases:
        try:
            with closing(sqlite3.connect(Path(filename).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
                for (path,) in db.execute('SELECT location FROM track_locations'):
                    if path:
                        references.add(path_key(path))
        except (OSError, sqlite3.Error) as exc:
            errors.append(f'{filename} · {exc}')
    return references, errors


def audio_paths(target, cancel, *, onerror=None, skip_directory=None):
    """Enumerate supported audio paths without following symlinks."""
    if target.is_file():
        return [target] if target.suffix.lower() in AUDIO and not target.is_symlink() else []
    files = []
    for folder, subdirs, names in os.walk(target, onerror=onerror):
        if cancel.is_set():
            break
        parent = Path(folder)
        if skip_directory is not None:
            subdirs[:] = [name for name in subdirs if parent / name != skip_directory]
        for name in names:
            path = parent / name
            if path.suffix.lower() in AUDIO and not path.is_symlink() and path.is_file():
                files.append(path)
    return sorted(files)


def scan(target, database, references, cancel):
    files = audio_paths(target, cancel)
    root = target.parent.parent if target.is_file() else target
    history = read_history(database, files)
    proposals, errors = [], []
    for path in files:
        if cancel.is_set():
            break
        try:
            item = propose(path, root, read_tags(path), history.get(str(path), ('', '', '')), references)
            if item.name != path.name:
                proposals.append(item)
        except (OSError, ValueError, RuntimeError) as exc:
            errors.append(f'{path.name} · {exc}')
    destinations = Counter(path_key(row.path.with_name(row.name)) for row in proposals if row.name
                           and Path(row.name).name == row.name)
    for row in proposals:
        if row.name and Path(row.name).name == row.name:
            target = row.path.with_name(row.name)
            try:
                available(row.path, target)
                if destinations[path_key(target)] > 1:
                    raise FileExistsError(target.name)
            except OSError as exc:
                row.issue = 'Destination collision' if isinstance(exc, FileExistsError) else str(exc)
                row.safe_default = False
    return proposals, errors


def fingerprint(path):
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def write_journal(path, data):
    with tempfile.NamedTemporaryFile('w', dir=path.parent, prefix='.journal-', delete=False,
                                     encoding='utf-8') as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def exact_entry(path):
    name = unicodedata.normalize('NFC', path.name)
    return any(unicodedata.normalize('NFC', entry) == name for entry in os.listdir(path.parent))


def available(source, destination):
    if destination.is_symlink():
        raise FileExistsError(destination.name)
    if destination.exists() and (exact_entry(destination) or not source.samefile(destination)):
        raise FileExistsError(destination.name)


def move(source, destination):
    available(source, destination)
    if destination.exists():
        # Case-only rename on a case-insensitive volume. The two spellings
        # currently resolve to this same directory entry.
        source.rename(destination)
    else:
        os.link(source, destination, follow_symlinks=False)
        try:
            source.unlink()
        except OSError:
            if source.exists() and destination.samefile(source):
                destination.unlink()
            raise


def apply(proposals, directory, references, *, allow_referenced=False):
    """Validate the complete batch before journaling or moving any file."""
    with RENAME_LOCK:
        entries, destinations = [], set()
        for row in proposals:
            source = row.path
            name = row.name
            if (not name or name != Path(name).name or INVALID.search(name) or RESERVED.match(name)
                    or name.endswith((' ', '.')) or name in ('.', '..')
                    or len(name.encode('utf-8')) > 255 or Path(name).suffix != source.suffix):
                raise ValueError(f'Invalid filename or changed extension · {name}')
            if source.is_symlink() or source.resolve() != source or quality_identity(source) != row.identity:
                raise ValueError(f'File changed since preview · {source.name}')
            if (row.referenced or path_key(source) in references) and not allow_referenced:
                raise ValueError(f'Mixxx references this file · {source.name}')
            if name == source.name:
                continue
            destination = source.with_name(name)
            unique = path_key(destination)
            if unique in destinations:
                raise FileExistsError(destination.name)
            available(source, destination)
            destinations.add(unique)
            entries.append({'old': str(source), 'new': str(destination), 'file': fingerprint(source), 'state': 'planned'})
        if not entries:
            raise ValueError('Select at least one changed filename.')
        directory.mkdir(parents=True, exist_ok=True)
        manifest = directory / f'rename-{time.time_ns()}.json'
        data = {'version': 1, 'entries': entries}
        write_journal(manifest, data)
        try:
            for row in entries:
                source, target = Path(row['old']), Path(row['new'])
                if source.is_symlink() or fingerprint(source) != row['file']:
                    raise ValueError(f'File changed during rename · {source.name}')
                row['state'] = 'moving'
                write_journal(manifest, data)
                move(source, target)
                row['state'] = 'renamed'
                write_journal(manifest, data)
        except Exception as exc:
            failures = restore(manifest, data)
            suffix = f' · Rollback errors: {" · ".join(failures)}' if failures else ' · All completed changes were rolled back.'
            raise RuntimeError(str(exc) + suffix) from exc
        return manifest


def restore(manifest, data):
    failures = []
    for entry in reversed(data['entries']):
        old, new = Path(entry['old']), Path(entry['new'])
        try:
            if not old.is_absolute() or old.parent != new.parent or new.suffix != old.suffix or old == new:
                raise ValueError('Invalid rollback paths')
            if old.is_symlink() or new.is_symlink():
                raise ValueError('Symlink blocks rollback')
            if entry['state'] == 'planned':
                continue
            if exact_entry(new):
                if fingerprint(new) != entry['file']:
                    raise ValueError('Renamed file changed')
                if exact_entry(old):
                    if not old.samefile(new):
                        raise FileExistsError(old.name)
                    new.unlink()
                else:
                    move(new, old)
            elif not exact_entry(old) or fingerprint(old) != entry['file']:
                raise ValueError('Original and renamed file could not be verified')
            entry['state'] = 'restored'
            write_journal(manifest, data)
        except (OSError, ValueError) as exc:
            failures.append(f'{new.name} · {exc}')
    return failures


def undo(manifest, references, *, allow_referenced=False):
    with RENAME_LOCK:
        data = json.loads(manifest.read_text(encoding='utf-8'))
        if data.get('version') != 1:
            raise ValueError('Unsupported rename manifest.')
        if not allow_referenced and any(path_key(entry['new']) in references for entry in data['entries']):
            raise ValueError('Mixxx references a renamed file. Review the relink warning before undoing.')
        return restore(manifest, data)
