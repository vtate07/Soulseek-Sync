"""Shared song-title normalization and named version parsing."""

import re

from artist_credits import normalize

EXTENDED_LABEL = re.compile(r"\b(?:extended(?:\s+(?:club|original|radio))?\s+(?:mix|edit|version)|extended|12[\s\-]*(?:inch|in)(?:\s+mix)?|full[\s-]*length|long\s+(?:version|mix))\b", re.I)
RADIO_LABEL = re.compile(r"\b(?:radio\s+(?:mix|edit|version)|short\s+(?:edit|version)|single\s+(?:edit|version)|video\s+(?:edit|version))\b", re.I)
VIDEO_WORDS = re.compile(r"[\(\[]\s*(?:official|lyrics?|music video|audio|visualizer)\b[^\)\]]*[\)\]]", re.I)
_TITLE_SEPARATOR = re.compile(r'\s+[-−|]\s+|\s*[–—]\s*')
_BRACKETS = re.compile(r'[\[(\{]([^\])}]+)[\])}]')
_PROMO = re.compile(r'(?:official(?:\s+(?:music\s+)?(?:video|audio|visualizer))?|'
                    r'(?:music\s+)?video|lyrics?|audio|visuali[sz]er|hq|hd|4k|'
                    r'(?:exclusive\s+)?premiere|free\s+download|out\s+now|promo(?:tional)?(?:\s+only)?)', re.I)
_PROMO_TAIL = r'official(?:\s+(?:music\s+)?(?:video|audio|visualizer))?|music\s+video|free\s+download|out\s+now'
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
_NAMED_VERSION = re.compile(
    r'(?:(.+?)\s+)?(remix(?:ed)?|rework|bootleg|vip|dub|instrumental|acapella|a\s+cappella)'
    r'(?:\s+by\s+(.+))?', re.I)
_NAMED_MIX = re.compile(
    r'(.+?)\s+(?:(?:radio|short|single|extended|club|original)\s+)?(?:mix|edit|version)', re.I)
_UNSAFE = re.compile(r'\b(?:loop|compilation|live|cover|sped|slowed|nightcore|hour|mashup|'
                     r'dj\s+(?:mix|set)|full\s+set|continuous\s+mix|megamix)\b', re.I)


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
    if _GENERIC_VERSION.fullmatch(text) or _PROMO.fullmatch(text):
        return '', ''
    clean = clean_title(text)
    match = _NAMED_VERSION.fullmatch(clean)
    if match:
        name, kind, by = match.groups()
        return normalize(kind), (by or name or '').strip()
    match = _NAMED_MIX.fullmatch(text)
    if match:
        # Peel the generic modifier from the credit, e.g. Jaxx Radio Mix.
        name = re.sub(r'\s+(?:radio|short|single|extended|club|original)$', '', match[1], flags=re.I)
        return 'mix', name
    return None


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


def _title_parts(title, remixers=()):
    versions = set()

    def remove_version(text):
        suffix = _version_suffix(text)
        if suffix is None:
            return False
        kind, name = suffix
        if kind:
            versions.add((kind, name))
        return True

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
        match = re.search(r'\s+' + re.escape(name) + r'\s+(remix|rework|bootleg|vip|dub)\s*$', core, re.I)
        if match:
            versions.add((match[1].lower(), name))
            core = core[:match.start()]
            break
    else:
        match = re.search(r'\s+(remix|rework|bootleg|vip|dub)\s*$', core, re.I)
        if match:
            versions.add((match[1].lower(), ''))
            core = core[:match.start()]
    return normalize(re.sub(r"['’]", '', core)), versions


def _song_key(title, remixers=()):
    key, _ = _title_parts(title, remixers)
    return key if set(key.split()) - {
        'official', 'audio', 'video', 'extended', 'original', 'club', 'radio',
        'mix', 'edit', 'version', 'remix', 'lyrics', 'hd', 'hq'} else ''


