"""Independent filename and tag evidence for the library duplicate review."""

from dataclasses import dataclass
from difflib import SequenceMatcher
import re
import unicodedata

try:
    from rapidfuzz import fuzz
except ImportError:
    fuzz = None


LEADING = re.compile(r'^\s*(?:\d{1,3}(?:\s+of\s+\d{1,3})?\s*[-._–—]\s*|\d{1,3}\s+(?=\D))', re.I)
SEPARATOR = re.compile(r'\s+[-−|]\s*|\s*[-−|]\s+|\s*[–—]\s*')
CLUTTER = re.compile(
    r'\b(?:free[\W_]*(?:dl|download)|download|final(?: version)?|master(?:ed)?|hq|'
    r'wav|flac|mp3|aiff?|aac|lossless|\d{2,4}\s*kbps|\d{2,3}(?:\.\d+)?\s*bpm)\b', re.I)
VERSION = re.compile(
    r'\b(?:(?:original|extended|radio|club|intro|outro|clean|dirty)\s+(?:mix|edit|version)|'
    r'remix(?:ed)?|flip|vip|bootleg|remaster(?:ed)?|rework|mashup|edit|mix|version)\b', re.I)
TITLE_PREFIX = re.compile(r'^\s*(?:\d{1,3}\s+of\s+\d{1,3}|\d{1,3}(?:[.-]\d{1,3})?)[\s._–—-]+(?=\S)', re.I)
TITLE_SEPARATOR = re.compile(r'\s+[-−|:]\s*|\s*[-−|:]\s+|\s*[–—｜]\s*|\s*__+\s*')
NUMBERED_VERSION = re.compile(r'\b(?:v(?:er(?:sion)?)?\.?\s*\d+(?:\.\d+)*|(?:19|20)\d{2})\b', re.I)
SUFFIX_VERSION = re.compile(
    rf'(?:{VERSION.pattern}|{NUMBERED_VERSION.pattern})(?:\s+{NUMBERED_VERSION.pattern})?\s*$', re.I)
SOURCE = re.compile(r'^(?:www\.|https?://)|\.(?:com|net|org|io)\b', re.I)
FEATURE = re.compile(r'\b(?:feat(?:uring)?|ft)\.?\s+\S', re.I)
BRACKETS = re.compile(r'[\[(]([^\])]+)[\])]')
CONNECTORS = {'and', 'x', 'vs', 'with', 'featuring', 'feat', 'ft', 'by'}
COMMON = CONNECTORS | {'a', 'an', 'the', 'of', 'to', 'at', 'in', 'on', 'it', 'is', 'i', 'you',
                       'me', 'my', 'this', 'that', 'for', 'be', 'all', 'we', 'your', 'like'}
APOSTROPHES = str.maketrans('', '', "'’‘ʼ`")
LEET = str.maketrans('013457', 'oieast')


def normalize(value):
    value = unicodedata.normalize('NFKD', value.casefold().translate(APOSTROPHES))
    value = ''.join(char for char in value if not unicodedata.combining(char))
    words = re.findall(r'[^\W_]+', value)
    return ' '.join(word for word in words if word not in CONNECTORS)


def compact(value):
    return re.sub(r'(?<=[^\W\d_])[013457](?=[^\W\d_])',
                  lambda match: match[0].translate(LEET), value.replace(' ', ''))


def significant(value):
    return frozenset(word for word in value.split() if word not in COMMON and len(word) > 1)


@dataclass(frozen=True)
class Name:
    full: str
    plain: str
    joined: str
    sorted_words: str
    words: frozenset
    titles: tuple
    reversed_title: str
    artists: frozenset
    versions: frozenset
    remixers: frozenset

@dataclass(frozen=True)
class Title:
    normalized: str
    compact: str
    source: str


@dataclass(frozen=True)
class TitleMatch:
    score: float
    left: Title
    right: Title


