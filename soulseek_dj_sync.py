#!/usr/bin/env python3
"""Soulseek Sync -- YouTube/SoundCloud -> Soulseek/source fallback -> MP3.

macOS / Python 3.9+, only stdlib. Requires Sockseek 3.0.6, ffmpeg, ffprobe,
yt-dlp (metadata, YouTube Opus and best-available SoundCloud fallback downloads).
Run without args for an interactive menu; see README for CLI commands.

Download policy:
 - accepts lossless audio, MP3 and AAC/ALAC M4A from Soulseek
  - downloads native yt-dlp fallback audio and encodes MP3 at the source bitrate ceiling
  - checks complete decoding; preserves questionable candidates for review
 - validates converted MP3s too; spectral measurements do not prove origin
 - preserves existing library files until a replacement is fully verified
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
import datetime as dt
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import ExitStack, closing, contextmanager, nullcontext
from difflib import SequenceMatcher
from fractions import Fraction
from dataclasses import dataclass, replace
from datetime import datetime
import time
from urllib.parse import parse_qs, urlsplit, quote
from spectrum_cutoff import DEFAULT_CUTOFF_HZ
import audio_quality
from artist_credits import normalize, credit_info, artist_variants, candidate_identity, matching_credit_keys
from artist_credits import soulseek_primary_artists
from song_titles import release_form, EXTENDED_LABEL, RADIO_LABEL, VIDEO_WORDS, clean_title, _title_parts, _UNSAFE, soulseek_content_rating, format_title, is_version_label
from song_titles import is_music_video, youtube_audio_preference, youtube_song_title
import dj_sync_runtime as runtime
from dj_sync_runtime import run_command
import soundcloud_support as soundcloud
import spotify_source

HOME = Path.home()
DEST = HOME / "Music" / "Updated Mixxx"
DATA = runtime.app_data_dir(home=HOME)
CONFIG_FILE = DATA / "config.json"
DATABASE = DATA / "quality.sqlite3"
REPORT_DIR = runtime.reports_dir(Path(__file__).resolve().parent, DATA)
REVIEW_DIR = HOME / "Music" / "DJ Sync Review"
AUDIO_EXTS = {'.mp3', '.flac', '.wav', '.wave', '.aif', '.aiff', '.m4a'}
MP3_HIGH_RATES = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
MP3_LOW_RATES = (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
MP3_HIGH_SAMPLE_RATES = (32000, 44100, 48000)
MP3_LOW_SAMPLE_RATES = (8000, 11025, 12000, 16000, 22050, 24000)
SOULSEEK_LOSSLESS = ('.flac', '.wav', '.wave', '.aif', '.aiff')
SOULSEEK_FORMATS = 'mp3,' + ','.join(ext[1:] for ext in SOULSEEK_LOSSLESS) + ',m4a'
BAD_NAMES = {".incomplete", ".part"}
MIN_CUTOFF_HZ = int(DEFAULT_CUTOFF_HZ)
MAX_SOURCE_ATTEMPTS = 6
SOULSEEK_READY_WAIT = 20
DOWNLOAD_TIMING = {
    'download_started_at': 'TEXT',
    'download_completed_at': 'TEXT',
    'download_elapsed_seconds': 'REAL',
    'queue_seconds': 'REAL',
    'transfer_seconds': 'REAL',
    'avg_transfer_bytes_per_second': 'REAL',
    'track_elapsed_seconds': 'REAL',
}
OPUS_EXTS = {'.opus', '.ogg', '.webm'}
SOUNDCLOUD_AUDIO_FORMAT = 'bestaudio[acodec=flac]/bestaudio[acodec=alac]/bestaudio/best'
SOUNDCLOUD_SOURCE_EXTS = OPUS_EXTS | {'.mp3', '.aac', '.m4a', '.mp4', '.flac', '.wav', '.wave', '.aif', '.aiff', '.alac', '.wma', '.mp2'}
EXTRACTED_MP3_SOURCES = {'youtube_opus_q0', 'soundcloud_best_q0'}
UNRESPONSIVE_USERS = set()
EVENT_FILE = None
EVENT_TRACKER = None
# Sockseek has separate worker pools; limiting jobs alone leaves searches and
# metadata extractors running concurrently.
SOCKSEEK_LIMITS = ["--concurrent-jobs", "1", "--concurrent-searches", "1",
                   "--concurrent-extractors", "1"]
SOCKSEEK_TRANSFER_LIMITS = ['--max-stale-time', '2147483647', '--max-retries', '1',
                            '--unknown-error-retries', '1', '--progress-json', '--remote', '',
                            '--no-incomplete-ext', 'false', '--interactive', 'false', '--yt-dlp', 'false']


def timestamp():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def emit_event(event, **details):
    if EVENT_FILE is None:
        return
    if event == 'source' and EVENT_TRACKER is not None:
        details.setdefault('index', EVENT_TRACKER.current)
    try:
        with EVENT_FILE.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'event': event, **details}, ensure_ascii=False) + '\n')
    except OSError as exc:
        print('Progress event could not be written:', exc, file=sys.stderr)


def slug(value, max_len=95):
    value = re.sub(r"[^\w\-. ]+", "_", str(value), flags=re.UNICODE).strip(" ._")
    return (value or "untitled")[:max_len]


def default_config():
    return {"output_dir": str(DEST), "keep_lossless_sources": False,
            "playlists": [], "youtube_sign_in_browser": "firefox",
            "soulseek_shorter_tolerance": 3, "soulseek_start_timeout": 45,
            "soulseek_inactivity_timeout": 120}


def config_load():
    if not CONFIG_FILE.exists():
        return default_config()
    d = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    initial = default_config()
    if 'quality_preset' in d and d['quality_preset'] != audio_quality.preset_name(d['quality_preset']):
        d.pop('quality_preset')
    initial.update(d)
    return initial


def config_save(cfg):
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    settings = dict(cfg)
    if ('quality_preset' in settings and
            settings['quality_preset'] != audio_quality.preset_name(settings['quality_preset'])):
        settings.pop('quality_preset')
    tmp.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(CONFIG_FILE)


@contextmanager
def db():
    DATA.mkdir(parents=True, exist_ok=True)
    cx = sqlite3.connect(str(DATABASE), timeout=30)
    try:
        cx.row_factory = sqlite3.Row
        cx.execute("PRAGMA busy_timeout=30000")
        cx.execute("""CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL, source_ref TEXT, item_name TEXT,
            source_artist TEXT, source_title TEXT, source_file TEXT,
            output_file TEXT, input_codec TEXT, input_bitrate INTEGER,
            sample_rate INTEGER, input_bitdepth INTEGER, spectrum_db REAL,
            spectrum_png TEXT, status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', cutoff_hz REAL,
            audio_source TEXT, credits_json TEXT, media_id TEXT
        )""")
        if 'cutoff_hz' not in {r[1] for r in cx.execute('PRAGMA table_info(events)')}:
            cx.execute('ALTER TABLE events ADD COLUMN cutoff_hz REAL')
        if 'audio_source' not in {r[1] for r in cx.execute('PRAGMA table_info(events)')}:
            cx.execute('ALTER TABLE events ADD COLUMN audio_source TEXT')
        if 'credits_json' not in {r[1] for r in cx.execute('PRAGMA table_info(events)')}:
            cx.execute('ALTER TABLE events ADD COLUMN credits_json TEXT')
            # Let the improved matcher retry old unsuccessful searches once,
            # without invalidating accepted files or their download identities.
            tables = {row[0] for row in cx.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'playlist_selections' in tables:
                cx.execute("UPDATE playlist_selections SET checked_at='' WHERE selection='normal'")
            if 'extended_smart_checks' in tables:
                cx.execute("UPDATE extended_smart_checks SET checked_at='' WHERE status!='UPGRADED'")
        if 'media_id' not in {r[1] for r in cx.execute('PRAGMA table_info(events)')}:
            cx.execute('ALTER TABLE events ADD COLUMN media_id TEXT')
        columns = {r[1] for r in cx.execute('PRAGMA table_info(events)')}
        for column, kind in (('source_playlist_url', 'TEXT'), ('custom_playlist_destination', 'INTEGER'),
                             *DOWNLOAD_TIMING.items()):
            if column not in columns:
                cx.execute(f'ALTER TABLE events ADD COLUMN {column} {kind}')
        cx.execute("""CREATE TABLE IF NOT EXISTS audio_measurements (
            identity TEXT NOT NULL, version INTEGER NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY (identity, version)
        )""")
        cx.execute("""CREATE TABLE IF NOT EXISTS audio_review_queue (
            destination TEXT PRIMARY KEY, payload TEXT NOT NULL
        )""")
        cx.execute("""CREATE TABLE IF NOT EXISTS rejected_audio_shares (
            peer TEXT NOT NULL, share TEXT NOT NULL, size INTEGER NOT NULL,
            retry_after REAL NOT NULL, reason TEXT NOT NULL,
            PRIMARY KEY (peer, share, size)
        )""")
        cx.execute("""CREATE TABLE IF NOT EXISTS rejected_audio_sizes (
            recording TEXT NOT NULL, size INTEGER NOT NULL, reason TEXT NOT NULL,
            PRIMARY KEY (recording, size)
        )""")
        cx.execute("""CREATE TABLE IF NOT EXISTS pcm_quality_references (
            rate INTEGER, channels INTEGER, frames INTEGER, digest TEXT, kbps REAL,
            PRIMARY KEY(rate, channels, frames, digest)
        )""")
        cx.execute("""CREATE TABLE IF NOT EXISTS published_audio_quality (
            path TEXT PRIMARY KEY, identity TEXT NOT NULL, payload TEXT NOT NULL
        )""")
        cx.execute("CREATE INDEX IF NOT EXISTS ix_source_ref ON events(source_ref)")
        cx.commit()
        with cx:
            yield cx
    finally:
        cx.close()


def record(*, connection=None, **kwargs):
    fields = ("created_at", "source_ref", "item_name", "source_artist", "source_title",
              "source_file", "output_file", "input_codec", "input_bitrate", "sample_rate",
              "input_bitdepth", "spectrum_db", "spectrum_png", "status", "reason", "cutoff_hz", "audio_source",
              "credits_json", "media_id", "source_playlist_url", "custom_playlist_destination",
              *DOWNLOAD_TIMING)
    vals = {k: kwargs.get(k) for k in fields}
    vals["created_at"] = timestamp()
    vals["reason"] = vals["reason"] or ""
    with (db() if connection is None else nullcontext(connection)) as cx:
        cx.execute(f"INSERT INTO events ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})",
                   [vals[k] for k in fields])


def find_sockseek():
    return runtime.find_executable('sockseek', explicit=config_load().get('tools', {}).get('sockseek') or None,
                                   home=HOME)


def need_tools(*names):
    tools = config_load().get('tools', {})
    unavailable = []
    for name in names:
        try:
            runtime.find_executable(name, explicit=tools.get(name) or None, home=HOME)
        except RuntimeError:
            unavailable.append(name)
    if unavailable:
        raise RuntimeError("Missing tools: " + ", ".join(unavailable) + ". Install them on PATH or set Tool Paths in the GUI.")


def probe(path, *, timeout=20, include_tags=False):
    p = run_command(["ffprobe", "-v", "error", "-show_entries",
                        "stream=index,codec_type,codec_name,codec_tag_string,bit_rate,sample_rate,bits_per_sample,"
                        "bits_per_raw_sample,channels,duration:stream_disposition=attached_pic:"
                        "format=duration,bit_rate,format_name" + (":format_tags:stream_tags:chapter=start_time,end_time:chapter_tags" if include_tags else ""),
                        "-of", "json", str(path)],
                       capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise ValueError("ffprobe failed: " + p.stderr.strip()[-250:])
    data = json.loads(p.stdout)
    streams = data.get("streams") or []
    s = next((stream for stream in streams if stream.get('codec_type') == 'audio'), None)
    if s is None:
        raise ValueError("No readable audio stream")
    artwork = [stream['index'] for stream in streams if stream.get('codec_type') == 'video'
               and stream.get('disposition', {}).get('attached_pic')]
    f = data.get("format") or {}
    def duration_value(value):
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return None
        return seconds if math.isfinite(seconds) and seconds > 0 else None

    def integer(value):
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    declared = duration_value(f.get('duration'))
    stream_duration = duration_value(s.get('duration'))
    duration = declared or stream_duration or 0
    if s.get('codec_tag_string', '').casefold() in ('enca', 'drms', 'drmi'):
        raise ValueError('Encrypted or DRM-protected audio is unsupported')
    metadata = {"codec": str(s.get("codec_name") or "").lower(),
            "kbps": (integer(s.get("bit_rate")) or integer(f.get("bit_rate"))) / 1000,
            "sample_rate": integer(s.get("sample_rate")),
            "bit_depth": integer(s.get("bits_per_raw_sample")) or integer(s.get("bits_per_sample")),
            "channels": integer(s.get("channels")), "duration": duration,
            "declared_duration": declared, "stream_duration": stream_duration, "container": f.get("format_name"),
            "artwork_streams": artwork}
    if include_tags:
        metadata['audio_streams'] = sum(stream.get('codec_type') == 'audio' for stream in streams)
        metadata['other_streams'] = len(streams) - metadata['audio_streams'] - len(artwork)
        metadata['chapters'] = data.get('chapters', [])
        metadata['stream_kbps'] = integer(s.get('bit_rate')) / 1000
        metadata['container_kbps'] = integer(f.get('bit_rate')) / 1000
        metadata['tags'] = {str(k).lower(): str(v) for entry in (f, s)
                            for k, v in (entry.get('tags') or {}).items()}
    return metadata


def validate_input(path, meta, *, allow_vbr=True):
    """Return a blocking reason or None. Never infer master quality from container."""
    ext, codec = path.suffix.lower(), meta["codec"]
    if ext not in AUDIO_EXTS:
        return "Unsupported file type (use MP3, FLAC, PCM WAV/AIFF or AAC/ALAC M4A)"
    if meta["duration"] <= 1 or meta["duration"] > 7200:
        return "Invalid or implausible duration"
    rate = meta['sample_rate']
    if ext == '.mp3':
        supported_rate = rate in (*MP3_HIGH_SAMPLE_RATES, *MP3_LOW_SAMPLE_RATES)
    elif ext == '.m4a':
        supported_rate = 8000 <= rate <= 192000
    else:
        supported_rate = rate in (44100, 48000)
    if not supported_rate:
        return f'Unsupported sample rate: {rate} Hz'
    if meta["channels"] < 1 or meta["channels"] > 2:
        return "Unsupported channel count (need mono/stereo)"
    if ext == ".mp3":
        if codec != "mp3":
            return "MP3 filename does not contain MP3 audio"
        if allow_vbr and not 8 <= meta['kbps'] <= 325:
            return 'Extracted MP3 reports an invalid bitrate'
        if not allow_vbr and not 315 <= meta["kbps"] <= 325:
            return f"MP3 source reports {meta['kbps']:.1f} kbps, not 320 CBR"
    elif ext == '.m4a':
        if codec not in ('aac', 'alac') or 'm4a' not in (meta.get('container') or '').split(','):
            return 'M4A must contain unencrypted AAC or ALAC audio'
    elif ext == ".flac":
        if codec != "flac":
            return "FLAC filename does not contain FLAC audio"
        if meta["bit_depth"] > 24:
            return "Lossless bit depth above 24-bit"
    else:
        if not is_lossless_codec(codec) or not codec.startswith("pcm_"):
            return "File does not contain uncompressed PCM; refusing lossy conversion"
        if meta["bit_depth"] > 24:
            return "PCM source above 24 bits"
    return None


def quality_identity(path):
    info = path.stat()
    return ':'.join(str(v) for v in (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))


def analyze_audio(path, *, policy='scan', expected_bytes=None, expected_duration=None, preset=None):
    """Cache file measurements; evaluate transfer and format policy for each caller."""
    path = Path(path).expanduser().resolve()
    evidence = {'metadata': {}}
    try:
        identity = quality_identity(path)
        size = path.stat().st_size
    except FileNotFoundError:
        return audio_quality.result('FAIL', ['missing'], ['Completed audio file is missing'], evidence)
    except OSError as exc:
        return audio_quality.result('REVIEW', ['io'], [f'Cannot read audio: {exc}'], evidence)
    evidence.update(file_identity=identity, size_bytes=size,
                    transfer_size_verified=bool(expected_bytes and size == expected_bytes))
    if not path.is_file() or not size or (expected_bytes and size != expected_bytes):
        reason = (f'Transfer produced {size} bytes, expected {expected_bytes}'
                  if expected_bytes else 'Audio path is empty or is not a regular file')
        return audio_quality.result('FAIL', ['transfer_size'], [reason], evidence)
    with db() as cx:
        row = cx.execute('SELECT payload FROM audio_measurements WHERE identity=? AND version=?',
                         (identity, audio_quality.VERSION)).fetchone()
    if row:
        evidence.update(json.loads(row['payload']))
    else:
        try:
            metadata = probe(path)
        except ValueError as exc:
            payload = dict(metadata={}, probe_error=str(exc))
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            return audio_quality.result('REVIEW', ['probe_unavailable'], [f'Could not inspect audio: {exc}'], evidence)
        else:
            evidence['metadata'] = metadata
            try:
                metrics = audio_quality.measure(path, metadata)
                payload = dict(metadata=metadata, **metrics)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                return audio_quality.result('REVIEW', ['analysis_unavailable'], [f'Could not finish audio analysis: {exc}'], evidence)
        try:
            unchanged = quality_identity(path) == identity
        except OSError:
            unchanged = False
        if not unchanged:
            return audio_quality.result('REVIEW', ['changed'], ['Audio changed during verification'], evidence)
        with db() as cx:
            cx.execute('INSERT OR REPLACE INTO audio_measurements VALUES (?, ?, ?)',
                       (identity, audio_quality.VERSION, json.dumps(payload)))
        evidence.update(payload)

    if evidence.get('probe_error'):
        return audio_quality.result('FAIL', ['probe'], [evidence['probe_error']], evidence)
    meta = {**evidence['metadata'], 'duration': evidence.get('decoded_duration') or evidence['metadata']['duration']}
    policy_error = None
    if policy == 'opus':
        policy_error = validate_opus(meta)
    elif policy == 'source':
        policy_error = validate_soundcloud_audio(meta)
        if not policy_error and path.suffix.lower() in ('.m4a', '.mp3'):
            policy_error = validate_input(path, meta, allow_vbr=True)
    elif policy != 'scan':
        policy_error = validate_input(path, meta, allow_vbr=True)
    if not policy_error and meta.get('codec') == 'mp3' and (
            policy in ('soulseek', 'soulseek_candidate') and meta['kbps'] < 315
            or policy == 'source' and meta['kbps'] <= 160):
        evidence['native_low_bitrate'] = meta['kbps']
    if expected_duration is None and evidence.get('normal_decode_completed') and not evidence.get('mp3_frame_duration'):
        # Reuse the transfer's independent length reference only for an unchanged published file.
        try:
            published = published_audio_quality(path)
        except OSError:
            published = None
        if published and published['measurements']:
            expected_duration = published['measurements'][-1].get('expected_duration')
    if not policy_error and not evidence.get('decode_error') and not evidence.get('unsupported'):
        check_pcm_provenance(path, evidence, policy)
    return audio_quality.assess(evidence, policy_error=policy_error, expected_duration=expected_duration,
                                preset=preset or config_load().get('quality_preset'))


def pcm_sha256(path, depth):
    command = ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', str(path),
               '-map', '0:a:0', '-c:a', f'pcm_s{depth}le', '-f', 'hash', '-hash', 'sha256', '-']
    proc = run_command(command, capture_output=True, text=True, timeout=180)
    digest = proc.stdout.strip().removeprefix('SHA256=').lower()
    return digest if not proc.returncode and re.fullmatch('[a-f0-9]{64}', digest) else None


def is_lossless_codec(codec):
    return audio_quality.is_lossless_codec(codec)


def adts_payload_bytes(path, packets):
    """Exclude ADTS transport headers from the AAC packet bitrate."""
    total = 0
    with Path(path).open('rb') as stream:
        for packet in packets:
            stream.seek(int(packet['pos']))
            header = stream.read(7)
            if len(header) != 7 or header[0] != 0xff or header[1] & 0xf6 != 0xf0:
                raise ValueError('Invalid ADTS header')
            size = ((header[3] & 3) << 11) | (header[4] << 3) | (header[5] >> 5)
            protected = not header[1] & 1
            if protected and header[6] & 3:
                raise ValueError('Cannot measure ADTS AAC with multiple CRC-protected blocks')
            overhead = 9 if protected else 7
            if size != int(packet['size']) or size <= overhead:
                raise ValueError('ADTS frame size does not match the audio packet')
            total += size - overhead
    return total


def measured_audio_bitrate(path):
    """Return kbps from the first audio stream's packet bytes and exact duration."""
    try:
        result = run_command(['ffprobe', '-v', 'error', '-select_streams', 'a:0', '-show_packets', '-show_streams',
                              '-show_entries', 'packet=duration,size,pos:stream=time_base:format=format_name',
                              '-of', 'json', str(path)],
                             capture_output=True, text=True, timeout=90)
        if result.returncode:
            raise ValueError(result.stderr.strip())
        report = json.loads(result.stdout)
        time_base = Fraction(report['streams'][0]['time_base'])
        sizes, ticks = 0, 0
        for packet in report['packets']:
            size, duration = int(packet['size']), int(packet['duration'])
            if size <= 0 or duration <= 0:
                raise ValueError('Invalid audio packet size or duration')
            sizes += size
            ticks += duration
        if not ticks or time_base <= 0:
            raise ValueError('No timed audio packets')
        if report.get('format', {}).get('format_name') == 'aac':
            sizes = adts_payload_bytes(path, report['packets'])
        return Fraction(sizes * 8, 1000) / (ticks * time_base)
    except (OSError, subprocess.SubprocessError, KeyError, IndexError, ValueError, TypeError, ZeroDivisionError) as exc:
        raise ValueError('Cannot establish a safe lossy source bitrate from audio packets') from exc


def mp3_is_constant_rate(path, *, full=False):
    interval = [] if full else ['-read_intervals', '0%+#180']
    result = run_command(['ffprobe', '-v', 'error', '-select_streams', 'a:0',
                          *interval, '-show_entries', 'packet=size',
                          '-of', 'json', str(path)], capture_output=True, text=True, timeout=90 if full else 15)
    if result.stderr:
        return False
    if result.returncode:
        return False
    sizes = [int(row['size']) for row in json.loads(result.stdout).get('packets', [])]
    return len(sizes) >= 40 and max(sizes) - min(sizes) <= 1


def mp3_encoding_settings(path, metadata, sample_rate=None):
    codec = metadata['codec']
    if not codec:
        raise ValueError('Cannot identify source codec')
    lossless = is_lossless_codec(codec)
    ceiling = Fraction(320) if lossless else measured_audio_bitrate(path)
    if sample_rate is None:
        native = metadata['sample_rate']
        if ceiling < 32:
            sample_rate = native if native in MP3_LOW_SAMPLE_RATES else 22050
        else:
            sample_rate = native if native in MP3_HIGH_SAMPLE_RATES else (48000 if native % 48000 == 0 else 44100)
    if sample_rate not in (*MP3_HIGH_SAMPLE_RATES, *MP3_LOW_SAMPLE_RATES):
        raise ValueError(f'Unsupported MP3 encoding sample rate: {sample_rate} Hz')
    rates = MP3_HIGH_RATES if sample_rate in MP3_HIGH_SAMPLE_RATES else MP3_LOW_RATES
    bitrate = max((rate for rate in rates if rate <= ceiling), default=0)
    if not bitrate or (lossless and bitrate != 320):
        raise ValueError('No policy-compliant MP3 bitrate for the requested sample rate')
    return bitrate, sample_rate, ceiling


def check_pcm_provenance(path, evidence, policy):
    """Look for exact PCM correspondence to an independently scanned low-bitrate MP3."""
    meta = evidence['metadata']
    codec = meta['codec']
    frames = evidence.get('decoded_samples_per_channel', 0)
    if not frames or evidence.get('decoded_duration', 0) < 10 or evidence.get('high_band_db') is None:
        return
    mp3 = codec == 'mp3' and meta.get('container') == 'mp3'
    reference = policy == 'scan' and mp3 and 0 < meta['kbps'] <= 160
    encoded_mp3 = mp3 and 315 <= meta['kbps'] <= 325
    lossless = is_lossless_codec(codec)
    if not (reference or encoded_mp3 or lossless):
        return
    key = (meta['sample_rate'], meta['channels'], frames)
    formats = ('16', '24') if reference else (
        ('mp3-320',) if encoded_mp3 else ('16' if 0 < meta['bit_depth'] <= 16 else '24',))
    with db() as cx:
        matches = {} if reference else {digest: kbps for digest, kbps in cx.execute(
            'SELECT digest, kbps FROM pcm_quality_references WHERE rate=? AND channels=? AND frames=?', key)
                                        if digest.partition(':')[0] in formats}
    if not (reference or matches):
        return
    hashes = {name: digest for name, digest in evidence.get('pcm_hashes', {}).items() if name in formats}
    original_hashes = hashes.copy()
    try:
        for format_key in formats:
            if format_key in hashes:
                continue
            if format_key == 'mp3-320':
                digest = pcm_sha256(path, 24)
            else:
                digest = pcm_sha256(path, int(format_key))
            if digest:
                hashes[format_key] = f'{format_key}:{digest}'
        if quality_identity(path) != evidence['file_identity']:
            return
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return
    if reference:
        with db() as cx:
            cx.executemany('INSERT OR IGNORE INTO pcm_quality_references VALUES (?, ?, ?, ?, ?)',
                           ((*key, digest, meta['kbps']) for digest in hashes.values()))
    else:
        for digest in hashes.values():
            if digest not in matches:
                continue
            comparison = ('full decoded PCM of a reproduced 320 kbps encode from'
                          if encoded_mp3 else 'full decoded PCM of')
            evidence['upconversion'] = (f'Confirmed fake-quality transcode: matches the {comparison} '
                                        f'a scanned {matches[digest]:.0f} kbps MP3')
            break
    if hashes != original_hashes or evidence.get('upconversion'):
        with db() as cx:
            row = cx.execute('SELECT payload FROM audio_measurements WHERE identity=? AND version=?',
                             (evidence['file_identity'], audio_quality.VERSION)).fetchone()
            if row:
                payload = {**json.loads(row['payload']), 'pcm_hashes': hashes}
                if evidence.get('upconversion'):
                    payload['upconversion'] = evidence['upconversion']
                cx.execute('UPDATE audio_measurements SET payload=? WHERE identity=? AND version=?',
                           (json.dumps(payload), evidence['file_identity'], audio_quality.VERSION))


def cached_bitrate_review(path):
    """Read new bitrate evidence without running a full decode during catalog discovery."""
    with db() as cx:
        row = cx.execute('SELECT payload FROM audio_measurements WHERE identity=? AND version<=? '
                         'ORDER BY version DESC LIMIT 1', (quality_identity(path), audio_quality.VERSION)).fetchone()
    if row:
        evidence = json.loads(row['payload'])
        if evidence.get('spectral_ceiling') or evidence.get('upconversion'):
            result = audio_quality.assess(evidence)
            if result['status'] == 'REVIEW':
                return result
    return None


def published_audio_quality(path):
    path = Path(path)
    with db() as cx:
        row = cx.execute('SELECT identity, payload FROM published_audio_quality WHERE path=?', (str(path),)).fetchone()
    if not row or row['identity'] != quality_identity(path):
        return None
    quality = json.loads(row['payload'])
    if not quality['last_resort']:
        preset = config_load().get('quality_preset')
        assessments = (audio_quality.assess(item, preset=preset) for item in quality['measurements'])
        strongest = max(assessments, key=quality_rank, default=None)
        if strongest and quality_rank(strongest) > quality['rank']:
            quality.update(rank=quality_rank(strongest), reason=strongest['reason'])
    return quality


