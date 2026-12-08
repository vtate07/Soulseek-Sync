"""Read-only path reference checks for the duplicate review confirmation."""

from contextlib import closing
from pathlib import Path
import os
import sqlite3
import sys
import unicodedata
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree


def path_key(path):
    value = unicodedata.normalize('NFC', os.path.realpath(path))
    return value.casefold() if sys.platform in ('darwin', 'win32') else value


def local_path(value, folder):
    if value.startswith('file:'):
        url = urlsplit(value)
        if url.netloc not in ('', 'localhost'):
            return None
        value = unquote(url.path)
        if sys.platform == 'win32' and len(value) > 2 and value[2] == ':':
            value = value[1:]
    elif '://' in value:
        return None
    path = Path(value).expanduser()
    return path if path.is_absolute() else folder / path


def mixxx_databases(config, home):
    settings = config.get('mixxx_rekordbox', {})
    mixxx_dirs = (
        home / 'Library/Containers/org.mixxx.mixxx/Data/Library/Application Support/Mixxx',
        home / 'Library/Application Support/Mixxx',
        home / '.mixxx',
        home / '.local/share/Mixxx',
        home / 'AppData/Local/Mixxx',
    )
    databases = {folder / 'mixxxdb.sqlite' for folder in mixxx_dirs}
    if settings.get('database'):
        databases.add(Path(settings['database']).expanduser())
    return sorted(databases)


def find_references(path, root, config, *, home=None, include_mixxx=True):
    """Query known Mixxx locations, nearby playlists and configured Rekordbox XML."""
    home = Path.home() if home is None else Path(home)
    target = path_key(path)
    matches, warnings = [], []
    settings = config.get('mixxx_rekordbox', {})
    for database in mixxx_databases(config, home) if include_mixxx else ():
        try:
            if not database.is_file():
                continue
            # Immutable read-only mode cannot create SQLite WAL/SHM sidecars.
            # It may lag uncheckpointed changes in a running DJ application.
            with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro&immutable=1',
                                         uri=True, timeout=3)) as db:
                for (location,) in db.execute(
                        'SELECT t.location FROM track_locations t JOIN library l ON l.location=t.id '
                        'WHERE COALESCE(l.mixxx_deleted, 0)=0'):
                    if location and path_key(location) == target:
                        matches.append(f'Mixxx library · {database}')
                        break
        except (OSError, sqlite3.Error) as exc:
            warnings.append(f'Could not read Mixxx references at {database}: {exc}')
    files = {root / 'rekordbox.xml', root / 'Rekordbox.xml',
             home / 'Library/Pioneer/rekordbox/rekordbox.xml'}
    if settings.get('output'):
        output = Path(settings['output']).expanduser()
        files.update((output / 'rekordbox.xml', output / 'latest' / 'rekordbox.xml'))
    for folder, _, names in os.walk(root, onerror=lambda exc: warnings.append(str(exc))):
        files.update(Path(folder, name) for name in names
                     if name.casefold().endswith(('.m3u', '.m3u8')) or name.casefold() == 'rekordbox.xml')
    seen = set()
    for file in sorted(files):
        try:
            key = path_key(file)
            if key in seen or not file.is_file():
                continue
            seen.add(key)
            if file.suffix.casefold() == '.xml':
                with file.open('rb') as stream:
                    for _, track in ElementTree.iterparse(stream, events=('end',)):
                        value = track.get('Location') or ''
                        track.clear()
                        reference = local_path(value, file.parent) if value else None
                        if reference and path_key(reference) == target:
                            matches.append(f'Rekordbox XML · {file}')
                            break
            else:
                with file.open(encoding='utf-8-sig', errors='replace') as stream:
                    for line in stream:
                        line = line.strip()
                        reference = local_path(line, file.parent) if line and not line.startswith('#') else None
                        if reference and path_key(reference) == target:
                            matches.append(f'Playlist · {file}')
                            break
        except (OSError, ValueError, ElementTree.ParseError) as exc:
            warnings.append(f'Could not read references at {file}: {exc}')
    return matches, warnings