def title_representations(value, *, filename=False, artist=''):
    """Keep literal and simplified readings of ambiguous filenames and tags."""
    literal = unicodedata.normalize('NFKC', value)
    raw = literal
    raw = re.sub(r'\[[A-Za-z0-9_-]{11}\]\s*$', '', raw)
    raw = BRACKETS.sub(lambda m: ' ' if SOURCE.search(m[1].strip()) else m[0], raw)
    raw = CLUTTER.sub(' ', re.sub(r'(?<!_)_(?!_)', ' _ ', raw))
    raw = re.sub(r'\[\s*\]|\(\s*\)', ' ', raw)
    source = 'filename' if filename else 'metadata'
    titles = {}

    def add(phrase):
        normalized = normalize(phrase)
        if not normalized:
            # Connector words can themselves be real titles (e.g. "With").
            normalized = ' '.join(re.findall(r'[^\W_]+', phrase.casefold()))
        if normalized:
            titles.setdefault(normalized, Title(normalized, compact(normalized), source))

    def strip_prefix(phrase):
        # Strip repeated album/track indices while keeping the literal title too.
        while match := TITLE_PREFIX.match(phrase):
            phrase = phrase[match.end():]
        return phrase

    def strip_versions(phrase):
        phrase = BRACKETS.sub(
            lambda m: ' ' if (VERSION.search(m[1]) or NUMBERED_VERSION.fullmatch(m[1].strip())
                              or FEATURE.match(m[1].strip())) else m[0], phrase)
        phrase = re.sub(r'\s_\s+([^_]+)$',
                        lambda m: ' ' if VERSION.search(m[1]) else m[0], phrase)
        phrase = phrase.strip(' -_–—')
        while match := SUFFIX_VERSION.search(phrase):
            phrase = phrase[:match.start()].strip(' -_–—')
        return phrase

    for text in dict.fromkeys((strip_versions(raw), raw)):
        clean = strip_prefix(text)
        # Try the whole string and either side of ambiguous artist separators.
        for piece in reversed(TITLE_SEPARATOR.split(clean)):
            if not SUFFIX_VERSION.fullmatch(piece.strip()):
                add(piece)
                add(strip_versions(piece))
        add(clean)
        add(text)
        credit = normalize(artist)
        if credit:
            plain = normalize(clean)
            for prefix, suffix in ((credit + ' ', ''), ('', ' ' + credit)):
                if plain.startswith(prefix) and plain.endswith(suffix):
                    add(plain[len(prefix):len(plain) - len(suffix)])
    add(strip_prefix(literal))
    add(literal)
    return tuple(titles.values())


def title_match(left, right, minimum=70):
    """Exhaustive search, skipping only comparisons that cannot meet the score."""
    exact = {title.compact: title for title in reversed(right)}
    for title in left:
        if title.compact in exact:
            return TitleMatch(100, title, exact[title.compact])
    best = None
    for first in left:
        for second in right:
            threshold = best.score if best else minimum
            points = 0
            forms = [(first.compact, second.compact)]
            if (first.normalized, second.normalized) != forms[0]:
                forms.append((first.normalized, second.normalized))
            for a, b in forms:
                # Indel similarity and SequenceMatcher cannot match more than
                # the length of the shorter string.
                if 200 * min(len(a), len(b)) >= threshold * (len(a) + len(b)):
                    points = max(points, ratio(a, b))
            if points >= minimum and (best is None or points > best.score):
                best = TitleMatch(points, first, second)
    return best


def representation(value, artist='', tag_version='', *, filename=False):
    value = LEADING.sub('', value) if filename else value
    value = CLUTTER.sub(' ', value.replace('__', '_').replace('_', ' _ '))
    value = re.sub(r'\[[A-Za-z0-9_-]{11}\]$', '', value).strip()
    versions = set()
    remixers = set()

    def version(match):
        phrase = match[1]
        labels = VERSION.findall(phrase)
        if labels or NUMBERED_VERSION.fullmatch(phrase.strip()):
            versions.update(normalize(label) for label in labels)
            versions.update(normalize(m[0]) for m in NUMBERED_VERSION.finditer(phrase))
            credit = normalize(NUMBERED_VERSION.sub(' ', VERSION.sub(' ', phrase)))
            if credit:
                remixers.add(credit)
            return ' '
        return match[0]

    full = normalize(' '.join((artist, value, tag_version)))
    core = BRACKETS.sub(version, value)
    # A download often uses underscores in place of parentheses around version credits.
    core = re.sub(r'\s_\s+([^_]+)$', version, core)
    versions.update(normalize(label) for label in VERSION.findall(core + ' ' + tag_version))
    if match := SUFFIX_VERSION.search(core):
        versions.update(normalize(m[0]) for m in NUMBERED_VERSION.finditer(match[0]))
    if tag_version:
        versions.update(normalize(m[0]) for m in NUMBERED_VERSION.finditer(tag_version))
        credit = normalize(VERSION.sub(' ', tag_version))
        if credit:
            remixers.add(credit)
    core = VERSION.sub(' ', core)
    pieces = tuple(filter(None, map(normalize, SEPARATOR.split(core))))
    plain = normalize(' '.join((artist, core)))
    words = significant(plain)
    titles = pieces[-1:] if filename else tuple(dict.fromkeys(filter(None, (normalize(core), *pieces[-1:]))))
    if not titles and plain:
        titles = (plain,)
    return Name(full, plain, compact(plain), ' '.join(sorted(plain.split())), words, titles,
                pieces[0] if len(pieces) > 1 else '',
                significant(normalize(artist)) | (significant(pieces[0]) if len(pieces) > 1 else frozenset()),
                frozenset(versions), frozenset(remixers))