def quality_rank(analysis):
    if analysis.get('native_low_bitrate'):
        return 3
    shelf = analysis.get('spectral_ceiling') or {}
    if analysis.get('severity') == 'substantial' or (
            shelf.get('edge_hz', 99999) <= 17000 and shelf.get('drop_db', 0) >= 39):
        return 2
    return int(analysis['status'] == 'REVIEW')


def playable_source_order(quality):
    severe_clipping = any(audio_quality.clipping_matches(peak, audio_quality.SUBSTANTIAL_CLIPPING)
                          for analysis in quality['measurements'] for peak in analysis.get('channel_peaks', ()))
    return quality['rank'], severe_clipping


def audit_quality(analysis):
    meta = analysis['metadata']
    return dict(input_codec=meta.get('codec'), input_bitrate=round(meta['kbps']) if 'kbps' in meta else None,
                sample_rate=meta.get('sample_rate'), input_bitdepth=meta.get('bit_depth'),
                spectrum_db=analysis.get('high_band_db'), cutoff_hz=analysis.get('cutoff_hz'))


QUALITY_AUDIT = {'PASS': 'PASS_BASIC_SCREEN', 'REVIEW': 'REVIEW_SPECTRUM', 'FAIL': 'BAD_QUALITY'}


def spectrogram(path, label, *, output_dir=None, duration=None):
    """Render the whole track in chronological, one-minute panels.

    showspectrumpic retains decoded audio until EOF. Bound each invocation to
    60 seconds instead of buffering a potentially two-hour stereo source.
    """
    duration = probe(path)["duration"] if duration is None else duration
    if not math.isfinite(duration) or not 0 < duration <= 7200:
        print("Spectrogram skipped: invalid duration or longer than two hours", file=sys.stderr)
        return None
    folder = Path(output_dir) if output_dir is not None else REPORT_DIR / "Spectrograms"
    folder.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:10]
    png = folder / f"{slug(label)}-{digest}.png"
    base = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
            "-filter_complex_threads", "1"]
    count = math.ceil(duration / 60)
    with tempfile.TemporaryDirectory(prefix="dj-spectrum-") as work:
        for i in range(count):
            panel = Path(work) / f"panel-{i:03d}.png"
            size = "1600x900" if count == 1 else "400x384"
            cmd = base + ["-threads", "1", "-ss", str(i * 60), "-t", str(min(60, duration - i * 60)),
                          "-i", str(path), "-filter_complex",
                          f"[0:a:0]aformat=channel_layouts=stereo,"
                          f"showspectrumpic=s={size}:legend=1:scale=log:mode=combined[v]",
                          "-map", "[v]", "-frames:v", "1", "-threads", "1", str(panel)]
            r = run_command(cmd, capture_output=True, text=True)
            if r.returncode or not panel.is_file():
                print("Spectrogram generation failed:", r.stderr[-350:], file=sys.stderr)
                return None
        if count == 1:
            shutil.copyfile(panel, png)
        else:
            columns = min(4, count)
            cmd = base + ["-threads", "1", "-i", str(Path(work) / "panel-%03d.png"),
                          "-filter_complex", f"tile={columns}x{math.ceil(count / columns)}:nb_frames={count}",
                          "-frames:v", "1", "-threads", "1", str(png)]
            r = run_command(cmd, capture_output=True, text=True)
            if r.returncode:
                print("Spectrogram assembly failed:", r.stderr[-350:], file=sys.stderr)
                return None
            print("Spectrogram panels: left to right, then top to bottom; "
                  "each covers 60 seconds (last may be shorter); time axes restart per panel.", file=sys.stderr)
    return str(png) if png.is_file() else None


def encode_mp3(source, destination, *, sample_rate=None, audio_filter=None):
    """Encode at a verified source bitrate limit, or preserve native MP3 packets."""
    source_identity = quality_identity(source)
    metadata = probe(source)
    codec = metadata['codec']
    copy_audio = (codec == 'mp3' and audio_filter is None and
                  sample_rate in (None, metadata['sample_rate']))
    if copy_audio and metadata.get('container') == 'mp3':
        shutil.copy2(source, destination)
        if quality_identity(source) != source_identity:
            raise ValueError('MP3 source changed during copy')
        return {'source_codec': codec, 'source_kbps': metadata['kbps'],
                'mp3_kbps': metadata['kbps'], 'mode': 'preserved'}
    command = ['ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error', '-xerror',
               '-y', '-i', str(source), '-map', '0:a:0', '-map_metadata', '0', '-id3v2_version', '3']
    for index in metadata.get('artwork_streams', ()):
        command += ['-map', f'0:{index}']
    if metadata.get('artwork_streams'):
        command += ['-c:v', 'copy']
    if copy_audio:
        command += ['-c:a', 'copy']
        bitrate, source_kbps = None, metadata['kbps']
    else:
        bitrate, rate, ceiling = mp3_encoding_settings(source, metadata, sample_rate)
        source_kbps = metadata['kbps'] if is_lossless_codec(codec) else float(ceiling)
        command += ['-c:a', 'libmp3lame', '-b:a', f'{bitrate}k', '-ar', str(rate)]
        if metadata['channels'] > 2:
            command += ['-ac', '2']
        if audio_filter is not None:
            command += ['-af', audio_filter]
    result = run_command(command + [str(destination)], capture_output=True, text=True, timeout=180)
    if result.returncode:
        raise RuntimeError('FFmpeg encoding failed: ' + result.stderr.strip()[-350:])
    output = probe(destination)
    if (quality_identity(source) != source_identity or output['codec'] != 'mp3'
            or not output['duration'] or (bitrate is not None and output['kbps'] != bitrate)):
        raise ValueError('MP3 output or source changed during bitrate verification')
    return {'source_codec': codec, 'source_kbps': source_kbps, 'mp3_kbps': output['kbps'],
            'mode': 'preserved' if copy_audio else 'lossless source' if is_lossless_codec(codec) else 'lossy source'}


def encoding_description(encoding):
    if encoding['mode'] == 'preserved':
        return 'Original MP3 encoding preserved'
    codec = encoding['source_codec'].upper()
    return (f"{codec} source {encoding['source_kbps']:g} kbps converted to {encoding['mp3_kbps']:g} kbps MP3"
            + (' (lossy format conversion)' if encoding['mode'] == 'lossy source' else ' (lossless source codec)'))


def handle_audio(path, *, cfg=None, item_name='', artist='', title='', uri='', hook=False,
                 allow_opus=False, youtube_mp3=False, credits_json=None,
                 fallback_source=None, media_id=None, analysis=None, measurements=None):
    """Prepare a verified file for publication; callers decide when to publish."""
    cfg = config_load() if cfg is None else cfg
    src = Path(path).expanduser().resolve()
    context = dict(source_ref=uri, item_name=item_name, source_artist=artist,
                   source_title=title or src.stem, source_file=str(src),
                   audio_source=fallback_source if fallback_source == 'soundcloud_best_q0' else
                                'youtube_opus_q0' if youtube_mp3 else None,
                   credits_json=credits_json, media_id=media_id)
    policy = ('opus' if allow_opus else 'source' if youtube_mp3 or fallback_source else 'soulseek')
    try:
        need_tools('ffmpeg', 'ffprobe')
        source = analysis if analysis is not None else analyze_audio(src, policy=policy)
        context.update(audit_quality(source))
        if source['status'] == 'FAIL' or source.get('upconversion'):
            record(**context, status=QUALITY_AUDIT['FAIL'], reason=source.get('upconversion') or source['reason'])
            return 'failed', None
        if not source.get('decoded_duration'):
            # An unavailable measurement can go to review, but cannot be encoded safely.
            record(**context, output_file=str(src), status=QUALITY_AUDIT['REVIEW'], reason=source['reason'])
            return 'review', src
        shelf = source.get('spectral_ceiling') or {}
        codec = source['metadata'].get('codec') or ''
        if (is_lossless_codec(codec) and shelf.get('edge_hz', 99999) <= 17000
                and shelf.get('drop_db', 0) >= 39):
            record(**context, status='REVIEW_SPECTRUM',
                   reason='Lossless container shows a persistent low shelf. Source bitrate is uncertain.')
            return 'review', src
        status, reason = source['status'], source['reason']
        out = src
        if src.suffix.lower() != '.mp3':
            out = src.with_suffix('.mp3')
            if out.exists() or out.is_symlink():
                record(**context, status='CONFLICT', reason='An MP3 already exists beside the source')
                return 'failed', None
            with tempfile.NamedTemporaryFile(suffix='.mp3', prefix='.dj-temp-', dir=src.parent, delete=False) as f:
                temp = Path(f.name)
            try:
                encoding = encode_mp3(src, temp)
                encoded = analyze_audio(temp, policy='extracted', expected_duration=source['decoded_duration'])
                if encoded['status'] == 'FAIL' or encoded.get('decode_error') or not encoded.get('decoded_duration'):
                    raise RuntimeError('Converted MP3: ' + encoded['reason'])
                if encoding:
                    context['input_bitrate'] = round(encoding['source_kbps'])
                    encoded['encoding'] = encoding
                    reason = reason.rstrip('.') + '. ' + encoding_description(encoding)
                    if encoding['mode'] == 'lossy source' and encoding['source_kbps'] <= 160:
                        encoded.update(native_low_bitrate=encoding['source_kbps'], severity='substantial')
                        status = 'REVIEW'
                if measurements is not None:
                    measurements.append(encoded)
                if abs(encoded['decoded_duration'] - source['decoded_duration']) > 0.15:
                    raise RuntimeError('Converted MP3 length differs from the decoded source')
                if encoded['status'] == 'REVIEW':
                    status, reason = 'REVIEW', reason + '; Converted MP3: ' + encoded['reason']
                if hook:
                    from download_metadata import strip_imported_cues
                    strip_imported_cues(temp)
                publish_new_download(temp, out)
            finally:
                temp.unlink(missing_ok=True)
            if hook and (src.suffix.lower() == '.m4a' or not cfg.get('keep_lossless_sources')):
                src.unlink()
        elif hook:
            from download_metadata import strip_imported_cues
            strip_imported_cues(src)
        if hook:
            out, context['source_title'] = standardize_hook_download(out, artist, uri)
        record(**context, output_file=str(out), status=QUALITY_AUDIT[status], reason=reason)
        print(f'{status}: {out.name} — {reason}', file=sys.stderr)
        return 'success', out
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        record(**context, status='PROCESSING_FAILED', reason=str(exc)[:800])
        print('Processing failed:', exc, file=sys.stderr)
        return 'failed', None


def validate_opus(meta):
    if meta['codec'] != 'opus' or meta['sample_rate'] not in (44100, 48000):
        return 'YouTube fallback is not supported Opus audio'
    if not 1 < meta['duration'] <= 7200 or not 1 <= meta['channels'] <= 2:
        return 'YouTube Opus duration/channel count is unsupported'
    return None


def validate_soundcloud_audio(meta):
    if not meta['codec'] or not 8000 <= meta['sample_rate'] <= 192000:
        return 'Unsupported SoundCloud source codec/sample rate'
    if not math.isfinite(meta['duration']) or not 1 < meta['duration'] <= 7200 or not 1 <= meta['channels'] <= 2:
        return 'SoundCloud source duration/channel count is unsupported'
    return None


def failure_event(uri, item, artist, title, why, status="DOWNLOAD_FAILED", *, media_id=None, source_playlist_url=None):
    record(source_ref=uri, item_name=item, source_artist=artist, source_title=title,
           status=status, reason=why or "Source search/transfer failed", media_id=media_id,
           source_playlist_url=source_playlist_url)


def hook(args):
    if args.action == "success":
        source = Path(args.path).expanduser().resolve()
        analysis = analyze_audio(source, policy='soulseek')
        if analysis.get('upconversion'):
            failure_event(args.uri, args.item, args.artist, args.title, analysis['upconversion'],
                          status='FAKE_QUALITY_SKIPPED')
            print('failed', flush=True)
            return
        if analysis['status'] != 'FAIL':
            try:
                verify_soulseek_source(source, analysis)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                failure_event(args.uri, args.item, args.artist, args.title, str(exc), status='BAD_QUALITY')
                print('failed', flush=True)
                return
        result, file = handle_audio(source, item_name=args.item, artist=args.artist,
                                    title=args.title, uri=args.uri, analysis=analysis, hook=True)
        # stdout is an API to Sockseek update-index; do not print status text there.
        print('success;' + str(file) if result == 'success' and file else 'failed', flush=True)
    elif args.action == "failed":
        failure_event(args.uri, args.item, args.artist, args.title, args.reason)
    elif args.action == "skipped":
        p = Path(args.path) if args.path else None
        if p and p.is_file() and p.suffix.lower() in AUDIO_EXTS:
            # Handle tracks downloaded BEFORE this app was installed. Index is
            # updated to the converted MP3, so future playlist syncs can skip it.
            with db() as cx:
                prior = cx.execute("SELECT * FROM events WHERE output_file=? AND "
                                   "status IN ('PASS_BASIC_SCREEN', 'REVIEW_SPECTRUM') "
                                   "ORDER BY id DESC LIMIT 1", (str(p),)).fetchone()
            if prior:
                record(source_ref=args.uri, item_name=args.item, source_artist=args.artist,
                       source_title=args.title, output_file=str(p),
                       status="SKIPPED_SOCKSEEK_INDEX", reason="Existing verified file")
                print("ignored;" + str(p), flush=True)
            else:
                analysis = analyze_audio(p)
                record(source_ref=args.uri, item_name=args.item, source_file=str(p), output_file=str(p),
                       status=QUALITY_AUDIT[analysis['status']], reason=analysis['reason'], **audit_quality(analysis))
                print('ignored;' + str(p), flush=True)
        else:
            record(source_ref=args.uri, item_name=args.item, source_artist=args.artist,
                   source_title=args.title, output_file=args.path,
                   status="SKIPPED_SOCKSEEK_INDEX", reason="Skipped, no existing audio path supplied")


def quote_arg(s):
    # Values in a Sockseek --on-complete command are parsed by Sockseek, not Python.
    return '"' + str(s).replace('\\', '\\\\').replace('"', '\\"') + '"'


def callback(action, *, update_index=False):
    py = quote_arg(sys.executable)
    script = quote_arg(Path(__file__).resolve())
    parts = [py, script, "_hook", "--action", action,
             "--path", quote_arg("{path}"), "--uri", quote_arg("{uri}"),
             "--item", quote_arg("{item-name}"), "--artist", quote_arg("{sartist}"),
             "--title", quote_arg("{stitle}"), "--reason", quote_arg("{failure-reason}")]
    prefix = f"when={'failure' if action == 'failed' else 'skipped' if action == 'skipped' else 'success'} scope=track lock"
    if update_index:
        prefix += " update-index"
    return prefix + " -- " + " ".join(parts)


def is_youtube_playlist(value):
    p = urlsplit(value)
    return p.hostname in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com") and bool(parse_qs(p.query).get("list"))


def maybe_youtube_video(value):
    p = urlsplit(value)
    return p.hostname in ("youtu.be", "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com")


def is_supported_playlist(value):
    return is_youtube_playlist(value) or soundcloud.is_soundcloud_playlist(value)


def playlist_reference(url):
    """Stable report reference without SoundCloud share credentials."""
    if not url:
        return None
    spotify_id = spotify_source.playlist_id(url)
    if spotify_id:
        return 'https://open.spotify.com/playlist/' + spotify_id
    parts = urlsplit(url)
    if is_youtube_playlist(url):
        return 'https://www.youtube.com/playlist?list=' + quote(parse_qs(parts.query)['list'][0], safe='')
    if soundcloud.is_soundcloud_playlist(url):
        return 'https://' + parts.hostname + '/' + '/'.join(parts.path.strip('/').split('/')[:3])
    return None


def source_media_id(item):
    if item.get('media_id'):
        return item['media_id']
    if item.get('provider') == 'soundcloud':
        ident = str(item.get('id') or '')
        if not ident or ident == 'soundcloud:':
            raise ValueError('SoundCloud track ID is missing')
        return ident if ident.startswith('soundcloud:') else 'soundcloud:' + ident
    ident = youtube_id(item.get('uri'))
    if ident:
        return 'youtube:' + ident
    return 'query:' + str(item['id']) if item.get('id') else None


def selection_ref(item):
    return source_media_id(item) if item.get('provider') == 'soundcloud' else item['uri']


def writable_playlist_folder(folder):
    if not str(folder).strip():
        raise ValueError('Choose a custom destination folder.')
    path = Path(folder).expanduser().resolve()
    if not path.is_dir():
        raise ValueError(f'Destination folder does not exist or is not a directory: {path}')
    try:
        with tempfile.NamedTemporaryFile(prefix='.dj-sync-write-', dir=path):
            pass
    except OSError as exc:
        raise ValueError(f'Destination folder is not writable: {path} ({exc.strerror or exc})') from exc
    return path


def destination_playlist(playlist, folder):
    folder = Path(folder).expanduser().resolve()
    if folder.exists() and not folder.is_dir():
        raise ValueError('Destination is not a folder: ' + str(folder))
    key = hashlib.sha256((playlist['url'] + '\0' + str(folder)).encode()).hexdigest()
    return {**playlist, 'output_dir': str(folder), '_selection_key': 'destination:' + key}


YOUTUBE_AUTH_BROWSERS = ('chrome', 'firefox', 'safari', 'brave', 'edge', 'chromium', 'opera', 'vivaldi', 'whale')
YOUTUBE_AUTH_SETTING = 'youtube_sign_in_browser'


def youtube_age_verification(error):
    return bool(re.search(r'confirm your age|age[- ]restricted|age verification', error, re.I))


def youtube_browser_retry(error, config=None):
    if not (youtube_age_verification(error) or re.search(r'sign in|login required|bot check', error, re.I)):
        return []
    config = config_load() if config is None else config
    browser = config.get(YOUTUBE_AUTH_SETTING)
    if browser in YOUTUBE_AUTH_BROWSERS:
        return ['--cookies-from-browser', browser]
    return []


def youtube_runtime_args(config=None):
    config = config_load() if config is None else config
    tools = config.get('tools', {})
    for runtime_name in ('deno', 'node', 'bun', 'qjs'):
        executable = tools.get(runtime_name) or shutil.which(runtime_name)
        if not executable:
            for folder in (Path('/opt/homebrew/bin'), Path('/usr/local/bin')):
                path = folder / runtime_name
                if path.is_file() and os.access(path, os.X_OK):
                    executable = str(path)
                    break
        if executable:
            name = 'quickjs' if runtime_name == 'qjs' else runtime_name
            return ['--no-js-runtimes', '--js-runtimes', f'{name}:{executable}']
    return []


def youtube_error_detail(error, *, authenticated=False):
    if youtube_age_verification(error):
        guidance = ('Open the video in the browser selected in Tool Paths and complete YouTube’s age check, then retry.'
                    if authenticated else
                    'Choose your signed-in browser under Tool Paths → YouTube sign-in browser, then retry.')
        return 'YouTube requires age verification. ' + guidance
    if re.search(r'challenge|javascript|yt-dlp-ejs|po token|signature|nsig', error, re.I):
        return ('YouTube challenge solving failed. Update yt-dlp with its EJS component and install Deno '
                'or configure a supported JavaScript runtime in Tool Paths.')
    if re.search(r'cookies?|sign in|login|keyring', error, re.I):
        return 'YouTube sign-in failed. Check the selected browser session and cookie access in Tool Paths.'
    if re.search(r'no formats|format.*not available|playable', error, re.I):
        return 'YouTube did not offer a playable audio format.'
    if match := re.search(r'HTTP Error\s+(\d{3})', error, re.I):
        return f'YouTube returned HTTP {match[1]}.'
    return 'YouTube could not provide this video. It may be unavailable, private or restricted.'


def read_youtube_song_metadata(url, runner):
    command = ['yt-dlp', '--ignore-config', '--no-warnings', '--no-playlist',
               '--dump-single-json', '--skip-download', *youtube_runtime_args()]
    options = dict(capture_output=True, text=True, timeout=90)
    result = runner([*command, url], **options)
    retry = youtube_browser_retry(result.stderr or '') if result.returncode else []
    if retry:
        # An authenticated page can expose song metadata even when YouTube
        # offers no playable formats to yt-dlp.
        result = runner([*command, *retry, '--ignore-no-formats-error', url], **options)
    if result.returncode:
        raise RuntimeError('Could not resolve song metadata. ' +
                           youtube_error_detail(result.stderr or '', authenticated=bool(retry)))
    return json.loads(result.stdout)


def youtube_song_to_query(url):
    need_tools("yt-dlp")
    item = read_youtube_song_metadata(url, run_command)
    artist = item.get("artist") or item.get("creator") or ""
    track = item.get("track") or ""
    title = item.get("title") or ""
    duration = item.get("duration")
    if not artist or not track:
        title = re.sub(r"\s*\((?:official|audio|visualizer|lyrics|music video)[^)]*\)", "", title, flags=re.I).strip()
        query = title
    else:
        query = f"{artist} - {track}"
    if duration and 30 < float(duration) < 3600:
        query += f", length={round(float(duration))}"
    return query, item.get("webpage_url") or url


def playlist_metadata(playlist, limit=None, runner=None, *, limit_from_end=False):
    if limit is not None and limit < 1:
        raise ValueError("Track limit must be positive")
    tail = limit if limit_from_end else None
    extraction_limit = None if tail else limit
    spotify_id = spotify_source.playlist_id(playlist['url'])
    if spotify_id:
        client_id = config_load().get(spotify_source.CLIENT_ID_SETTING, '')
        title, entries = spotify_source.read_playlist(spotify_id, client_id, limit, runtime.check_cancelled,
                                                      limit_from_end=bool(tail))
        if playlist.get('name') == playlist_reference(playlist['url']):
            playlist['name'] = title
        tracks = [entry if isinstance(entry, dict) else {} for entry in entries]
        return [{**entry, 'provider': 'spotify', 'title': entry.get('name')} for entry in tracks]
    if soundcloud.is_soundcloud_url(playlist['url']):
        options = {'limit_from_end': True} if tail else {}
        return soundcloud.playlist_entries(playlist['url'], limit=limit, runner=runner, **options)
    runner = runner or run_command
    need_tools("yt-dlp")
    cmd = ["yt-dlp", "--ignore-config", "--no-warnings", "--flat-playlist",
           "--dump-single-json", "--ignore-errors", "--skip-download"]
    if extraction_limit is not None:
        cmd += ["--playlist-end", str(extraction_limit)]
    res = runner(cmd + [playlist["url"]], capture_output=True, text=True, timeout=180)
    try:
        data = json.loads(res.stdout)
    except (TypeError, ValueError):
        raise RuntimeError('Could not read playlist metadata. Check whether the playlist is accessible.') from None
    if not isinstance(data.get('entries'), list):
        raise RuntimeError('The source did not provide a readable playlist.')
    entries = data['entries'][-tail:] if tail else data['entries'][:extraction_limit]
    return [entry if isinstance(entry, dict) else {'title': '[Unavailable entry]'} for entry in entries]


