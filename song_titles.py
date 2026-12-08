"""Shared song-title normalization and named version parsing."""

import re

from artist_credits import normalize

INCH_MIX = re.compile(r"""(?<![\w.])(7|12)\s*[- ]?\s*(?:inch(?:es)?\b|in\b|["″”])(?:\s+(?:mix|edit|version))?""", re.I)
EXTENDED_LABEL = re.compile(r"\b(?:extended(?:\s+(?:club|original|radio))?\s+(?:mix|edit|version)|extended|12[\s\-]*(?:inch|in)(?:\s+mix)?|full[\s-]*length|long\s+(?:version|mix))\b", re.I)
RADIO_LABEL = re.compile(r"\b(?:radio\s+(?:mix|edit|version)|short\s+(?:edit|version)|single\s+(?:edit|version)|video\s+(?:edit|version))\b", re.I)
VIDEO_WORDS = re.compile(r"[\(\[]\s*(?:official|lyrics?|music video|audio|visualizer)\b[^\)\]]*[\)\]]", re.I)
_TITLE_SEPARATOR = re.compile(r'\s+[-−|]\s+|\s*[–—]\s*')
_BRACKETS = re.compile(r'[\[(\{]([^\])}]+)[\])}]')
_PROMO = re.compile(r'(?:official(?:\s+(?:music\s+)?(?:video|audio|visualizer))?|'
                    r'(?:music\s+)?video|lyrics?|audio|visuali[sz]er|hq|hd|4k|'
                    r'(?:exclusive\s+)?premiere|free\s+(?:dl|download)|out\s+now|promo(?:tional)?(?:\s+only)?)', re.I)
_PROMO_TAIL = r'official(?:\s+(?:music\s+)?(?:video|audio|visualizer))?|music\s+video|free\s+(?:dl|download)|out\s+now'
_STANDARD_MIX = r'(?:original|club)\s+(?:mix|edit|version)'
_EXTENDED = re.compile(r'\b(?:extended|12\s*[- ]?\s*(?:inch|in)|'
                       r'full\s*[- ]?\s*(?:length|version)|long\s+(?:version|mix))\b', re.I)
_EXPLICIT_EXTENDED = re.compile(r'\b(?:extended\s+(?:mix|edit)|club\s+mix)\b', re.I)
_ORIGINAL_MIX = re.compile(r'original\s+mix', re.I)
_DJ_VERSION = rf'{_STANDARD_MIX}|(?:{_EXTENDED.pattern})(?:\s+(?:club|original|radio))?(?:\s+(?:mix|edit|version))?'
_RELEASE_LABEL = re.compile(r'(?:(?i:label\s*:\s*.+|.+\s+(?:records|recordings))|'
                            r'[A-Z]{2,}[ -]?\d{3,}[A-Z]?|(?:19|20)\d{2}[-/]\d{2}[-/]\d{2})')
_TRAILING_TAGS = re.compile(rf'(?:\s*{_BRACKETS.pattern})+\s*$')
_VERSION_QUALIFIER = re.compile(
    r'\b(?:mix\w*|edit\w*|version\w*|refix|flip|rework\w*|bootleg\w*|vip\d*|dub|'
    r'instrumental|vocal|acapella|a\s+cappella|radio|demo|remaster\w*|release|'
    r'part|pt\.?|vol\.?|take|alternate|alternative|reprise|re\s*record\w*|v\d+)\b', re.I)
_GENERIC_VERSION = re.compile(
    rf'{_DJ_VERSION}|'
    r'(?:radio|short|single|video)\s+(?:mix|edit|version)|'
    r'(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?', re.I)
_REMIX_KIND = r'remix(?:ed)?|rework|bootleg|flip|refix|vip|dub'
_NAMED_VERSION = re.compile(
    rf'(?:(.+?)\s+)?({_REMIX_KIND}|instrumental|acapella|a\s+cappella)'
    r'(?:\s+by\s+(.+))?', re.I)
_NAMED_MIX = re.compile(
    r'(.+?)\s+(?:(?:radio|short|single|extended|club|original)\s+)?(?:mix|edit|version)', re.I)
