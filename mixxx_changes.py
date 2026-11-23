"""Compare a selected Mixxx snapshot with the last confirmed import."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from mixxx_library import read_library
from mixxx_metadata import Track, content_signature, fingerprint, normalize_track


INITIAL = 'Initial Export'
SYNC = 'Sync Changes'
REVIEW_STATES = ('Unchecked', 'Needs Review', 'Manually Verified')


@dataclass
class TrackChange:
    id: str
    track: Track
    previous: dict | None
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    blocked: bool = False
    can_reconcile: bool = False
    grid_changed: bool = False
    metadata_changed: bool = False
    cues_changed: bool = False
    unsupported_updates: bool = False
    cue_updates: dict = field(default_factory=dict)
    target: dict | None = None

    @property
    def automatic(self):
        return not self.blocked and (self.previous is None or bool(self.cue_updates))

    @property
    def can_export_grid(self):
        return (not self.blocked and self.previous is not None and self.grid_changed
                and self.track.grid['kind'] == 'fixed')


@dataclass
class PlaylistChange:
    key: str
    name: str
    kind: str
    members: list[str]
    reason: str
    blocked: bool

    def as_state(self):
        return {'name': self.name, 'kind': self.kind, 'members': self.members}


@dataclass
class Preview:
    mode: str
    revision: int
    tracks: dict[str, TrackChange]
    playlists: dict[str, PlaylistChange]
    reviews: dict
    removed_tracks: list
    warnings: list

    def counts(self):
        rows = list(self.tracks.values())
        return {
            'New tracks': sum(row.previous is None for row in rows),
            'New playlists': sum(row.reason == 'New playlist' for row in self.playlists.values()),
            'Updated playlists': sum(row.reason not in ('New playlist', 'Unchanged')
                                     for row in self.playlists.values()),
            'Updated cues': sum(row.cues_changed for row in rows),
            'Updated metadata': sum(row.metadata_changed for row in rows),
            'Beatgrid changes': sum(row.grid_changed for row in rows),
            'Missing audio': sum(row.track.media is None for row in rows) + len(self.removed_tracks),
            'Unsupported metadata': sum(bool(row.track.unsupported or row.metadata_changed or row.unsupported_updates)
                                        for row in rows),
            'Unchanged tracks': sum(row.previous is not None and not row.reasons for row in rows),
        }

    def review_status(self, change):
        saved = self.reviews.get(change.id, {})
        if saved.get('state') == 'Manually Verified' and saved.get('version') != review_version(change.track):
            return 'Needs Review'
        return saved.get('state', 'Unchecked')


def review_version(track):
    media = track.media
    return [track.grid, track.bpm, track.path, media]


def compare_track(identifier, track, previous, mode):
    change = TrackChange(identifier, track, previous, warnings=list(track.warnings))
    change.blocked = track.media is None
    if previous is None:
        change.reasons.append('New track')
        if any(mark['num'] == -1 or mark['type'] == 4 for mark in track.marks.values()):
            change.warnings.append('Memory cues and saved loops are formatted for initial import; verify in Rekordbox')
        return change

    if mode == INITIAL:
        change.blocked = True
        change.reasons.append('Already confirmed; use Sync Changes')
        return change

    previous_media = previous['media']
    target = previous['target']
    if track.media is None:
        change.reasons.append('Unavailable audio')
    elif track.path != previous['path'] or track.media['resolved'] != previous_media['resolved']:
        change.reasons.append('Audio relocated')
        change.warnings.append('Relocate the existing Collection entry and verify its path before syncing')
        change.can_reconcile = True
        if content_signature(track.media) != content_signature(previous_media):
            change.warnings.append('Audio content also differs at the new location')
    elif track.media['stat'] != previous_media['stat'] or track.media['sample'] != previous_media['sample']:
        change.reasons.append('Audio file replaced or changed')
        change.warnings.append('Review the waveform, cues and grid in Rekordbox before syncing this audio')
        change.can_reconcile = True
    else:
        try:
            actual = track.media if target['path'] == track.path else fingerprint(target['path'], target['media'])
            if actual != target['media']:
                raise OSError('The audio at the confirmed Rekordbox path changed')
            change.target = target
        except (OSError, RuntimeError, ValueError) as exc:
            change.reasons.append('Confirmed export audio changed or is unavailable')
            change.warnings.append(f'{exc}. Verify the Collection path manually.')
            change.can_reconcile = True
    change.blocked |= change.can_reconcile
    change.grid_changed = track.grid != previous['grid']
    if change.grid_changed:
        change.reasons.append('Beatgrid Changed — Review Required')
        change.warnings.append('Replacing a grid may overwrite Rekordbox corrections; replacement requires manual verification')
    if track.bpm != previous['bpm']:
        change.metadata_changed = True
        change.reasons.append('BPM changed')
        change.warnings.append('Existing-track BPM changes require manual verification')
    changed_tags = sorted(key for key in previous['tags'].keys() | track.tags.keys()
                          if track.tags.get(key) != previous['tags'].get(key))
    if changed_tags:
        change.metadata_changed = True
        fields = ', '.join(changed_tags)
        change.reasons.append(f'Metadata changed ({fields})')
        change.warnings.append(f'Existing-track metadata changes require manual editing or validation ({fields})')

    for key, old in previous['marks'].items():
        if key not in track.marks:
            slot = f'hot cue {chr(65 + old["num"])}' if old['num'] >= 0 else 'memory cue or loop'
            change.cues_changed = True
            change.unsupported_updates = True
            change.reasons.append(f'Deleted {slot}')
            change.warnings.append(f'Deleting {slot} via XML is unverified; check or remove it in Rekordbox after cue imports')
    for key, mark in track.marks.items():
        old = previous['marks'].get(key)
        if mark == old:
            continue
        change.cues_changed = True
        if mark['num'] == -1 or mark['type'] == 4 or (old and old['type'] == 4):
            change.unsupported_updates = True
            change.reasons.append('Saved loop or memory cue changed')
            change.warnings.append('Existing-track loop and memory cue changes require manual verification')
            continue
        slot = chr(65 + mark['num'])
        if old is None or mark['start'] != old['start']:
            change.reasons.append(f'Hot cue {slot} {"added" if old is None else "moved"}')
            if old is None:
                change.cue_updates[key] = {**mark, 'label': '', 'color': None}
            else:
                change.cue_updates[key] = {**old, 'start': mark['start']}
        if ((mark['label'], mark['color']) !=
                ((old['label'], old['color']) if old else ('', None))):
            change.unsupported_updates = True
            change.reasons.append(f'Hot cue {slot} label or color changed')
            change.warnings.append(f'Existing-track label and color updates for hot cue {slot} require manual verification')
    change.reasons = list(dict.fromkeys(change.reasons))
    change.warnings = list(dict.fromkeys(change.warnings))
    return change


def preview_changes(database, selected, complete, baseline, mode):
    library = read_library(database, selected, complete)
    before = baseline.tracks
    by_source, by_path, by_inode, by_content = (defaultdict(set) for _ in range(4))
    by_row = defaultdict(set)
    for identifier, old in before.items():
        by_source[(old['source_id'], old['added'])].add(identifier)
        by_row[old['source_id']].add(identifier)
        for path in (old['path'], old['media']['resolved'], old['target']['path'], old['target']['media']['resolved']):
            by_path[path].add(identifier)
        for media in (old['media'], old['target']['media']):
            by_inode[tuple(media['stat'][:2])].add(identifier)
        by_content[content_signature(old['media'])].add(identifier)

    tracks, matches, physical = {}, {}, defaultdict(list)
    for source_id, row in library.tracks.items():
        same = by_source[(source_id, str(row['datetime_added'] or ''))]
        old_media = before[next(iter(same))]['media'] if len(same) == 1 else None
        track = normalize_track(row, library.cues.get(source_id, ()), old_media)
        inferred = set(by_path.get(track.path, ()))
        if track.media:
            inferred.update(by_path.get(track.media['resolved'], ()))
            inode = tuple(track.media['stat'][:2])
            physical[inode].append(source_id)
            inferred.update(by_inode.get(inode, ()))
            if not same and not inferred:
                inferred.update(identifier for identifier in by_content.get(content_signature(track.media), ())
                                if not Path(before[identifier]['path']).is_file())
        matches[source_id] = same | inferred | by_row[source_id]
        tracks[source_id] = track

    reserved = set(before)
    used_existing = defaultdict(list)
    for source_id, candidates in matches.items():
        if len(candidates) == 1:
            used_existing[next(iter(candidates))].append(source_id)
    next_id = 1
    mapped, changes = {}, {}
    for source_id, track in tracks.items():
        candidates = matches[source_id]
        identifier = next(iter(candidates)) if len(candidates) == 1 else None
        ambiguous = len(candidates) > 1 or (identifier and len(used_existing[identifier]) > 1)
        duplicate = track.media and len(physical[tuple(track.media['stat'][:2])]) > 1
        if identifier is None or ambiguous:
            if str(source_id) not in reserved and 0 < source_id <= 2147483647:
                identifier = str(source_id)
            else:
                while str(next_id) in reserved or next_id in tracks:
                    next_id += 1
                identifier = str(next_id)
            reserved.add(identifier)
        mapped[source_id] = identifier
        change = compare_track(identifier, track, before.get(identifier), mode)
        if ambiguous or duplicate:
            change.blocked = True
            change.can_reconcile = False
            change.reasons.append('Ambiguous file identity')
            change.warnings.append('Multiple Mixxx rows or previously exported tracks match this audio; resolve duplicates first')
        if track.media is None and 'Unavailable audio' not in change.reasons:
            change.reasons.append('Unavailable audio')
        changes[identifier] = change

    warnings, playlists = [], {}
    for key, item in library.playlists.items():
        ids = [mapped[member] for member in item.members if member in mapped]
        blocked = len(ids) != len(item.members) or any(changes[i].blocked for i in ids)
        proposed = PlaylistChange(key, item.name, item.kind, ids, 'New playlist', blocked)
        old = baseline.playlists.get(key)
        if old:
            if old == proposed.as_state() and not blocked:
                proposed.reason = 'Unchanged'
            elif old['name'] != item.name:
                proposed.reason = 'Playlist renamed'
            elif sorted(old['members']) == sorted(ids):
                proposed.reason = 'Playlist reordered' if old['members'] != ids else 'Playlist audio unavailable'
            else:
                proposed.reason = 'Playlist membership changed'
        if blocked:
            warnings.append(f'{item.name}: playlist withheld because at least one entry needs attention')
        playlists[key] = proposed
    for key in sorted(baseline.playlists.keys() - library.known_playlists):
        warnings.append(f'{baseline.playlists[key]["name"]}: no longer visible in Mixxx; remove manually in Rekordbox if desired')

    scoped_previous = set(before) if complete else {
        identifier for key in selected if key in baseline.playlists
        for identifier in baseline.playlists[key]['members']
    }
    removed = [f'{before[i]["tags"].get("Name", Path(before[i]["path"]).name)}: removed or hidden in Mixxx'
               for i in sorted(scoped_previous - changes.keys())
               if i in before and before[i]['source_id'] not in library.known_tracks]
    return Preview(mode, baseline.revision, changes, playlists, baseline.reviews, removed, warnings)