def playlist_track(entry, runner=None, *, enrich=True):
    """Use the normal version only as identity/duration metadata, never as audio."""
    if entry.get('provider') == 'spotify':
        title, artists, seconds, available = spotify_source.track_metadata(entry)
        ident = str(entry.get('id') or '')
        if not (title and artists):
            raise ValueError('Spotify entry has no usable identifying information')
        if not re.fullmatch(r'[A-Za-z0-9]{22}', ident):
            if available:
                raise ValueError('Spotify entry has no usable track ID')
            return {'provider': 'spotify', 'id': '', 'uri': '', 'artist': ', '.join(artists),
                    'artists': artists, 'title': title, 'seconds': seconds or 0}
        uri = f'https://open.spotify.com/track/{ident}'
        return {'provider': 'spotify', 'id': ident, 'uri': uri, 'media_id': 'spotify:' + ident,
                'artist': ', '.join(artists), 'artists': artists, 'title': title, 'seconds': seconds}
    if (entry.get('provider') == 'soundcloud' or
            str(entry.get('ie_key') or entry.get('extractor_key') or entry.get('extractor') or '').lower().startswith('soundcloud') or
            any(soundcloud.is_soundcloud_url(str(entry.get(key) or '')) for key in ('url', 'webpage_url'))):
        return soundcloud.track_metadata(entry, runner=runner)
    runner = runner or run_command
    ident = youtube_id(entry.get("id") or entry.get("url") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", ident):
        raise ValueError("Playlist entry has no usable YouTube video ID")
    uri = f"https://www.youtube.com/watch?v={ident}"
    data = dict(entry)
    ambiguous_credit = isinstance(data.get('artist'), str) and bool(re.search(r'[,;&]|\s[xX]\s', data['artist']))
    needs_metadata = not ((data.get('artist') or data.get('artists')) and data.get('track') and data.get('duration'))
    if enrich and (needs_metadata or (ambiguous_credit and not data.get('artists'))):
        try:
            details = read_youtube_song_metadata(uri, runner)
            if not isinstance(details, dict):
                raise ValueError('Unexpected song metadata format')
            data.update(details)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            if needs_metadata and not (' - ' in str(data.get('title') or '') or
                                       (data.get('track') and (data.get('artist') or data.get('artists')))):
                raise
            print('Could not enrich artist credits; retaining the complete provided credit: ' + str(exc)[-250:],
                  file=sys.stderr)
    title = str(data.get("track") or data.get("title") or "").strip()
    raw_artist = data.get('artist') or data.get('creator') or ''
    if isinstance(raw_artist, list) and not data.get('artists'):
        data['artists'] = raw_artist
    artist = raw_artist.strip() if isinstance(raw_artist, str) else ''
    structured_credits = credit_info({'artists': data.get('artists')})
    structured = structured_credits.primary
    if not artist and structured:
        artist = structured_credits.full
    display = str(data.get('title') or '')
    display_prefix = display.partition(' - ')[0]
    if ' - ' in display:
        metadata_credits = credit_info({'artist': artist, 'artists': data.get('artists')})
        prefix = display_prefix.replace('/', ' ').replace('\\', ' ')
        if candidate_identity(metadata_credits, prefix + ' - Metadata.mp3', '').artist_ok:
            features = credit_info({'artist': display_prefix, 'artists': data.get('artists')}).featured
            if features:
                supplied = data.get('featured_artists')
                data['featured_artists'] = (supplied if isinstance(supplied, list) else []) + list(features)
    def has_version(value):
        return (_title_parts(value)[1] or REMIX_LABEL.search(value) or
                RADIO_LABEL.search(value) or EXTENDED_LABEL.search(value))

    if data.get('track') and has_version(display):
        if not has_version(title):
            title = re.sub(r'^' + re.escape(artist) + r'\s+-\s+', '', display, flags=re.I)
    if not data.get("track") and " - " in title:
        title_artist, title = title.split(" - ", 1)
        if not structured:
            artist = title_artist.strip()
    channel = str(data.get("uploader") or data.get("channel") or "")
    if not artist and not data.get('artists') and channel.endswith(" - Topic"):
        artist = channel[:-8].strip()
    title = youtube_song_title(title)
    title = VIDEO_WORDS.sub(lambda m: m.group() if REMIX_LABEL.search(m.group()) else '', title).strip()
    if not title or title.lower() in ('[deleted video]', '[private video]', '[unavailable entry]', '[unavailable video]'):
        raise ValueError("Playlist entry is unavailable or has no song title")
    seconds = float(data.get("duration") or 0)
    if not math.isfinite(seconds) or seconds < 0:
        seconds = 0
    credits = credit_info({'artist': artist, 'artists': data.get('artists'),
                           'featured_artists': data.get('featured_artists'), 'title': title})
    upload = {'youtube_title': display, 'youtube_channel': channel, 'youtube_version': data.get('version')}
    return {"uri": uri, "id": ident, "artist": credits.full, "title": title, "seconds": seconds,
            'artists': list(credits.primary), 'featured_artists': list(credits.featured),
            **{key: value for key, value in upload.items() if value}}



def youtube_id(ref):
    """Normalize a YouTube watch link or bare video ID for coverage reporting."""
    ref = str(ref or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", ref):
        return ref
    try:
        url = urlsplit(ref)
        if url.hostname in ("youtu.be", "www.youtu.be"):
            return url.path.strip("/").split("/")[0]
        if "youtube.com" in (url.hostname or ""):
            if parse_qs(url.query).get("v"):
                return parse_qs(url.query)["v"][0]
            if url.path.startswith("/shorts/"):
                return url.path.split("/")[2]
    except (ValueError, IndexError):
        pass
    return ""


def youtube_identity(video_id):
    """Read an optional credit hint without creating or migrating the audit DB."""
    if not isinstance(video_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id) or not DATABASE.is_file():
        return None
    cx = None
    try:
        cx = sqlite3.connect(DATABASE.resolve().as_uri() + '?mode=ro', uri=True, timeout=3)
        cx.row_factory = sqlite3.Row
        columns = {row[1] for row in cx.execute('PRAGMA table_info(events)')}
        if not {'id', 'source_ref', 'source_artist', 'source_title', 'status'} <= columns:
            return None
        optional = [name if name in columns else 'NULL AS ' + name for name in ('credits_json', 'media_id')]
        condition = 'source_ref LIKE ?'
        parameters = ['%' + video_id + '%']
        if 'media_id' in columns:
            condition += ' OR media_id=?'
            parameters.append('youtube:' + video_id)
        sql = ('SELECT source_ref,source_artist,source_title,' + ','.join(optional) +
               " FROM events WHERE status IN ('PASS_BASIC_SCREEN','REVIEW_SPECTRUM','EXTENDED_UPGRADED',"
               "'EXTENDED_DOWNLOADED','EXTENDED_EXISTING','NORMAL_FALLBACK') AND (" + condition +
               ') ORDER BY id DESC LIMIT 100')
        for row in cx.execute(sql, parameters):
            if row['media_id']:
                matches = row['media_id'] == 'youtube:' + video_id
            else:
                matches = youtube_id(row['source_ref']) == video_id
            if not matches or not row['source_artist'] or not row['source_title']:
                continue
            identity = {'artist': row['source_artist'], 'title': row['source_title']}
            try:
                stored = json.loads(row['credits_json']) if row['credits_json'] else {}
                if isinstance(stored, dict):
                    for name in ('artists', 'featured_artists'):
                        if isinstance(stored.get(name), list):
                            identity[name] = [artist for artist in stored[name] if isinstance(artist, str) and artist.strip()]
            except (ValueError, TypeError):
                pass
            return identity
    except sqlite3.Error:
        return None
    finally:
        if cx is not None:
            cx.close()
    return None


def normalized_title(value):
    value = re.sub(r"\((?:official|lyric|visualizer|audio|music video)[^)]*\)", "", str(value), flags=re.I)
    return " ".join(re.findall(r"[a-z0-9]+", value.lower()))


def coverage_report(playlist_url, limit=None, output_dir=None, *, limit_from_end=False):
    """Optional cross-check against provider IDs (NOT download evidence).

    A mismatch is reported as UNCONFIRMED, never incorrectly declared missing.
    """
    from_soundcloud = soundcloud.is_soundcloud_url(playlist_url)
    try:
        need_tools('yt-dlp')
        if limit_from_end:
            entries = playlist_metadata({'url': playlist_url}, limit=limit, limit_from_end=True)
        elif from_soundcloud:
            entries = playlist_metadata({'url': playlist_url}, limit=limit)
        else:
            cmd = ["yt-dlp", "--ignore-config", "--no-warnings", "--flat-playlist",
                   "--dump-single-json", "--ignore-errors"]
            if limit:
                cmd += ["--playlist-end", str(limit)]
            resp = run_command(cmd + [playlist_url], capture_output=True, text=True)
            if resp.returncode:
                raise RuntimeError(resp.stderr.strip()[-250:])
            data = json.loads(resp.stdout)
            entries = [e for e in data.get('entries', []) if isinstance(e, dict)]
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print('Playlist coverage check unavailable:', exc)
        return None
    with db() as cx:
        events = list(cx.execute("SELECT * FROM events ORDER BY id DESC"))
    latest_by_id = {}
    scope = Path(output_dir).expanduser().resolve() if output_dir else None
    for event in events:
        if event['status'] in ('SOULSEEK_REQUESTED', 'SOULSEEK_EXTENDED'):
            continue
        if scope and event['output_file'] and Path(event['output_file']).resolve().parent != scope:
            continue
        media_id = event['media_id'] or ''
        if from_soundcloud:
            ident = media_id if media_id.startswith('soundcloud:') else ''
        else:
            ident = (media_id.split(':', 1)[1] if media_id.startswith('youtube:') else
                     youtube_id(event['source_ref']) if not media_id else '')
        if ident and ident not in latest_by_id:
            latest_by_id[ident] = event
    rows = []
    for entry in entries:
        ident = str(entry.get("id") or "")
        if from_soundcloud and ident and not ident.startswith('soundcloud:'):
            ident = 'soundcloud:' + ident
        expected = str(entry.get("title") or "Unknown")
        event = latest_by_id.get(ident)
        # Different YouTube extractors can expose their URIs differently.
        # Fuzzy title fallback is used only for 'possible match', never success.
        if event:
            status = event["status"]
            reason = event["reason"]
            path = event["output_file"] or ""
            if status in ("PASS_BASIC_SCREEN", "REVIEW_SPECTRUM", "SKIPPED_SOCKSEEK_INDEX", "EXTENDED_UPGRADED",
                          "EXTENDED_DOWNLOADED", "NORMAL_FALLBACK", "EXTENDED_EXISTING", "SOURCE_DOWNLOADED", "SOURCE_EXISTING"):
                if not path or not Path(path).is_file():
                    status = "MISSING_OR_UNCONFIRMED_LOCAL_FILE"
                    reason = "No confirmed existing MP3 file at the indexed path"
        else:
            norm = normalized_title(expected)
            potential = []
            for row in events:
                if row['status'] in ('SOULSEEK_REQUESTED', 'SOULSEEK_EXTENDED'):
                    continue
                candidate = normalized_title(" ".join([row["source_artist"] or "", row["source_title"] or ""]))
                if candidate and SequenceMatcher(None, norm, candidate).ratio() >= 0.68:
                    potential.append(row)
            if potential:
                status = "UNCONFIRMED_TITLE_MATCH"
                reason = "Similar title in download history; verify track manually (no matching video ID)"
                path = potential[0]["output_file"] or ""
            else:
                status = "UNCONFIRMED_NO_EVENT"
                reason = "No matching completion event; may be unavailable, skipped, or from an older run"
                path = ""
        rows.append((ident, expected, status, path, reason))
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    dest = REPORT_DIR / ("playlist_checklist_" + hashlib.sha256(playlist_url.encode()).hexdigest()[:10] + ".csv")
    with dest.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["media_id" if from_soundcloud else "youtube_id", "source_title" if from_soundcloud else "youtube_title",
                    "status", "local_file", "notes"])
        w.writerows(rows)
    flagged = sum(status not in ("PASS_BASIC_SCREEN", "SKIPPED_SOCKSEEK_INDEX", "EXTENDED_UPGRADED",
                                 "EXTENDED_DOWNLOADED", "NORMAL_FALLBACK", "EXTENDED_EXISTING", "SOURCE_DOWNLOADED", "SOURCE_EXISTING")
                  for _, _, status, _, _ in rows)
    print(f"Playlist coverage: {len(rows)} entries; {flagged} flagged or unconfirmed for review.")
    print("Playlist checklist:", dest)
    return dest


def preview_playlist(url, *, limit=None, name=None, limit_from_end=False):
    if limit_from_end or soundcloud.is_soundcloud_url(url):
        options = {'limit_from_end': True} if limit_from_end else {}
        for number, entry in enumerate(playlist_metadata({'url': url}, limit=limit, **options), 1):
            print(f"{number}. {entry.get('title') or entry.get('id') or 'Unavailable track'}")
        return 0
    options = {'limit': limit, 'dry_run': True}
    if name is not None:
        options['name'] = name
    return sockseek_run(url, **options)


def sockseek_run(source, *, limit=None, name=None, single=False, dry_run=False, defer_reports=False):
    need_tools("ffmpeg", "ffprobe")
    exe = find_sockseek()
    cfg = config_load()
    output = Path(cfg["output_dir"]).expanduser()
    output.mkdir(parents=True, exist_ok=True)
    cmd = [exe, source, "--output-dir", str(output),
           "--format", SOULSEEK_FORMATS, "--pref-format", "flac,mp3,m4a",
           "--min-bitrate", "0",
           "--max-samplerate", "48000", "--max-bitdepth", "24",
           "--length-tol", "4", "--strict-title",
           "--skip-check-cond", "--write-index"] + SOCKSEEK_LIMITS
    if single:
        cmd += ["--song"]
    if limit:
        cmd += ["--number", str(limit)]
    if dry_run:
        cmd += ["--print", "jobs-full"]
    else:
        cmd += ["--on-complete", callback("success", update_index=True),
                "--on-complete", "+ " + callback("failed"),
                "--on-complete", "+ " + callback("skipped", update_index=True)]
    print("\nUsing only Soulseek for audio (YouTube provides metadata).")
    print("Output:", output)
    print("Source:", source)
    print("Preferring lossless and high-quality native MP3. Lossy conversions are capped at the source bitrate.")
    print("Low-memory mode: one download job, search worker and metadata extractor at a time.")
    if dry_run:
        print("Preview only; no downloads.")
    print()
    cp = run_command(cmd, check=False)
    if cp.returncode:
        print("Sockseek returned exit code", cp.returncode, "-- see its output for errors.")
    if not dry_run and not defer_reports:
        export_report()
        print("\nReport:", REPORT_DIR / "latest_quality_report.csv")
        print("Spectrograms:", REPORT_DIR / "Spectrograms")
        if is_youtube_playlist(source):
            coverage_report(source, limit=limit)
    return cp.returncode


def quality_targets(path):
    root = Path(path).expanduser().resolve()
    if not root.exists():
        raise ValueError(f'Audio path does not exist: {root}')
    if root.is_file():
        return [root]
    return sorted(p for p in root.rglob('*') if p.suffix.lower() in audio_quality.SCAN_EXTENSIONS
                  and not p.is_symlink() and p.is_file() and not p.name.startswith('.dj-'))


def scan_quality(paths, *, canceled=None):
    cfg = config_load()
    with runtime.use_tools(cfg.get('tools', {})), runtime.use_cancellation(canceled):
        for path in paths:
            if canceled and canceled():
                break
            runtime.check_cancelled()
            analysis = analyze_audio(path)
            try:
                saved = published_audio_quality(path)
            except OSError:
                saved = None
            if saved and (saved['last_resort'] or saved['rank']):
                analysis['information'] = [*analysis.get('information', ()), 'Download audit: ' + saved['reason']]
                analysis['last_resort'] = saved['last_resort']
            yield path, analysis


def playlist_quality_paths(playlist):
    ensure_tables()
    reference = playlist_reference(playlist['url'])
    with db() as cx:
        rows = cx.execute("""SELECT output_file FROM playlist_selections WHERE playlist_url=?
                           UNION SELECT output_file FROM events WHERE source_playlist_url=?
                           AND status IN ('PASS_BASIC_SCREEN', 'REVIEW_SPECTRUM', 'SOURCE_DOWNLOADED',
                                          'SOURCE_EXISTING', 'EXTENDED_DOWNLOADED', 'NORMAL_FALLBACK')
                           AND output_file IS NOT NULL""", (playlist['url'], reference)).fetchall()
    paths = {Path(row['output_file']) for row in rows
             if Path(row['output_file']).is_file() and not Path(row['output_file']).is_symlink()}
    if not paths:
        folder = Path(playlist.get('output_dir') or
                      Path(config_load()['output_dir']).expanduser() / slug(playlist['name'])).expanduser()
        if folder.is_dir():
            paths.update(quality_targets(folder))
    return sorted(paths)


def write_quality_csv(rows, path):
    # Exclusive creation prevents a mistyped path from overwriting music or another report.
    with Path(path).open('x', newline='', encoding='utf-8-sig') as stream:
        writer = csv.DictWriter(stream, fieldnames=audio_quality.csv_row('', {'status': '', 'reason': '', 'codes': []}))
        writer.writeheader()
        for file, analysis in rows:
            writer.writerow(audio_quality.csv_row(file, analysis))


def scan_existing(path, *, output=None):
    need_tools('ffmpeg', 'ffprobe')
    paths = quality_targets(path)
    rows = []
    try:
        for index, (file, analysis) in enumerate(scan_quality(paths), 1):
            rows.append((file, analysis))
            print(f'[{index}/{len(paths)}] {analysis["status"]} {file.name} — {analysis["reason"]}', flush=True)
    finally:
        if output is not None:
            write_quality_csv(rows, output)
            print(f'Audio quality report: {output}')


def export_report():
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = REPORT_DIR / "latest_quality_report.csv"
    cols = ("created_at", "status", "item_name", "source_artist", "source_title", "source_ref",
            "input_codec", "input_bitrate", "sample_rate", "input_bitdepth", "spectrum_db",
            "source_file", "output_file", "spectrum_png", "cutoff_hz", "audio_source", "credits_json", "media_id", "reason",
            "source_playlist_url", "custom_playlist_destination", *DOWNLOAD_TIMING)
    with db() as cx, path.open("w", newline="", encoding="utf-8-sig") as h:
        writer = csv.writer(h)
        writer.writerow(cols)
        for r in cx.execute("SELECT * FROM events ORDER BY id DESC"):
            writer.writerow([r[k] if r[k] is not None else "" for k in cols])
    return path


def report_summary():
    with db() as cx:
        rows = cx.execute("SELECT * FROM events ORDER BY id DESC LIMIT 100").fetchall()
    print("\nRECENT DOWNLOAD/QUALITY EVENTS")
    if not rows:
        print("No events yet. Existing downloaded files can be checked with the Scan option.")
    for r in rows:
        print(f"{r['status']:<22} {(r['source_title'] or Path(r['source_file'] or '').stem)[:48]}")
        if r["status"] not in ("PASS_BASIC_SCREEN", "SKIPPED_SOCKSEEK_INDEX"):
            print("  ", r["reason"])
    print("\nCSV report:", export_report())
    print("Inspect spectrogram PNGs for suspicious files; spectral activity is NOT proof of authenticity.")


def select_playlist(playlists):
    if not playlists:
        print("No saved playlists. Add a YouTube or SoundCloud playlist first.")
        return None
    if len(playlists) == 1:
        return playlists[0]
    for i, playlist in enumerate(playlists, 1):
        print(f"{i}. {playlist['name']}: {playlist['url']}")
    number = int(input("Playlist number: ").strip()) - 1
    if number not in range(len(playlists)):
        raise ValueError("Invalid playlist number.")
    return playlists[number]


def menu():
    cfg = config_load()
    config_save(cfg)
    while True:
        print("\n" + "=" * 57)
        print("SOULSEEK DJ SYNC - YouTube / SoundCloud to MP3")
        print("Folder:", cfg["output_dir"])
        print("=" * 57)
        print("1. Sync ONE saved playlist (YouTube extended-first / SoundCloud requested version)")
        print("2. Add YouTube / SoundCloud playlist")
        print("3. Download individual song (YouTube/SoundCloud URL or Artist - Title)")
        print("4. Scan/convert existing files and generate spectrograms")
        print("5. View failed/flagged tracks + export CSV report")
        print("6. Preview playlist tracks (no download)")
        print("7. List/remove saved playlists")
        print("8. Check for extended DJ mixes (preview, no downloads)")
        print("9. Download strong extended matches separately for review")
        print("0. Quit")
        action = input("Choose: ").strip()
        try:
            if action == "0":
                return
            if action == "2":
                url = input("YouTube / SoundCloud playlist URL: ").strip()
                if not is_supported_playlist(url):
                    print("That isn't a supported playlist URL.")
                    continue
                name = input("Playlist name: ").strip() or f"Playlist {len(cfg['playlists']) + 1}"
                cfg["playlists"].append({"name": name, "url": url})
                config_save(cfg)
                continue
            if action in ("1", "6"):
                p = select_playlist(cfg["playlists"])
                if p is None:
                    continue
                limit = input("Limit first N tracks (Enter = all): ").strip()
                if action == "1":
                    smart_run(playlists=[p], limit=int(limit) if limit else None)
                else:
                    preview_playlist(p['url'], limit=int(limit) if limit else None, name=p['name'])
            elif action == "3":
                q = input("YouTube/SoundCloud track URL or 'Artist - Title': ").strip()
                single_run(q)
            elif action == "4":
                folder = input(f"Folder/file (Enter = {cfg['output_dir']}): ").strip() or cfg["output_dir"]
                scan_existing(folder)
            elif action == "5":
                report_summary()
            elif action in ("8", "9"):
                folder = input(f"Music folder (Enter = {cfg['output_dir']}): ").strip() or cfg["output_dir"]
                howmany = input("Check first N eligible tracks (Enter = 5; 0 = all): ").strip()
                if action == "9":
                    print("Only strongly matched extended mixes will replace local files.")
                    print("The existing MP3 will be backed up; audio quality is checked first.")
                    if input("Type UPGRADE to proceed: ").strip() != "UPGRADE":
                        print("Cancelled; no music changed.")
                        continue
                extended_run(folder, auto=action == "9", limit=int(howmany) if howmany else 5)
            elif action == "7":
                for i, p in enumerate(cfg["playlists"], 1):
                    print(f"{i}. {p['name']}: {p['url']}")
                x = input("Number to REMOVE, or Enter to keep: ").strip()
                if x:
                    cfg["playlists"].pop(int(x) - 1)
                    config_save(cfg)
            else:
                print("Choose 0-9.")
        except (OSError, RuntimeError, ValueError, IndexError) as exc:
            print("Error:", exc)


def parse_args():
    parser = argparse.ArgumentParser(description="Extended-first MP3 sync with audio screening")
    parser.add_argument('--events-file', help=argparse.SUPPRESS)
    parser.add_argument('--cancel-file', help=argparse.SUPPRESS)
    parser.add_argument('--excluded-users-file', help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command")
    playlist = sub.add_parser("playlist", help="Sync a YouTube or SoundCloud playlist; optionally append into another local playlist folder")
    playlist.add_argument("url")
    playlist.add_argument("--limit", type=int, help="First N tracks")
    playlist.add_argument("--last", action="store_true", help="Apply the limit to the end of the playlist")
    playlist.add_argument("--preview", action="store_true")
    target = playlist.add_mutually_exclusive_group()
    target.add_argument('-o', '--output-dir', help='Exact local destination folder')
    target.add_argument('--into-playlist', help='Append into this saved playlist local folder (name)')
    playlist.add_argument('--custom-destination', action='store_true',
                          help='Require an existing writable --output-dir and exclude new files from Overnight')
    song = sub.add_parser("song", help="Single YouTube/SoundCloud track URL or Artist - Song")
    song.add_argument("query")
    song.add_argument('-o', '--output-dir', help='Destination folder (otherwise choose interactively)')
    replacement = sub.add_parser("_replace-review")
    replacement.add_argument("--track", required=True)
    scan = sub.add_parser("scan", help="Read-only quality scan of existing audio")
    scan.add_argument("path", nargs="?", default=str(DEST))
    scan.add_argument("--csv", help="Write a new companion CSV report for Mixxx → Rekordbox")
    sub.add_parser("report", help="Show recent events + export CSV")
    upgrade = sub.add_parser("extended", help="Check for extended versions or download separate candidates")
    upgrade.add_argument("--path", help="Local music folder or single MP3 (default: Updated Mixxx)")
    upgrade.add_argument("--limit", type=int, default=5, help="First N eligible files (default: 5, 0 means all)")
    upgrade.add_argument("--auto", action="store_true", help="Download high-confidence candidates as separate MP3s")
    smart = sub.add_parser("smart", help="Select one saved playlist; YouTube extended-first, SoundCloud requested versions")
    smart.add_argument("--limit", type=int, help="First N playlist tracks")
    smart.add_argument("--last", action="store_true", help="Apply the limit to the end of the playlist")
    smart.add_argument("--no-upgrade", action="store_true", help="Discover extended candidates but download/keep normal versions")
    smart.add_argument("--max-extended", type=int, default=0, help="Limit new extended searches per playlist (0 = all)")
    smart.add_argument("--force-extended", action="store_true", help="Recheck previously checked versions")
    smart.add_argument("--playlist", help="Saved playlist name (otherwise select one interactively)")
    hookp = sub.add_parser("_hook")
    hookp.add_argument("--action", choices=["success", "failed", "skipped"], required=True)
    for name in ("path", "uri", "item", "artist", "title", "reason"):
        hookp.add_argument("--" + name, default="")
    return parser.parse_args()


def main():
    global EVENT_FILE, EVENT_TRACKER
    args = parse_args()
    previous_signals = {}
    EVENT_FILE, EVENT_TRACKER = None, None
    try:
        tools = config_load().get('tools', {})
        runtime.configure(cancel_file=args.cancel_file,
                          tools={name: path for name, path in tools.items() if isinstance(path, str) and path.strip()})
        if args.events_file:
            EVENT_FILE = Path(args.events_file).expanduser().resolve()
            EVENT_FILE.touch(exist_ok=True)
        if args.excluded_users_file:
            users = json.loads(Path(args.excluded_users_file).read_text(encoding='utf-8'))
            if not isinstance(users, list) or not all(isinstance(user, str) for user in users):
                raise ValueError('Invalid session peer exclusions')
            UNRESPONSIVE_USERS.update(user.casefold() for user in users if user)
        if args.cancel_file:
            def cancel_signal(signum, frame):
                raise KeyboardInterrupt('Cancellation requested')
            for name in ('SIGTERM', 'SIGBREAK'):
                sig = getattr(signal, name, None)
                if sig is not None:
                    previous_signals[sig] = signal.signal(sig, cancel_signal)
        runtime.check_cancelled()
        if args.command == "_hook":
            hook(args)
        elif args.command == "playlist":
            spotify_id = spotify_source.playlist_id(args.url)
            if not (spotify_id or is_supported_playlist(args.url)):
                raise ValueError("YouTube, SoundCloud or Spotify playlist URL required")
            options = {'limit_from_end': True} if args.last and args.limit is not None else {}
            if args.preview:
                if spotify_id:
                    raise ValueError('Use YouTube Replacement Finder to scan a Spotify playlist.')
                sys.exit(preview_playlist(args.url, limit=args.limit, **options))
            reference = playlist_reference(args.url)
            saved = next((p for p in config_load()["playlists"] if p["url"] == args.url), None)
            if saved is None:
                saved = {"name": reference if args.custom_destination or spotify_id else args.url, "url": args.url}
            output = args.output_dir
            if args.custom_destination:
                if output is None:
                    raise ValueError('Custom folder downloads require --output-dir')
                output = writable_playlist_folder(output)
                saved = {**saved, '_custom_destination': True}
            if args.into_playlist:
                cfg = config_load()
                matches = [p for p in cfg['playlists'] if p['name'].casefold() == args.into_playlist.casefold()]
                if len(matches) != 1:
                    raise ValueError('Choose one uniquely named destination playlist')
                output = Path(cfg['output_dir']).expanduser() / slug(matches[0]['name'])
            if output is not None:
                if not str(output).strip():
                    raise ValueError('Destination cannot be empty')
                saved = destination_playlist(saved, output)
            sys.exit(smart_run(playlists=[saved], limit=args.limit, **options))
        elif args.command == "song":
            sys.exit(single_run(args.query, output_dir=args.output_dir) if args.output_dir is not None
                     else single_run(args.query))
        elif args.command == "_replace-review":
            replace_review_with_youtube(json.loads(args.track))
        elif args.command == "scan":
            scan_existing(args.path, output=args.csv)
        elif args.command == "report":
            report_summary()
        elif args.command == "extended":
            extended_run(args.path, auto=args.auto, limit=args.limit)
        elif args.command == "smart":
            if args.playlist:
                matches = [p for p in config_load()["playlists"] if p["name"].lower() == args.playlist.lower()]
                if not matches:
                    raise ValueError("No saved playlist with that name: " + args.playlist)
                if len(matches) != 1:
                    raise ValueError("Multiple saved playlists have that name; select one from the menu.")
            else:
                matches = None
            options = {'limit_from_end': True} if args.last and args.limit is not None else {}
            sys.exit(smart_run(playlists=matches, limit=args.limit, **options,
                 auto_upgrade=not args.no_upgrade, max_extended=args.max_extended,
                 force_extended=args.force_extended))
        else:
            menu()
    except KeyboardInterrupt:
        emit_event('cancelled', message='Cancelled. Already completed tracks remain intact.')
        print("\nInterrupted. Already completed tracks remain intact.")
        sys.exit(130)
    except Exception as exc:
        emit_event('error', message=str(exc))
        print("Error:", exc, file=sys.stderr)
        sys.exit(1)
    finally:
        for sig, handler in previous_signals.items():
            signal.signal(sig, handler)
        runtime.configure()
        EVENT_FILE, EVENT_TRACKER = None, None

# == Internal compatibility aliases (now one Python module) ==
sync = sys.modules[__name__]
extended = sys.modules[__name__]

# == Extended DJ mix detection / upgrade ==
REMIX_LABEL = re.compile(r"\b(?:remix|rework|bootleg|flip|refix|vip|mashup|dub|instrumental|acapella|a\s*cappella|live|sped[ -]?up|slowed)\b", re.I)
RESULT = re.compile(r"^\[\s*(?P<secs>\d+)s/[^\]]*\]\s+(?P<path>.*?\.(?:flac|wave?|aiff?|mp3|m4a))\s+\(nec:", re.I | re.M)
REPORT_NAME = "extended_mix_candidates.csv"
MIN_EXTRA_SECONDS = 25
MAX_EXTRA_SECONDS = 480
MAX_EXTENDED_SECONDS = 900
# Each Sockseek CLI call is a fresh process, so a little cross-call pacing
# helps protect against Soulseek server search-rate bans in long batches.
LAST_SEARCH = 0.0
SEARCH_GAP_SECONDS = 7.0


def pace_search():
    global LAST_SEARCH
    now = time.monotonic()
    if LAST_SEARCH and now - LAST_SEARCH < SEARCH_GAP_SECONDS:
        runtime.cancellable_sleep(SEARCH_GAP_SECONDS - (now - LAST_SEARCH))
    LAST_SEARCH = time.monotonic()


def nrm(text: str) -> str:
    return normalize(text)


def credits_payload(item):
    credits = credit_info(item)
    return json.dumps({'artist': credits.full, 'artists': list(credits.primary),
                       'featured_artists': list(credits.featured),
                       **{key: item[key] for key in ('matched_platform', 'matched_url', 'matched_relation', 'remixers',
                                                    'soulseek_path')
                          if item.get(key)}})


def source_title(credits):
    source = candidate_identity(credits, credits.title.replace('/', ' ').replace('\\', ' ') + '.mp3', '')
    return source.title if source.source == 'filename' else credits.title


def soulseek_query(item):
    credits = credit_info(item)
    title, _ = soulseek_content_rating(source_title(credits))
    title, _ = _title_parts(title, item.get('remixers') or (), raw=True)
    artists = soulseek_primary_artists(credits)
    if not artists or not nrm(title):
        return ''
    artist = nrm(artists[0])
    return f'{artist} {title.casefold().strip(" .!?")}' if artist else ''


SOULSEEK_QUERY_TIMEOUT = 35
SOULSEEK_MAX_CORE_QUERIES = 3


def soulseek_title(item):
    """Keep structured remix credits when the title itself omits the remix label."""
    title = source_title(credit_info(item))
    remixers = item.get('remixers') or ()
    if remixers:
        core, versions = _title_parts(title, remixers, raw=True)
        if versions == {('flip', '')}:
            return f"{core} ({' & '.join(remixers)} Flip)"
        if versions == {('remix', '')} or (not versions and core == title):
            return f"{core} ({' & '.join(remixers)} Remix)"
    return title


def soulseek_search_artists(credits):
    artists = soulseek_primary_artists(credits)
    if len(artists) == 1:
        # A suffix composed of dotted initials is a useful separate search credit.
        collab = re.fullmatch(r"(.+?)\s+&\s+((?:[a-z]\.){2,}[a-z]?)", artists[0], re.I)
        if collab:
            return (*collab.groups(), *artists)
    return artists


@dataclass(frozen=True)
class SoulseekSearchPlan:
    core: tuple
    lossless: str = ''
    title_only: str = ''

    def next_query(self, attempted, candidates):
        for query in self.core:
            if query not in attempted:
                return query
        practical = [candidate for candidate in candidates
                     if candidate.score >= 0.95 and not candidate_backlogged(candidate)]
        credible_lossless = any(candidate_is_lossless(candidate) for candidate in practical)
        if self.lossless and self.lossless not in attempted and not credible_lossless:
            return self.lossless
        if self.title_only and self.title_only not in attempted and not credible_lossless:
            if len({candidate_username(candidate).casefold() for candidate in practical}) <= 1:
                return self.title_only
        return ''


def title_aliases(title):
    for pattern in (r'^\s*9\s*pm\s*["“(]+\s*(till i come)\s*["”)]*\s*$',
                    r'^\s*(still)\s+getting\s+(it)\s*$'):
        m = re.fullmatch(pattern, title, re.I)
        if m:
            return (' '.join(m.groups()) if len(m.groups()) == 1 else f"{m[1]} gettin {m[2]}",)
    return ()


def equivalent_title(core, requested, original):
    return (core == requested or core in {nrm(title) for title in title_aliases(original)}
            or {core, requested} == {'still gettin it', 'still getting it'}
            or {core, requested} == {'9pm till i come', 'till i come'})


def soulseek_search_plan(item, *, require_extended=False):
    credits = credit_info(item)
    artists = soulseek_search_artists(credits)
    title, _ = soulseek_content_rating(soulseek_title(item))
    title_core, versions = _title_parts(title, item.get('remixers') or (), raw=True)
    if not artists or not nrm(title_core):
        return SoulseekSearchPlan(())
    title_core = title_core.strip(' .!?')
    artist = artists[0]
    base = f'{artist} {title_core}'
    named = ' '.join(f'{name} {kind}' for kind, name in sorted(versions) if name)
    version = EXTENDED_LABEL.search(title) or RADIO_LABEL.search(title) or re.search(
        r'\b(?:original|club)\s+(?:mix|edit|version)\b', title, re.I)
    queries = ([f'{title_core} {named}', f'{base} {named}', base] if named else [base])
    aliases = title_aliases(title_core)
    queries.extend(f'{artist} {alias}' for alias in aliases)
    if aliases:
        queries.extend(f'{name} {aliases[0]}' for name in credits.featured)
    if not named and (version or require_extended):
        version_query = "extended mix" if require_extended else version[0]
        queries.append(f'{base} {version_query}')
    queries.extend(f'{name} {title_core}' for name in artists[1:])
    if credits.featured:
        queries.append(f'{artist} {title_core} feat. {credits.featured[0]}')

    def term_key(query):
        return frozenset(nrm(query).split())

    seen = set()

    def unique(values):
        result = []
        for value in values:
            query = ' '.join(value.casefold().split()).strip(' .!?')
            key = term_key(query)
            if key and key not in seen:
                result.append(query)
                seen.add(key)
        return tuple(result)

    core = unique(queries)[:SOULSEEK_MAX_CORE_QUERIES]
    lossless_query = f'{core[0]} flac'
    lossless = '' if 'flac' in nrm(core[0]).split() else lossless_query
    title_only = '' if any(term_key(q) == term_key(title_core) for q in core) else title_core.casefold()
    return SoulseekSearchPlan(core, lossless, title_only)


def tags(path: Path, *, timeout=None) -> dict:
    p = run_command(["ffprobe", "-v", "error", "-show_entries",
                        "format_tags=title,artist,version,mix,bpm,TBPM:stream_tags=title,artist,version,mix,bpm,TBPM", "-of", "json", str(path)],
                       capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        return {}
    try:
        import json
        data = json.loads(p.stdout)
        d = dict(data.get("format", {}).get("tags") or {})
        if data.get("streams"):
            d.update(data["streams"][0].get("tags") or {})
        result = {str(k).lower(): str(v) for k, v in d.items()}
        if path.suffix.casefold() == '.m4a' and not result.get('bpm'):
            from download_metadata import mp4_tempo
            if tempo := mp4_tempo(path):
                result['bpm'] = tempo
        return result
    except (ValueError, IndexError):
        return {}


def filename_credits(path):
    stem = re.sub(r'^\s*(?:\d{1,3}\s+(?i:of)\s+\d{1,3}\s*[-._–—]\s*|\d{1,3}\s*[-._]\s*|0\d{1,2}\s+)',
                  '', path.stem)
    artist, separator, title = stem.partition(' - ')
    return (artist, title) if separator else ('', stem)


def library_duplicates(root, *, canceled=lambda: False, progress=lambda *_: None,
                       exhaustive=False, duration_only=False, cache_path=None):
    """Analyze a library without modifying its audio or DJ databases."""
    from duplicate_scan import scan

    cfg = config_load()
    return scan(root, cache_path=cache_path or DATA / 'duplicates.sqlite3', report_dir=REPORT_DIR,
                tools=cfg.get('tools', {}), preset=cfg.get('quality_preset'), quality_database=DATABASE,
                extensions=AUDIO_EXTS | SOUNDCLOUD_SOURCE_EXTS, identity=quality_identity, digest=audio_digest,
                probe=lambda path: probe(path, include_tags=True), canceled=canceled, progress=progress,
                exhaustive=exhaustive, duration_only=duration_only)


def convert_library_mp3(root, *, delete_sources=False, legacy_formats=False, on_scan_error=None):
    """Convert audio and report success only after the requested retirement is verified."""
    from duplicate_scan import BASE_EXTENSIONS
    from mp3_cleanup import candidates, identity, is_mp3, name_key, require_source, retire, verify

    engine = sys.modules[__name__]
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f'Library folder does not exist: {root}')
    need_tools('ffmpeg', 'ffprobe')
    config = config_load()
    folder_errors = []
    for folder, dirs, filenames in os.walk(root, onerror=folder_errors.append):
        runtime.check_cancelled()
        dirs[:] = [name for name in dirs if not name.startswith('.dj-mp3-recovery-')]
        files = sorted((Path(folder, name) for name in filenames), key=lambda path: name_key(path.name))
        outputs = candidates(files)
        for source in files:
            suffix = source.suffix.casefold()
            if legacy_formats and suffix not in ('.flac', '.m4a'):
                continue
            if not source.is_file() or source.is_symlink():
                continue
            if suffix not in BASE_EXTENSIONS:
                try:
                    probe(source, timeout=5)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    continue
            runtime.check_cancelled()
            try:
                if suffix == '.mp3':
                    if not is_mp3(probe(source)):
                        raise ValueError('This MP3-named file does not contain native MP3 audio.')
                    yield source, 'Skipped', 'Already native MP3.'
                    continue
                source_identity = identity(source)
                metadata = probe(source, include_tags=True)
                require_source(source, metadata)
                if legacy_formats and suffix == '.flac' and metadata['codec'] != 'flac':
                    raise ValueError('This file does not contain FLAC audio.')
                key = source.parent, name_key(source.stem)
                matches = outputs[key]
                if len(matches) > 1:
                    raise ValueError('Multiple case-equivalent MP3 counterparts exist.')
                if matches:
                    destination = matches[0]
                    pair = verify(engine, source, destination)
                    if not delete_sources:
                        yield source, 'Skipped', f'Verified existing MP3: {destination}'
                        continue
                else:
                    destination = source.with_suffix('.mp3')
                    analysis = analyze_audio(source)
                    if analysis['status'] == 'FAIL' or analysis.get('upconversion') or not analysis.get('decoded_duration'):
                        raise ValueError(analysis.get('upconversion') or analysis['reason'])
                    shelf = analysis.get('spectral_ceiling') or {}
                    if (is_lossless_codec(metadata['codec']) and shelf.get('edge_hz', 99999) <= 17000
                            and shelf.get('drop_db', 0) >= 39):
                        raise ValueError('Lossless container has a persistent low shelf. Prior bitrate is unknown.')
                    with tempfile.TemporaryDirectory(prefix='.dj-convert-', dir=source.parent) as folder:
                        pending = Path(folder) / 'output.mp3'
                        encoding = encode_mp3(source, pending)
                        pair = verify(engine, source, pending)
                        if identity(source) != source_identity:
                            raise ValueError('The source changed during conversion.')
                        runtime.check_cancelled()
                        # The link is atomic and fails if a destination already exists.
                        os.link(pending, destination)
                    matches.append(destination)
                    destination_id = identity(destination)
                    if destination_id[:4] != pair.mp3_identity[:4]:
                        raise ValueError('The published MP3 changed.')
                    pair = replace(pair, mp3=destination, mp3_identity=destination_id)
                    record(source_file=str(source), output_file=str(destination), status='LIBRARY_MP3_CONVERTED',
                           input_codec=metadata['codec'], input_bitrate=round(encoding['source_kbps']),
                           reason=encoding_description(encoding))
                detail = str(destination)
                if delete_sources:
                    retired = retire(engine, pair, root, config, REPORT_DIR)
                    detail = f'{destination} · Original moved to {retired["trash"]}'
                yield source, 'Converted', detail
            except FileExistsError:
                yield source, 'Failed', 'An MP3 appeared at the destination. The original was retained.'
            except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
                yield source, 'Failed', str(exc)
    for error in folder_errors:
        if on_scan_error is None:
            yield Path(error.filename or root), 'Failed', str(error)
        else:
            on_scan_error(error)


def convert_library_flac(root, *, delete_sources=False):
    """Compatibility entry point for scripts using the former FLAC/M4A action."""
    yield from convert_library_mp3(root, delete_sources=delete_sources, legacy_formats=True)


def library_entries(path: Path | None = None, limit: int = 0):
    root = Path(path or sync.config_load()["output_dir"]).expanduser().resolve()
    if root.is_file():
        targets = [root] if root.suffix.lower() == ".mp3" else []
    elif root.is_dir():
        targets = sorted(x for x in root.rglob("*") if x.is_file() and x.suffix.lower() == ".mp3")
    else:
        raise ValueError(f"Music path doesn't exist: {root}")
    with sync.db() as cx:
        events = cx.execute("SELECT source_artist,source_title,output_file,status,credits_json,audio_source,source_ref,media_id FROM events "
                            "WHERE output_file IS NOT NULL ORDER BY id DESC").fetchall()
    by_path = {}
    for e in events:
        if e["output_file"] and e["output_file"] not in by_path:
            by_path[e["output_file"]] = e
    result = []
    for p in targets:
        if not p.is_file():
            continue
        try:
            info = sync.probe(p)
        except Exception:
            continue
        if sync.validate_input(p, info, allow_vbr=True):
            continue  # invalid files aren't candidates for replacing existing quality
        t = tags(p)
        history = by_path.get(str(p))
        stem_artist, stem_title = filename_credits(p)
        artist = t.get("artist") or (history["source_artist"] if history else "") or stem_artist
        title = t.get("title") or (history["source_title"] if history else "") or stem_title
        stored_credits = {}
        if history and history['credits_json']:
            try:
                payload = json.loads(history['credits_json'])
                if isinstance(payload, dict):
                    for key in ('artists', 'featured_artists'):
                        if isinstance(payload.get(key), list):
                            stored_credits[key] = [name for name in payload[key] if isinstance(name, str) and name.strip()]
                    if isinstance(payload.get('artist'), str) and payload['artist'].strip():
                        artist = payload['artist']
            except (ValueError, TypeError):
                pass
        # When tags are unhelpful generic video labels, favor track identity from history.
        if not title or len(title) < 3:
            title = stem_title
        if not artist:
            artist = stem_artist
        title = title.strip()
        # Avoid re-upgrading a file whose tags or name already explicitly say 'Extended'.
        if EXTENDED_LABEL.search(title) or EXTENDED_LABEL.search(p.stem):
            continue
        origin = {'media_id': history['media_id'], 'uri': history['source_ref']} if history else {}
        if str(origin.get('media_id') or '').startswith('soundcloud:'):
            origin['provider'] = 'soundcloud'
        result.append({"path": p, "artist": artist.strip(), "title": title,
                       "seconds": info["duration"], **stored_credits, **origin})
        if limit and len(result) >= limit:
            break
    return result


@dataclass
class Candidate:
    seconds: float | None
    remote_path: str
    filename: str
    extension: str
    query: str
    score: float = 0.0
    confidence: str = ""
    issue: str = ""
    username: str = ""
    share_path: str = ""
    bitrate: int | None = None
    sample_rate: int | None = None
    bit_depth: int | None = None
    free_slot: bool | None = None
    queue_length: int | None = None
    upload_speed: float | None = None
    size: int | None = None
    artist_evidence: str = ""
    matched_title: str = ""
    decoded_seconds: float | None = None
    tagged_artist: str = ""
    queries: tuple = ()
    codec: str = ''


class SockseekError(RuntimeError):
    def __init__(self, message, returncode):
        super().__init__(message)
        self.returncode = returncode

    @property
    def fatal(self):
        return self.returncode < 0 or self.returncode in (134, 137)


def candidate_username(candidate):
    if candidate is None:
        return ''
    return candidate.username or candidate.remote_path.replace('\\', '/').partition('/')[0]


def candidate_share(candidate):
    remote_path = candidate.remote_path.replace('\\', '/')
    return (candidate.share_path or remote_path.partition('/')[2]).replace('\\', '/')


def soulseek_share_key(candidate):
    return (candidate_username(candidate).casefold(), candidate_share(candidate))


def user_unavailable(candidate):
    return candidate_username(candidate).casefold() in UNRESPONSIVE_USERS


class TransferError(SockseekError):
    def __init__(self, message):
        super().__init__(message, 1)


def watch_sockseek_transfer(cmd, candidate, stage, start_timeout, inactivity_timeout, *, progress=None):
    """Own one local Sockseek process and wait for its terminal song event."""
    runtime.check_cancelled()
    options = {'start_new_session': True} if os.name == 'posix' else {}
    # Separate read/write handles keep the child free to write progress on any OS.
    events = stage / 'sockseek-progress.jsonl'
    with events.open('wb') as output, events.open('rb') as stream, tempfile.TemporaryFile() as errors:
        with subprocess.Popen(cmd, stdout=output, stderr=errors, **options) as process:
            if os.name == 'posix':
                process._dj_sync_process_group = process.pid
            started = last_progress = last_update = time.monotonic()
            first_progress = completed_at = None
            transferred, pending, completed = 0, b'', None
            try:
                while True:
                    runtime.check_cancelled()
                    code = process.poll()
                    lines = (pending + stream.read()).split(b'\n')
                    pending = lines.pop()
                    for line in lines:
                        try:
                            event = json.loads(line)
                        except (ValueError, UnicodeError):
                            continue
                        if not isinstance(event, dict) or not isinstance(event.get('data'), dict):
                            continue
                        data = event['data']
                        event_type = event.get('type')
                        if event_type == 'download_start' and progress:
                            progress('DOWNLOADING', f'Waiting for first bytes from {candidate_username(candidate)}')
                        elif event_type == 'download_progress' and (data.get('bytesTransferred') or 0) > transferred:
                            transferred = data['bytesTransferred']
                            last_progress = time.monotonic()
                            if first_progress is None:
                                first_progress = last_progress, transferred
                            if progress and last_progress - last_update >= 5:
                                progress('DOWNLOADING', f'{candidate.filename} · {transferred / 1048576:.1f} MiB received')
                                last_update = last_progress
                        elif event_type in ('track_state', 'extraction_failed'):
                            outcome = data.get('terminalOutcome')
                            if outcome == 'Succeeded':
                                completed = data
                                completed_at = time.monotonic()
                            elif outcome in ('Failed', 'Skipped', 'Cancelled') or event_type == 'extraction_failed':
                                detail = data.get('failureReason') or data.get('skipReason') or data.get('reason') or outcome
                                raise TransferError(f'Sockseek transfer failed: {detail} ({transferred} bytes transferred)')
                    if code is not None:
                        if code:
                            errors.seek(0, os.SEEK_END)
                            errors.seek(max(0, errors.tell() - 2048))
                            detail = errors.read().decode('utf-8', errors='replace').strip()
                            raise SockseekError(f'Sockseek download exited with code {code}: {detail}', code)
                        if not completed:
                            raise TransferError('Sockseek exited without confirming a completed transfer')
                        break
                    limit = inactivity_timeout if transferred else start_timeout
                    if time.monotonic() - last_progress >= limit:
                        if transferred:
                            raise TransferError(f'Download inactivity timeout ({limit:g}s, {transferred} bytes transferred)')
                        raise TransferError(f'Download start timeout ({limit:g}s without receiving bytes)')
                    runtime.cancellable_sleep(0.2)
            except BaseException:
                runtime.stop_process_tree(process)
                raise
    share = candidate_share(candidate)
    remote_file = str(completed.get('filename') or '').replace('\\', '/')
    if completed.get('username') != candidate_username(candidate) or remote_file != share:
        raise TransferError('Sockseek completion refers to a different peer or share')
    path = Path(completed.get('downloadPath') or '').resolve()
    if not path.is_relative_to(stage.resolve()) or not path.is_file() or path.suffix.lower() != candidate.extension:
        raise TransferError('Sockseek did not produce a completed audio file in staging')
    size = candidate.size if candidate.size and candidate.size > 0 else completed.get('size')
    if size and size > 0 and path.stat().st_size != size:
        raise TransferError(f'Downloaded file size differs from the advertised {size} bytes')
    result = subprocess.CompletedProcess(cmd, 0)
    result.download_path = path
    if first_progress:
        first_at, first_count = first_progress
        result.transfer_timing = {'queue_seconds': first_at - started}
        elapsed = completed_at - first_at
        later_bytes = path.stat().st_size - first_count
        if elapsed > 0 and later_bytes > 0:
            result.transfer_timing.update(transfer_seconds=elapsed,
                                          avg_transfer_bytes_per_second=later_bytes / elapsed)
    return result


def peer_failure_details(log_path, candidate):
    try:
        with Path(log_path).open('rb') as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 65536))
            tail = stream.read(65536).decode('utf-8', errors='replace')
    except OSError:
        return '', False
    username = candidate_username(candidate)
    remote = username + '\\' + candidate_share(candidate).replace('/', '\\')
    stale = re.search(r'Download attempt became stale after \d+ms without peer transfer activity: '
                      + re.escape(remote) + r'(?:\r?$)', tail, re.I | re.M)
    attributed = re.findall(
        r"(?:Download attempt \d+ failed for|Error while downloading) '" + re.escape(remote)
        + r"' to '[^\r\n]*'(?: \(attempt \d+/\d+\))?: ([^\r\n]*)", tail, re.I)
    offline_or_timeout = any(re.search(
        r'\b(?:Inactivity timeout of \d+ milliseconds was reached|'
        r'Operation timed out after \d+ milliseconds|Transfer timed out)\b', reason, re.I) or
        re.search(r'User ' + re.escape(username) + r' appears to be offline', reason, re.I)
        for reason in attributed)
    return (attributed[-1][:350] if attributed else ''), bool(stale or offline_or_timeout)