_UNSAFE = re.compile(r'\b(?:loop|compilation|live|cover|sped|slowed|nightcore|hour|mashup|'
                     r'dj\s+(?:mix|set)|full\s+set|continuous\s+mix|megamix)\b', re.I)
_CENSORED = r'(?:clean|censored|non[ -]explicit|radio[ -]clean)'
_CONTENT_RATING = rf'{_CENSORED}|(?:explicit|dirty|uncensored)'
_RATING_SUFFIX = rf'(?:{_CONTENT_RATING})(?:\s+(?:edit|version|mix))?'
_RATING_TAIL = re.compile(rf'\s+(?:[-–—]\s*)?({_RATING_SUFFIX})\s*$', re.I)


_VIDEO_FORMAT = r'(?:(?:official\s+)?(?:4k\s+|hd\s+)?music[\s-]+video|official\s+(?:(?:4k|hd)\s+)?(?:video|m\s*/?\s*v))'
_VIDEO_EDIT = r'(?:mix|edit|version)'
_VIDEO_ANNOTATION = rf'{_VIDEO_FORMAT}(?:\s+{_VIDEO_EDIT})?|video\s+{_VIDEO_EDIT}'
_VIDEO_QUALITY = r'(?:[\s,]+(?:hdr?|4k|1080p))*'
_MUSIC_VIDEO_LABEL = re.compile(rf'(?:{_VIDEO_ANNOTATION}|m\s*/?\s*v){_VIDEO_QUALITY}', re.I)
_MUSIC_VIDEO_TAIL = re.compile(rf'\s+(?:{_VIDEO_ANNOTATION}){_VIDEO_QUALITY}$', re.I)
_AUDIO_ANNOTATION = r'official\s+audio|(?:official\s+)?art\s+track|full\s+track'
_RELEASED_AUDIO_LABEL = re.compile(rf'{_AUDIO_ANNOTATION}|\b(?:original|extended)\s+mix\b', re.I)
_YOUTUBE_FORMAT = (rf'{_AUDIO_ANNOTATION}|{_VIDEO_FORMAT}|(?:official\s+)?(?:lyrics?\s+video|video\s+lyrics?)|'
                   r'official\s+visuali[sz]er(?:\s+video)?')
_YOUTUBE_PRESENTATION = re.compile(
    rf'(?:{_YOUTUBE_FORMAT}|lyrics?|visuali[sz]er(?:\s+video)?){_VIDEO_QUALITY}', re.I)
_YOUTUBE_PRESENTATION_TAIL = re.compile(rf'\s+(?:{_YOUTUBE_FORMAT}){_VIDEO_QUALITY}$', re.I)


def is_music_video(title, version=None):
    """Recognize explicit upload labels in title suffixes and version metadata."""
    if isinstance(version, str) and _MUSIC_VIDEO_LABEL.fullmatch(version.strip()):
        return True
    if not isinstance(title, str):
        return False
    if any(_MUSIC_VIDEO_LABEL.fullmatch(label.strip()) for tag in _BRACKETS.findall(title)
           for label in re.split(r'\s+[|/–—-]\s+', tag)):
        return True
    outside_tags = _BRACKETS.sub(' ', title).strip()
    parts = _TITLE_SEPARATOR.split(outside_tags)
    if _MUSIC_VIDEO_TAIL.search(parts[-1].strip()):
        return True
    if len(parts) > 2:
        return any(_MUSIC_VIDEO_LABEL.fullmatch(label.strip()) for label in parts[2:])
    # A bare MV or Music Video can be the track name in "Artist - Title".
    return len(parts) == 2 and bool(_MUSIC_VIDEO_LABEL.fullmatch(parts[-1].strip())
                                    and not re.fullmatch(r'music[\s-]+video|m\s*/?\s*v', parts[-1].strip(), re.I))


def youtube_audio_preference(title, channel=''):
    """Prefer released-audio labels and Topic channels among equivalent matches."""
    return bool(_RELEASED_AUDIO_LABEL.search(title or '') or re.search(r'\s+-\s+Topic$', channel or '', re.I))