def ratio(left, right):
    if not left or not right:
        return 0
    if fuzz is not None:
        return fuzz.ratio(left, right)
    return 100 * SequenceMatcher(None, left, right, autojunk=False).ratio()


def token_ratio(a, b):
    if not a.words or not b.words:
        return 0
    if fuzz is not None:
        return fuzz.token_set_ratio(a.plain, b.plain)
    shared = a.words & b.words
    if not shared:
        return 0
    start = ' '.join(sorted(shared))
    left, right = (' '.join(filter(None, (start, ' '.join(sorted(words - shared)))))
                   for words in (a.words, b.words))
    return max(ratio(start, left), ratio(start, right), ratio(left, right))


def partial_ratio(left, right):
    if fuzz is not None:
        return fuzz.partial_ratio(left, right)
    if len(left) > len(right):
        left, right = right, left
    if left in right:
        return 100
    blocks = SequenceMatcher(None, left, right, autojunk=False).get_matching_blocks()
    return max((ratio(left, right[max(0, block.b - block.a):max(0, block.b - block.a) + len(left)])
                for block in blocks if block.size >= 2), default=0)


def similarity(a, b, duration_difference, frequency, population):
    """Return the strongest score and any independent structural title evidence."""
    if not a.joined or not b.joined:
        return 0, '', '', False, False
    if a.joined == b.joined and (a.words or b.words):
        return 100, 'compact name', 'Shared normalized name', True, False
    shared = a.words & b.words
    distinctive = {word for word in shared
                   if len(word) >= 4 and frequency.get(word, 0) <= max(4, population * .035)}
    artist = bool((a.artists & b.artists) or (a.remixers & b.remixers))
    title_matches, short_matches = [], []
    title_score = 0
    titles_a = (*a.titles, a.reversed_title)
    titles_b = (*b.titles, b.reversed_title)
    for left in filter(None, titles_a):
        for right in filter(None, titles_b):
            if left == a.reversed_title and right == b.reversed_title:
                continue  # A shared leading artist alone is not title evidence.
            clean_left, clean_right = compact(left), compact(right)
            if min(len(clean_left), len(clean_right)) < 4 or not (significant(left) and significant(right)):
                continue
            if clean_left == clean_right:
                title_matches.append(left)
            elif (min(len(clean_left), len(clean_right)) >= 6
                  and min(len(clean_left), len(clean_right)) >= .72 * max(len(clean_left), len(clean_right))):
                title_score = max(title_score, ratio(clean_left, clean_right))
    for title, other in [(title, b) for title in a.titles] + [(title, a) for title in b.titles]:
        phrase = compact(title)
        if not significant(title) or len(phrase) < 4:
            continue
        if (len(phrase) >= 8 and phrase in other.joined
                and (len(title.split()) > 1 or len(phrase) >= 10)):
            title_matches.append(title)
        elif len(phrase) >= 4 and title in other.words and title in distinctive:
            short_matches.append(title)
    if title_matches:
        return 100, 'title', f'Shared normalized title “{max(title_matches, key=len)}”', True, artist

    # Score ordered, reordered, subset and partial evidence independently. The
    # longest input can add credits or versions without diluting a contained title.
    scores = [(ratio(a.full, b.full), 'version-aware name'), (ratio(a.plain, b.plain), 'name'),
              (ratio(a.sorted_words, b.sorted_words), 'sorted token'), (ratio(a.joined, b.joined), 'compact name')]
    if distinctive or len(shared) >= 2:
        scores.append((token_ratio(a, b), 'token set'))
    if min(len(a.joined), len(b.joined)) >= 9 and (shared or scores[-1][0] >= 48):
        scores.append((partial_ratio(a.joined, b.joined), 'partial name'))
    if title_score >= 70:
        scores.append((title_score, 'extracted title'))
    score, method = max(scores, key=lambda item: item[0])
    near = duration_difference is not None and duration_difference <= 15
    evidence = ''
    if short_matches and (near or artist):
        evidence = f'Distinctive shared title word “{max(short_matches, key=len)}”'
    elif len(distinctive) >= 2:
        evidence = 'Shared distinctive words ' + ', '.join(sorted(distinctive))
    return score, method, evidence, bool(short_matches and (near or artist)), artist