def run_peer_transfer(cmd, candidate, log_path, runner=None, *, cfg=None, progress=None):
    """Run one exact-share transfer, preserving attributed peer failures."""
    cfg = cfg if cfg is not None else config_load()
    start = candidate_wait(candidate, soulseek_setting(cfg, 'soulseek_start_timeout'))
    inactive = soulseek_setting(cfg, 'soulseek_inactivity_timeout')
    username = candidate_username(candidate)
    custom_runner = runner is not None and runner is not run_command
    if not username and not custom_runner:
        raise ValueError('A vetted Soulseek share is required for a staged transfer')
    if user_unavailable(candidate):
        raise SockseekError(f'Skipping previously unresponsive Soulseek user {username!r}', 1)
    cmd = cmd + SOCKSEEK_TRANSFER_LIMITS + ['--log-file', str(log_path)]
    failure = None
    try:
        if custom_runner:
            result = runner(cmd)
        else:
            print(f'Soulseek transfer {candidate.remote_path} (start {start:g}s, inactivity {inactive:g}s)', flush=True)
            result = watch_sockseek_transfer(cmd, candidate, Path(log_path).parent, start, inactive, progress=progress)
    except TransferError as exc:
        failure = exc
    finally:
        detail, exclude = peer_failure_details(log_path, candidate) if username else ('', False)
        if exclude and username.casefold() not in UNRESPONSIVE_USERS:
            UNRESPONSIVE_USERS.add(username.casefold())
            emit_event('peer_excluded', username=username)
            print(f'Excluding unresponsive Soulseek user {username!r} for the rest of this session.',
                  file=sys.stderr, flush=True)
    if failure:
        if detail:
            raise TransferError(f'{failure}. Peer reported: {detail}') from failure
        raise failure
    return result


def parse_results(output: str, query: str) -> list[Candidate]:
    try:
        data = json.loads(output)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, list):
        candidates = []
        for row in data:
            user, file = row.get('User') or {}, row.get('File') or {}
            username, share = user.get('Username'), file.get('Filename')
            if not username or not share:
                continue
            length = file.get('Length') or 0
            name = re.split(r'[\\/]', share)[-1]
            candidates.append(Candidate(length if length > 0 else None, username + '/' + share, name,
                                        Path(name).suffix.lower(), query, username=username, share_path=share,
                                        bitrate=file.get('Bitrate'), sample_rate=file.get('SampleRate'),
                                        bit_depth=file.get('BitDepth'), free_slot=user.get('HasFreeUploadSlot'),
                                        queue_length=user.get('QueueLength'), upload_speed=user.get('UploadSpeed'),
                                        size=file.get('Size'), tagged_artist=file.get('Artist') or '', codec=file.get('Codec') or ''))
        return candidates
    candidates = []
    for match in RESULT.finditer(output):
        condition = output[match.end():].split('\n', 1)[0].split(',', 1)[0].strip().rstrip(')').lower()
        if condition not in ('satisfied', 'true'):
            continue
        path = re.sub(r"^\([^)]*\)\s+", "", match.group("path").strip())
        name = re.split(r"[\\/]", path)[-1]
        candidates.append(Candidate(int(match.group("secs")) or None, path, name, Path(name).suffix.lower(), query))
    if not candidates:
        raise ValueError('Sockseek returned an unreadable search report')
    return candidates


def advertised_quality(cand, *, allow_lower=False):
    if cand.extension.removeprefix('.') not in SOULSEEK_FORMATS.split(','):
        return 'Soulseek audio must be supported lossless, MP3 or AAC/ALAC M4A'
    if cand.extension == '.mp3' and cand.bitrate and not 8 <= cand.bitrate <= 325:
        return f'Reported MP3 bitrate {cand.bitrate} kbps is invalid'
    codec = str(cand.codec or '').casefold()
    if (cand.bitrate and cand.bitrate < (96 if allow_lower else 320) and
            (cand.extension == '.mp3' or (cand.extension == '.m4a' and codec == 'aac'))):
        return f'Reported {cand.bitrate} kbps is below the {96 if allow_lower else 320} kbps Soulseek source minimum'
    rates = (*MP3_LOW_SAMPLE_RATES, *MP3_HIGH_SAMPLE_RATES) if cand.extension == '.mp3' else (44100, 48000)
    if cand.sample_rate and not (8000 <= cand.sample_rate <= 192000 if cand.extension == '.m4a'
                                 else cand.sample_rate in rates):
        return f'Reported sample rate {cand.sample_rate} Hz is unsupported'
    if cand.extension in SOULSEEK_LOSSLESS and cand.bit_depth and cand.bit_depth > 24:
        return f'Reported bit depth {cand.bit_depth} exceeds 24 bits'
    return ''


def soulseek_setting(cfg, key, *, allow_zero=False):
    value = float(cfg.get(key, default_config()[key]))
    if not math.isfinite(value) or value < 0 or (not value and not allow_zero):
        raise ValueError(f'Invalid {key}: {value}')
    return value


def candidate_wait(candidate, maximum):
    return min(maximum, SOULSEEK_READY_WAIT) if getattr(candidate, 'free_slot', None) is True else maximum


def duration_match(expected, reported, original, proposed, *, require_extended, tolerance):
    if not reported or reported <= 0:
        return '', 0.86
    if require_extended:
        if reported > MAX_EXTENDED_SECONDS:
            return 'Implausible extended-track duration', 0
        labelled = bool(EXTENDED_LABEL.search(proposed))
        minimum = 10 if labelled else MIN_EXTRA_SECONDS
        delta = reported - expected
        if not minimum <= delta <= MAX_EXTRA_SECONDS:
            return f'Extended duration difference {delta:+.1f}s outside {minimum}-{MAX_EXTRA_SECONDS}s', 0
        return '', 1.0 if labelled else 0.92
    if not expected:
        return '', 1.0
    delta = reported - expected
    if delta < -tolerance:
        return f'{-delta:.1f}s shorter than reference (allowed {tolerance:g}s)', 0
    if abs(delta) <= 3:
        return '', 1.0
    if delta <= max(30, expected * 0.15):
        return '', 0.97
    # A much longer file needs a shared version label in addition to matching identity.
    standard_mix = r'\b(original|club)\s+(?:mix|edit|version)\b'
    original_labels = set(re.findall(standard_mix, original.casefold()))
    proposed_labels = set(re.findall(standard_mix, proposed.casefold()))
    same_label = (EXTENDED_LABEL.search(original) and EXTENDED_LABEL.search(proposed) or
                  original_labels & proposed_labels)
    if same_label and delta <= max(90, expected * 0.4):
        return '', 0.88
    return f'{delta:.1f}s longer than reference without sufficient version evidence', 0


def version_keys(labels, known):
    return {(kind.removesuffix('ed') if kind == 'remixed' else kind,
             frozenset(matching_credit_keys((name,), known=known))) for kind, name in labels}


def soulseek_match_credits(item):
    credits = credit_info(item)
    artists = soulseek_search_artists(credits)
    return replace(credits, primary=artists) if len(artists) > len(credits.primary) else credits


