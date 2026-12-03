"""Conservative, stdlib-only artist credits and candidate identity evidence.

Share paths must exclude the peer username. Folder evidence alone does not
establish a title match; callers must compare the returned title themselves.
"""

from dataclasses import dataclass
import re
import unicodedata


@dataclass(frozen=True)
class CreditInfo:
    full: str
    primary: tuple[str, ...]
    featured: tuple[str, ...]
    title: str
    structured: bool


@dataclass(frozen=True)
class CandidateIdentity:
    title: str
    artist_ok: bool
    source: str
    reason: str


_FEATURE = re.compile(r"(?<!\w)(?:featuring|feat\.?|ft\.?)\s+", re.I)
_GROUP = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
_MIX = re.compile(r"\b(?:remix|mix|remixed|rework|edit|version|dub|vip)\b", re.I)
_JOINER = re.compile(r"\s*(?:[,;&×]|\band\b|\bx\b|\bwith\b|\bvs\b\.?|\bversus\b|(?<=\s)\+(?=\s))\s*", re.I)
_DISPLAY_JOINER = re.compile(r"\s*[,;&×]\s*|\s+(?:and|x|\+|with|vs\.?|versus)\s+", re.I)
_CLEAR_JOINER = re.compile(r"\s*[,;&×]\s*|\s+(?:x|\+)\s+", re.I)
_ARTIST_SEPARATOR = re.compile(r"[\s_]+[-−:][\s_]+|\s*[–—|]\s*")
_COMPACT_SEPARATOR = re.compile(r'(?<=\w)-(?=\w)')
_COLLABORATION = re.compile(r'\s*;\s*|\s+(?:x|vs\.?|versus)\s+', re.I)
_TRACK = re.compile(r"^\s*\d{1,3}(?:\s+of\s+\d{1,3}\s*[-._–—]\s*|\s*[-._–—]\s*|\s+)", re.I)
_EXTENSION = re.compile(r"\.(?:mp3|flac|wav|wave|aiff?|m4a|aac|ogg|opus|wma|alac)$", re.I)
_GENERIC_FOLDERS = {'download', 'downloads', 'music', 'audio', 'singles', 'album', 'albums', 'tracks', 'house',
                    'bass', 'dance', 'electronic', 'edm', 'compilation', 'compilations',
                    'various', 'various artists', 'unknown artist', 'flac', 'mp3'}


def normalize(text):
    """Return Unicode-folded alphanumeric words, treating '&' as 'and'."""
    if not isinstance(text, str):
        return ""
    text = unicodedata.normalize("NFKD", text.casefold()).replace("&", " and ")
    text = "".join(char for char in text if not unicodedata.combining(char))
    return " ".join("".join(char if char.isalnum() else " " for char in text).split())


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _unique(values):
    result = []
    seen = set()
    for value in values:
        value = _text(value)
        key = normalize(value)
        if key and key not in seen:
            seen.add(key)
            result.append(value)
    return tuple(result)


def _names(value):
    return _unique(value) if isinstance(value, list) else ()


def _strip_features(text, *, preserve_mixes=True):
    """Strip only clear feature clauses, retaining named mixes verbatim."""
    features = []

    def group(match):
        content = match.group()[1:-1].strip()
        marker = _FEATURE.match(content)
        if marker and (not preserve_mixes or not _MIX.search(content)):
            name = content[marker.end():].strip(" ,;-")
            if normalize(name):
                features.append(name)
                return " "
        return match.group()

    clean = _GROUP.sub(group, text)
    # Only top-level feature clauses are safe: a marker inside a named mix
    # must not consume the rest of that mix's name or its closing bracket.
    depth = 0
    for index, char in enumerate(clean):
        if char in "([":
            depth += 1
        elif char in ")]":
            depth = max(0, depth - 1)
        if depth:
            continue
        marker = _FEATURE.match(clean, index)
        if not marker:
            continue
        tail = clean[marker.end():]
        suffix = ""
        bracket = re.search(r"[([]", tail)
        if bracket and _MIX.search(tail[bracket.start():]):
            suffix = tail[bracket.start():].strip()
            tail = tail[:bracket.start()]
        elif ' - ' in tail:
            feature, _, version = tail.rpartition(' - ')
            if _MIX.search(version):
                tail, suffix = feature, '- ' + version
            elif preserve_mixes:
                # This may be a whole "Artist feat. Guest - Song" display.
                return re.sub(r'\s+', ' ', clean).strip(), _unique(features)
        if (not preserve_mixes or not _MIX.search(tail)) and normalize(tail):
            features.append(tail.strip(" ,;-"))
            clean = clean[:index].rstrip(" ,;-") + (" " + suffix if suffix else "")
        break
    return re.sub(r"\s+", " ", clean).strip(), _unique(features)


