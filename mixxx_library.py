"""Read-only access to the Mixxx 2.5 library layout (schema 39)."""
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import tempfile
from time import monotonic


@dataclass(frozen=True)
class Playlist:
    key: str
    name: str
    kind: str
    members: tuple[int, ...]


@dataclass(frozen=True)
class Library:
    playlists: dict[str, Playlist]
    tracks: dict[int, sqlite3.Row]
    cues: dict[int, list[sqlite3.Row]]
    known_tracks: frozenset[int]
    known_playlists: frozenset[str]


def locate_database(home=None):
    home = Path.home() if home is None else Path(home)
    settings = home / 'Library' / 'Application Support' / 'Mixxx'
    sandbox = home / 'Library' / 'Containers' / 'org.mixxx.mixxx' / 'Data'
    candidates = (sandbox / settings.relative_to(home), settings, home / '.mixxx',
                  home / '.local' / 'share' / 'Mixxx', home / 'AppData' / 'Local' / 'Mixxx')
    return next((folder / 'mixxxdb.sqlite' for folder in candidates
                 if (folder / 'mixxxdb.sqlite').is_file()), None)


@contextmanager
def snapshot(database):
    database = Path(database).expanduser().resolve(strict=True)
    try:
        with tempfile.TemporaryDirectory(prefix='dj-sync-mixxx-') as temp:
            copy = Path(temp) / 'snapshot.sqlite'
            with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=5)) as source:
                source.execute('PRAGMA query_only = ON')
                last_progress = monotonic()

                def progress(status, _remaining, _total):
                    nonlocal last_progress
                    if status == 0:  # SQLITE_OK, a page batch completed
                        last_progress = monotonic()
                    elif status != 101 and monotonic() - last_progress > 10:  # SQLITE_DONE
                        raise ValueError('Mixxx database is busy. Retry the snapshot when its current operation finishes.')

                with closing(sqlite3.connect(copy)) as target:
                    source.backup(target, pages=512, progress=progress, sleep=.1)
            with closing(sqlite3.connect(copy.as_uri() + '?mode=ro', uri=True)) as connection:
                connection.row_factory = sqlite3.Row
                version = connection.execute(
                    "SELECT value FROM settings WHERE name = 'mixxx.schema.version'").fetchone()
                if version is None or str(version[0]) != '39':
                    found = version[0] if version else 'unknown'
                    raise ValueError(f'Mixxx schema {found} is incompatible. This exporter supports schema 39.')
                yield connection
    except sqlite3.Error as exc:
        raise ValueError(f'Could not read the Mixxx schema 39 snapshot at {database}: {exc}') from exc


def playlists_in(connection):
    members = defaultdict(list)
    for row in connection.execute("""
        SELECT pt.playlist_id, pt.track_id FROM PlaylistTracks pt
        JOIN Playlists p ON p.id = pt.playlist_id WHERE p.hidden = 0
        ORDER BY pt.playlist_id, pt.position, pt.id
    """):
        members[f"playlist:{row['playlist_id']}"].append(row['track_id'])
    # Mixxx crates have membership only. Track ID provides a deterministic order.
    for row in connection.execute("""
        SELECT ct.crate_id, ct.track_id FROM crate_tracks ct
        JOIN crates c ON c.id = ct.crate_id WHERE c.show = 1
        ORDER BY ct.crate_id, ct.track_id
    """):
        members[f"crate:{row['crate_id']}"].append(row['track_id'])
    result = {}
    for kind, query in (
        ('playlist', 'SELECT id, name FROM Playlists WHERE hidden = 0 ORDER BY position, id'),
        ('crate', 'SELECT id, name FROM crates WHERE show = 1 ORDER BY name COLLATE NOCASE, id'),
    ):
        for row in connection.execute(query):
            key = f"{kind}:{row['id']}"
            result[key] = Playlist(key, row['name'] or f'Untitled {kind}', kind, tuple(members[key]))
    return result


def list_playlists(database):
    with snapshot(database) as connection:
        return playlists_in(connection)


def read_library(database, selected, complete=False):
    with snapshot(database) as connection:
        playlists = playlists_in(connection)
        if not complete and (set(selected) - playlists.keys()):
            raise ValueError('A selected Mixxx playlist disappeared. Refresh the playlist list and select again.')
        scoped = playlists if complete else {key: playlists[key] for key in selected}
        ids = {member for playlist in scoped.values() for member in playlist.members if member is not None}
        known = frozenset(row[0] for row in connection.execute(
            'SELECT id FROM library WHERE COALESCE(mixxx_deleted, 0) = 0'))
        columns = """
            SELECT l.id, l.datetime_added, l.artist, l.title, l.album, l.album_artist, l.genre,
                   l.composer, l.grouping, l.year, l.tracknumber, l.comment, l.duration, l.bitrate,
                   l.samplerate, l.channels, l.bpm, l.key, l.key_id, l.rating, l.color,
                   l.beats, l.beats_version, t.location AS audio, t.fs_deleted
            FROM library l LEFT JOIN track_locations t ON t.id = l.location
            WHERE COALESCE(l.mixxx_deleted, 0) = 0
        """
        cue_query = """
            SELECT id, track_id, type, position, length, hotcue, label, color FROM cues
        """
        tracks, cues = {}, defaultdict(list)
        if complete:
            tracks.update((row['id'], row) for row in connection.execute(columns + ' ORDER BY l.id'))
            for row in connection.execute(cue_query + ' ORDER BY track_id, id'):
                if row['track_id'] in tracks:
                    cues[row['track_id']].append(row)
        else:
            ordered = sorted(ids & known)
            for start in range(0, len(ordered), 500):
                batch = ordered[start:start + 500]
                slots = ','.join('?' for _ in batch)
                tracks.update((row['id'], row) for row in connection.execute(
                    columns + f' AND l.id IN ({slots}) ORDER BY l.id', batch))
                for row in connection.execute(cue_query + f' WHERE track_id IN ({slots}) ORDER BY track_id, id', batch):
                    cues[row['track_id']].append(row)
    return Library(scoped, tracks, dict(cues), known, frozenset(playlists))
