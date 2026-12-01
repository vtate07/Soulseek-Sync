"""Durable export receipts and user-confirmed Mixxx baselines."""
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import sqlite3


@dataclass
class Baseline:
    revision: int = 0
    tracks: dict = field(default_factory=dict)
    playlists: dict = field(default_factory=dict)
    reviews: dict = field(default_factory=dict)


class Manifest:
    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            version = connection.execute('PRAGMA user_version').fetchone()[0]
            if version == 0:
                connection.executescript("""
                    CREATE TABLE IF NOT EXISTS profiles (
                        library TEXT PRIMARY KEY, revision INTEGER NOT NULL, data TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS exports (
                        id TEXT PRIMARY KEY, library TEXT NOT NULL, status TEXT NOT NULL,
                        created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, completed TEXT,
                        xml TEXT NOT NULL, staging TEXT NOT NULL, data TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS exports_library_status ON exports(library, status);
                    CREATE UNIQUE INDEX IF NOT EXISTS one_pending_export ON exports(library)
                        WHERE status IN ('staged', 'pending');
                    PRAGMA user_version = 1;
                """)
            elif version != 1:
                raise ValueError(f'Unsupported Mixxx sync manifest version {version}')
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _load(connection, library):
        row = connection.execute('SELECT revision, data FROM profiles WHERE library = ?', (library,)).fetchone()
        return Baseline(row['revision'], **json.loads(row['data'])) if row else Baseline()

    @staticmethod
    def _save(connection, library, state, *, bump=True):
        data = json.dumps({'tracks': state.tracks, 'playlists': state.playlists, 'reviews': state.reviews},
                          ensure_ascii=False, allow_nan=False)
        connection.execute("""
            INSERT INTO profiles VALUES (?, ?, ?)
            ON CONFLICT(library) DO UPDATE SET revision = excluded.revision, data = excluded.data
        """, (library, state.revision + int(bump), data))

    @staticmethod
    def _pending(connection, library):
        return connection.execute(
            "SELECT * FROM exports WHERE library = ? AND status IN ('staged', 'pending')",
            (library,)).fetchone()

    def load(self, library):
        with self.connect() as connection:
            return self._load(connection, library)

    def last_confirmed_xml(self, library):
        with self.connect() as connection:
            row = connection.execute("""
                SELECT xml FROM exports WHERE library = ? AND status = 'confirmed' ORDER BY rowid DESC LIMIT 1
            """, (library,)).fetchone()
            return Path(row['xml']) if row else None

    def pending(self, library):
        with self.connect() as connection:
            row = self._pending(connection, library)
            return dict(row) if row else None

    def reserve(self, library, revision, identifier, xml, staging, data):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            if self._pending(connection, library):
                raise ValueError('An export is already pending for this Mixxx database.')
            if self._load(connection, library).revision != revision:
                raise ValueError('The sync history changed. Refresh the preview before exporting.')
            connection.execute("""
                INSERT INTO exports (id, library, status, xml, staging, data)
                VALUES (?, ?, 'staged', ?, ?, ?)
            """, (identifier, library, str(xml), str(staging),
                  json.dumps(data, ensure_ascii=False, allow_nan=False)))

    def publish(self, library, identifier, publish_files):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = self._pending(connection, library)
            if not row or row['id'] != identifier:
                raise ValueError('This export is no longer pending.')
            if row['status'] == 'staged':
                publish_files(row, json.loads(row['data']))
                connection.execute("UPDATE exports SET status = 'pending' WHERE id = ?", (identifier,))
            return Path(row['xml'])

    def complete(self, library, identifier):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = self._pending(connection, library)
            if not row or row['id'] != identifier or row['status'] != 'pending':
                raise ValueError('Publish the pending export before confirming the import.')
            data = json.loads(row['data'])
            xml = Path(row['xml'])
            if hashlib.sha256(xml.read_bytes()).hexdigest() != data['xml_hash']:
                raise ValueError('The pending XML has changed. Verify the export before confirming.')
            state = self._load(connection, library)
            state.tracks.update(data['tracks'])
            state.playlists.update(data['playlists'])
            self._save(connection, library, state)
            connection.execute("""
                UPDATE exports SET status = 'confirmed', completed = CURRENT_TIMESTAMP WHERE id = ?
            """, (identifier,))

    def discard(self, library, identifier):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = self._pending(connection, library)
            if not row or row['id'] != identifier:
                raise ValueError('This export is no longer pending.')
            connection.execute("UPDATE exports SET status = 'discarded' WHERE id = ?", (identifier,))

    def set_review(self, library, key, value):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            state = self._load(connection, library)
            state.reviews[key] = value
            self._save(connection, library, state, bump=False)

    def reconcile(self, library, revision, track_id, source):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            if self._pending(connection, library):
                raise ValueError('Resolve the pending export before reconciling a path.')
            state = self._load(connection, library)
            if state.revision != revision or track_id not in state.tracks:
                raise ValueError('Refresh the preview before reconciling this track.')
            previous = state.tracks[track_id]
            for key in ('source_id', 'added', 'path', 'media'):
                previous[key] = source[key]
            previous['target'] = {'path': source['path'], 'media': source['media']}
            self._save(connection, library, state)

    def pilot_ready(self):
        """An imported five-track initial playlist followed by confirmed cue updates."""
        with self.connect() as connection:
            eligible = {}
            for row in connection.execute("""
                SELECT library, data FROM exports WHERE status = 'confirmed' ORDER BY rowid
            """):
                data = json.loads(row['data'])
                if data['mode'] == 'Initial Export' and len(data['tracks']) == 5:
                    ids = set(data['tracks'])
                    if any(set(playlist['members']) == ids for playlist in data['playlists'].values()):
                        eligible.setdefault(row['library'], []).append(ids)
                if data['mode'] == 'Sync Changes' and data['cue_updates'] and not data['grid_updates']:
                    changed = set(data['tracks'])
                    if any(changed <= ids for ids in eligible.get(row['library'], ())):
                        return True
        return False