def youtube_song_title(title):
    """Remove presentation labels while preserving named mixes and edits."""
    def strip_tag(tag):
        label = tag[1].strip()
        return ' ' if _YOUTUBE_PRESENTATION.fullmatch(label) or re.fullmatch(r'm\s*/?\s*v', label, re.I) else tag[0]

    title = _BRACKETS.sub(strip_tag, title)
    parts = _TITLE_SEPARATOR.split(title)
    label = parts[-1].strip()
    if len(parts) > 1 and (_YOUTUBE_PRESENTATION_TAIL.fullmatch(' ' + label)
                           or len(parts) > 2 and _YOUTUBE_PRESENTATION.fullmatch(label)):
        title = ' - '.join(parts[:-1])
    return _YOUTUBE_PRESENTATION_TAIL.sub('', title.rstrip()).strip()


def soulseek_content_rating(title):
    """Strip edition labels while preserving words in the actual title."""
    censored = False

    def rating_tail(value):
        match = _RATING_TAIL.search(value.rstrip())
        if match:
            head = value[:match.start()].rstrip()
            if head and (re.match(rf'{_CENSORED}\b', match[1], re.I)
                         or re.match(r'\s+[-–—]', match[0])
                         or head.endswith((')', ']', '}'))
                         or is_version_label(head)):
                return match
        return None

    def strip_label(label):
        nonlocal censored
        label = label.strip(' .!')
        if re.fullmatch(_RATING_SUFFIX, label, re.I):
            censored |= bool(re.match(rf'{_CENSORED}\b', label, re.I))
            return ''
        tail = rating_tail(label)
        if tail:
            strip_label(tail[1])
            return label[:tail.start()].strip(' -–—')
        return label

    def keep_brackets(match):
        label = strip_label(match[1])
        return match[0][0] + label + match[0][-1] if label else ''

    title = _BRACKETS.sub(keep_brackets, title)
    tail = rating_tail(title)
    if tail and title[:tail.start()].strip(' -_'):
        strip_label(tail[1])
        title = title[:tail.start()]
    return title.strip(), censored


def clean_title(text: str) -> str:
    text = VIDEO_WORDS.sub("", text)
    text = EXTENDED_LABEL.sub("", text)
    text = RADIO_LABEL.sub("", text)
    text = re.sub(r"\b(?:original|club)\s+(?:mix|edit|version)\b", "", text, flags=re.I)
    text = re.sub(r"\b(?:remaster(?:ed)?\s*\d{4}|\d{4}\s*remaster(?:ed)?)\b", "", text, flags=re.I)
    text = re.sub(r"\s*[\[\(\{]\s*[\]\)\}]", " ", text)
    return re.sub(r"\s+", " ", text).strip(" -_")


def _version_suffix(text):
    """Read a suffix once it has been delimited from the song title."""
    text = text.strip()
    if text.casefold() in {'radio', 'mix', 'edit'} or _GENERIC_VERSION.fullmatch(text) or _PROMO.fullmatch(text):
        return '', ''
    clean = clean_title(text)
    match = _NAMED_VERSION.fullmatch(clean)
    if match:
        name, kind, by = match.groups()
        credit = by or name or ''
        credit = re.sub(r'^(?:extended|radio)\s+|\s+(?:extended|radio)$', '', credit, flags=re.I)
        return normalize(kind), credit.strip()
    match = _NAMED_MIX.fullmatch(text)
    if match:
        # Peel the generic modifier from the credit, e.g. Jaxx Radio Mix.
        name = re.sub(r'\s+(?:radio|short|single|extended|club|original)$', '', match[1], flags=re.I)
        return 'mix', name
    return None


# A standalone number is tempo only when corroborated by a dedicated tag.
_TEMPO = r'\d{2,3}(?:\.\d+)?'
_BPM = re.compile(rf'({_TEMPO})\s*bpm', re.I)
_TITLE_JUNK = re.compile(r'(?:dirty|explicit)(?:\s+version)?|free\s+(?:dl|download)', re.I)
_LABEL_SEPARATOR = re.compile(r'\s*[,;|]\s*|\s+[-–—/]\s+')
_VERSION_WORD = re.compile(r'\b(?:mix|remix|edit|version|bootleg|vip|instrumental|dub|remaster(?:ed)?|'
                           r'rework|flip|refix|a\s*cappella|live|demo)\b', re.I)
