"""Targeted metadata edits for staged audio files."""

import re

_MARKER = re.compile(r'^(?:(?:serato|rekordbox|traktor|mixxx|virtualdj)\s*)?'
                     r'(?:hot\s*cues?|cue\s*(?:points?|markers?)|markers\s*2?|beat\s*grids?)'
                     r'(?:\s*\d+)?$', re.I)


def strip_imported_cues(path):
    from mutagen import MutagenError
    from mutagen.id3 import ID3, ID3NoHeaderError

    try:
        tags = ID3(path, translate=False)
    except ID3NoHeaderError:
        return
    except MutagenError as error:
        raise ValueError('Could not inspect imported cue tags.') from error
    remove = []
    for key, frame in tags.items():
        description = str(getattr(frame, 'desc', '')).strip()
        owner = str(getattr(frame, 'owner', '')).strip()
        normalized = re.sub(r'[^\w]+|_', ' ', description).strip()
        if (frame.FrameID in ('CHAP', 'CTOC') or
                frame.FrameID in ('GEOB', 'PRIV', 'TXXX') and
                (_MARKER.fullmatch(normalized) or 'serato markers' in owner.casefold())):
            remove.append(key)
    if remove:
        for key in remove:
            del tags[key]
        try:
            tags.save(path, v2_version=max(3, tags.version[1]))
        except MutagenError as error:
            raise ValueError('Could not remove imported cue tags.') from error


def mp4_tempo(path):
    """Read the MP4 tempo atom, which FFprobe does not expose as a format tag."""
    from mutagen import MutagenError
    from mutagen.mp4 import MP4

    try:
        tags = MP4(path).tags or {}
        if tags.get('tmpo'):
            return str(tags['tmpo'][0])
        if tags.get('----:com.apple.iTunes:BPM'):
            return tags['----:com.apple.iTunes:BPM'][0].decode('ascii')
    except (MutagenError, UnicodeError):
        pass
    return ''


def write_title_metadata(path, title, tempo=''):
    """Change only the title and fill an absent BPM field on a staging copy."""
    from mutagen import File, MutagenError
    from mutagen.asf import ASF
    from mutagen.id3 import ID3, ID3NoHeaderError, TBPM, TIT2
    from mutagen.mp4 import MP4

    try:
        if path.suffix.lower() == '.mp3':
            try:
                tags = ID3(path, translate=False)
            except ID3NoHeaderError:
                tags = ID3()
            audio = None
        else:
            audio = File(path)
            if audio is None:
                raise ValueError('Unrecognized audio metadata format')
            if audio.tags is None:
                audio.add_tags()
            tags = audio.tags

        if isinstance(tags, ID3):
            changed = False
            if title and str(tags.get('TIT2', '')) != title:
                tags.add(TIT2(encoding=3, text=[title]))
                changed = True
            has_bpm = tags.get('TBPM') or any(frame.desc.casefold() == 'bpm'
                                             for frame in tags.getall('TXXX'))
            if tempo and not has_bpm:
                tags.add(TBPM(encoding=3, text=[tempo]))
                changed = True
            if changed:
                if audio is None:
                    tags.save(path, v2_version=max(3, tags.version[1]))
                else:
                    audio.save(v2_version=max(3, tags.version[1]))
        else:
            if isinstance(audio, MP4):
                title_key, bpm_key = '©nam', 'tmpo'
            elif isinstance(audio, ASF):
                title_key, bpm_key = 'Title', 'WM/BeatsPerMinute'
            else:
                title_key, bpm_key = 'title', 'bpm'
            changed = False
            if title and tags.get(title_key) != [title]:
                tags[title_key] = [title]
                changed = True
            if tempo and not (tags.get(bpm_key) or isinstance(audio, MP4)
                              and tags.get('----:com.apple.iTunes:BPM')):
                # MP4's standard tempo atom only accepts integers. Keep exact
                # fractional tempos in the corresponding freeform tag.
                if isinstance(audio, MP4) and not float(tempo).is_integer():
                    tags['----:com.apple.iTunes:BPM'] = [tempo.encode()]
                else:
                    tags[bpm_key] = [int(float(tempo))] if isinstance(audio, MP4) else [tempo]
                changed = True
            if changed:
                audio.save()
    except MutagenError as exc:
        raise ValueError(f'Could not update audio title metadata: {exc}') from exc
