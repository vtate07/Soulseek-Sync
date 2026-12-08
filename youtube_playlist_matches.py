"""Read and compare destination playlist recordings before searching or appending."""

from collections import defaultdict
import json
from pathlib import Path
import re

from artist_credits import credit_info, matching_credit_keys
from playlist_downloads import _evidence, _variants, versioned_title
from song_titles import _TITLE_SEPARATOR, youtube_song_title
import youtube_extended as workflow


def snapshot(api, target, cancel):
    if hasattr(api, 'destination_videos'):
        videos = api.destination_videos(target)
    else:
        workflow._playlist(api, target, cancel)
        items = workflow._items(api, target, cancel)
        videos = workflow._videos(api, [workflow._video_id(item) for item in items], cancel).values()
    return {video['video_id']: video for video in videos if video.get('video_id')}


def _key(title):
    return re.sub(r"(?<=\w)['’](?=\w)", '', title)


def _titles(video):
    display = youtube_song_title(_key(video['title']))
    parts = _TITLE_SEPARATOR.split(display, maxsplit=1)
    return {variant.core for title in (display, *parts, _key(video.get('track') or ''))
            if title for variant in _variants(_evidence('Video', {'title': title})) if variant.core}


def _orient(video, identity):
    """Recognize a reversed title only when its suffix names a source artist."""
    display = youtube_song_title(video['title'])
    parts = _TITLE_SEPARATOR.split(display, maxsplit=1)
    expected = credit_info(identity)
    known = matching_credit_keys(expected.primary, structured=expected.structured)
    if len(parts) == 2 and matching_credit_keys((parts[1],), known=expected.primary) & known:
        return {**video, 'title': f'{parts[1]} - {parts[0]}'}
    return video


def relation(row, video, *, mapped=False, want_extended=False, minimum=10):
    """Return an equivalent, an extended replacement, a possible match, or no match."""
    identity = row.get('identity') or workflow.video_identity(row)
    identity = {**identity, 'title': _key(identity['title'])}
    oriented = _orient({**video, 'title': _key(video['title']), 'track': _key(video.get('track') or '')}, identity)
    match = workflow._candidate(identity, row, oriented, check_duration=False, cross_platform=True,
                                allow_music_video=True)
    proposed = match['identity']
    if not match['title_match']:
        return None
    if match['reason'] in {'Conflicting primary artist credit', 'Requested version differs from the candidate version',
                          'Named remix/remixer differs from the existing track',
                          'Loop, compilation, performance, or changed-speed version'}:
        return None
    duration = row.get('seconds') or 0
    seconds = video.get('seconds') or 0
    delta = seconds - duration
    near = bool(duration and seconds and abs(delta) <= min(8, max(3, duration * .02)))
    verified = match['verified']
    if mapped and not (identity.get('source_conflict') or proposed['source_conflict'] or proposed['track_conflict']):
        verified |= (workflow._version_evidence(identity) == workflow._version_evidence(proposed)
                     and match['reason'] == 'Available track and matching primary artist required')
    if not verified or not video.get('available'):
        return 'possible'
    if proposed['short_edit'] != identity['short_edit'] or match.get('relation') == 'Different master':
        return 'possible'
    if identity['extended']:
        return 'extended' if (near and (proposed['extended'] or proposed['explicit_extended'])) else 'possible'
    is_extended = proposed['extended'] or (proposed['explicit_extended'] and delta >= minimum)
    if is_extended and (near or minimum <= delta <= workflow.MAX_DURATION_INCREASE):
        if not want_extended and identity['original_mix']:
            return 'possible'
        return 'extended'
    if near and not is_extended:
        return 'shorter' if want_extended else 'equivalent'
    return 'possible'


class Destination:
    def __init__(self, videos):
        self.videos = videos
        self.titles = defaultdict(set)
        for ident, video in videos.items():
            for title in _titles(video):
                self.titles[title].add(ident)

    def add(self, video):
        ident = video['video_id']
        self.videos[ident] = video
        for title in _titles(video):
            self.titles[title].add(ident)

    def matches(self, row, mapped=(), *, want_extended=False, minimum=10):
        identity = row.get('identity') or workflow.video_identity(row)
        key = versioned_title(_key(identity['title']), remixers=identity.get('remixers', ()))[0]
        ids = self.titles[key] | (set(mapped) & self.videos.keys())
        rows = []
        for ident in sorted(ids):
            video = self.videos[ident]
            status = relation(row, video, mapped=ident in mapped, want_extended=want_extended, minimum=minimum)
            if status:
                rows.append((status, video))
        return rows


def saved_mappings(directory, current):
    """Reuse source originals and approved choices from prior Finder plans."""
    result = defaultdict(set)
    for path in Path(directory).glob('extended-*.json'):
        if path.resolve() == Path(current).resolve():
            continue
        try:
            with path.open(encoding='utf-8') as stream:
                plan = json.load(stream)
            if plan.get('source', {}).get('provider') != 'spotify':
                continue
            for row in plan['rows']:
                if not row.get('spotify_track_id'):
                    continue
                ids = (row.get('video_id'), workflow.replacement_choice(row))
                result[row['spotify_track_id']].update(ident for ident in ids if ident)
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            continue
    return result


def append_changes(baseline, changes, videos, fresh):
    """Filter against the existing playlist and earlier accepted additions."""
    seen = {video for _, video in baseline}
    existing = Destination(dict(videos))
    kept = []
    for change in changes:
        ident = change['video_id']
        proposed = fresh.get(ident)
        if ident in seen:
            continue
        if proposed:
            row = {**proposed, 'identity': workflow.video_identity(proposed)}
            equivalents = existing.matches(row)
            # Both directions must describe the same recording. An extended
            # replacement may satisfy a source but is distinct from its short edit.
            if any(status in {'equivalent', 'extended'} and
                   relation(video, proposed) in {'equivalent', 'extended'} and
                   abs(video['seconds'] - proposed['seconds']) <= min(8, max(3, proposed['seconds'] * .02))
                   for status, video in equivalents):
                continue
            existing.add(proposed)
        seen.add(ident)
        kept.append(change)
    return kept
