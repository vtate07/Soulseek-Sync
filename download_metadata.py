"""Remove imported DJ cue data from a newly downloaded MP3."""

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