def assess(item: dict, cand: Candidate, *, require_extended=True, tolerance=3, compare_release=False):
    credits = soulseek_match_credits(item)
    original, _ = soulseek_content_rating(soulseek_title(item))
    if not credits.primary:
        return 'Primary artist unknown; manual verification required', 0
    share = candidate_share(cand)
    folders = share.split('/')[:-1]
    if any(nrm(folder) in {'clean', 'clean edits', 'clean versions', 'censored', 'non explicit', 'radio clean'}
           or any(soulseek_content_rating(tag)[1] for tag in re.findall(r'\([^()]+\)|\[[^\[\]]+\]', folder))
           for folder in folders):
        return 'Candidate is shared under a clean or censored folder', 0
    if (is_music_video(Path(cand.filename).stem.replace('_', ' ')) or
            any(nrm(folder) in {'music video', 'music videos', 'official music videos', 'video edits'}
                for folder in folders)):
        return 'Candidate is labeled as a music-video version', 0
    identity = candidate_identity(credits, cand.filename, share, cand.tagged_artist, partial_credits=True)
    cand.artist_evidence = identity.reason
    cand.matched_title = identity.title
    remixers = item.get('remixers') or ()
    orig_core, orig_versions = _title_parts(original, remixers)
    known = (*remixers, *(name for _, name in orig_versions if name))
    proposed = identity.title
    # Tagged BPM values are metadata. A bare terminal number is optional
    # metadata only when removing it recovers the reference's full title.
    proposed, _ = format_title(proposed)
    tagged = re.sub(r'\s+[0-9]{1,2}[AB]\s+(?:[6-9]\d|1\d{2}|2[0-4]\d)\s*$', '', proposed, flags=re.I)
    unrated, censored = soulseek_content_rating(tagged)
    if censored:
        return 'Candidate is labeled as a clean or censored edition', 0
    proposed = unrated
    cand_core, versions = _title_parts(proposed, known)
    if cand_core != orig_core and identity.source == 'filename':
        # Some records are named Artist - Release - 01 - Title.
        indexed = re.search(r'\s+[-–—]\s+\d{1,3}\s+[-–—]\s+(.+)$', proposed)
        if indexed and _title_parts(indexed[1], known)[0] == orig_core:
            proposed = indexed[1]
            cand_core, versions = _title_parts(proposed, known)
    if cand_core != orig_core:
        without_bpm = re.sub(r'\s+[\[(]?(?:[6-9]\d|1\d{2}|2[0-4]\d)[\])]?\s*$', '', proposed)
        alt_core, alt_versions = _title_parts(without_bpm, known)
        if alt_core == orig_core:
            proposed, cand_core, versions = without_bpm, alt_core, alt_versions
    cand.matched_title = proposed
    if identity.source in ('folder', 'tags') and ' - ' in proposed:
        tail = proposed.split(' - ', 1)[1]
        if _title_parts(tail, known)[0] and not REMIX_LABEL.search(tail):
            return 'Ambiguous explicit artist prefix; folder evidence is insufficient', 0
    if not orig_core or not equivalent_title(cand_core, orig_core, original):
        if orig_core and cand_core.startswith(orig_core + ' ') and versions and orig_versions:
            return 'Named remix, mix or edit identity differs from the reference', 0
        if identity.source == 'folder':
            return 'Folder-only artist evidence requires an exact title match', 0
        return f'Core title mismatch ({cand_core!r} vs {orig_core!r})', 0
    if version_keys(orig_versions, known) != version_keys(versions, known):
        return 'Named remix, mix or edit identity differs from the reference', 0
    if {nrm(word) for word in _UNSAFE.findall(proposed)} != {nrm(word) for word in _UNSAFE.findall(original)}:
        return 'Candidate appears to be a different remix or edit', 0
    if not identity.artist_ok:
        if identity.reason != 'no primary artist evidence':
            return identity.reason, 0
        # Exact named mixes can be catalogued under the remixer. A release
        # folder or close advertised duration must corroborate the title.
        named = {nrm(name) for _, name in orig_versions if name}
        release = {label for name in named for label in
                   (f'{name} remixes', f'the {name} remixes', f'{name} remix collection')}
        expected = item.get('seconds')
        close_duration = expected and cand.seconds and abs(cand.seconds - expected) <= tolerance
        if named and any(nrm(folder) in release for folder in folders):
            cand.artist_evidence = 'exact named version and remixer release folder'
        elif named and close_duration:
            cand.artist_evidence = 'exact named version and compatible duration'
        else:
            return identity.reason, 0
    before, offered = release_form(original), release_form(proposed)
    if before and offered and before != offered and not compare_release:
        if {before, offered} & {'7-inch', '12-inch'}:
            return 'Release version differs from the requested inch mix', 0
        if not require_extended and 'radio edit' in (before, offered):
            return 'Release version differs from the requested mix or edit', 0
    if compare_release and offered and offered != before and not orig_versions:
        return '', 0.94 if identity.source == 'filename' else 0.92
    issue, score = duration_match(item.get('seconds') or 0, cand.seconds, original, proposed,
                                  require_extended=require_extended, tolerance=tolerance)
    return issue, score - (0.02 if score and identity.source in ('folder', 'tags') else 0)


def search_args(item: dict, *, source: str):
    # Retrieve all reported audio candidates before applying our match and quality policy.
    return [sync.find_sockseek(), source, '--song', '--input-type', 'string',
            '--format', SOULSEEK_FORMATS,
            '--pref-format', SOULSEEK_FORMATS, '--min-bitrate', '0', '--max-bitrate', '2147483647',
            '--min-samplerate', '0', '--max-samplerate', '2147483647',
            '--min-bitdepth', '0', '--max-bitdepth', '2147483647', '--strict', 'false',
            '--length-tol=-1', '--strict-title', 'false', '--strict-artist', 'false', '--strict-album', 'false',
            '--accept-no-length', 'true', '--fast-search', 'false', '--desperate', 'false',
            '--search-timeout', '12000', '--album', 'false', '--aggregate', 'false',
            '--no-progress', '--progress-json', 'false', '--remote', '',
            '--no-write-index', '--interactive', 'false'] + SOCKSEEK_LIMITS


def candidate_backlogged(candidate):
    return (candidate.free_slot is False and (candidate.queue_length is None or candidate.queue_length > 2) or
            candidate.upload_speed is not None and candidate.upload_speed < 0.05)


def candidate_is_lossless(candidate):
    return candidate.extension in SOULSEEK_LOSSLESS or (
        candidate.extension == '.m4a' and str(candidate.codec).casefold() == 'alac')


def candidate_rank(candidate):
    availability = {True: 0, None: 1, False: 2}[candidate.free_slot]
    queue = candidate.queue_length if candidate.queue_length is not None else math.inf
    if candidate.extension == '.flac':
        format_rank = 0
    elif candidate_is_lossless(candidate):
        format_rank = 1
    elif candidate.extension == '.mp3' and (not candidate.bitrate or candidate.bitrate >= 315):
        format_rank = 2
    elif candidate.extension == '.m4a' and (not candidate.bitrate or candidate.bitrate >= 192):
        format_rank = 3
    else:
        format_rank = 4
    return (candidate_backlogged(candidate), candidate.score < 0.95, format_rank, availability, queue,
            -candidate.score, -(candidate.upload_speed or 0), candidate.size or math.inf, candidate.remote_path)


def merge_soulseek_candidate(previous, candidate):
    """Keep the best eligible observation and every query that discovered the share."""
    if previous is None:
        return replace(candidate, queries=candidate.queries or (candidate.query,))
    best = min((previous, candidate), key=candidate_rank)
    queries = tuple(dict.fromkeys((*(previous.queries or (previous.query,)),
                                   *(candidate.queries or (candidate.query,)))))
    return replace(best, queries=queries)


def soulseek_selection_reason(candidate):
    kind = ('FLAC' if candidate.extension == '.flac' else
            'lossless' if candidate_is_lossless(candidate) else candidate.extension[1:].upper())
    confidence = 'strong track match' if candidate.score >= 0.95 else 'track match needs verification'
    return f'{confidence}, {kind}; {candidate_detail(candidate)}'


def soulseek_version_rejection(issue):
    return any(word in issue for word in ('mix', 'edit', 'version', 'clean', 'censored', 'remaster'))


def duration_detail(seconds):
    return f'{seconds:g}s' if seconds else 'unknown'


def candidate_detail(candidate):
    slot = 'unknown' if candidate.free_slot is None else 'yes' if candidate.free_slot else 'no'
    queue = candidate.queue_length if candidate.queue_length is not None else 'unknown'
    return (f'{candidate.remote_path}, reported duration={duration_detail(candidate.seconds)}, '
            f'artist={candidate.artist_evidence or "unknown"}, title={candidate.matched_title or "unknown"!r}, '
            f'free slot={slot}, queue={queue}, upload MiB/s={candidate.upload_speed or "unknown"}, '
            f'bitrate kbps={candidate.bitrate or "unknown"}, size={candidate.size or "unknown"}, '
            f'queries={", ".join(candidate.queries or (candidate.query,))}')


def candidate_attempt_order(candidates):
    # Give other peers an opportunity before spending the budget on one peer's copies.
    first, repeats = [], []
    peers = set()
    for candidate in candidates:
        peer = candidate_username(candidate).casefold()
        (repeats if peer in peers else first).append(candidate)
        peers.add(peer)
    candidates = first + repeats
    if any(candidate.extension == '.mp3' for candidate in candidates[:MAX_SOURCE_ATTEMPTS]):
        return candidates
    for index, candidate in enumerate(candidates[MAX_SOURCE_ATTEMPTS:], MAX_SOURCE_ATTEMPTS):
        if (candidate.extension == '.mp3' and candidate.score >= 0.95
                and (not candidate.bitrate or candidate.bitrate >= 315) and candidate.free_slot is not False and not advertised_quality(candidate)):
            candidates.insert(MAX_SOURCE_ATTEMPTS - 1, candidates.pop(index))
            break
    return candidates


def confirm_downloaded_identity(item, candidate, path, *, compare_release=False):
    if candidate is None:
        return
    embedded = tags(path, timeout=15)
    credits = soulseek_match_credits(item)
    original, _ = soulseek_content_rating(soulseek_title(item))
    remixers = item.get('remixers') or ()
    core, versions = _title_parts(original, remixers)
    known = (*remixers, *(name for _, name in versions if name))
    artist = embedded.get('artist', '')
    if nrm(artist) not in ('', 'unknown', 'unknown artist', 'various artists'):
        tagged = candidate_identity(credits, 'Track.mp3', '', artist, partial_credits=True)
        remixer_only = (candidate.artist_evidence != 'reported primary artist tag'
                        and nrm(artist) in {nrm(name) for name in known})
        if not tagged.artist_ok and not remixer_only:
            raise ValueError('Embedded artist differs from the requested artist')
    elif candidate.artist_evidence == 'reported primary artist tag':
        raise ValueError('Downloaded file did not corroborate the advertised artist tag')
    title = embedded.get('title', '')
    for field in ('version', 'mix'):
        label = embedded.get(field, '')
        if is_music_video(title, label):
            raise ValueError('Embedded metadata identifies a music-video version')
        if soulseek_content_rating(f'({label})')[1]:
            raise ValueError('Embedded version identifies a clean or censored edition')
        if label:
            _, tagged_versions = _title_parts(f'Track ({label})', known)
            if tagged_versions and version_keys(tagged_versions, known) != version_keys(versions, known):
                raise ValueError('Embedded version identifies a different named mix')
    if nrm(title) in ('', 'unknown', 'unknown title', 'untitled track'):
        return embedded
    proposed, censored = soulseek_content_rating(source_title(credit_info({**item, 'title': title})))
    proposed, _ = format_title(proposed, embedded.get('bpm') or embedded.get('tbpm'))
    if censored:
        raise ValueError('Embedded title identifies a clean or censored edition')
    embedded_core, embedded_versions = _title_parts(proposed, known)
    if not equivalent_title(embedded_core, core, original) or (embedded_versions and version_keys(versions, known) != version_keys(embedded_versions, known)):
        raise ValueError('Embedded title or named mix differs from the requested recording')
    return embedded


def search_candidates(item, runner, *, require_extended, diagnostics=None, search_cache=None, allow_lower=False):
    runner = runner or run_command
    diagnostics = diagnostics if diagnostics is not None else []
    cache = search_cache if search_cache is not None else {}
    tolerance = soulseek_setting(config_load(), 'soulseek_shorter_tolerance', allow_zero=True)
    plan = soulseek_search_plan(item, require_extended=require_extended)
    if not plan.core:
        reason = 'No usable artist and core title for Soulseek search'
        diagnostics.append(reason)
        return [], reason
    attempted = {}
    matched, quality_matched, version_rejected = set(), set(), set()
    discovered, accepted = {}, {}
    errors = []
    total = 0
    successful = False
    while query := plan.next_query(attempted, accepted.values()):
        attempted[query] = None
        cached = query in cache
        try:
            if not cached:
                cmd = search_args(item, source=query) + ['--print', 'json-all']
                pace_search()
                result = runner(cmd, capture_output=True, text=True, timeout=SOULSEEK_QUERY_TIMEOUT)
                if result.returncode and not (result.returncode == 1 and (result.stdout or '').strip() == '[]'):
                    mode = 'Extended search' if require_extended else 'Soulseek search'
                    error = (result.stderr or result.stdout or str(result.returncode)).strip()[-350:]
                    raise SockseekError(f'{mode} failed: {error}', result.returncode)
                cache[query] = parse_results(result.stdout, query)
            raw_candidates = cache[query]
            if isinstance(raw_candidates, Exception):
                raise raw_candidates
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            if isinstance(exc, SockseekError) and exc.fatal:
                raise
            errors.append(exc)
            cache[query] = exc
            diagnostics.append(f'Query {query!r} failed{" (cached)" if cached else ""}: {exc}')
            continue

        successful = True
        total += len(raw_candidates)
        diagnostics.append(f'{len(raw_candidates)} results received for {query!r}'
                           f'{" (cached)" if cached else ""}; expected duration={duration_detail(item.get("seconds"))}')
        for raw in raw_candidates:
            candidate = replace(raw)
            key = soulseek_share_key(candidate)
            discovered.setdefault(key, {}).setdefault(query)
            issue, candidate.score = assess(item, candidate, require_extended=require_extended, tolerance=tolerance)
            if soulseek_version_rejection(issue):
                version_rejected.add(key)
            if not issue:
                matched.add(key)
                quality = advertised_quality(candidate, allow_lower=True) if allow_lower else advertised_quality(candidate)
                if not quality:
                    quality_matched.add(key)
                issue = quality or ('Peer excluded after confirmed transfer failure' if user_unavailable(candidate) else '')
            candidate.issue = issue
            candidate.confidence = 'STRONG' if candidate.score >= 0.95 else 'VERIFY'
            diagnostics.append(candidate_detail(candidate) + ' → ' + (issue or candidate.confidence))
            if not issue:
                accepted[key] = merge_soulseek_candidate(accepted.get(key), candidate)

    if not successful and errors:
        raise errors[0]
    for key, candidate in accepted.items():
        candidate.queries = tuple(discovered[key])
    ranked = sorted(accepted.values(), key=candidate_rank)
    flac = sum(c.extension == '.flac' for c in ranked)
    diagnostics.append(f'{len(attempted)} queries, {len(discovered)} unique shares, '
                       f'{len(version_rejected - matched)} rejected for version, {flac} eligible FLAC shares')
    print(f'Soulseek found {len(discovered)} unique shares across {len(attempted)} queries, '
          f'{len(ranked)} eligible ({flac} FLAC)', flush=True)
    reason = ('No Soulseek search results' if not total else 'No matching Soulseek results' if not matched else
              'No acceptable Soulseek quality results' if not quality_matched else 'Matching Soulseek peers excluded')
    diagnostics.append(f'{len(ranked)} eligible shares; first ranked: {soulseek_selection_reason(ranked[0])}'
                       if ranked else reason)
    return ranked, '' if ranked else reason


def search_extended_candidates(item: dict, runner=None, *, diagnostics=None, search_cache=None):
    if item.get('provider') == 'soundcloud' or str(item.get('media_id') or '').startswith('soundcloud:'):
        return [], 'Extended discovery is disabled for SoundCloud sources'
    if not credit_info(item).primary or not item.get('seconds'):
        return [], 'Artist or original duration unknown; cannot safely select an extended version'
    return search_candidates(item, runner, require_extended=True, diagnostics=diagnostics, search_cache=search_cache)


def search_extended(item: dict, runner=None):
    candidates, reason = search_extended_candidates(item, runner=runner)
    return (candidates[0], "") if candidates else (None, reason)


def search_normal_candidates(item, runner=None, *, diagnostics=None, search_cache=None, allow_lower=False):
    return search_candidates(item, runner, require_extended=False, diagnostics=diagnostics, search_cache=search_cache,
                             allow_lower=allow_lower)[0]


def youtube_source_for(item, runner=None):
    """Verify the original upload or select a matching audio upload from a bounded search."""
    runner = runner or run_command
    if maybe_youtube_video(item['uri']):
        original = item
        if not item.get('youtube_title'):
            try:
                original = playlist_track({'id': youtube_id(item['uri'])}, runner=runner)
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                original = {}
        if original and not is_music_video(original.get('youtube_title') or original.get('title'),
                                           original.get('youtube_version')) and not is_music_video(original.get('title')):
            if original is item:
                return item
            wanted = soulseek_title(item)
            offered = soulseek_title(original)
            left = _title_parts(wanted, item.get('remixers') or ())
            right = _title_parts(offered, original.get('remixers') or ())
            release, uploaded_release = release_form(wanted), release_form(offered)
            matching_release = not (release and uploaded_release and release != uploaded_release and
                                    {release, uploaded_release} & {'radio edit', '7-inch', '12-inch'})
            if left == right and matching_release and nrm(original.get('artist')) == nrm(item.get('artist')):
                return {**item, 'youtube_title': original.get('youtube_title')}
    credits = credit_info(item)
    queries = [f'{artist} - {source_title(credits)}' for artist in artist_variants(item, limit=2)]
    core, named = _title_parts(soulseek_title(item), item.get('remixers') or (), raw=True)
    remixers = [name for _, name in named if name]
    if remixers:
        queries.append(f"{core} {' '.join(remixers)}")
    seen = set()
    matched = None
    remaining = 8 if remixers else 5
    for index, query in enumerate(queries):
        result = runner(['yt-dlp', '--ignore-config', '--no-warnings', '--flat-playlist',
                         '--dump-single-json', '--skip-download', *youtube_runtime_args(), 'ytsearch5:' + query],
                        capture_output=True, text=True, timeout=120)
        if result.returncode:
            continue
        # Reserve two metadata lookups for a second primary-artist query.
        budget = min(3, remaining) if index < len(queries) - 1 else remaining
        assessed = 0
        for entry in json.loads(result.stdout).get('entries', [])[:5]:
            if not isinstance(entry, dict) or assessed >= budget:
                continue
            ident = youtube_id(entry.get('id') or entry.get('url') or '')
            if not ident or ident in seen:
                continue
            seen.add(ident)
            if is_music_video(entry.get('title'), entry.get('version')) or is_music_video(entry.get('track')):
                continue
            assessed += 1
            remaining -= 1
            try:
                video = playlist_track(entry, runner=runner)
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                continue
            display = video.get('youtube_title') or entry.get('title') or video['title']
            if is_music_video(display, video.get('youtube_version')) or is_music_video(video['title']):
                continue
            video_credits = credit_info(video)
            primary = next((name for name in video_credits.primary if nrm(name) in
                            {nrm(artist) for artist in credits.primary}), '')
            if not primary and nrm(video_credits.full) == nrm(credits.full) and credits.primary:
                primary = credits.primary[0]
            if not primary:
                continue
            if video_credits.featured:
                primary += ' feat. ' + ' & '.join(video_credits.featured)
            candidate = Candidate(round(video['seconds']), 'YouTube/' + video_credits.title + '.mp3',
                                  primary + ' - ' + video_credits.title + '.mp3', '.mp3', query)
            issue, score = assess(item, candidate, require_extended=False)
            if not issue and score >= 0.83:
                source = {**item, 'uri': video['uri'], 'seconds': item['seconds'] or video['seconds'],
                          'youtube_title': display, 'youtube_version': video.get('youtube_version')}
                if youtube_audio_preference(display, video.get('youtube_channel')):
                    return source
                if matched is None:
                    matched = source
        if matched is not None:
            return matched
    raise RuntimeError('No matching YouTube audio version could be verified for fallback')


def get_direct_link(item, candidate, runner=None):
    if user_unavailable(candidate):
        raise SockseekError(f'Skipping previously unresponsive Soulseek user {candidate_username(candidate)!r}', 1)
    # Sockseek URL-decodes once before splitting user/path. Encode literal '+'
    # and '%' too, and never repeat a search to retrieve a different top result.
    username, separator, share = candidate.remote_path.replace('\\', '/').partition('/')
    username = candidate.username or username
    share = (candidate.share_path or share).replace('\\', '/')
    if not separator or not username or '/' in username or '\\' in username or not share:
        raise ValueError('Candidate has no unambiguous Soulseek user/share path')
    if re.split(r'[\\/]', share)[-1] != candidate.filename:
        raise ValueError('Candidate filename does not match its assessed share path')
    return 'slsk://' + quote(username, safe='') + '/' + quote(share, safe='/')


def auto_upgrade(item: dict, candidate: Candidate, runner=None):
    if item.get('provider') == 'soundcloud' or str(item.get('media_id') or '').startswith('soundcloud:'):
        return 'SKIPPED', 'Extended discovery is disabled for SoundCloud sources', ''
    """Download candidate to staging, validate, and atomically replace original."""
    original = Path(item["path"])
    if not original.exists():
        return "SKIPPED", "Original file disappeared", ""
    if original.suffix.lower() != ".mp3":
        return "SKIPPED", "Only existing MP3 files can be upgraded", ""
    baseline = fingerprint(original)
    stage = None
    try:
        link = get_direct_link(item, candidate, runner=runner)
        sync.DATA.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix="extended-", dir=sync.DATA))
        cmd = [sync.find_sockseek(), link, "--output-dir", str(stage),
                "--format", SOULSEEK_FORMATS, "--pref-format", "mp3",
                "--length-tol=-1", "--name-format", "{slsk-filename}",
                "--no-skip-existing", "--no-write-index"] + SOCKSEEK_LIMITS
        started_at, started = timestamp(), time.monotonic()
        resp = run_peer_transfer(cmd, candidate, stage / 'sockseek.log', runner=runner)
        timing = download_timing(resp, started_at, started)
        if resp.returncode:
            return "DOWNLOAD_FAILED", (resp.stderr or resp.stdout or f"Sockseek exit code {resp.returncode}").strip()[-220:], ""
        files = [p for p in stage.rglob("*") if p.is_file() and p.suffix.lower() in sync.AUDIO_EXTS
                 and not p.name.endswith(".incomplete")]
        if not files:
            return "DOWNLOAD_FAILED", (resp.stderr or resp.stdout or "No downloaded file").strip()[-220:], ""
        # slsk link may include folder; require exact filename from vetted preview.
        files = [resp.download_path] if hasattr(resp, 'download_path') else [p for p in files if p.name == candidate.filename]
        if len(files) != 1:
            return "SKIPPED", "Downloaded filename doesn't match vetted candidate", ""
        source = files[0]
        confirm_downloaded_identity(item, candidate, source)
        analysis = sync.analyze_audio(source, policy='soulseek_candidate', expected_bytes=candidate.size,
                                      expected_duration=candidate.seconds)
        try:
            require_soulseek_quality(item, candidate, analysis)
        except ConfirmedUpconversion as exc:
            return 'FAKE_QUALITY_SKIPPED', str(exc), ''
        except (AudioIntegrityFailure, SoulseekAudioRejected) as exc:
            return 'BAD_QUALITY', str(exc), ''
        if analysis['status'] == 'FAIL':
            return 'BAD_QUALITY', analysis['reason'], ''
        if not analysis.get('decoded_duration'):
            return 'PROCESSING_FAILED', analysis['reason'], ''
        verify_soulseek_source(source, analysis)
        meta = {**analysis['metadata'], 'duration': analysis['decoded_duration']}
        duration_issue, _ = duration_match(float(item['seconds']), meta['duration'], source_title(credit_info(item)),
                                           candidate.matched_title or candidate.filename,
                                           require_extended=True, tolerance=0)
        if duration_issue:
            return 'DURATION_MISMATCH', duration_issue, ''
        measurements = [analysis]
        outcome, converted = sync.handle_audio(source, cfg={**sync.config_load(), "keep_lossless_sources": True},
                                                item_name="extended mix candidate", artist=item["artist"],
                                                title=candidate.filename, uri=link,
                                                credits_json=credits_payload(item), analysis=analysis,
                                                measurements=measurements)
        if outcome != "success" or not converted or not converted.is_file():
            return "BAD_QUALITY", "Candidate failed audio verification", ""
        # Inconclusive spectra are review flags, not evidence for rejecting audio.
        with sync.db() as cx:
            evt = cx.execute("SELECT status, reason, cutoff_hz FROM events WHERE output_file=? "
                             "ORDER BY id DESC LIMIT 1", (str(converted),)).fetchone()
        if not evt or evt['status'] not in ('PASS_BASIC_SCREEN', 'REVIEW_SPECTRUM'):
            return 'BAD_QUALITY', 'Candidate did not complete audio verification', ''
        if original.is_symlink() or fingerprint(original) != baseline:
            return 'CONFLICT', 'Original changed during verification', ''
        sync.ensure_tables()
        title, tempo = download_title(item, candidate, tags(source))
        from download_metadata import write_title_metadata
        if tempo or title != item['title']:
            write_title_metadata(converted, title, tempo)
        destination = sync.new_download_path(original.parent, f"{item['artist']} - {title}", link)
        reason = 'Existing file retained. Extended version saved separately. ' + evt['reason']
        audit = dict(source_ref=link, item_name='Extended versions', source_artist=item['artist'],
                     source_title=title, output_file=str(destination), audio_source='soulseek_native',
                     status='REVIEW_SPECTRUM', reason=reason, spectrum_png=None,
                     cutoff_hz=evt['cutoff_hz'], credits_json=credits_payload(item), **timing)
        rank = max(1, max(sync.quality_rank(value) for value in measurements))
        quality = dict(rank=rank, last_resort=rank >= 2, reason=reason, measurements=measurements)
        path, _, _ = sync.publish_prepared_download(converted, destination, audit, quality, extracted=rank == 3)
        return 'REVIEW', f'Saved {path.name} separately for review. {evt["reason"]}', ''

    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        return 'FAILED', str(exc)[:260], ''
    finally:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)


def extended_run(path: str | Path | None = None, *, auto=False, limit=0, runner=None):
    runner = runner or run_command
    sync.need_tools("ffmpeg", "ffprobe")
    sync.find_sockseek()
    entries = library_entries(Path(path) if path else None, limit=limit)
    if not entries:
        print("No eligible, non-extended MP3s found in that location.")
        return None
    rows = []
    for i, item in enumerate(entries, 1):
        print(f"[{i}/{len(entries)}] {item['artist']} - {item['title']} ({item['seconds']:.0f}s)", flush=True)
        diagnostics = []
        candidates, why = search_extended_candidates(item, runner=runner, diagnostics=diagnostics)
        candidate = candidates[0] if candidates else None
        backup = ""
        status = "NO_SAFE_MATCH"
        if candidate and auto:
            attempts = 0
            cfg = config_load()
            start = soulseek_setting(cfg, 'soulseek_start_timeout')
            inactive = soulseek_setting(cfg, 'soulseek_inactivity_timeout')
            for share in candidate_attempt_order(candidates):
                if user_unavailable(share):
                    continue
                if share.size and share.size in rejected_soulseek_sizes(item):
                    diagnostics.append(f'Skipped {share.remote_path}: {share.size} bytes matches rejected audio')
                    continue
                if attempts >= MAX_SOURCE_ATTEMPTS:
                    diagnostics.append(f'Attempt limit reached ({MAX_SOURCE_ATTEMPTS}); additional eligible shares remain')
                    break
                attempts += 1
                candidate = share
                diagnostics.append(f'Attempt {attempts}: {candidate_detail(candidate)}, '
                                   f'start timeout={candidate_wait(candidate, start):g}s, '
                                   f'inactivity timeout={inactive:g}s')
                status, why, backup = auto_upgrade(item, candidate, runner=runner)
                diagnostics.append(f'{status}: {why}')
                if status in ('UPGRADED', 'REVIEW'):
                    diagnostics.append('Selected ' + soulseek_selection_reason(candidate))
                    break
        elif candidate:
            status, why = "FOUND_FOR_REVIEW", "Available for review"
        print(f"   {status}: {candidate.filename if candidate else why}", flush=True)
        rows.append({"original_file": str(item["path"]), "artist": item["artist"],
                     "title": item["title"], "original_seconds": round(item["seconds"]),
                     "candidate_file": candidate.filename if candidate else "",
                     "candidate_seconds": candidate.seconds if candidate else "",
                     "soulseek_path": candidate.remote_path if candidate else "",
                     "confidence": candidate.confidence if candidate else "",
                     "status": status, "notes": "\n".join(diagnostics + [why]), "backup_path": backup})
    sync.REPORT_DIR.mkdir(parents=True, exist_ok=True)
    report = sync.REPORT_DIR / REPORT_NAME
    with report.open("w", newline="", encoding="utf-8-sig") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print("\nExtended mix report:", report)
    if auto:
        print('Extended candidates are saved separately for review.')
    return report