def _group_names(text, names, key_for=normalize, joiner=_JOINER):
    """Whole identity first, then a group made exclusively of known names."""
    keys = {key_for(name): name for name in names if key_for(name)}
    if key_for(text) in keys:
        return (keys[key_for(text)],)
    if len(keys) < 2:
        return ()

    def consume(rest, used):
        key = key_for(rest)
        if key in keys and key not in used:
            return (keys[key],)
        for match in joiner.finditer(rest):
            key = key_for(rest[:match.start()])
            if key in keys and key not in used:
                remaining = consume(rest[match.end():], used | {key})
                if remaining:
                    return (keys[key],) + remaining
        return ()

    return consume(text, set())


def artist_key(name):
    # An attached plus can distinguish artist names, as in "Omar+".
    return '+'.join(normalize(part) for part in re.split(r'(?<=\w)\+', name))


def matching_credit_keys(names, *, structured=False, known=(), allow_ambiguous=False):
    """Resolve display credits against known identities before inferring collaborators."""
    keys = set()
    for name in names:
        if structured:
            keys.add(artist_key(name))
            continue
        group = _group_names(name, known, artist_key, _DISPLAY_JOINER)
        if group:
            keys.update(map(artist_key, group))
            continue
        # In prose, 'and' and 'with' can be part of one artist's name.
        # Use those boundaries only for agreement across complete displays.
        parts = (_DISPLAY_JOINER if allow_ambiguous else _CLEAR_JOINER).split(name)
        keys.update(artist_key(part) for part in parts)
    return keys - {''}


def credit_info(item):
    """Read raw credits without guessing boundaries within artist names.

    Only lists of nonempty strings supply structured semantic identities.
    Invalid list entries and non-string scalar values are ignored.
    """
    raw = item.get("artist")
    raw = raw if isinstance(raw, str) and _text(raw) else ""
    listed = _names(item.get("artists"))
    artists, listed_features = [], []
    for name in listed:
        primary_name, features = _strip_features(name, preserve_mixes=False)
        artists.append(primary_name)
        listed_features.extend(features)
    artists = _unique(artists)
    explicit = _names(item.get("featured_artists"))
    artist_primary, artist_features = _strip_features(raw, preserve_mixes=False)
    title, title_features = _strip_features(_text(item.get("title")))
    featured = _unique(explicit + artist_features + title_features + tuple(listed_features))
    # Resolve a clause such as 'B & C' against structured identities, without
    # splitting a band such as 'Earth, Wind & Fire' into invented identities.
    resolved = []
    for feature in featured:
        resolved.extend(_group_names(feature, artists) or (feature,))
    featured = _unique(resolved)
    feature_keys = {normalize(name) for name in featured}
    if artists:
        primary = tuple(name for name in artists if normalize(name) not in feature_keys)
    else:
        primary = _unique((artist_primary,))
        primary = tuple(name for name in primary if normalize(name) not in feature_keys)
    full = raw or ' & '.join(primary)
    if not raw and featured:
        full += (' feat. ' if full else 'feat. ') + ' & '.join(featured)
    return CreditInfo(full, primary, featured, title, bool(listed))


def artist_variants(item, limit=4):
    """Return up to three primary queries followed by a complete-credit query.

    The result never exceeds four queries, even with a larger requested limit.
    Missing scalar credits can be completed from structured names without
    changing the preserved raw display. Featured-only queries are never emitted.
    """
    if limit <= 0:
        return []
    info = credit_info(item)
    if not info.primary:
        return []
    full = info.full
    if any(not re.search(r'(?:^|\s)' + re.escape(normalize(name)) + r'(?:\s|$)', normalize(full))
           for name in info.primary + info.featured):
        full = ' & '.join(info.primary)
        if info.featured:
            full += ' feat. ' + ' & '.join(info.featured)
    return list(_unique(info.primary[:3] + (full,)))[:min(limit, 4)]


