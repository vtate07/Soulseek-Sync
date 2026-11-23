"""Plan, stage, verify and publish explicitly requested Rekordbox exports."""
from datetime import datetime
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from uuid import uuid4

from mixxx_metadata import fingerprint
from rekordbox_xml import build_xml, validate_xml


def library_key(database):
    return str(Path(database).expanduser().resolve())


def file_hash(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def verified_copy(source, destination, media):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == 'darwin':
        result = subprocess.run(['/usr/bin/ditto', '--rsrc', '--extattr', '--acl', str(source), str(destination)],
                                capture_output=True, text=True, check=False)
        if result.returncode:
            raise OSError(f'Failed to copy {source.name}: {result.stderr.strip()}')
    else:
        shutil.copy2(source, destination)
    source_info, copied_info = source.stat(), destination.stat()
    if (source_info.st_size != copied_info.st_size
            or stat.S_IMODE(source_info.st_mode) != stat.S_IMODE(copied_info.st_mode)
            or abs(source_info.st_mtime_ns - copied_info.st_mtime_ns) >= 1000
            or file_hash(source) != file_hash(destination) or fingerprint(source, media) != media):
        raise OSError(f'Audio copy verification failed: {source}')
    return fingerprint(destination)


def check_selection(preview, tracks, playlists, grids):
    tracks, playlists, grids = set(tracks), set(playlists), set(grids)
    if not tracks and not playlists and not grids:
        raise ValueError('Select at least one available track change or playlist to export.')
    if any(identifier not in preview.tracks or not preview.tracks[identifier].automatic for identifier in tracks):
        raise ValueError('A selected track change is blocked or requires manual review.')
    if any(identifier not in preview.tracks or not preview.tracks[identifier].can_export_grid for identifier in grids):
        raise ValueError('Only a reviewed replacement for a supported fixed grid can be exported.')
    for key in playlists:
        item = preview.playlists.get(key)
        if not item or item.blocked or item.reason == 'Unchanged':
            raise ValueError('A selected playlist is unavailable or unchanged.')
        if any(i not in tracks and preview.tracks[i].previous is None for i in item.members):
            raise ValueError(f'Select all new tracks in “{item.name}” or deselect that playlist.')
    return tracks, playlists, grids


def import_notes(preview, plan_tracks, selected_tracks, approved_grids, playlist_state):
    lines = [f'Mixxx → Rekordbox · {preview.mode}', '',
             'Import the following tracks via rekordbox xml → All Tracks → Import To Collection. '
             'Match by filename or path. Keep BPM/Grid analysis disabled.', '',
             'Fixed grids use the Mixxx anchor as beat 1 in 4/4. Verify downbeats by ear.', '']
    for identifier, entry in plan_tracks.items():
        change = preview.tracks[identifier]
        if change.previous is None:
            action = 'New Collection track'
        elif identifier in approved_grids:
            action = ('Experimental grid replacement and cue update' if identifier in selected_tracks
                      else 'Experimental grid replacement')
        elif identifier in selected_tracks:
            action = 'Existing Collection track · hot cue update'
        else:
            continue
        lines += [f'{action} · {change.track.label}', entry['path']]
    if playlist_state:
        lines += ['', 'Import and verify these playlists separately. For an updated playlist, '
                   'compare with the existing list and make any required local adjustments.']
        lines += [f'{item["name"]} · {len(item["members"])} entries' for item in playlist_state.values()]
    lines += ['', 'Review before confirming the import.']
    lines += preview.warnings + preview.removed_tracks
    for change in preview.tracks.values():
        warnings = list(dict.fromkeys(change.warnings + change.track.unsupported))
        if warnings:
            lines += ['', change.track.label, *warnings]
    return '\n'.join(lines) + '\n'


def export_changes(manifest, library, preview, tracks, playlists, grids, output, copy_audio=False):
    tracks, playlists, grids = check_selection(preview, tracks, playlists, grids)
    if manifest.pending(library):
        raise ValueError('Confirm or discard the pending export before creating another.')
    output = Path(output).expanduser().resolve(strict=True)
    if not output.is_dir():
        raise ValueError('Choose an existing XML output directory.')
    identifier = uuid4().hex
    final = output / f'Mixxx Rekordbox {datetime.now():%Y-%m-%d %H%M%S} {identifier[:8]}'
    stage = Path(tempfile.mkdtemp(prefix='.mixxx-export-', dir=output))
    xml = final / 'rekordbox.xml'
    registered = False
    try:
        plan_tracks, track_state, media = {}, {}, {}
        playlist_state = {key: item.as_state() for key, item in preview.playlists.items() if key in playlists}
        references = {i for playlist in playlist_state.values() for i in playlist['members']}
        used_tracks = references | tracks | grids
        for track_id in sorted(used_tracks, key=int):
            change = preview.tracks[track_id]
            track, old = change.track, change.previous
            source = Path(track.path)
            if fingerprint(source, track.media) != track.media:
                raise ValueError(f'Audio changed since preview. Refresh the preview for {track.label}.')
            attributes, marks, grid = {}, {}, None
            if old is None:
                if copy_audio:
                    relative = Path('Audio') / track_id / source.name
                    copied = verified_copy(source, stage / relative, track.media)
                    location = final / relative
                    copied['resolved'] = str(location)
                    target = {'path': str(location), 'media': copied}
                else:
                    target = {'path': track.path, 'media': track.media}
                attributes = dict(track.tags)
                attributes.setdefault('Name', source.stem)
                bpm = track.bpm or track.grid.get('bpm')
                if bpm:
                    attributes['AverageBpm'] = bpm
                marks = track.marks
                grid = track.grid if track.grid['kind'] == 'fixed' else None
                track_state[track_id] = {**track.as_source(), 'target': target}
            else:
                target = change.target
                if track_id in tracks or track_id in grids:
                    updated = {**old, 'source_id': track.source_id, 'added': track.added}
                    if track_id in tracks:
                        updated['marks'] = {**old['marks'], **change.cue_updates}
                        # Include the confirmed numbered slots, plus the approved additions and moves.
                        marks = {key: mark for key, mark in updated['marks'].items() if mark['num'] >= 0}
                    if track_id in grids:
                        grid = track.grid
                        updated['grid'] = grid
                    track_state[track_id] = updated
            plan_tracks[track_id] = {'attributes': attributes, 'path': target['path'], 'grid': grid, 'marks': marks}
            media[track_id] = target['media']

        stage_xml = stage / xml.name
        binary = build_xml(plan_tracks, playlist_state)
        with stage_xml.open('wb') as handle:
            handle.write(binary)
            handle.flush()
            os.fsync(handle.fileno())
        (stage / 'import-notes.txt').write_text(
            import_notes(preview, plan_tracks, tracks, grids, playlist_state), encoding='utf-8')
        data = {'mode': preview.mode, 'tracks': track_state, 'playlists': playlist_state,
                'cue_updates': sum(bool(preview.tracks[i].cue_updates) for i in tracks),
                'grid_updates': len(grids), 'xml_hash': hashlib.sha256(binary).hexdigest(), 'media': media}
        manifest.reserve(library, preview.revision, identifier, xml, stage, data)
        registered = True
        return recover_export(manifest, library, identifier)
    finally:
        if not registered:
            shutil.rmtree(stage, ignore_errors=True)


def recover_export(manifest, library, identifier):
    def publish(row, data):
        xml, stage = Path(row['xml']), Path(row['staging'])
        final = xml.parent
        staged = not final.exists()
        xml_to_read = stage / xml.name if staged else xml
        if not xml_to_read.is_file():
            raise ValueError('The staged XML is missing. Discard this unimported export and preview again.')
        if file_hash(xml_to_read) != data['xml_hash']:
            raise ValueError('The staged XML changed. Discard this unimported export and preview again.')

        def resolve_audio(path):
            return stage / path.relative_to(final) if staged and path.is_relative_to(final) else path

        resolved = validate_xml(xml_to_read, resolve_audio)
        if set(resolved) != data['media'].keys():
            raise ValueError('The XML track IDs do not match the staged export.')
        for identifier, path in resolved.items():
            expected = data['media'][identifier]
            actual = fingerprint(resolve_audio(path), expected)
            if staged and path.is_relative_to(final):
                actual['resolved'] = str(path)
            if actual != expected:
                raise ValueError(f'Audio changed before publication: {path}')
        if staged:
            stage.rename(final)

    return manifest.publish(library, identifier, publish)


def discard_export(manifest, library, pending):
    manifest.discard(library, pending['id'])
    stage = Path(pending['staging'])
    if stage.name.startswith('.mixxx-export-') and stage.parent == Path(pending['xml']).parent.parent:
        shutil.rmtree(stage, ignore_errors=True)