# == One-click Smart Sync / reporting ==
PASS = {'PASS_BASIC_SCREEN', 'SKIPPED_SOCKSEEK_INDEX', 'EXTENDED_UPGRADED',
        'EXTENDED_DOWNLOADED', 'EXTENDED_EXISTING', 'NORMAL_FALLBACK', 'SOURCE_DOWNLOADED', 'SOURCE_EXISTING'}
FAILURE = {'DOWNLOAD_FAILED', 'BAD_QUALITY', 'PROCESSING_FAILED', 'MISSING', 'CONFLICT', 'SPECTRUM_REJECTED', 'FAKE_QUALITY_SKIPPED'}
CHECK_COOLDOWN_DAYS = 14
COLUMNS = ['playlist', 'type', 'track', 'status', 'details', 'local_file', 'spectrum_png', 'source_playlist_url',
           'audio_source', *DOWNLOAD_TIMING, 'playlist_elapsed_seconds', 'download_avoided']


def ensure_tables():
    with sync.db() as cx:
        cx.execute('''CREATE TABLE IF NOT EXISTS overnight_manual_replacements (
            path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL
        )''')
        cx.execute('''CREATE TABLE IF NOT EXISTS extended_smart_checks (
            path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
            checked_at TEXT NOT NULL, playlist TEXT, artist TEXT, title TEXT,
            status TEXT, notes TEXT, candidate TEXT, backup_path TEXT
        )''')
        cx.execute('''CREATE TABLE IF NOT EXISTS playlist_selections (
            playlist_url TEXT NOT NULL, source_ref TEXT NOT NULL,
            output_file TEXT NOT NULL, fingerprint TEXT NOT NULL,
            selection TEXT NOT NULL, checked_at TEXT NOT NULL,
            PRIMARY KEY (playlist_url, source_ref)
        )''')


def existing_playlist_track(playlist, item, *, verified_only=False):
    """Adopt prior verified downloads by video ID, never by fuzzy title alone."""
    root = Path(playlist.get('output_dir') or config_load()['output_dir']).expanduser().resolve()
    exact_folder = bool(playlist.get('output_dir'))
    with db() as cx:
        row = cx.execute("SELECT * FROM playlist_selections WHERE playlist_url=? AND source_ref=?",
                         (playlist.get('_selection_key', playlist['url']), selection_ref(item))).fetchone()
        if verified_only and not row:
            return None
        published_custom = (set() if exact_folder or row else
                            {event[0] for event in cx.execute(
                                'SELECT output_file FROM events WHERE custom_playlist_destination=1')})
        history = cx.execute("SELECT source_ref,output_file,media_id FROM events WHERE output_file IS NOT NULL "
                             "AND status IN ('PASS_BASIC_SCREEN','REVIEW_SPECTRUM','SKIPPED_SOCKSEEK_INDEX',"
                             "'EXTENDED_DOWNLOADED','EXTENDED_UPGRADED','NORMAL_FALLBACK','EXTENDED_EXISTING',"
                             "'SOURCE_DOWNLOADED','SOURCE_EXISTING') "
                             "ORDER BY id DESC").fetchall() if not row else []
    if row:
        found = dict(row)
    else:
        prior = next((r for r in history if (r['media_id'] == source_media_id(item) or r['source_ref'] == item['uri'] or
                      (youtube_id(item['uri']) and youtube_id(r['source_ref']) == youtube_id(item['uri']))) and
                      r['output_file'] and r['output_file'] not in published_custom and Path(r['output_file']).is_file() and
                      root in Path(r['output_file']).resolve().parents and
                      (not exact_folder or Path(r['output_file']).resolve().parent == root)), None)
        if not prior:
            return None
        found = {'output_file': prior['output_file'], 'selection': 'normal', 'checked_at': '', 'fingerprint': ''}
    path = Path(found['output_file']).expanduser().resolve()
    if (root not in path.parents or (exact_folder and path.parent != root) or
            not path.is_file() or path.suffix.lower() != '.mp3'):
        return None
    if verified_only and (found['fingerprint'] != fingerprint(path) or
                          (EXTENDED_LABEL.search(item['title']) and found['selection'] != 'extended')):
        return None
    with db() as cx:
        audit = cx.execute("SELECT status,spectrum_png,cutoff_hz,audio_source FROM events WHERE output_file=? "
                           "AND status IN ('PASS_BASIC_SCREEN','REVIEW_SPECTRUM') ORDER BY id DESC LIMIT 1",
                           (str(path),)).fetchone()
    saved = published_audio_quality(path)
    policy = ('extracted' if audit and audit['audio_source'] in EXTRACTED_MP3_SOURCES else
              'soulseek_candidate' if saved and saved['provider'] == 'soulseek_native' else 'soulseek')
    analysis = analyze_audio(path, policy=policy)
    if 'format_policy' in analysis['codes']:
        return None
    changed = found['fingerprint'] != fingerprint(path)
    if changed:
        found.update(selection='normal', checked_at='')
    found['path'] = path
    found['fingerprint'] = fingerprint(path)
    found['quality'] = ('LAST_RESORT' if saved and saved['last_resort'] else
                        'REVIEW_SPECTRUM' if saved and saved['rank'] and analysis['status'] == 'PASS' else
                        QUALITY_AUDIT[analysis['status']])
    found['spectrum_png'] = ''
    found['reason'] = saved['reason'] if saved and saved['rank'] else analysis['reason']
    if found['quality'] != 'LAST_RESORT' and (not audit or changed or found['quality'] != audit['status']):
        record(source_ref=item['uri'], source_artist=item['artist'], source_title=item['title'],
               output_file=str(path), status=found['quality'], **audit_quality(analysis),
               audio_source=audit['audio_source'] if audit else None,
               credits_json=credits_payload(item), media_id=source_media_id(item),
               reason='Existing file rechecked: ' + analysis['reason'])
    return found


def remember_selection(playlist, item, path, selection, checked, *, connection=None):
    with (db() if connection is None else nullcontext(connection)) as cx:
        cx.execute('''INSERT INTO playlist_selections VALUES (?,?,?,?,?,?)
                      ON CONFLICT(playlist_url,source_ref) DO UPDATE SET
                      output_file=excluded.output_file, fingerprint=excluded.fingerprint,
                      selection=excluded.selection, checked_at=excluded.checked_at''',
                   (playlist.get('_selection_key', playlist['url']), selection_ref(item), str(path), fingerprint(path), selection,
                    dt.datetime.now(dt.timezone.utc).isoformat() if checked else ''))


def standardize_hook_download(path, artist, source_ref):
    from download_metadata import write_title_metadata

    file_artist, file_title = filename_credits(path)
    embedded = tags(path)
    bpm = embedded.get('bpm') or embedded.get('tbpm', '')
    title, tempo = format_title(file_title, bpm)
    tag_title, tag_tempo = format_title(embedded.get('title') or title, bpm)
    if tempo or tag_tempo or (embedded.get('title') and tag_title != embedded['title']):
        write_title_metadata(path, tag_title, tag_tempo or tempo)
    if title and title != file_title:
        identity = ' - '.join(filter(None, (file_artist or artist, title)))
        destination = new_download_path(path.parent, identity, source_ref)
        publish_new_download(path, destination)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            destination.unlink()
            raise
        path = destination
    return path, tag_title or title


def download_title(item, candidate=None, embedded=None):
    """Use a verified source's specific version label when one is available."""
    requested, tempo = format_title(soulseek_title(item))
    if candidate and candidate.matched_title:
        offered, offered_tempo = format_title(candidate.matched_title)
        _, file_tempo = format_title(Path(candidate.filename).stem)
        if any(is_version_label(label) for label in re.findall(r'\(([^()]+)\)', offered)):
            requested = offered
        tempo = offered_tempo or file_tempo or tempo
    embedded = embedded or {}
    bpm = embedded.get('bpm') or embedded.get('tbpm')
    if embedded.get('title'):
        clean, tagged_tempo = format_title(embedded['title'])
        if bpm and _title_parts(clean)[0] != _title_parts(requested)[0]:
            clean, _ = format_title(clean, bpm)
        if _title_parts(clean)[0] == _title_parts(requested)[0] and not any(
                is_version_label(label) for label in re.findall(r'\(([^()]+)\)', requested)):
            requested = clean
        tempo = tagged_tempo or tempo
    return requested, bpm or tempo


def new_download_path(folder, identity, source_ref):
    folder = Path(folder).expanduser().resolve()
    artist, separator, title = identity.partition(' - ')
    title, _ = format_title(title if separator else artist)
    normalized = artist + separator + title if separator else title
    stem = re.sub(r'[^\w\-. ()]+', '_', normalized).strip(' ._')[:140] or 'untitled'
    # Keep deleted-but-tracked paths reserved for their original songs.
    with db() as cx:
        rows = cx.execute('SELECT output_file FROM playlist_selections WHERE source_ref<>?', (source_ref,)).fetchall()
    reserved = {str(Path(row['output_file']).resolve()).casefold() for row in rows}
    number, path = 1, folder / (stem + '.mp3')
    while path.exists() or path.is_symlink() or str(path).casefold() in reserved:
        number += 1
        path = folder / f'{stem} ({number}).mp3'
    return path


def publish_new_download(pending, destination):
    """Publish beside the staging file while refusing a filename claimed during transfer."""
    if os.name == 'nt':
        pending.rename(destination)  # Windows rename fails if the destination exists.
        return
    try:
        os.link(pending, destination)
    except OSError as exc:
        if exc.errno not in (errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM):
            raise
        # Some removable filesystems do not support hard links.
        with destination.open('xb'):
            pass
        try:
            pending.replace(destination)
        except BaseException:
            destination.unlink(missing_ok=True)
            raise


class AudioIntegrityFailure(RuntimeError):
    """Confirmed file damage that can be remembered for the same advertised share."""


class ConfirmedUpconversion(RuntimeError):
    pass


class SoulseekAudioRejected(RuntimeError):
    """A complete Soulseek file did not meet the requested audio quality."""


def soulseek_recording_key(item):
    title, _ = soulseek_content_rating(source_title(credit_info(item)))
    _, versions = _title_parts(title, item.get('remixers') or ())
    return json.dumps((nrm(soulseek_query(item)), sorted((kind, nrm(name)) for kind, name in versions)))


def rejected_soulseek_sizes(item):
    with db() as cx:
        rows = cx.execute("SELECT size, reason FROM rejected_audio_sizes WHERE recording=? "
                          "AND reason NOT LIKE 'Audio has a sharp cutoff near %'", (soulseek_recording_key(item),))
        return {row['size']: row['reason'] for row in rows}


def remember_rejected_size(item, size, reason):
    if not size:
        return
    with db() as cx:
        cx.execute('INSERT OR REPLACE INTO rejected_audio_sizes VALUES (?, ?, ?)',
                   (soulseek_recording_key(item), size, reason))


def require_soulseek_quality(item, candidate, analysis):
    """Remember intrinsic defects only after the transfer has completed."""
    codes = set(analysis.get('codes', ()))
    size = analysis.get('size_bytes') or (candidate.size if candidate else None)
    if 'transfer_size' in codes:
        raise AudioIntegrityFailure(analysis['reason'])
    if analysis.get('upconversion'):
        error = ConfirmedUpconversion(analysis['upconversion'])
    elif analysis['status'] == 'FAIL' and codes & {'decode', 'truncation', 'probe'}:
        error = AudioIntegrityFailure(analysis['reason'])
    elif codes & {'format_policy', 'layout'}:
        error = SoulseekAudioRejected(analysis['reason'])
    else:
        return
    remember_rejected_size(item, size, str(error))
    raise error


def verify_soulseek_source(path, analysis, *, allow_lower=False):
    """Admit downloaded sources independently of share metadata and output encoding."""
    if analysis.get('decode_error'):
        raise AudioIntegrityFailure(analysis['reason'])
    meta = analysis.get('metadata') or {}
    codec = meta.get('codec')
    if not codec or audio_quality.is_lossless_codec(codec):
        return
    # FFprobe derives a near-320 MP3 stream rate from its MPEG frames. Allow
    # frame-padding variation around nominal 320; lower VBR averages do not qualify.
    bitrate = (meta.get('kbps', 0) if codec == 'mp3' and meta.get('container') != 'mp3'
               else float(measured_audio_bitrate(path)))
    minimum = 95.9 if allow_lower else 319.9 if codec == 'mp3' else 320
    if bitrate < minimum:
        raise ValueError(f'{codec.upper()} source measures {bitrate:g} kbps, below the {96 if allow_lower else 320} kbps Soulseek source minimum')
    return bitrate


def quality_reviews():
    with db() as cx:
        return [json.loads(row['payload']) for row in cx.execute(
            'SELECT payload FROM audio_review_queue ORDER BY destination')]


def dismiss_quality_review(destination):
    """Close the queue entry while preserving the candidate for manual recovery."""
    with db() as cx:
        cx.execute('DELETE FROM audio_review_queue WHERE destination=?', (str(destination),))


def audio_digest(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def verify_retained_conversion(source, prepared):
    """Check older prepared files against their retained source before publishing."""
    if source == prepared:
        return
    before, after = probe(source), probe(prepared)
    if not before['codec']:
        raise ValueError('Cannot identify the retained source codec')
    lossless = is_lossless_codec(before['codec'])
    source_kbps = before['kbps'] if lossless else measured_audio_bitrate(source)
    if after['codec'] != 'mp3' or (not lossless and measured_audio_bitrate(prepared) > source_kbps):
        raise ValueError('Prepared MP3 exceeds the retained lossy source bitrate or is not MP3')
    return dict(source_codec=before['codec'], source_kbps=float(source_kbps), mp3_kbps=after['kbps'],
                mode='lossless source' if lossless else 'lossy source')


def approve_quality_review(destination):
    with db() as cx:
        cx.execute('BEGIN IMMEDIATE')
        row = cx.execute('SELECT payload FROM audio_review_queue WHERE destination=?', (str(destination),)).fetchone()
        if row is None:
            raise ValueError('This candidate is no longer pending review')
        entry = json.loads(row['payload'])
        source, destination = Path(entry['path']), Path(entry['destination'])
        if (not entry['ready'] or source.suffix.lower() != '.mp3' or not source.is_file()
                or audio_digest(source) != entry['digest']):
            raise ValueError('This candidate lacks an unchanged, prepared MP3')
        encoding = verify_retained_conversion(Path(entry['source']), source) if entry.get('source') else None
        # Use a separate filename when an existing library copy occupies the intended destination.
        reserved_destination = destination
        if destination.exists() or destination.is_symlink():
            destination = new_download_path(destination.parent, destination.stem, entry['audit'].get('source_ref'))
        if destination.parent.resolve() != destination.parent:
            raise ValueError('The destination folder changed')
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix='.dj-approved-', suffix='.mp3', dir=destination.parent, delete=False) as f:
            pending = Path(f.name)
        published = False
        try:
            shutil.copy2(source, pending)
            if audio_digest(pending) != entry['digest']:
                raise ValueError('The candidate changed during approval')
            publish_new_download(pending, destination)
            published = True
            audit = {**entry['audit'], 'output_file': str(destination), 'status': 'REVIEW_SPECTRUM',
                     'reason': 'Manually approved: ' + entry['reason']}
            if encoding:
                audit.update(input_codec=encoding['source_codec'], input_bitrate=round(encoding['source_kbps']),
                             reason=audit['reason'] + '. ' + encoding_description(encoding))
            record(connection=cx, **audit)
            if entry['playlist'] and entry['item']:
                remember_selection(entry['playlist'], entry['item'], destination,
                                   'extended' if entry['extended'] else 'normal', True, connection=cx)
            cx.execute('DELETE FROM audio_review_queue WHERE destination=?', (str(reserved_destination),))
            cx.commit()
        except BaseException:
            if published:
                destination.unlink(missing_ok=True)
            raise
        finally:
            pending.unlink(missing_ok=True)
    return destination


def download_timing(result, started_at, started):
    return dict(download_started_at=started_at, download_completed_at=timestamp(),
                download_elapsed_seconds=time.monotonic() - started, **getattr(result, 'transfer_timing', {}))


def source_transfer_timing(log):
    for line in reversed(log.splitlines()):
        fields = line.split('\t')
        if len(fields) != 4 or fields[:2] != ['DJ_SYNC_TRANSFER', 'finished']:
            continue
        try:
            seconds, size = float(fields[2]), int(fields[3])
        except ValueError:
            continue
        if math.isfinite(seconds) and seconds > 0 and size > 0:
            return {'transfer_seconds': seconds, 'avg_transfer_bytes_per_second': size / seconds}
    return {}


def download_playlist_track(playlist, item, source, destination, *, candidate=None, existing=None, runner=None, progress=None,
                            extended_candidate=True, provider='soulseek', review_replacement=False, consider=None, allow_lower=False):
    """Validate in staging, then publish atomically; never overwrite an untracked file."""
    cfg = config_load()
    destination = Path(destination)
    if not review_replacement:
        destination = destination.parent.resolve() / destination.name
    custom = playlist.get('_custom_destination')
    if custom and destination.parent != Path(playlist['output_dir']):
        raise ValueError('Custom destination folder moved or changed.')
    if destination.is_symlink() or (destination.exists() and (existing is None or destination != existing['path'])):
        raise RuntimeError('Untracked destination already exists; refusing to overwrite: ' + str(destination))
    DATA.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='playlist-track-', dir=DATA) as work:
        stage = Path(work)
        extracted = provider in ('youtube', 'soundcloud')
        cmd = [find_sockseek() if provider == 'soulseek' else 'yt-dlp', source, '--output-dir', str(stage), '--song',
               '--format', SOULSEEK_FORMATS, '--pref-format', 'mp3', '--length-tol=-1',
               '--name-format', '{slsk-filename}', '--album', 'false', '--aggregate', 'false',
               '--no-skip-existing', '--no-write-index'] + SOCKSEEK_LIMITS
        if provider == 'youtube':
            if not maybe_youtube_video(source):
                raise ValueError('Verified YouTube video URL required for Opus fallback')
            cmd = ['yt-dlp', '--ignore-config', '--no-playlist', '--no-warnings',
                   '-f', 'bestaudio[acodec=opus]/bestaudio', *youtube_runtime_args(cfg),
                   '-o', str(stage / '%(title)s.%(ext)s'), source]
        elif provider == 'soundcloud':
            if not soundcloud.is_soundcloud_track(source):
                raise ValueError('Verified SoundCloud track URL required for fallback')
            cmd = ['yt-dlp', '--ignore-config', '--no-playlist', '--no-warnings',
                   '-f', SOUNDCLOUD_AUDIO_FORMAT, '-o', str(stage / '%(title)s.%(ext)s'), source]
        elif provider != 'soulseek':
            raise ValueError('Unknown audio provider')
        if progress:
            progress('DOWNLOADING', 'Downloading YouTube Opus audio' if review_replacement else
                     'SoundCloud best-available fallback' if provider == 'soundcloud' else
                     'YouTube Opus fallback' if provider == 'youtube' else
                     'Extended version' if candidate and extended_candidate else 'Requested normal version')
        emit_event('source', source={'youtube': 'YouTube', 'soundcloud': 'SoundCloud'}.get(provider, 'Soulseek'))
        started_at, started = timestamp(), time.monotonic()
        if provider == 'soulseek':
            res = run_peer_transfer(cmd, candidate, stage / 'sockseek.log', runner=runner, cfg=cfg, progress=progress)
        else:
            template = 'download:DJ_SYNC_TRANSFER\t%(progress.status)s\t%(progress.elapsed)s\t%(progress.downloaded_bytes)s'
            cmd[1:1] = ['--newline', '--progress', '--progress-template', template]

            def transfer(command):
                with tempfile.TemporaryFile(mode='w+b') as log:
                    try:
                        result = (runner or run_command)(command, timeout=900, stdout=log, stderr=subprocess.STDOUT)
                    except subprocess.TimeoutExpired:
                        raise RuntimeError(f'{provider.title()} audio download timed out.') from None
                    log.seek(max(0, log.tell() - 65536))
                    return result, log.read().decode('utf-8', errors='replace')

            res, tail = transfer(cmd)
            if provider == 'youtube' and res.returncode:
                retry = youtube_browser_retry(tail, cfg)
                if retry:
                    res, tail = transfer([*cmd[:-1], *retry, cmd[-1]])
                if res.returncode:
                    raise RuntimeError(youtube_error_detail(tail, authenticated=bool(retry)))
            res.transfer_timing = source_transfer_timing(tail)
        timing = download_timing(res, started_at, started)
        if res.returncode:
            if extracted:
                raise RuntimeError(f'{provider.title()} fallback exited with code {res.returncode}')
            raise SockseekError(f'Sockseek download exited with code {res.returncode}', res.returncode)
        extensions = SOUNDCLOUD_SOURCE_EXTS if extracted else AUDIO_EXTS
        files = [p for p in stage.rglob('*') if p.is_file() and p.suffix.lower() in extensions]
        if candidate:
            files = [res.download_path] if hasattr(res, 'download_path') else [p for p in files if p.name == candidate.filename]
        if len(files) != 1:
            raise RuntimeError('Download did not produce exactly one matching audio file')
        src = files[0]
        embedded = confirm_downloaded_identity(item, candidate, src) if candidate else tags(src)
        title, tempo = download_title(item, candidate, embedded)
        requested_title, _ = format_title(soulseek_title(item))
        if not review_replacement and title != requested_title:
            identity = ' - '.join(filter(None, (item['artist'], title)))
            destination = new_download_path(destination.parent, identity, selection_ref(item))
        if progress:
            progress('VALIDATING', 'Transfer finished; checking the original audio and duration')
        policy = 'source' if extracted else 'soulseek_candidate'
        analysis = analyze_audio(src, policy=policy,
                                 expected_bytes=candidate.size if candidate else None,
                                 expected_duration=candidate.seconds if candidate else item.get('seconds'))
        if candidate and not extracted:
            try:
                require_soulseek_quality(item, candidate, analysis)
            except (AudioIntegrityFailure, ConfirmedUpconversion, SoulseekAudioRejected) as exc:
                record(source_ref=item['uri'], source_file=str(src), source_title=item['title'],
                       status='FAKE_QUALITY_SKIPPED' if isinstance(exc, ConfirmedUpconversion) else 'BAD_QUALITY',
                       reason=str(exc), **audit_quality(analysis))
                raise
        if analysis['status'] == 'FAIL':
            record(source_ref=item['uri'], source_file=str(src), source_title=item['title'],
                   status='BAD_QUALITY', reason=analysis['reason'], **audit_quality(analysis))
            error = (AudioIntegrityFailure if set(analysis['codes']) & {'decode', 'truncation', 'probe', 'transfer_size'}
                     else RuntimeError)
            raise error(analysis['reason'])
        if extracted and analysis.get('severity') == 'substantial' and any(
                key.startswith('clip_') for key in analysis.get('codes', ())):
            raise ValueError('Fallback recording contains severe clipping')
        if analysis.get('upconversion'):
            record(source_ref=item['uri'], source_file=str(src), source_title=item['title'],
                   status='FAKE_QUALITY_SKIPPED', reason=analysis['upconversion'], **audit_quality(analysis))
            raise ConfirmedUpconversion(analysis['upconversion'])
        if not analysis.get('decoded_duration'):
            raise RuntimeError('Audio verification could not finish: ' + analysis['reason'])
        if not extracted:
            native_rate = (verify_soulseek_source(src, analysis, allow_lower=True) if allow_lower
                           else verify_soulseek_source(src, analysis))
            if allow_lower and native_rate is not None and native_rate < 319.9:
                analysis.update(native_low_bitrate=native_rate, severity='substantial')
        md = {**analysis['metadata'], 'duration': analysis['decoded_duration']}
        if item.get('matched_platform') and abs(md['duration'] - item['seconds']) > 3:
            raise RuntimeError('Decoded audio duration differs from the approved platform match')
        if candidate:
            candidate.decoded_seconds = md['duration']
            tolerance = soulseek_setting(cfg, 'soulseek_shorter_tolerance', allow_zero=True)
            issue, _ = duration_match(item.get('seconds') or 0, md['duration'],
                                      source_title(credit_info(item)), candidate.matched_title or candidate.filename,
                                      require_extended=extended_candidate, tolerance=tolerance)
            if issue:
                raise RuntimeError(f'Decoded duration {md["duration"]:.1f}s: {issue}')
        elif item['seconds'] and abs(md['duration'] - item['seconds']) > 12:
            raise RuntimeError('Normal-version download duration does not match the requested song')
        if progress:
            progress('ANALYZING', 'Verifying source quality and preparing MP3 output')
        measurements = [analysis]
        result, converted = handle_audio(src, cfg={**cfg, 'keep_lossless_sources': True},
                                         item_name=playlist['name'], artist=item['artist'],
                                         title=item['title'], uri=item['uri'],
                                         youtube_mp3=provider == 'youtube', credits_json=credits_payload(item),
                                         fallback_source='soundcloud_best_q0' if provider == 'soundcloud' else None,
                                         media_id=source_media_id(item), analysis=analysis, measurements=measurements)
        if result != 'success' or not converted:
            with db() as cx:
                rejected = cx.execute('SELECT reason FROM events WHERE source_file=? ORDER BY id DESC LIMIT 1',
                                      (str(src.resolve()),)).fetchone()
            raise RuntimeError(rejected['reason'] if rejected else 'Downloaded audio failed verification')
        with db() as cx:
            event = cx.execute('SELECT * FROM events WHERE output_file=? ORDER BY id DESC LIMIT 1',
                               (str(converted),)).fetchone()
        if not event or event['status'] not in ('PASS_BASIC_SCREEN', 'REVIEW_SPECTRUM'):
            raise RuntimeError('Candidate did not complete audio verification')
        quality_status = event['status']
        quality_reason = event['reason']
        if candidate and extended_candidate and not EXTENDED_LABEL.search(candidate.matched_title or candidate.filename):
            quality_reason = 'Longer recording selected by duration. ' + quality_reason
            if existing:
                quality_status = 'REVIEW_SPECTRUM'
        if review_replacement:
            quality_reason = f'Manual YouTube replacement ({source}). ' + quality_reason
        _, filename_tempo = format_title(src.stem)
        tempo = tempo or filename_tempo
        if not review_replacement and (tempo or (embedded or {}).get('title') or title != item['title']):
            from download_metadata import write_title_metadata
            write_title_metadata(converted, title, tempo)
        audit = dict(source_ref=item['uri'], item_name=playlist['name'], source_artist=item['artist'],
                     source_title=title, output_file=str(destination), status=quality_status,
                     reason=quality_reason, spectrum_png=event['spectrum_png'], spectrum_db=event['spectrum_db'],
                     input_codec=event['input_codec'], input_bitrate=event['input_bitrate'],
                     sample_rate=event['sample_rate'], input_bitdepth=event['input_bitdepth'],
                     cutoff_hz=event['cutoff_hz'],
                     audio_source=({'soundcloud': 'soundcloud_best_q0', 'youtube': 'youtube_opus_q0'}
                                   .get(provider, 'soulseek_native')),
                     credits_json=credits_payload({**item, 'soulseek_path': candidate_share(candidate)}
                                                  if candidate and provider == 'soulseek' else item),
                     media_id=source_media_id(item),
                     source_playlist_url=playlist_reference(playlist.get('url')),
                     custom_playlist_destination=1 if custom else None, **timing)
        rank = max(quality_rank(result) for result in measurements)
        rank = max(rank, int(quality_status == 'REVIEW_SPECTRUM'))
        quality = dict(rank=rank, last_resort=rank >= 2, reason=quality_reason, measurements=measurements)
        if consider and rank:
            consider(converted, audit, quality, extracted or rank == 3)
            return None
        return publish_prepared_download(converted, destination, audit, quality, extracted=extracted or rank == 3,
                                         existing=existing, progress=progress, custom=custom,
                                         review_replacement=review_replacement)


