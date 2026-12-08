"""Read-only filename proposals and journaled, no-clobber sibling renames."""

from __future__ import annotations

from collections import Counter
from contextlib import closing
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import unicodedata

from artist_credits import normalize
from artwork_discovery import version_identity
from dj_sync_runtime import run_command
from download_metadata import mp4_tempo, write_title_metadata
from song_titles import _PLAIN_VERSION, format_title, is_version_label as is_version, split_title_dashes
from soulseek_dj_sync import quality_identity


AUDIO = {'.mp3', '.flac', '.wav', '.wave', '.aif', '.aiff', '.m4a', '.aac', '.ogg', '.opus', '.wma'}
GENERIC = set('bass bassline house music downloads download compilation compilations dubstep techno tracks audio mp3 flac various'.split())
GENERIC.update({'updated mixxx', 'mixxx', 'soulseek', 'various artists', 'unknown artist', 'unknown', 'untitled', 'tech tunes'})
JUNK = re.compile(r'\s*[\[(]\s*(?:digital media|flac|mp3|wav|aiff|lossless|web(?:-?dl)?|vinyl rip|'
                  r'\d{2,4}\s*(?:kbps|kbit/s)|\d{2}bit(?:\s+\d+(?:\.\d+)?\s*khz)?|'
                  r'(?:www\.)?[\w.-]+\.(?:com|net|org|ru))\s*[\])]', re.I)
SITE = re.compile(r'\s+(?:(?:www\.)[\w.-]+\.[a-z]{2,}|[\w.-]+\.(?:com|net|org|ru))\s*$', re.I)
NUMBER = re.compile(r'^\s*(?:\d{1,3}\s+of\s+\d{1,3}\s*[-._]\s*|\d{1,3}\s*[-.]\s+|\d{1,3}[._](?=\D)|0\d{1,2}\s+)', re.I)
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
    tag_title: str = ''
    tempo: str = ''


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


def normalize_title(value, bpm=''):
    return format_title(clean(value), bpm)[0]


def split_filename(stem, tagged_title='', bpm=''):
    stem = clean(numbered_stem(stem, tagged_title))
    tagged_title = normalize_title(tagged_title, bpm)
    if tagged_title and normalize(normalize_title(stem, bpm)) == normalize(tagged_title):
        return '', normalize_title(stem, bpm)
    parts = split_title_dashes(stem, maxsplit=1)
    if len(parts) == 2 and not is_version(normalize_title(parts[1], bpm)):
        return clean(parts[0].replace('_', ' ')), normalize_title(parts[1], bpm)
    if len(parts) == 2:
        rest = split_title_dashes(parts[1], maxsplit=1)
        if len(rest) == 2 and is_version(rest[1]):
            return clean(parts[0].replace('_', ' ')), normalize_title(parts[1], bpm)
        return '', normalize_title(stem, bpm)
    if '_' in stem and not stem.startswith('_'):
        artist, title = stem.split('_', 1)
        if title and not is_version(title.replace('_', ' ')):
            return clean(artist), normalize_title(title, bpm)
        if title and _PLAIN_VERSION.search(title.replace('_', ' ')):
            return clean(artist), normalize_title(title, bpm)
    return '', normalize_title(stem, bpm)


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
    keys = 'artist,title,album,bpm,TBPM,WM/BeatsPerMinute'
    if with_duration:
        keys += ',version,mix,remixer'
    fields = f'format_tags={keys}:stream_tags={keys}:stream=codec_type'
    if with_duration:
        fields += ',duration:format=duration'
    result = run_command(['ffprobe', '-v', 'error', '-show_entries', fields,
                          '-of', 'json', str(path)], capture_output=True, text=True, timeout=12)
    if result.returncode:
        if with_duration:
            raise ValueError('Could not read audio metadata')
        return {}
    data = json.loads(result.stdout)
    container = data.get('format') or {}
    tags = dict(container.get('tags') or {})
    stream = next((item for item in data.get('streams', []) if item.get('codec_type') == 'audio'), None)
    if stream is not None:
        tags = {**(stream.get('tags') or {}), **tags}
    if with_duration:
        if stream is None:
            raise ValueError('No readable audio stream')
        tags['duration'] = container.get('duration') or stream.get('duration') or ''
    tags = {key.casefold(): clean(value) for key, value in tags.items() if isinstance(value, str)}
    if tags.get('wm/beatsperminute') and not tags.get('bpm'):
        tags['bpm'] = tags['wm/beatsperminute']
    if path.suffix.casefold() == '.m4a' and not tags.get('bpm'):
        if tempo := mp4_tempo(path):
            tags['bpm'] = tempo
    return tags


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