_PLAIN_VERSION = re.compile(r'\s+((?:original|extended|radio|club|dub|single|instrumental|alternate|'
                            r'clean|explicit|acoustic|live)\s+(?:mix|edit|version)|VIP|Instrumental)$', re.I)
_UNDERSCORE_TAG = re.compile(r'_([^_]+)_(?=\W|$)')


def is_version_label(value):
    return bool(_VERSION_WORD.search(value) and (_version_suffix(value) is not None or
                re.search(r'\b(?:version|bootleg|vip|instrumental|flip|refix|live|demo)$', value, re.I)))


def title_annotations(value, bpm=''):
    """Return title text and any explicitly annotated tempo."""
    tempos = set()

    def strip_label(label, *, number=False):
        if match := _BPM.fullmatch(label):
            tempos.add(match[1])
            return True
        return bool(_TITLE_JUNK.fullmatch(label) or
                    number and bpm and re.fullmatch(_TEMPO, label) and float(label) == float(bpm))

    def strip_group(match):
        parts = _LABEL_SEPARATOR.split(match[1].strip())
        kept = [part for part in parts if not strip_label(part, number=True)]
        if kept == parts:
            return match[0]
        return match[0][0] + ' - '.join(kept) + match[0][-1] if kept else ' '

    bpm = str(bpm or '').strip()
    if not re.fullmatch(_TEMPO, bpm):
        bpm = ''
    # Include separators attached to a group only when the whole group is removed.
    def strip_delimited_group(match):
        group = match[2]
        stripped = _BRACKETS.sub(strip_group, group)
        return (match[1] or '') + stripped if stripped.strip() else ' '

    original = value.strip()
    value = re.sub(rf'(\s+[-–—|/,;]\s*)?({_BRACKETS.pattern})', strip_delimited_group, original)
    if not value.strip() and re.search(r'\w', original):
        return original, ''
    while True:
        value = re.sub(r'\s*(?:\(\s*\)|\[\s*\]|\{\s*\})', ' ', value).rstrip()
        match = re.search(rf'(?<!\w)(?:{_BPM.pattern}|free\s+(?:dl|download))$', value, re.I)
        if not match:
            match = re.search(r'(?<=\s[-–—|/,;]\s)(?:dirty|explicit)(?:\s+version)?$|'
                              r'(?<=[)\]\}])\s+(?:dirty|explicit)$', value, re.I)
        if not match and bpm and not tempos:
            match = re.search(rf'(?<=\s){_TEMPO}$', value)
            if match and (not strip_label(match[0], number=True)
                          or re.search(rf'(?<!\w){re.escape(match[0])}\s+$', value[:match.start()])):
                match = None
        if not match or not value[:match.start()].strip(' -–—|/,;'):
            break
        strip_label(match[0].strip())
        value = value[:match.start()].rstrip()
        value = re.sub(r'(?:\s+[-–—]|[|/,;])$', '', value).rstrip()
        # Remove at most one bare number. Repeated numbers may belong to the title.
        if re.fullmatch(_TEMPO, match[0]):
            bpm = ''
    return ' '.join(value.split()), next(iter(tempos)) if len(tempos) == 1 else ''


def split_title_dashes(value, maxsplit=0):
    """Split artist and version separators outside bracketed title text."""
    parts = []
    start = 0
    for match in re.finditer(rf'{_BRACKETS.pattern}|(\s+[-–—]\s+)', value):
        if match[2]:
            parts.append(value[start:match.start()])
            start = match.end()
            if len(parts) == maxsplit:
                break
    return [*parts, value[start:]]


def format_title(value, bpm='', *, normalize_underscores=True):
    """Format delimited versions without changing the credit or version label."""
    value = _UNDERSCORE_TAG.sub(lambda m: ' (' + m[1] + ')' if is_version_label(m[1])
                                or _TITLE_JUNK.fullmatch(m[1]) or _BPM.fullmatch(m[1]) else m[0], value)
    if normalize_underscores:
        value = value.replace('_', ' ')
    value, tempo = title_annotations(value, bpm)
    pieces = split_title_dashes(value)
    if len(pieces) > 1 and is_version_label(pieces[-1]):
        value = ' - '.join(pieces[:-1]) + f' ({pieces[-1]})'
    value = re.sub(r'\[([^\[\]]+)\]', lambda m: '(' + m[1].strip() + ')'
                   if is_version_label(m[1]) else m[0], value)
    if tail := _PLAIN_VERSION.search(value):
        value = value[:tail.start()] + f' ({tail[1]})'
    return value, tempo


