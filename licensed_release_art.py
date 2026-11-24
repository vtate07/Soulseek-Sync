"""Accept explicitly licensed front artwork from an official release page."""

from html.parser import HTMLParser
import ipaddress
import json
import socket
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import artwork_discovery as discovery


CC0 = 'https://creativecommons.org/publicdomain/zero/1.0'
PLATFORMS = ('youtube.com', 'youtu.be', 'ytimg.com', 'bandcamp.com', 'soundcloud.com',
             'spotify.com', 'apple.com', 'beatport.com', 'qobuz.com', 'tidal.com',
             'deezer.com', 'amazon.com', 'facebook.com', 'instagram.com', 'linktr.ee',
             'youtube-nocookie.com', 'googlevideo.com', 'ggpht.com')


class StructuredData(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        if tag == 'script' and dict(attrs).get('type') == 'application/ld+json':
            self.current = []

    def handle_data(self, data):
        if self.current is not None:
            self.current.append(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self.current is not None:
            self.scripts.append(''.join(self.current))
            self.current = None


def objects(value):
    if isinstance(value, list):
        for item in value:
            yield from objects(item)
    elif isinstance(value, dict):
        yield value
        yield from objects(value.get('@graph', []))


def schema_types(node):
    values = node.get('@type', [])
    return {str(value).rsplit('/', 1)[-1] for value in (values if isinstance(values, list) else [values])}


def page_image(html, url, edition):
    parsed = StructuredData()
    parsed.feed(html.decode('utf-8', errors='replace'))
    for script in parsed.scripts:
        try:
            data = list(objects(json.loads(script)))
        except (ValueError, RecursionError):
            continue
        by_id = {node['@id']: node for node in data if isinstance(node.get('@id'), str)}
        for release in data:
            if (not schema_types(release) & {'MusicAlbum', 'MusicRelease'} or
                    discovery.normalize(str(release.get('name', ''))) != discovery.normalize(edition.title)):
                continue
            images = release.get('image', [])
            for image in objects(images):
                image = by_id.get(image.get('@id'), image) if isinstance(image.get('@id'), str) else image
                licence = str(image.get('license', '')).rstrip('/')
                address = image.get('contentUrl') or image.get('url')
                if 'ImageObject' in schema_types(image) and licence == CC0 and isinstance(address, str):
                    candidate = urljoin(url, address)
                    if origin(url) and origin(candidate) == origin(url):
                        return candidate
    return ''


def origin(url):
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').rstrip('.')
        if (parts.scheme == 'https' and '.' in host and not parts.username and not parts.password
                and parts.port in (None, 443) and not parts.fragment
                and not any(host == domain or host.endswith('.' + domain) for domain in PLATFORMS)):
            return host
    except ValueError:
        pass
    return ''


def public_origin(url):
    host = origin(url)
    if not host:
        return ''
    try:
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        if addresses and all(ipaddress.ip_address(item[4][0]).is_global for item in addresses):
            return host
    except (OSError, ValueError):
        pass
    return ''


def candidates(edition, metadata, cancelled):
    """Use official release relations, and require explicit CC0 on the image."""
    targets = [('release', edition.id)]
    if edition.group:
        targets.append(('release-group', edition.group))
    seen = set()
    for kind, ident in targets:
        if cancelled.is_set():
            return
        result = metadata('MusicBrainz', f'https://musicbrainz.org/ws/2/{kind}/{ident}?inc=url-rels&fmt=json')
        for relation in result.get('relations', []):
            if cancelled.is_set():
                return
            if relation.get('type') != 'official homepage':
                continue
            url = (relation.get('url') or {}).get('resource', '')
            host = public_origin(url)
            if not host or url in seen or len(seen) >= 2:
                continue
            seen.add(url)
            try:
                try:
                    robot_data = discovery._public_read(f'https://{host}/robots.txt', 256 * 1024)
                except HTTPError as exc:
                    if exc.code != 404:
                        raise
                    robot_data = b''
                robots = RobotFileParser()
                robots.parse(robot_data.decode('utf-8', errors='replace').splitlines())
                if not robots.can_fetch('Soulseek DJ Sync Artwork Review', url):
                    continue
                page = discovery._public_read(url, 1024 * 1024, {'text/html', 'application/xhtml+xml'})
                image = page_image(page, url, edition)
                if image and robots.can_fetch('Soulseek DJ Sync Artwork Review', image):
                    yield discovery.Cover(edition.title, f'{host} · CC0', 'High',
                                          'Official release page licenses this image under CC0.',
                                          image, scope='publisher')
                    return
            except (OSError, ValueError):
                continue