def version_labels(title):
    return tuple(normalize(label) for label in re.findall(r'\(([^()]+)\)', title) if is_version(label))


def identify(path, root, metadata, history):
    local_artist, local_title, album = (metadata.get(k, '') for k in ('artist', 'title', 'album'))
    source_artist, source_title, source_path = history
    bpm = metadata.get('bpm') or metadata.get('tbpm', '')
    filename_artist, filename_title = split_filename(path.stem, local_title, bpm if not local_title else '')
    raw_artist = local_artist or source_artist
    if normalize(raw_artist) in GENERIC:
        raw_artist = source_artist if normalize(source_artist) not in GENERIC else ''
    original_artist = infer_folder(Path(source_path), album, Path(source_path).parent.parent) if source_path else ''
    artist = raw_artist or filename_artist or original_artist or infer_folder(path, album, root)
    artist = re.sub(r'\s*;\s*', ' & ', clean(artist))
    title = normalize_title(local_title or source_title) or filename_title
    if local_title and bpm and normalize_title(local_title, bpm) == filename_title:
        title = filename_title
    conflict = False
    if local_title:
        base, named, flags = version_identity(title)
        file_base, _, _ = version_identity(filename_title)
        tagged_labels, file_labels = version_labels(title), version_labels(filename_title)
        if base == file_base and file_labels:
            conflict = bool(tagged_labels and tagged_labels != file_labels)
            if conflict or (not (named or flags) and not re.search(r'\([^()]+\)$', title)):
                title = filename_title
    evidence = ('Audio tags' if local_artist and local_title else 'Download history' if source_artist or source_title
                else 'Filename' if filename_artist else 'Folder inference · review' if artist else 'Artist unknown · edit filename')
    if conflict:
        evidence = 'Conflicting version labels · review'
    return artist, title, evidence, bool((raw_artist or filename_artist) and not conflict)


def propose(path, root, metadata, history, references):
    artist, title, evidence, strong_identity = identify(path, root, metadata, history)
    referenced = path_key(path) in references
    name = safe_name(artist, title, path.suffix) if artist and title else ''
    local_title = metadata.get('title', '')
    bpm = metadata.get('bpm') or metadata.get('tbpm', '')
    clean_tag, tag_tempo = format_title(local_title)
    _, file_tempo = format_title(path.stem)
    tempo = (tag_tempo or file_tempo) if not bpm else ''
    desired_tag = clean_tag if version_labels(clean_tag) and version_labels(clean_tag) != version_labels(title) else title
    tag_title = desired_tag if (clean_tag and local_title != clean_tag
                                or bpm and title != clean_tag and normalize_title(local_title, bpm) == title
                                or tempo and not local_title) else ''
    changed = name != path.name or tag_title or tempo
    return Proposal(path, name, quality_identity(path), evidence, referenced,
                    bool(name and changed and strong_identity and not referenced),
                    tag_title=tag_title, tempo=tempo)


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