def strip_track_prefix(text, reference=''):
    """Remove an index prefix while preserving a numeric reference title."""
    words = normalize(reference).split()[:2]
    if words and words[0].isdigit() and normalize(text).split()[:len(words)] == words:
        return text
    return _TRACK.sub('', text).strip()


def soulseek_primary_artists(info):
    if info.structured:
        return info.primary
    names = []
    for credit in info.primary:
        for group in _COLLABORATION.split(credit):
            listed = group.split(',')
            if len(listed) > 1 and all(len(name.split()) > 1 for name in listed):
                names.extend(listed)
            else:
                names.append(group)
    return _unique(names)


def candidate_identity(info, filename, share_path, tagged_artist='', *, partial_credits=False):
    """Return conservative filename/folder artist evidence and a clean title.

    Missing feature credits are allowed. Explicit conflicting credits fail
    closed; named remix/version interpretation belongs to the caller.
    """
    basename = _text(filename).replace("\\", "/").rsplit("/", 1)[-1]
    title = _EXTENSION.sub('', basename).strip()
    primary_keys = {normalize(name) for name in info.primary}
    known = _unique(info.primary + info.featured)
    if partial_credits and not info.structured:
        named_collaborators = soulseek_primary_artists(info)
        primary_keys.update(map(normalize, named_collaborators))
        known = _unique(known + named_collaborators)

    def matches_artist(display):
        if any(normalize(name) in primary_keys for name in _group_names(display, known)):
            return True
        return partial_credits and any(normalize(name) in primary_keys
                                       for name in _JOINER.split(display.replace('_', ' ')))

    raw_parts = _ARTIST_SEPARATOR.split(title, maxsplit=1)
    raw_prefix, _ = _strip_features(raw_parts[0], preserve_mixes=False)
    if not (len(raw_parts) == 2 and matches_artist(raw_prefix)):
        title = strip_track_prefix(title, info.title)

    clean_title, title_features = _strip_features(title)
    separators = list(_ARTIST_SEPARATOR.finditer(title))
    compact = list(_COMPACT_SEPARATOR.finditer(title)) if partial_credits else []
    for boundaries in (separators, compact):
        if boundaries:
            first, last = boundaries[0], boundaries[-1]
            for display, remainder in ((title[:first.start()], title[first.end():]),
                                       (title[last.end():], title[:last.start()])):
                display, features = _strip_features(display.replace('_', ' ') if partial_credits else display,
                                                    preserve_mixes=False)
                if matches_artist(display):
                    clean_title, song_features = _strip_features(strip_track_prefix(remainder, info.title))
                    candidate_features = _unique(features + song_features)
                    if candidate_features and info.featured and any(
                            not _group_names(name, info.featured) for name in candidate_features):
                        return CandidateIdentity(clean_title, False, "", "conflicting explicit featured credit")
                    return CandidateIdentity(clean_title, True, "filename", "known primary artist in filename")
    if separators:
        first = separators[0]
        prefix, prefix_features = _strip_features(title[:first.start()], preserve_mixes=False)
        remainder, remainder_features = _strip_features(title[first.end():])
        clean_title = prefix + ' - ' + remainder
        title_features = prefix_features + remainder_features
    if title_features and info.featured and any(not _group_names(name, info.featured) for name in title_features):
        return CandidateIdentity(clean_title, False, "", "conflicting explicit featured credit")
    components = _text(share_path).replace("\\", "/").split("/")
    # A share path is normally the full remote file path. Exclude its final
    # component when it is a filename, rather than treating it as a folder.
    if components and (components[-1] == basename or _EXTENSION.search(components[-1])):
        components.pop()
    if any(normalize(component) not in _GENERIC_FOLDERS and (
            matches_artist(component) or (partial_credits and
                                          matches_artist(_ARTIST_SEPARATOR.split(component, maxsplit=1)[0])))
           for component in components if component):
        return CandidateIdentity(clean_title, True, "folder", "exact primary artist folder")
    tag_credit, _ = _strip_features(_text(tagged_artist), preserve_mixes=False)
    if tag_credit and matches_artist(tag_credit):
        return CandidateIdentity(clean_title, True, "tags", "reported primary artist tag")
    return CandidateIdentity(clean_title, False, "", "no primary artist evidence")
