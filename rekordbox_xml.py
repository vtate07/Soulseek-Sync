"""Write and validate the documented Rekordbox playlist XML format."""
import math
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import url2pathname
from xml.etree import ElementTree as ET

from mixxx_metadata import MAX_HOT_CUES, XML_INVALID


def file_url(path):
    path = Path(path)
    if not path.is_absolute():
        raise ValueError(f'Rekordbox requires an absolute audio path: {path}')
    return 'file://localhost' + quote(path.as_posix(), safe='/') if path.as_posix().startswith('/') else (
        'file://localhost/' + quote(path.as_posix(), safe='/:'))


def local_path(location):
    url = urlsplit(location)
    if (url.scheme, url.netloc) != ('file', 'localhost') or url.fragment or url.query:
        raise ValueError(f'Invalid local audio URI: {location}')
    path = Path(url2pathname(url.path))
    if not path.is_absolute() or file_url(path) != location or '\x00' in str(path):
        raise ValueError(f'Invalid audio filename in {location}')
    return path


def decimal(value):
    return f'{value:.8f}'.rstrip('0').rstrip('.') or '0'


def add_track(collection, identifier, track):
    attributes = {key: str(value) for key, value in track['attributes'].items()}
    attributes.update(TrackID=identifier, Location=file_url(track['path']))
    node = ET.SubElement(collection, 'TRACK', attributes)
    grid = track['grid']
    if grid:
        ET.SubElement(node, 'TEMPO', Inizio=decimal(grid['start']), Bpm=decimal(grid['bpm']),
                      Metro=grid['meter'], Battito=str(grid['beat']))
    for mark in sorted(track['marks'].values(), key=lambda mark: (mark['num'], mark['start'])):
        attributes = {'Name': mark['label'], 'Type': str(mark['type']),
                      'Start': decimal(mark['start']), 'Num': str(mark['num'])}
        if mark['end'] is not None:
            attributes['End'] = decimal(mark['end'])
        if mark['color'] is not None:
            color = mark['color']
            attributes.update(Red=str(color >> 16), Green=str((color >> 8) & 255), Blue=str(color & 255))
        ET.SubElement(node, 'POSITION_MARK', attributes)


def build_xml(tracks, playlists):
    root = ET.Element('DJ_PLAYLISTS', Version='1.0.0')
    ET.SubElement(root, 'PRODUCT', Name='Soulseek DJ Sync', Version='1.0', Company='Soulseek DJ Sync')
    collection = ET.SubElement(root, 'COLLECTION', Entries=str(len(tracks)))
    for identifier, track in sorted(tracks.items(), key=lambda item: int(item[0])):
        add_track(collection, identifier, track)
    folders = ET.SubElement(root, 'PLAYLISTS')
    listing = ET.SubElement(folders, 'NODE', Name='ROOT', Type='0')
    crates = None
    names, crate_names = set(), set()
    for key, playlist in playlists.items():
        parent, taken = listing, names
        if playlist['kind'] == 'crate':
            if crates is None:
                crates = ET.SubElement(listing, 'NODE', Name='Mixxx Crates', Type='0')
            parent, taken = crates, crate_names
        title = XML_INVALID.sub('', playlist['name']).strip() or 'Untitled'
        if title.casefold() in taken:
            title = f'{title} ({key.replace(":", " ")})'
        if title.casefold() in taken:
            raise ValueError(f'Duplicate playlist name after XML normalization: {title}')
        taken.add(title.casefold())
        node = ET.SubElement(parent, 'NODE', Name=title, Type='1', KeyType='0',
                             Entries=str(len(playlist['members'])))
        for identifier in playlist['members']:
            ET.SubElement(node, 'TRACK', Key=identifier)
    listing.set('Count', str(len(listing)))
    if crates is not None:
        crates.set('Count', str(len(crates)))
    ET.indent(root, space='  ')
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


def validate_xml(path, resolve_audio=lambda path: path):
    """Reject incomplete references, invalid cue/grid values and unavailable files."""
    root = ET.parse(path).getroot()
    collection = root.find('COLLECTION')
    folder = root.find('./PLAYLISTS/NODE')
    if (root.tag != 'DJ_PLAYLISTS' or root.get('Version') != '1.0.0' or root.find('PRODUCT') is None
            or collection is None or folder is None or folder.get('Name') != 'ROOT' or folder.get('Type') != '0'):
        raise ValueError('Invalid Rekordbox XML root structure.')
    if collection.get('Entries') != str(len(collection)):
        raise ValueError('Rekordbox Collection count does not match the XML tracks.')
    paths, locations = {}, set()
    for track in collection:
        identifier = track.get('TrackID', '')
        if (track.tag != 'TRACK' or not identifier.isascii() or not identifier.isdecimal()
                or not 0 < int(identifier) <= 2147483647 or identifier in paths):
            raise ValueError(f'Invalid or repeated track ID {identifier}')
        location = local_path(track.get('Location', ''))
        audio = resolve_audio(location)
        info = audio.stat()
        identity = (info.st_dev, info.st_ino)
        if not audio.is_file() or not info.st_size or identity in locations:
            raise ValueError(f'Missing, empty or repeated Collection audio at {location}')
        paths[identifier] = location
        locations.add(identity)
        slots, grids = set(), 0
        for marker in track:
            if marker.tag == 'TEMPO':
                grids += 1
                start, bpm = float(marker.get('Inizio', 'nan')), float(marker.get('Bpm', 'nan'))
                if (grids > 1 or not math.isfinite(start) or start < -60 or not 0 < bpm <= 1000
                        or marker.get('Metro') != '4/4' or marker.get('Battito') not in ('1', '2', '3', '4')):
                    raise ValueError(f'Invalid TEMPO in track {identifier}')
            elif marker.tag == 'POSITION_MARK':
                slot, kind = int(marker.get('Num', '-2')), marker.get('Type')
                start = float(marker.get('Start', 'nan'))
                end = float(marker.get('End', 'nan'))
                if (not -1 <= slot < MAX_HOT_CUES or slot in slots or kind not in ('0', '4')
                        or not math.isfinite(start) or start < 0
                        or (kind == '4' and (not math.isfinite(end) or end <= start))):
                    raise ValueError(f'Invalid cue or loop in track {identifier}')
                colors = [marker.get(color) for color in ('Red', 'Green', 'Blue')]
                if any(c is not None for c in colors):
                    if not all(c is not None and c.isdecimal() and 0 <= int(c) <= 255 for c in colors):
                        raise ValueError(f'Invalid cue color in track {identifier}')
                if slot >= 0:
                    slots.add(slot)
            else:
                raise ValueError(f'Unexpected track element {marker.tag}')
    validate_folder(folder, paths)
    return paths


def validate_folder(node, paths):
    if node.tag != 'NODE' or not node.get('Name'):
        raise ValueError('Invalid playlist XML node.')
    if node.get('Type') == '0' and node.get('Count') == str(len(node)):
        for child in node:
            validate_folder(child, paths)
    elif node.get('Type') == '1' and node.get('KeyType') == '0' and node.get('Entries') == str(len(node)):
        if not all(child.tag == 'TRACK' and child.get('Key') in paths for child in node):
            raise ValueError(f'Unresolved track in playlist {node.get("Name")}')
    else:
        raise ValueError(f'Incorrect XML type or count in playlist {node.get("Name")}')