def _release_title(title):
    """Drop release tags while keeping named mixes and ambiguous title qualifiers."""
    tail = _TRAILING_TAGS.search(title)
    if not tail:
        return title
    head = title[:tail.start()]
    dj_version_seen = bool(re.search(rf'\s+(?:{_DJ_VERSION})\s*$', head, re.I))
    kept = []
    for tag in _BRACKETS.finditer(tail.group()):
        label = tag[1].strip()
        if re.fullmatch(_DJ_VERSION, label, re.I):
            dj_version_seen = True
        elif _PROMO.fullmatch(label):
            continue
        elif _version_suffix(label) is None and _RELEASE_LABEL.fullmatch(label):
            continue
        elif (dj_version_seen and _version_suffix(label) is None and not _VERSION_QUALIFIER.search(label)
              and not _UNSAFE.search(label) and re.fullmatch(r"[A-Za-z][\w &'’.-]*", label)):
            # After a delimited version, a plain name can be a label imprint
            # even if it has no "Records" suffix.
            continue
        kept.append(tag[0])
    return ' '.join((head, *kept))


def _has_original_mix(title):
    return (any(_ORIGINAL_MIX.fullmatch(tag.strip()) for tag in _BRACKETS.findall(title))
            or bool(re.search(rf'\s+{_ORIGINAL_MIX.pattern}\s*$', _release_title(title), re.I)))


def release_form(title):
    inch = INCH_MIX.search(title)
    if inch:
        return inch[1] + '-inch'
    if RADIO_LABEL.search(title):
        return 'radio edit'
    if _has_original_mix(title):
        return 'original mix'
    if EXTENDED_LABEL.search(title):
        return 'extended mix'
    if re.search(r'\bclub\s+mix\b', title, re.I):
        return 'club mix'
    return ''


def _title_parts(title, remixers=(), *, raw=False):
    versions = set()

    def remove_version(text):
        suffix = _version_suffix(text)
        if suffix is None:
            return False
        kind, name = suffix
        if kind:
            versions.add((kind, name))
        return True

    title, _ = format_title(title, normalize_underscores=not raw)
    # Preserve inch labels for release comparison, but keep them out of the title key.
    title = INCH_MIX.sub(lambda m: 'extended mix' if m[1] == '12' else 'single edit', title)
    core = _BRACKETS.sub(lambda m: ' ' if remove_version(m[1]) else m[0], _release_title(title))
    while True:
        parts = _TITLE_SEPARATOR.split(core)
        if len(parts) > 1 and remove_version(parts[-1]):
            core = ' - '.join(parts[:-1])
            continue
        match = re.search(rf'\s+(?:{_GENERIC_VERSION.pattern}|{_PROMO_TAIL})\s*$', core, re.I)
        if match:
            core = core[:match.start()]
            continue
        break
    # For unbracketed named remixes, only remove a name already known from credits.
    for name in sorted(remixers, key=lambda value: (len(value), value), reverse=True):
        match = re.search(r'\s+(?:(?:extended|radio)\s+)?' + re.escape(name)
                          + rf'\s+(?:(?:extended|radio)\s+)?({_REMIX_KIND})\s*$', core, re.I)
        if match:
            versions.add((match[1].lower(), name))
            core = core[:match.start()]
            break
    else:
        match = re.search(rf'\s+({_REMIX_KIND})\s*$', core, re.I)
        if match:
            versions.add((match[1].lower(), ''))
            core = core[:match.start()]
    return (' '.join(core.split()) if raw else normalize(re.sub(r"['’]", '', core))), versions


def _song_key(title, remixers=()):
    key, _ = _title_parts(title, remixers)
    return key if set(key.split()) - {
        'official', 'audio', 'video', 'extended', 'original', 'club', 'radio',
        'mix', 'edit', 'version', 'remix', 'lyrics', 'hd', 'hq'} else ''