def audio_paths(target, cancel, *, onerror=None, skip_directory=None, on_directory=None, extensions=AUDIO):
    """Enumerate supported audio paths without following symlinks."""
    if target.is_file():
        return [target] if target.suffix.lower() in extensions and not target.is_symlink() else []
    files = []
    for folder, subdirs, names in os.walk(target, onerror=onerror):
        if cancel.is_set():
            break
        parent = Path(folder)
        if on_directory:
            on_directory(parent)
        if skip_directory is not None:
            subdirs[:] = [name for name in subdirs if parent / name != skip_directory]
        for name in names:
            path = parent / name
            if path.suffix.lower() in extensions and not path.is_symlink() and path.is_file():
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
            if item.name != path.name or item.tag_title or item.tempo:
                proposals.append(item)
        except (OSError, ValueError, RuntimeError) as exc:
            errors.append(f'{path.name} · {exc}')
    destinations = Counter(path_key(row.path.with_name(row.name)) for row in proposals if row.name
                           and Path(row.name).name == row.name)
    for row in proposals:
        if row.name and Path(row.name).name == row.name:
            target = row.path.with_name(row.name)
            try:
                if target.name != row.path.name:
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
            if name == source.name and not (row.tag_title or row.tempo):
                continue
            destination = source.with_name(name)
            unique = path_key(destination)
            if unique in destinations:
                raise FileExistsError(destination.name)
            if destination.name != source.name:
                available(source, destination)
            destinations.add(unique)
            entries.append({'old': str(source), 'new': str(destination), 'file': fingerprint(source), 'state': 'planned',
                            'title': row.tag_title, 'tempo': row.tempo})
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
                if row.get('title') or row.get('tempo'):
                    apply_title_edit(source, target, row, manifest, data)
                else:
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


def apply_title_edit(source, target, row, manifest, data):
    with tempfile.NamedTemporaryFile(prefix='.dj-title-', suffix=source.suffix,
                                     dir=source.parent, delete=False) as stream:
        staged = Path(stream.name)
    backup = staged.with_suffix('.bak')
    try:
        shutil.copy2(source, staged)
        write_title_metadata(staged, row['title'], row['tempo'])
        if fingerprint(source) != row['file']:
            raise ValueError('File changed during metadata preparation')
        row.update(state='moving', backup=backup.name, edited=fingerprint(staged))
        write_journal(manifest, data)
        os.link(source, backup, follow_symlinks=False)
        if source.name != target.name:
            move(source, target)
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)


def restore_title_edit(old, new, entry):
    name = entry['backup']
    if Path(name).name != name or not name.startswith('.dj-title-') or not name.endswith('.bak'):
        raise ValueError('Invalid metadata backup path')
    backup = old.with_name(name)
    if backup.is_symlink():
        raise ValueError('Symlink blocks metadata rollback')
    if exact_entry(old) and fingerprint(old) == entry['file']:
        if backup.exists():
            if fingerprint(backup) != entry['file']:
                raise ValueError('Metadata backup changed')
            # move() may have linked the original to the destination before unlinking.
            if new.name != old.name and exact_entry(new):
                if not old.samefile(new):
                    raise FileExistsError(new.name)
                new.unlink()
            backup.unlink()
        return
    if not backup.is_file() or fingerprint(backup) != entry['file']:
        raise ValueError('Original metadata backup could not be verified')
    current = new if exact_entry(new) else old
    if fingerprint(current) not in (entry['file'], entry['edited']):
        raise ValueError('Edited file changed')
    if current.name != old.name:
        move(current, old)
    backup.replace(old)


def restore(manifest, data):
    failures = []
    for entry in reversed(data['entries']):
        old, new = Path(entry['old']), Path(entry['new'])
        try:
            if not old.is_absolute() or old.parent != new.parent or new.suffix != old.suffix:
                raise ValueError('Invalid rollback paths')
            if old.is_symlink() or new.is_symlink():
                raise ValueError('Symlink blocks rollback')
            if entry['state'] == 'planned':
                continue
            if 'backup' in entry:
                restore_title_edit(old, new, entry)
            elif old.name == new.name:
                raise ValueError('Missing metadata backup record')
            elif exact_entry(new):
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