def publish_prepared_download(converted, destination, audit, quality, *, extracted=False, existing=None,
                              progress=None, custom=False, review_replacement=False):
    if not custom:
        destination.parent.mkdir(parents=True, exist_ok=True)
    elif destination.parent.resolve() != destination.parent or not destination.parent.is_dir():
        raise ValueError(f'Custom destination folder is no longer available: {destination.parent}')
    if progress:
        progress('SAVING', 'Audio verified; publishing final MP3')
    if existing and destination.exists() and not review_replacement:
        destination = new_download_path(destination.parent, destination.stem, audit['source_ref'])
        reason = 'Existing file retained. Candidate saved separately. ' + audit['reason']
        audit = {**audit, 'output_file': str(destination), 'status': 'REVIEW_SPECTRUM', 'reason': reason}
        quality = {**quality, 'rank': max(1, quality['rank']), 'reason': reason}
        existing = None
    with tempfile.NamedTemporaryFile(prefix='.dj-selected-', suffix='.mp3', dir=destination.parent, delete=False) as temp:
        pending = Path(temp.name)
    try:
        shutil.copy2(converted, pending)
        if validate_input(pending, probe(pending), allow_vbr=True):
            raise RuntimeError('Final MP3 failed validation')
        runtime.check_cancelled()
        if review_replacement:
            check_review_destination(destination, existing['fingerprint'])
            verify_same_path_gain(destination, pending, quality)
            publish_review_replacement(destination, pending, existing['fingerprint'], audit)
        else:
            if not existing:
                from download_metadata import strip_imported_cues
                strip_imported_cues(pending)
            publish_new_download(pending, destination)
            record(**audit)
    finally:
        pending.unlink(missing_ok=True)
    quality = {**quality, 'provider': audit['audio_source']}
    with db() as cx:
        cx.execute('INSERT OR REPLACE INTO published_audio_quality VALUES (?, ?, ?)',
                   (str(destination), quality_identity(destination), json.dumps(quality)))
        cx.execute('DELETE FROM audio_review_queue WHERE destination=?', (str(destination),))
    if EVENT_FILE is not None:
        provider = {'youtube_opus_q0': 'YouTube', 'soundcloud_best_q0': 'SoundCloud'}.get(audit['audio_source'], 'Soulseek')
        encoding = quality['measurements'][-1].get('encoding') or {}
        emit_event('source', final_filename=destination.name, source=provider,
                   **download_result_fields(destination, encoding),
                   **{key: audit[key] for key in DOWNLOAD_TIMING if key in audit})
    return destination, 'LAST_RESORT' if quality['last_resort'] else audit['status'], audit['spectrum_png'] or ''


def replacement_improves_quality(original, measurements):
    baseline = analyze_audio(original)
    level, _ = audio_quality.compare_quality(baseline, measurements[-1], source=measurements[0])
    return level in ('Strong improvement', 'Likely improvement')


def verify_same_path_gain(destination, pending, quality):
    from overnight_library import alignment, preserve_tags

    previous = analyze_audio(destination)
    candidate = quality['measurements'][-1]
    level, _ = audio_quality.compare_quality(previous, candidate, source=quality['measurements'][0])
    if level not in ('Strong improvement', 'Likely improvement') or quality['rank'] >= 2:
        raise RuntimeError('Existing audio retained: comparison did not demonstrate a quality gain')
    with tempfile.TemporaryDirectory(prefix='same-path-', dir=DATA) as folder:
        work = Path(folder)
        safe, reason = alignment(destination, pending,
                                 {**previous['metadata'], 'duration': previous['decoded_duration']},
                                 {**candidate['metadata'], 'duration': candidate['decoded_duration']}, work)
        if not safe:
            raise RuntimeError('Existing audio retained: ' + reason)
        tagged = work / 'with-original-tags.mp3'
        preserve_tags(destination, pending, tagged, allow_vbr=True)
        shutil.copyfile(tagged, pending)


def check_review_destination(path, expected):
    if path.resolve() != path or not path.is_file() or fingerprint(path) != expected:
        raise RuntimeError('The reviewed file has changed or moved. Run the download again to refresh the list.')


def publish_review_replacement(destination, pending, expected, audit):
    with tempfile.TemporaryDirectory(prefix='.dj-replacement-', dir=destination.parent) as folder:
        backup = Path(folder) / 'original.mp3'
        published = False
        try:
            with db() as cx:
                cx.execute('BEGIN IMMEDIATE')
                check_review_destination(destination, expected)
                shutil.copy2(destination, backup)
                record(connection=cx, **audit)
                cx.execute('UPDATE playlist_selections SET fingerprint=?, selection=?, checked_at=? '
                           'WHERE output_file=? AND fingerprint=?',
                           (fingerprint(pending), 'normal', dt.datetime.now(dt.timezone.utc).isoformat(),
                            str(destination), expected))
                check_review_destination(destination, expected)
                runtime.check_cancelled()
                pending.replace(destination)
                published = True
        except BaseException:
            if published:
                backup.replace(destination)
            raise


def replace_review_with_youtube(track):
    destination = Path(track['path'])
    expected = track['fingerprint']
    item = track['item']
    check_review_destination(destination, expected)
    with db() as cx:
        audit = cx.execute("SELECT status,audio_source FROM events WHERE output_file=? "
                           "AND status IN ('PASS_BASIC_SCREEN','REVIEW_SPECTRUM') ORDER BY id DESC LIMIT 1",
                           (str(destination),)).fetchone()
    if not audit or audit['status'] != 'REVIEW_SPECTRUM' or audit['audio_source'] == 'youtube_opus_q0':
        raise ValueError('Select a download marked Review recommended that has a different source.')
    need_tools('ffmpeg', 'ffprobe', 'yt-dlp')

    def progress(_state, detail):
        runtime.check_cancelled()
        emit_event('replacement_progress', detail=detail)

    progress('YOUTUBE', 'Finding the YouTube version of the requested track')
    video = youtube_source_for(item)
    path, quality, _ = download_playlist_track(
        {'name': track['playlist']}, {**item, 'seconds': video['seconds']}, video['uri'], destination,
        provider='youtube', existing={'path': destination, 'fingerprint': expected},
        progress=progress, review_replacement=True)
    with db() as cx:
        audit = cx.execute('SELECT * FROM events WHERE output_file=? ORDER BY id DESC LIMIT 1',
                           (str(path),)).fetchone()
    timing = {key: audit[key] for key in DOWNLOAD_TIMING if audit and audit[key] is not None}
    emit_event('replacement_finished', path=str(path), fingerprint=expected, final_filename=path.name,
               state='REVIEW' if quality == 'REVIEW_SPECTRUM' else 'COMPLETED', **timing)
    export_report()


def record_soulseek_report(playlist, item, status, diagnostics):
    if diagnostics:
        record(source_ref=item['uri'], item_name=playlist['name'], source_artist=item['artist'],
               source_title=item['title'], status=status, reason='\n'.join(diagnostics),
               media_id=source_media_id(item), source_playlist_url=playlist_reference(playlist.get('url')))


def recover_review_candidate(destination, item, extended):
    """Re-verify an intact download held by the earlier approval workflow."""
    if not DATABASE.is_file():
        return None
    with closing(sqlite3.connect(DATABASE.resolve().as_uri() + '?mode=ro', uri=True)) as cx:
        if not cx.execute("SELECT 1 FROM sqlite_master WHERE name='audio_review_queue'").fetchone():
            return None
        row = cx.execute('SELECT payload FROM audio_review_queue WHERE destination=?', (str(destination),)).fetchone()
    if not row:
        return None
    entry = json.loads(row[0])
    if not entry['ready'] or not entry.get('item') or entry['extended'] != extended:
        return None
    audit = dict(entry['audit'])
    if audit.get('source_ref') != item['uri']:
        return None
    prepared = Path(entry['path'])
    source = Path(entry['source']) if entry.get('source') else prepared
    root = (DATA / 'audio-review').resolve()
    if any(path.resolve() != path or not path.is_relative_to(root) or not path.is_file()
           for path in (source, prepared)):
        return None
    if audio_digest(prepared) != entry['digest']:
        return None
    provider = audit['audio_source'] or 'soulseek_native'
    extracted = provider in EXTRACTED_MP3_SOURCES
    measurements = [analyze_audio(prepared, policy='extracted' if extracted else 'soulseek_candidate',
                                  expected_duration=None if extended else item.get('seconds'))]
    if source != prepared:
        try:
            encoding = verify_retained_conversion(source, prepared)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return None
        measurements[-1]['encoding'] = encoding
        audit.update(input_codec=encoding['source_codec'], input_bitrate=round(encoding['source_kbps']))
        measurements.insert(0, analyze_audio(source, policy='source' if extracted else 'soulseek_candidate'))
    if not extracted:
        try:
            require_soulseek_quality(item, None, measurements[0])
            if len(measurements) > 1:
                require_soulseek_quality(item, None, {**measurements[1], 'size_bytes': None})
        except (AudioIntegrityFailure, ConfirmedUpconversion, SoulseekAudioRejected):
            return None
    if not extracted:
        try:
            verify_soulseek_source(source, measurements[0])
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return None
    if any(value['status'] == 'FAIL' or value.get('upconversion') or not value.get('decoded_duration')
           for value in measurements):
        return None
    rank = max(map(quality_rank, measurements))
    reason = 'Recovered an earlier staged download: ' + '; '.join(value['reason'] for value in measurements)
    if len(measurements) > 1:
        reason += '. ' + encoding_description(measurements[-1]['encoding'])
    audit.update(status='REVIEW_SPECTRUM' if rank else 'PASS_BASIC_SCREEN', audio_source=provider, reason=reason)
    quality = dict(rank=rank, last_resort=rank >= 2, reason=reason, measurements=measurements)
    return prepared, audit, quality, extracted or rank == 3


def remember_rejected_share(key, size, reason):
    if size:
        with db() as cx:
            now = time.time()
            cx.execute('DELETE FROM rejected_audio_shares WHERE retry_after<=?', (now,))
            cx.execute('INSERT OR REPLACE INTO rejected_audio_shares VALUES (?, ?, ?, ?, ?)',
                       (*key, size, now + 24 * 3600, reason))


def download_soulseek_candidates(playlist, item, destination, candidates, diagnostics, *,
                                 extended_candidate, existing, progress, attempted, defer=None):
    attempts = failures = 0
    cfg = config_load()
    start = soulseek_setting(cfg, 'soulseek_start_timeout')
    inactive = soulseek_setting(cfg, 'soulseek_inactivity_timeout')
    outcome = ''
    best = None
    with ExitStack() as staging:
        def consider(prepared, audit, quality, extracted):
            nonlocal best
            diagnostics.append(f'Playable candidate {candidate.remote_path}: {audit["reason"]}')
            if best is None or playable_source_order(quality) < playable_source_order(best[2]) or (
                    playable_source_order(quality) == playable_source_order(best[2]) and audio_quality.quality_gain(
                        best[2]['measurements'][-1], quality['measurements'][-1])):
                folder = (Path(staging.enter_context(tempfile.TemporaryDirectory(prefix='ranked-', dir=DATA)))
                          if best is None else best[0].parent)
                saved = folder / 'candidate.mp3'
                temporary = folder / 'copy.tmp'
                shutil.copy2(prepared, temporary)
                temporary.replace(saved)
                best = (saved, audit, quality, extracted, candidate)

        if not existing:
            try:
                recovered = recover_review_candidate(destination, item, extended_candidate)
            except (OSError, sqlite3.Error, KeyError, ValueError) as exc:
                diagnostics.append(f'Earlier staged file could not be recovered: {exc}')
                recovered = None
            if recovered:
                prepared, audit, quality, extracted = recovered
                candidate = Candidate(quality['measurements'][-1]['decoded_duration'],
                                      'Earlier staged download', prepared.name, '.mp3', 'Recovered staging')
                if not quality['rank']:
                    result = publish_prepared_download(prepared, Path(destination), audit, quality,
                                                       extracted=extracted, progress=progress,
                                                       custom=bool(playlist.get('_custom_destination')))
                    diagnostics.append(audit['reason'])
                    return result, candidate, ''
                consider(*recovered)
        for candidate in candidate_attempt_order(candidates):
            key = soulseek_share_key(candidate)
            if key in attempted:
                diagnostics.append('Skipped previously attempted share: ' + candidate_detail(candidate))
                continue
            if user_unavailable(candidate):
                diagnostics.append('Skipped excluded peer: ' + candidate_detail(candidate))
                continue
            size = candidate.size
            if size:
                rejected = rejected_soulseek_sizes(item).get(size)
                if rejected:
                    diagnostics.append(f'Skipped {candidate.remote_path}: {size} bytes matches rejected audio. {rejected}')
                    continue
                with db() as cx:
                    old = cx.execute("""SELECT reason FROM rejected_audio_shares
                                        WHERE peer=? AND share=? AND size=? AND retry_after>?""",
                                     (*key, size, time.time())).fetchone()
                if old:
                    label = ('Skipped recently confirmed fake-quality share' if old['reason'].startswith(
                        'Confirmed fake-quality transcode:') else 'Skipped recently confirmed damaged share')
                    diagnostics.append(label + ': ' + candidate_detail(candidate) + ' — ' + old['reason'])
                    continue
            if attempts >= MAX_SOURCE_ATTEMPTS:
                diagnostics.append(f'Attempt limit reached ({MAX_SOURCE_ATTEMPTS}); additional eligible shares remain')
                break
            attempts += 1
            attempted.add(key)
            diagnostics.append(f'Attempt {attempts}: {candidate_detail(candidate)}, '
                               f'start timeout={candidate_wait(candidate, start):g}s, '
                               f'inactivity timeout={inactive:g}s')
            try:
                result = download_playlist_track(playlist, item, get_direct_link(item, candidate), destination,
                                                 candidate=candidate, extended_candidate=extended_candidate,
                                                 existing=existing, progress=progress, consider=consider,
                                                 **({'allow_lower': True} if defer is not None else {}))
            except ConfirmedUpconversion as exc:
                remember_rejected_share(key, size, str(exc))
                diagnostics.append('Skipped — Confirmed fake-quality transcode: ' + str(exc))
                if progress:
                    progress('FAKE_SKIPPED', str(exc))
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                if isinstance(exc, AudioIntegrityFailure):
                    remember_rejected_share(key, size, str(exc))
                transfer_failed = isinstance(exc, (SockseekError, subprocess.TimeoutExpired))
                failures += transfer_failed
                diagnostics.append(('Transfer failed: ' if transfer_failed else 'Candidate rejected: ') + str(exc))
                if isinstance(exc, SockseekError) and exc.fatal:
                    if best:
                        break
                    raise
                if progress:
                    progress('CORRUPT_RETRY' if isinstance(exc, AudioIntegrityFailure) else 'RETRYING', str(exc))
            else:
                if result is None:
                    continue
                diagnostics.append(f'Selected {candidate.remote_path} ({result[1]}), '
                                   f'decoded duration={duration_detail(candidate.decoded_seconds)}. ' + soulseek_selection_reason(candidate))
                return result, candidate, ''
        if best:
            saved, audit, quality, extracted, selected = best
            if defer is not None and quality['rank'] >= 2:
                defer(saved, audit, quality, extracted, selected)
                return None, None, 'Soulseek found only lower-quality audio'
            result = publish_prepared_download(saved, Path(audit['output_file']), audit, quality,
                                               extracted=extracted, existing=existing, progress=progress,
                                               custom=bool(playlist.get('_custom_destination')))
            diagnostics.append(f'Selected {selected.remote_path} ({result[1]}) after {attempts} attempts. ' +
                               soulseek_selection_reason(selected))
            return result, selected, ''
    if attempts:
        outcome = (f'Soulseek transfer failures ({failures}/{attempts} attempts); '
                   f'verification or processing rejections ({attempts - failures}/{attempts})' if failures else
                   f'No acceptable Soulseek download after verification ({attempts} attempts)')
    elif candidates:
        outcome = 'Matching Soulseek peers excluded or shares already attempted'
    if outcome:
        diagnostics.append(outcome)
    return None, None, outcome


def download_with_fallback(playlist, item, destination, *, existing=None, progress=None, attempted=None,
                           preferred=None, search_cache=None):
    publication = {'PASS_BASIC_SCREEN': 'Downloaded — Passed',
                   'REVIEW_SPECTRUM': 'Downloaded — Review suggested',
                   'LAST_RESORT': 'Downloaded — Last resort, upgrade prioritized'}
    diagnostics = []
    if attempted is None:
        attempted = set()
    if search_cache is None:
        search_cache = {}
    if progress:
        progress('SEARCHING', 'Searching Soulseek for the requested version')
    last_resort = None
    staging = ExitStack()

    def remember_lower(path, audit, quality, extracted, candidate):
        nonlocal last_resort
        if last_resort and playable_source_order(last_resort[2]) <= playable_source_order(quality):
            return
        DATA.mkdir(parents=True, exist_ok=True)
        folder = Path(staging.enter_context(tempfile.TemporaryDirectory(prefix='fallback-', dir=DATA)))
        saved = folder / 'candidate.mp3'
        shutil.copy2(path, saved)
        last_resort = saved, audit, quality, extracted, candidate

    try:
        targets = (preferred, item) if preferred else (item,)
        for target in targets:
            try:
                candidates = search_normal_candidates(target, diagnostics=diagnostics, search_cache=search_cache,
                                                      allow_lower=True)
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                diagnostics.append(f'Soulseek search failed: {exc}')
                if isinstance(exc, SockseekError) and exc.fatal:
                    raise
                candidates = []
            if target is preferred:
                tolerance = soulseek_setting(config_load(), 'soulseek_shorter_tolerance', allow_zero=True)
                candidates = [candidate for candidate in candidates if candidate.seconds and
                              -tolerance <= candidate.seconds - preferred['seconds'] <= 3]
            result, candidate, outcome = download_soulseek_candidates(
                playlist, target, destination, candidates, diagnostics,
                extended_candidate=False, existing=existing, progress=progress, attempted=attempted,
                defer=remember_lower)
            if result:
                return (*result, publication.get(result[1], 'Downloaded') + '; query: ' + candidate.query)
            if target is preferred and preferred['matched_platform'] == 'youtube':
                try:
                    video = youtube_source_for({**preferred, 'uri': preferred['matched_url']})
                    result = download_playlist_track(playlist, preferred, video['uri'], destination,
                                                     provider='youtube', existing=existing, progress=progress)
                except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                    diagnostics.append(f'Approved YouTube fallback failed: {exc}')
                else:
                    diagnostics.append('Approved YouTube match selected')
                    return (*result, 'Approved YouTube match; ' + publication.get(result[1], 'Downloaded'))
        outcome = outcome or (diagnostics[-1] if diagnostics else 'No Soulseek search results')
        from_soundcloud = item.get('provider') == 'soundcloud'
        provider = 'soundcloud' if from_soundcloud else 'youtube'
        fallback_label = ('SoundCloud best available audio' if from_soundcloud else
                          'YouTube best available audio within the source bitrate')
        if progress:
            progress(provider.upper(), f'{outcome}. Trying {fallback_label}')
        try:
            video = item if from_soundcloud else youtube_source_for(item)
            source = (video.get('source_url') or video['uri']) if from_soundcloud else video['uri']
            result = download_playlist_track(playlist, video, source, destination,
                                             provider=provider, existing=existing, progress=progress)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            diagnostics.append(f'{fallback_label} failed: {exc}')
            if last_resort:
                saved, audit, quality, extracted, selected = last_resort
                result = publish_prepared_download(saved, Path(audit['output_file']), audit, quality,
                                                   extracted=extracted, existing=existing, progress=progress,
                                                   custom=bool(playlist.get('_custom_destination')))
                return (*result, 'Soulseek last resort; query: ' + selected.query)
            raise RuntimeError(f'No acceptable source: {outcome} | {fallback_label} failed: {exc}') from exc
        diagnostics.append(f'{fallback_label} selected ({result[1]})')
        return (*result, f'{fallback_label}; ' + publication.get(result[1], 'Downloaded'))
    finally:
        staging.close()
        record_soulseek_report(playlist, item, 'SOULSEEK_REQUESTED', diagnostics)


def download_result_fields(path, encoding=None):
    fields = {'file_type': Path(path).suffix[1:].upper()}
    try:
        meta = probe(path)
        fields.update(kbps=meta.get('kbps'), duration=meta.get('duration'))
        if encoding is None:
            quality = published_audio_quality(path) or {}
            measurements = quality.get('measurements') or []
            encoding = measurements[-1].get('encoding') if measurements else None
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    if encoding and encoding.get('mode') == 'lossy source':
        fields['source_kbps'] = encoding.get('source_kbps')
    return fields


class PlaylistTracker:
    FINISHED = {'COMPLETED', 'EXISTING', 'FALLBACK', 'REVIEW', 'LAST_RESORT'}

    def __init__(self, entries):
        global EVENT_TRACKER
        self.started = time.monotonic()
        self.labels = [str(e.get('title') or e.get('track') or e.get('id') or f'Track {i + 1}')
                       for i, e in enumerate(entries)]
        self.states = ['PENDING'] * len(entries)
        self.current = 0
        if EVENT_FILE is not None:
            EVENT_TRACKER = self
        for start in range(0, max(1, len(self.states)), 200):
            emit_event('queue', tracks=[{'index': i, 'title': self.labels[i], 'state': 'PENDING'}
                                       for i in range(start, min(start + 200, len(self.states)))],
                       total=len(self.states))
        self.render(queue=True)

    def update(self, index, state, detail='', *, label=None, **fields):
        if state not in self.FINISHED and state not in ('FAILED', 'STOPPED', 'UNAVAILABLE'):
            runtime.check_cancelled()
        self.current = index
        if label:
            self.labels[index] = label
        self.states[index] = state
        emit_event('track', index=index, title=self.labels[index], state=state, detail=detail, **fields)
        print(f'\n[{index + 1}/{len(self.states)}] {state}: {self.labels[index]}' +
              (f' - {detail}' if detail else ''), flush=True)
        self.render(index, queue=state in self.FINISHED or state == 'FAILED')

    def render(self, current=0, *, queue=False):
        completed = sum(s in self.FINISHED for s in self.states)
        failed = self.states.count('FAILED')
        pending = self.states.count('PENDING')
        stopped = self.states.count('STOPPED')
        unavailable = self.states.count('UNAVAILABLE')
        active = len(self.states) - completed - failed - pending - stopped - unavailable
        emit_event('progress', completed=completed, active=active, pending=pending, failed=failed,
                   stopped=stopped, unavailable=unavailable, total=len(self.states))
        print(f'TRACKER | {completed}/{len(self.states)} completed/kept | {active} active | '
              f'{pending} pending | {failed} failed | {stopped} stopped', flush=True)
        if queue:
            start = 0 if len(self.states) <= 25 else max(0, min(current - 4, len(self.states) - 10))
            end = len(self.states) if len(self.states) <= 25 else min(len(self.states), start + 10)
            for i in range(start, end):
                print(f'  {i + 1:>3}. {self.states[i]:<12} {self.labels[i]}', flush=True)
            if start or end < len(self.states):
                print(f'  Showing tracks {start + 1}-{end} of {len(self.states)}.', flush=True)

    def stop(self):
        self.states = ['STOPPED' if s == 'PENDING' else s for s in self.states]
        self.render(self.current, queue=True)


def extended_first_playlist(playlist, *, limit=None, auto=True, max_checks=0, force=False,
                            tracks=None, discover_extended=True, limit_from_end=False):
    from download_library import LibraryIndex, download_session

    if max_checks < 0:
        raise ValueError('Extended search limit cannot be negative')
    with download_session(DATA):
        settings = config_load()
        roots = [DEST, Path(settings['output_dir'])]
        if settings.get('library_root'):
            roots.append(Path(settings['library_root']))
        if playlist.get('output_dir'):
            roots.append(Path(playlist['output_dir']))
        print('Checking the music library for existing recordings…', flush=True)
        library = LibraryIndex(roots, DATA, DATABASE)
        return _extended_first_playlist(playlist, library, limit=limit, auto=auto, max_checks=max_checks,
                                        force=force, tracks=tracks, discover_extended=discover_extended,
                                        limit_from_end=limit_from_end)


def _extended_first_playlist(playlist, library, *, limit, auto, max_checks, force, tracks,
                             discover_extended, limit_from_end):
    options = {'limit_from_end': True} if limit_from_end else {}
    entries = playlist_metadata(playlist, limit=limit, **options) if tracks is None else tracks
    tracker = PlaylistTracker(entries)
    rows, failures, checks = [], 0, 0
    soundcloud_choices = None
    for number, entry in enumerate(entries, 1):
        track_started = time.monotonic()
        if playlist.get('_custom_destination'):
            folder = Path(playlist['output_dir'])
            if folder.resolve() != folder or not folder.is_dir():
                tracker.stop()
                raise ValueError(f'Custom destination folder is no longer available: {folder}')
        item, possible = None, None
        try:
            tracker.update(number - 1, 'METADATA')
            item = playlist_track(entry) if tracks is None else entry
            from_soundcloud = item.get('provider') == 'soundcloud'
            identity = ' - '.join(x for x in (item['artist'], item['title']) if x)
            tracker.update(number - 1, 'CHECKING', label=identity)
            requested = {**item, 'media_id': source_media_id(item)}
            # The existing extended-first workflow can revise a prior managed selection
            # in place. Cross-folder matches never become replacement destinations.
            existing = (existing_playlist_track(playlist, item, verified_only=not force)
                        if force or not from_soundcloud else None)
            if not existing and not force:
                path, possible = library.check(requested)
                if path:
                    reason = f'Already in library: {path}'
                    rows.append({'playlist': playlist['name'], 'type': 'selection', 'track': identity,
                                 'status': 'ALREADY_IN_LIBRARY', 'details': reason, 'local_file': str(path),
                                 'download_avoided': True})
                    tracker.update(number - 1, 'EXISTING', reason, existing_path=str(path))
                    continue
                if possible:
                    tracker.update(number - 1, 'POSSIBLE_EXISTING', str(possible), possible_existing=str(possible))
            normal = from_soundcloud or not EXTENDED_LABEL.search(item['title'])
            candidates, reason, checked = [], '', False
            extended_diagnostics, attempted = [], set()
            search_cache = {}
            cached = downloaded = False
            if existing and not force:
                if not discover_extended or from_soundcloud or existing['selection'] == 'extended':
                    cached = True
                elif normal and existing['checked_at']:
                    try:
                        age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(existing['checked_at'])
                        cached = age.days < CHECK_COOLDOWN_DAYS
                    except (ValueError, TypeError):
                        pass
            if cached:
                normal = existing['selection'] != 'extended'
                reason = ('Existing requested SoundCloud version retained' if from_soundcloud else
                          'Existing extended version retained' if not normal else
                          'Existing requested version retained' if not discover_extended else
                          'No safe extended match at last check; normal version retained (14-day recheck)')
                path, quality, png = existing['path'], existing.get('quality', 'PASS_BASIC_SCREEN'), existing.get('spectrum_png', '')
            else:
                if normal:
                    if from_soundcloud:
                        reason = 'SoundCloud requested version; extended discovery disabled'
                    elif not discover_extended:
                        reason = 'Requested single-song version'
                    elif max_checks and checks >= max_checks:
                        reason = 'Extended search limit reached; normal-version fallback'
                    elif not item['artist'] or not item['seconds']:
                        reason = 'Artist or duration unknown; extended identity cannot be verified'
                    else:
                        checks += 1
                        tracker.update(number - 1, 'SEARCHING', 'Looking for extended versions before downloading')
                        print('Searching extended versions BEFORE downloading audio...', flush=True)
                        try:
                            candidates, reason = search_extended_candidates(
                                item, diagnostics=extended_diagnostics, search_cache=search_cache)
                            checked = True
                        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                            reason = str(exc) if str(exc).startswith('Extended search') else f'Extended search failed: {exc}'
                            extended_diagnostics.append(reason)
                            if isinstance(exc, SockseekError) and exc.fatal:
                                record_soulseek_report(playlist, item, 'SOULSEEK_EXTENDED', extended_diagnostics)
                                raise
                    if candidates and not auto:
                        reason = 'Extended candidate found, but automatic selection disabled: ' + candidates[0].filename
                        checked = False
                folder = (Path(playlist['output_dir']).expanduser() if playlist.get('output_dir') else
                          Path(config_load()['output_dir']).expanduser() / slug(playlist['name']))
                title, _ = download_title(item)
                filename_identity = ' - '.join(filter(None, (item['artist'], title)))
                destination = existing['path'] if existing else new_download_path(folder, filename_identity, selection_ref(item))
                path, quality, png = None, '', ''
                if candidates and auto:
                    try:
                        result, selected, outcome = download_soulseek_candidates(
                            playlist, item, destination, candidates, extended_diagnostics, extended_candidate=True,
                            existing=existing, progress=lambda state, detail: tracker.update(number - 1, state, detail),
                            attempted=attempted)
                        if result:
                            path, quality, png = result
                            downloaded = True
                            normal = False
                            reason = 'Selected extended version: ' + selected.remote_path + '; query: ' + selected.query
                        else:
                            checked = False
                            reason = outcome
                    finally:
                        record_soulseek_report(playlist, item, 'SOULSEEK_EXTENDED', extended_diagnostics)
                elif extended_diagnostics:
                    extended_diagnostics.append(reason)
                    record_soulseek_report(playlist, item, 'SOULSEEK_EXTENDED', extended_diagnostics)
                if path is None:
                    source_detail = ''
                    if existing:
                        path, quality, png = existing['path'], existing.get('quality', 'PASS_BASIC_SCREEN'), existing.get('spectrum_png', '')
                        reason = (reason or 'No safe extended version found') + '; existing file retained'
                        if not from_soundcloud and existing['selection'] == 'extended':
                            normal = False
                    else:
                        print(('REQUESTED VERSION: ' if from_soundcloud else 'NORMAL FALLBACK: ') + reason if normal else
                              'Downloading extended version requested by playlist metadata.', flush=True)
                        match_options = {}
                        if from_soundcloud:
                            from soundcloud_matches import approved_matches, approved_target, FINDER_DIRECTORY
                            if soundcloud_choices is None:
                                soundcloud_choices = approved_matches(DATA / FINDER_DIRECTORY)
                            preferred = approved_target(item, soundcloud_choices)
                            if preferred:
                                match_options['preferred'] = preferred
                        path, quality, png, source_detail = download_with_fallback(
                            playlist, item, destination, existing=existing,
                            progress=lambda state, detail: tracker.update(number - 1, state, detail),
                            **({'search_cache': search_cache} if search_cache else {}),
                            **match_options,
                            **({'attempted': attempted} if attempted else {}))
                        downloaded = True
                    if not normal:
                        reason = 'Playlist entry already requests an extended version'
                    if source_detail:
                        reason = (reason + '; ' if reason else '') + source_detail
                selected_path = existing['path'] if existing else path
                selection = 'normal' if normal else 'extended'
                remember_selection(playlist, item, selected_path, selection, checked or not normal)
            kept = not downloaded
            if downloaded:
                library.add(path, requested, extended=not normal and not EXTENDED_LABEL.search(item['title']))
            status = (('SOURCE_EXISTING' if kept else 'SOURCE_DOWNLOADED') if from_soundcloud else
                      'NORMAL_FALLBACK' if normal else ('EXTENDED_EXISTING' if kept else 'EXTENDED_DOWNLOADED'))
            print(f'{status}: {path.name} - {reason}', flush=True)
            quality_audit = None
            if quality != 'PASS_BASIC_SCREEN':
                with db() as cx:
                    quality_audit = cx.execute("SELECT reason,cutoff_hz,audio_source FROM events WHERE output_file=? "
                                              "AND status=? ORDER BY id DESC LIMIT 1",
                                              (str(path), 'REVIEW_SPECTRUM' if quality == 'LAST_RESORT' else quality)).fetchone()
            audit_reason = quality_audit['reason'] if quality_audit else ''
            report_reason = (audit_reason + '; ' + reason if audit_reason and not audit_reason.endswith(reason)
                             else audit_reason or reason)
            if possible:
                report_reason += f' | Possible existing match: {possible}'
            if kept:
                report_reason += f' | Existing file: {path}'
            track_elapsed = time.monotonic() - track_started
            record(source_ref=item['uri'], item_name=playlist['name'], source_artist=item['artist'],
                   source_title=item['title'], output_file=str(path),
                   status=quality if quality in ('REVIEW_SPECTRUM', 'BAD_QUALITY') else status,
                   reason=report_reason,
                   cutoff_hz=quality_audit['cutoff_hz'] if quality_audit else None,
                   audio_source=quality_audit['audio_source'] if quality_audit else None,
                   credits_json=credits_payload(item),
                   media_id=source_media_id(item),
                   track_elapsed_seconds=track_elapsed,
                   source_playlist_url=playlist_reference(playlist.get('url')),
                   spectrum_png=png)
            rows.append({'playlist': playlist['name'], 'type': 'selection', 'track': identity,
                         'status': quality if quality in ('REVIEW_SPECTRUM', 'LAST_RESORT') else status,
                         'details': report_reason, 'local_file': str(path), 'spectrum_png': png,
                         'download_avoided': kept, 'track_elapsed_seconds': track_elapsed})
            replacement = None
            if EVENT_FILE is not None and quality in ('REVIEW_SPECTRUM', 'LAST_RESORT') and quality_audit and quality_audit['audio_source'] != 'youtube_opus_q0':
                replacement = {'path': str(path), 'fingerprint': fingerprint(path), 'playlist': playlist['name'],
                               'item': {key: item[key] for key in ('uri', 'id', 'artist', 'title', 'seconds',
                                        'provider', 'artists', 'featured_artists', 'media_id',
                                        'youtube_title', 'youtube_version') if key in item}}
            tracker.update(number - 1, 'LAST_RESORT' if quality == 'LAST_RESORT' else 'REVIEW' if quality in ('REVIEW_SPECTRUM', 'BAD_QUALITY') else
                           'EXISTING' if kept else 'FALLBACK' if (
                               normal and not from_soundcloud and discover_extended or ' best available audio' in reason or
                               'Approved YouTube match' in reason or 'Soulseek last resort' in reason) else 'COMPLETED',
                           report_reason if possible or kept or quality in ('REVIEW_SPECTRUM', 'LAST_RESORT') else path.name,
                           track_elapsed_seconds=track_elapsed,
                           **({'existing_path': str(path)} if kept else {}),
                           **(download_result_fields(path) if EVENT_FILE is not None else {}),
                           **({'replacement': replacement} if replacement else {}))
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
            failures += 1
            state = 'FAILED' if item else 'UNAVAILABLE'
            if state == 'UNAVAILABLE' and len(entries) > 1:
                failures -= 1
            detail = str(exc) + (f' | Possible existing match: {possible}' if possible else '')
            query = item and (' - '.join(filter(None, (item.get('artist'), item.get('title')))))
            tracker.update(number - 1, state, detail, retry_query=query or entry.get('webpage_url') or '',
                           retry_folder=str(Path(playlist.get('output_dir') or
                                                 Path(config_load()['output_dir']) / slug(playlist['name']))))
            rows.append({'playlist': playlist['name'], 'type': 'selection',
                         'track': item['title'] if item else entry.get('title') or f'Track {number}',
                         'status': state, 'details': detail})
            print('TRACK ' + state + ':', exc, file=sys.stderr)
            uri = item['uri'] if item else str(entry.get('url') or entry.get('id') or '')
            failure_event(uri, playlist['name'], item['artist'] if item else '',
                          item['title'] if item else str(entry.get('title') or ''), str(exc),
                          media_id=source_media_id(item) if item else
                          ('soundcloud:' + str(entry['id']) if soundcloud.is_soundcloud_url(playlist['url']) and entry.get('id') else None),
                          source_playlist_url=playlist_reference(playlist['url']))
            if isinstance(exc, SockseekError) and exc.fatal:
                tracker.stop()
                print('Sockseek aborted; stopping without further downloads.', file=sys.stderr)
                return exc.returncode, rows
    return (1 if failures else 0), rows


def select_download_folder(default):
    if not sys.stdin.isatty():
        raise ValueError('Single downloads require a destination: use song "Artist - Title" --output-dir FOLDER')
    try:
        import tkinter as tk
        from tkinter import filedialog
        native = True
    except ImportError:
        native = False
    print('\nSingle-song destination:')
    if native:
        print('1. Choose folder with native folder picker')
    print('2. Enter folder path')
    print('0. Cancel')
    choice = input('Folder selection [' + ('1' if native else '2') + ']: ').strip() or ('1' if native else '2')
    if choice == '0':
        return None
    if choice == '1' and native:
        start = Path(default).expanduser().resolve()
        if not start.is_dir():
            start = HOME
        root = None
        try:
            root = tk.Tk()
            root.withdraw()
            value = filedialog.askdirectory(parent=root, initialdir=str(start), title='Choose single-song download folder')
        except tk.TclError as exc:
            raise RuntimeError('Folder picker unavailable; choose manual path entry instead: ' + str(exc)) from exc
        finally:
            if root is not None:
                root.destroy()
    elif choice == '2':
        value = input('Destination folder (Enter cancels): ').strip().strip('\'"')
    else:
        raise ValueError('Choose a listed folder-selection option')
    return Path(value).expanduser().resolve() if value else None


def single_run(source, *, output_dir=None):
    if output_dir is not None and not str(output_dir).strip():
        raise ValueError('Destination folder cannot be empty')
    folder = (Path(output_dir).expanduser().resolve() if output_dir is not None else
              select_download_folder(config_load()['output_dir']))
    if folder is None:
        print('Single download cancelled; no downloads started.')
        return 0
    folder = Path(folder).expanduser().resolve()
    if folder.exists() and not folder.is_dir():
        raise ValueError('Destination is not a folder: ' + str(folder))
    job_started = time.monotonic()
    print('Single-song destination:', folder, flush=True)
    need_tools('ffmpeg', 'ffprobe', 'yt-dlp')
    ensure_tables()
    if soundcloud.is_soundcloud_url(source):
        item = soundcloud.track_metadata(source)
    elif maybe_youtube_video(source):
        item = playlist_track({'id': youtube_id(source)})
    else:
        artist, separator, title = source.partition(' - ')
        if not separator or not artist.strip() or not title.strip():
            raise ValueError('Use Artist - Title or a YouTube/SoundCloud track URL for a single download')
        ident = hashlib.sha256(source.strip().casefold().encode()).hexdigest()[:11]
        item = {'artist': artist.strip(), 'title': title.strip(), 'seconds': 0,
                'id': ident, 'uri': 'song:' + ident}
    credits = credit_info(item)
    item.update(artists=list(credits.primary), featured_artists=list(credits.featured))
    folder_key = hashlib.sha256(str(folder).encode()).hexdigest()[:12]
    playlist = {'name': folder.name or 'Single song', 'url': 'single:' + item['uri'] + ':' + folder_key,
                'output_dir': str(folder)}
    mark = snapshot_event_id()
    code, rows = extended_first_playlist(playlist, tracks=[item], discover_extended=False)
    events = [event for event in events_since(mark) if not event['output_file'] or
              not Path(event['output_file']).resolve().is_relative_to(DATA.resolve())]
    rows.extend(event_report(playlist, events))
    job_elapsed = time.monotonic() - job_started
    for row in rows:
        row['playlist_elapsed_seconds'] = job_elapsed
    export_report()
    print_summary(rows, [code], REPORT_DIR / 'latest_quality_report.csv')
    return 1 if code else 0


def snapshot_event_id():
    with sync.db() as cx:
        return cx.execute('SELECT COALESCE(MAX(id), 0) FROM events').fetchone()[0]


def events_since(mark):
    with sync.db() as cx:
        return [dict(row) for row in cx.execute('SELECT * FROM events WHERE id > ? ORDER BY id', (mark,))]


def fingerprint(path):
    st = path.stat()
    return f'{st.st_size}:{st.st_mtime_ns}'


def should_search(item, *, force=False):
    path = str(item['path'])
    with sync.db() as cx:
        row = cx.execute('SELECT fingerprint,checked_at,status FROM extended_smart_checks WHERE path=?', (path,)).fetchone()
    if force or not row or row['fingerprint'] != fingerprint(item['path']):
        return True
    # A preview or operational failure must not suppress the next real upgrade.
    if row['status'] not in ('UPGRADED', 'NO_SAFE_EXTENDED_MATCH', 'REVIEW', 'BAD_QUALITY', 'DURATION_MISMATCH'):
        return True
    try:
        age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(row['checked_at'])
        return age.days >= CHECK_COOLDOWN_DAYS
    except (ValueError, TypeError):
        return True


def update_check(item, playlist, status, notes='', candidate='', backup=''):
    path = item['path']
    # An upgrade replaces the MP3, so store its NEW signature to avoid rechecking next run.
    stamp = fingerprint(path) if path.exists() else 'missing'
    with sync.db() as cx:
        cx.execute('''INSERT INTO extended_smart_checks
          (path,fingerprint,checked_at,playlist,artist,title,status,notes,candidate,backup_path)
          VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET
          fingerprint=excluded.fingerprint, checked_at=excluded.checked_at,
          playlist=excluded.playlist, artist=excluded.artist, title=excluded.title,
          status=excluded.status, notes=excluded.notes,
          candidate=excluded.candidate, backup_path=excluded.backup_path''',
          (str(path), stamp, dt.datetime.now(dt.timezone.utc).isoformat(), playlist,
           item['artist'], item['title'], status, notes, candidate, backup))


def playlist_entries(playlist, new_events):
    """Only consider MP3s in this playlist and files verified in this run.

    Never crawl other playlists to avoid unrelated replacements. Sockseek names its
    YouTube playlist subdir from YouTube metadata, usually the saved playlist name.
    """
    out_root = Path(sync.config_load()['output_dir']).expanduser()
    folder = out_root / playlist['name']
    entries = {}
    if folder.is_dir():
        for item in extended.library_entries(folder, limit=0):
            entries[str(item['path'])] = item
    paths = []
    for event in new_events:
        if event['status'] not in ('PASS_BASIC_SCREEN', 'REVIEW_SPECTRUM', 'SKIPPED_SOCKSEEK_INDEX'):
            continue
        path_str = event['output_file'] or ''
        if path_str and path_str.lower().endswith('.mp3') and Path(path_str).is_file():
            paths.append(path_str)
    for path in paths:
        if path in entries:
            continue
        # Check the new file individually if Sockseek used a different playlist folder name.
        for item in extended.library_entries(Path(path), limit=1):
            entries[str(item['path'])] = item
    return list(entries.values())


def audit_extended(playlist, files, *, auto=True, max_checks=0, force=False):
    rows = []
    candidates = [f for f in files if should_search(f, force=force)]
    if max_checks > 0:
        candidates = candidates[:max_checks]
    print(f'\n[2/3] Extended versions: {len(candidates)} new/due checks '
          f'({len(files)} eligible library files).', flush=True)
    for i, item in enumerate(candidates, 1):
        identity = ' - '.join(x for x in (item['artist'], item['title']) if x)
        print(f'  [{i}/{len(candidates)}] {identity}', flush=True)
        status, notes, filename, backup = 'ERROR', '', '', ''
        try:
            candidate, reason = extended.search_extended(item)
            if not candidate:
                status, notes = 'NO_SAFE_EXTENDED_MATCH', reason
            elif auto:
                filename = candidate.filename
                status, notes, backup = extended.auto_upgrade(item, candidate)
            else:
                filename = candidate.filename
                status, notes = 'EXTENDED_FOR_REVIEW', 'Possible extended candidate; auto-upgrade disabled'
        except Exception as exc:
            status, notes = 'EXTENDED_CHECK_FAILED', str(exc)[:400]
        update_check(item, playlist['name'], status, notes, filename, backup)
        print(f'      {status}' + (f': {filename or notes[:100]}' if filename or notes else ''), flush=True)
        rows.append({'playlist': playlist['name'], 'type': 'extended',
                     'track': identity or item['path'].stem, 'status': status,
                     'details': (f'{filename}; ' if filename else '') + notes,
                     'local_file': str(item['path']), 'spectrum_png': ''})
    return rows


def existing_extended_issues(playlist, files):
    """Include still-unresolved extended checks from previous runs in terminal summary."""
    paths = {str(item['path']) for item in files}
    if not paths:
        return []
    with sync.db() as cx:
        rows = [dict(r) for r in cx.execute('''SELECT * FROM extended_smart_checks
                                      WHERE playlist=? ORDER BY checked_at DESC''', (playlist['name'],))]
    issues = []
    for row in rows:
        if row['path'] not in paths:
            continue
        if row['status'] in {'UPGRADED'}:
            continue
        issues.append({'playlist': playlist['name'], 'type': 'extended-previous',
                       'track': ' - '.join(x for x in (row['artist'], row['title']) if x),
                       'status': row['status'], 'details': row['notes'] or '',
                       'local_file': row['path'], 'spectrum_png': ''})
    return issues


def report_coverage(playlist, limit=None, *, limit_from_end=False):
    """Cross-check playlist IDs with the app's conservative coverage report.
    These are UNCONFIRMED entries, not definite missing files.
    """
    options = {'limit_from_end': True} if limit_from_end else {}
    if playlist.get('output_dir'):
        options['output_dir'] = playlist['output_dir']
    csv_path = sync.coverage_report(playlist['url'], limit=limit, **options)
    rows = []
    if csv_path:
        with csv_path.open(encoding='utf-8-sig', newline='') as f:
            for row in csv.DictReader(f):
                if row['status'] not in PASS:
                    rows.append({'playlist': playlist['name'], 'type': 'playlist',
                                 'track': row.get('source_title') or row.get('youtube_title', ''), 'status': row['status'],
                                 'details': row['notes'], 'local_file': row['local_file'],
                                 'spectrum_png': ''})
    return rows


def event_report(playlist, events):
    events = list({(e['output_file'] or e['source_file'] or e['source_ref'], e['status']): e
                   for e in events}.values())
    return [{'playlist': playlist['name'], 'type': 'audio',
             'track': ' - '.join(x for x in (e['source_artist'], e['source_title']) if x)
                      or e['item_name'] or Path(e['output_file'] or e['source_file'] or '').stem,
             'status': e['status'], 'details': e['reason'],
             'local_file': e['output_file'] or '', 'spectrum_png': e['spectrum_png'] or '',
             **{key: e[key] for key in ('audio_source', *DOWNLOAD_TIMING) if key in e.keys()}}
            for e in events if e['status'] not in ('EXTENDED_UPGRADED', 'EXTENDED_DOWNLOADED',
                                                  'EXTENDED_EXISTING', 'NORMAL_FALLBACK', 'SOURCE_DOWNLOADED', 'SOURCE_EXISTING')]


def write_csv(rows):
    sync.REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    versioned = sync.REPORT_DIR / f'smart_sync_{stamp}.csv'
    latest = sync.REPORT_DIR / 'smart_sync_latest.csv'
    for p in (versioned, latest):
        with p.open('w', encoding='utf-8-sig', newline='') as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS)
            w.writeheader()
            w.writerows(rows)
    return versioned, latest


def _dedupe_issues(rows):
    """Avoid showing the same extended issue twice for current and previous check."""
    current = {(r['playlist'], r['local_file']) for r in rows if r['type'] == 'extended'}
    return [r for r in rows if not (r['type'] == 'extended-previous' and
                (r['playlist'], r['local_file']) in current)]


def print_summary(rows, exit_codes, report_path):
    failures = [r for r in rows if r['type'] == 'audio' and r['status'] in FAILURE]
    flagged_audio = [r for r in rows if r['status'] == 'QUALITY_REVIEW_PENDING' or
                     (r['type'] == 'audio' and r['status'] == 'REVIEW_SPECTRUM')]
    upgrades = [r for r in rows if (r['type'] == 'extended' and r['status'] == 'UPGRADED')
                or r['status'] == 'EXTENDED_DOWNLOADED']
    fallbacks = [r for r in rows if r['status'] == 'NORMAL_FALLBACK']
    other_extended = [r for r in rows if r['type'].startswith('extended')
                      and r['status'] != 'UPGRADED']
    unconfirmed = [r for r in rows if r['type'] == 'playlist']
    successes = [r for r in rows if r['type'] == 'audio' and r['status'] == 'PASS_BASIC_SCREEN']
    states = EVENT_TRACKER.states if EVENT_TRACKER is not None else []
    avoided = (sum(row['status'] == 'ALREADY_IN_LIBRARY' or bool(row.get('download_avoided')) for row in rows)
               if rows else states.count('EXISTING'))
    emit_event('summary', downloads_avoided=avoided, accepted=sum(s in ('COMPLETED', 'EXISTING', 'FALLBACK') for s in states) if states else len(successes),
               review=(states.count('REVIEW') + states.count('LAST_RESORT')) if states else len(flagged_audio),
               failed=states.count('FAILED') if states else len(failures),
               stopped=states.count('STOPPED'), report_path=str(report_path),
               playlist_elapsed_seconds=max((r.get('playlist_elapsed_seconds') or 0 for r in rows), default=0)
               or (time.monotonic() - EVENT_TRACKER.started if EVENT_TRACKER is not None else None))
    print('\n' + '=' * 72)
    print('SMART SYNC COMPLETE — WHAT NEEDS YOUR ATTENTION')
    print('=' * 72)
    print(f'  Downloads avoided (already in library): {avoided}')
    print(f'  Accepted MP3s this run:    {len(successes)}')
    print(f'  Extended versions downloaded/upgraded: {len(upgrades)}')
    print(f'  Normal-version fallbacks:  {len(fallbacks)}')
    print(f'  Quality flags and holds:    {len(flagged_audio)}')
    print(f'  Download/quality failures:  {len(failures)}')
    print(f'  Extended review/no match:   {len(other_extended)}')
    print(f'  Playlist entries unconfirmed: {len(unconfirmed)}')
    print(f'  Unresponsive peers excluded this session: {len(UNRESPONSIVE_USERS)}')
    if any(exit_codes):
        print('  WARNING: Sockseek exited unsuccessfully for at least one playlist.')

    def section(header, items, limit=500):
        if not items:
            return
        print('\n' + header)
        for r in items[:limit]:
            print(f"  - [{r['playlist']}] {r['track']} — {r['status']}")
            if r['details']:
                print('      ' + r['details'].replace('\n', ' ')[:200])
        if len(items) > limit:
            print(f'  ... {len(items) - limit} more in CSV')

    section('FAILED DOWNLOADS / REJECTED QUALITY', failures)
    section('NORMAL VERSIONS USED AS FALLBACKS', fallbacks)
    section('AUDIO QUALITY REVIEW', flagged_audio)
    section('EXTENDED MIXES TO CHECK OR FIND MANUALLY', other_extended)
    section('PLAYLIST ENTRIES NOT CONFIRMED BY YOUTUBE ID', unconfirmed)
    if upgrades:
        section('EXTENDED VERSIONS SELECTED AND DOWNLOADED', upgrades)
    print('\nFull CSV:', report_path)
    print('Spectrograms: open Audio Quality to render one on demand.')
    print('NOTE: Spectrum analysis can flag cuts; it cannot prove a source is authentic.')
    print('NOTE: Reanalyze BPM/beatgrid/cues in DJ software after extended upgrades.')
    return len(failures) + len(flagged_audio) + len(other_extended) + len(unconfirmed)


def smart_run(*, playlists=None, limit=None, auto_upgrade=True, max_extended=0,
        force_extended=False, include_coverage=True, limit_from_end=False):
    options = {'limit_from_end': True} if limit_from_end else {}
    saved = sync.config_load()['playlists']
    if playlists is None:
        selected = select_playlist(saved)
        playlists = [selected] if selected else []
    if not playlists:
        print('No saved playlists. Add one using the main menu first.')
        return 1
    if len(playlists) != 1:
        raise ValueError('Sync one playlist at a time; sync-all is currently disabled.')
    sync.need_tools('ffmpeg', 'ffprobe', 'yt-dlp')
    sync.find_sockseek()
    ensure_tables()
    issues = []
    exit_codes = []
    from_soundcloud = soundcloud.is_soundcloud_url(playlists[0]['url'])
    from_spotify = bool(spotify_source.playlist_id(playlists[0]['url']))
    print('\nSINGLE-PLAYLIST SYNC - ' + ('REQUESTED SOUNDCLOUD VERSIONS' if from_soundcloud else 'EXTENDED FIRST'))
    print('Music:', sync.config_load()['output_dir'])
    print('Playlist:', playlists[0]['name'])
    print('Each track: SoundCloud metadata -> normal Soulseek search -> best SoundCloud fallback' if from_soundcloud else
          ('Each track: Spotify metadata' if from_spotify else 'Each track: YouTube metadata') +
          ' -> extended search -> verified download (normal only as fallback)')
    if playlists[0].get('output_dir'):
        print('Destination:', playlists[0]['output_dir'])
    for n, playlist in enumerate(playlists, 1):
        playlist_started = time.monotonic()
        first_row = len(issues)
        print(f'\n[{n}/{len(playlists)}] {playlist["name"]}', flush=True)
        mark = snapshot_event_id()
        print('[1/2] Resolving songs and ' + ('searching requested versions...' if from_soundcloud else
                                            'selecting extended versions BEFORE downloading...'), flush=True)
        try:
            rc, selections = extended_first_playlist(playlist, limit=limit, auto=auto_upgrade,
                                                     max_checks=max_extended, force=force_extended, **options)
            issues.extend(selections)
        except Exception as e:
            print(f'Playlist sync failed: {e}')
            rc = 1
            issues.append({'playlist': playlist['name'], 'type': 'audio',
                           'track': 'Entire playlist', 'status': 'DOWNLOAD_FAILED',
                           'details': str(e), 'local_file': '', 'spectrum_png': ''})
        exit_codes.append(rc)
        new_events = [e for e in events_since(mark) if not e['output_file'] or
                      not Path(e['output_file']).resolve().is_relative_to(DATA.resolve())]
        issues.extend(event_report(playlist, new_events))
        fatal = rc < 0 or rc in (134, 137)
        if rc:
            issues.append({'playlist': playlist['name'], 'type': 'audio',
                           'track': 'Playlist sync', 'status': 'DOWNLOAD_FAILED',
                           'details': f'Playlist sync returned code {rc}; completed files are preserved.',
                           'local_file': '', 'spectrum_png': ''})
        if include_coverage and not from_spotify and not fatal:
            print('[2/2] Checking playlist coverage...', flush=True)
            try:
                issues.extend(report_coverage(playlist, limit=limit, **options))
            except Exception as e:
                issues.append({'playlist': playlist['name'], 'type': 'playlist',
                               'track': 'Playlist coverage', 'status': 'COVERAGE_UNAVAILABLE',
                               'details': str(e), 'local_file': '', 'spectrum_png': ''})
        playlist_elapsed = time.monotonic() - playlist_started
        for row in issues[first_row:]:
            row['source_playlist_url'] = playlist_reference(playlist['url'])
            row['playlist_elapsed_seconds'] = playlist_elapsed
        if fatal:
            print('Sockseek aborted or was killed. Stopping sync to avoid repeated crashes.')
            break
    issues = _dedupe_issues(issues)
    report, _ = write_csv(issues)
    print_summary(issues, exit_codes, report)
    sync.export_report()
    return 1 if any(exit_codes) else 0

if __name__ == "__main__":
    main()
