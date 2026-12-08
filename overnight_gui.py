"""Tk dashboard for the background overnight controller."""
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from textwrap import shorten
from queue import Empty, Queue
import threading
import time
from tkinter import filedialog

import overnight_audio as audio
from overnight_backend import DEFAULT_ENDPOINT
from overnight_selection import MANUAL_REQUEST, ManualLibrary
from overnight_quality import automatic_target
from overnight_upgrade import (QUEUE_AUTO, QUEUE_MANUAL, QUEUE_MANUAL_FIRST, QUEUE_ORDERS, SETTINGS_KEY, Scheduler, Settings, Store,
                               create_session, merge_requests, order_requests)
import soulseek_dj_sync as sync
from quality_display import bitrate_label, duration_label


FIELDS = (
    ('candidate_wait', 'Maximum candidate wait (minutes)', float, 60),
    ('concurrent_songs', 'Concurrent songs', int, 1),
    ('hours', 'Session duration (hours)', float, 1),
    ('inactivity', 'Transfer inactivity timeout (minutes)', float, 60),
    ('effective_quality_kbps', 'Effective quality target (kbps)', int, 1),
)
STATUS = {
    'pending': 'Needs upgrade', 'searching': 'Searching', 'waiting': 'Queued',
    'downloading': 'Downloading', 'verifying': 'Verifying', 'review': 'Upgrade ready',
    'upgraded': 'Applied', 'deferred': 'No better source found', 'failed': 'Failed', 'paused': 'Paused',
    'canceled': 'Canceled', 'rolled back': 'Rolled back',
}
MODE = {'running': 'Running', 'paused': 'Paused · monitoring existing jobs',
        'draining': 'Finishing active downloads', 'stopping': 'Stopping', 'ended': 'Session finished'}
CHECKED = '☑'
UNCHECKED = '☐'
MIXED = '▣'
TRACK_COLUMNS = ('Artist', 'Title', 'Request type', 'Filename', 'Format', 'Original quality', 'Bitrate',
                 'Details', 'Peer', 'Wait elapsed', 'Wait left', 'Attempt', 'Speed', 'Progress', 'Location')
SUMMARY_COLUMNS = ('Song', 'Current format / kbps', 'Estimated source quality',
                   'Replacement', 'Length', 'Priority')
DRAFT_COLUMNS = ('Include', *SUMMARY_COLUMNS, 'Status')
SESSION_COLUMNS = (*SUMMARY_COLUMNS, 'Status')


def duration(seconds):
    seconds = max(0, round(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f'{hours}h {minutes:02d}m {seconds:02d}s' if hours else f'{minutes}m {seconds:02d}s'


def quality(meta):
    if not meta:
        return 'Unknown'
    cutoff = meta.get('cutoff_hz')
    codec = (meta.get('codec') or 'Unknown').upper()
    bitrate = f'{bitrate_label(meta)} kbps' if meta.get('kbps') else 'Unknown bitrate'
    return f'{codec} {bitrate}' + (f' / {cutoff / 1000:.1f} kHz' if cutoff else '')


def quality_columns(track):
    original = track.get('original') or (track.get('verified') or {}).get('original') or {}
    verified = track.get('verified') or track.get('compared') or {}
    candidate = verified.get('candidate') or verified.get('replacement') or {}
    current = {'kbps': track.get('current_kbps') or original.get('kbps')}
    quality_meta = {'estimated_source_kbps': track.get('estimated_source_kbps')}
    codec = track.get('current_format') or Path(track['path']).suffix[1:].upper()
    before = track.get('current_duration') or original.get('duration') or track['item'].get('seconds')
    next_duration = duration_label(candidate.get('duration'))
    length = duration_label(before)
    if next_duration != '—':
        length += f' → {next_duration}'
    item = track['item']
    replacement = quality(candidate) if candidate else '—'
    source = verified.get('quality_comparison', {}).get('source', {}).get('source_quality')
    if source and candidate:
        if sync.is_lossless_codec(candidate.get('codec') or '') and source == 'Broad high-frequency support':
            replacement = f"{candidate['codec'].upper()} · credible lossless"
        else:
            replacement += f' · {source}'
    return (' – '.join(filter(None, (item['artist'], item['title']))), f'{codec} {bitrate_label(current, quality_meta)}',
            track.get('current_quality') or 'Unknown', replacement, length,
            track.get('priority_name') or ('Manual' if track.get('manual_request') else '—'))


def file_values(track):
    path = Path(track['path'])
    kbps = track.get('current_kbps') or (track.get('original') or {}).get('kbps') or (track.get('verified') or {}).get('original', {}).get('kbps')
    verified = track.get('verified') or track.get('compared') or {}
    measured = verified.get('quality_comparison', {}).get('original', {})
    status = measured.get('status') or track.get('current_quality')
    if status in (None, 'Not analyzed') and verified.get('original'):
        status = 'Analysis unavailable'
    return (path.name, track.get('current_format') or path.suffix[1:].upper(),
            f'{kbps:.0f} kbps' if kbps else 'Unknown', status or 'Unknown')


def review_details(track):
    verified = track['verified']
    comparison = verified.get('quality_comparison', {})
    timing = verified.get('timing_alignment', {})
    initial = verified.get('initial_timing', {})
    original = verified.get('original', {})
    source = verified.get('candidate', {})
    replacement = verified.get('replacement', {})

    def describe(label, meta, verdict):
        codec = str(meta.get('codec') or 'Unknown').upper()
        container = str(meta.get('container') or 'Unknown').upper()
        bitrate = f'{meta["kbps"]:.1f} kbps' if meta.get('kbps') is not None else 'Unknown'
        sample_rate = f'{meta["sample_rate"]:,} Hz' if meta.get('sample_rate') else 'Unknown'
        channels = meta.get('channels')
        channel_text = f'{channels} (stereo)' if channels == 2 else f'{channels} (mono)' if channels == 1 else str(channels or 'Unknown')
        duration = verdict.get('decoded_duration', meta.get('duration'))
        duration_text = f'{duration:.3f} s' if duration is not None else 'Unknown'
        lines = [f'[{label.upper()}]',
                 f'Codec / container · {codec} / {container}',
                 f'Bitrate · {bitrate}',
                 f'Sample rate · {sample_rate}',
                 f'Channels · {channel_text}',
                 f'Decoded duration · {duration_text}',
                 f'Quality analysis · {verdict.get("status") or "Analysis unavailable"}']
        if verdict:
            tier = verdict.get('source_quality') or sync.audio_quality.source_quality(verdict)
            lines.append(f'Suspected quality · {tier}')
        if ceiling := verdict.get('spectral_ceiling'):
            lines.append(f"Spectral ceiling · ~{ceiling['edge_hz']/1000:.2f} kHz across "
                         f"{ceiling['matching']} of {ceiling['sampled']} excerpts")
        if verdict.get('high_band_db') is not None:
            lines.append(f"High-band energy · {verdict['high_band_db']:.1f} dB relative to 11–15.5 kHz")
        return '\n'.join(lines)

    lines = [value for value in (comparison.get('assessment'), comparison.get('reason'),
                                 verified.get('version_issue')) if value]
    lines.extend((describe('Existing library file', original, comparison.get('original', {})),
                  describe('Downloaded source', source, comparison.get('source', {})),
                  describe('Staged MP3 for replacement', replacement, comparison.get('replacement', {}))))
    lines.append('TIMING / CUE REVIEW')
    timing_ok = timing.get('status') in ('Verified compatible', 'Compatible after verified timing correction')
    lines.append('Timing alignment was verified.' if timing_ok else
                 'Timing differs or could not be verified. Apply uses the candidate exactly as staged; cue and beatgrid positions may no longer match.')
    if 'duration_delta' in initial:
        delta = initial['duration_delta']
        lines.append(f'Duration difference · {delta*1000:+.1f} ms')
    offset = initial.get('offset')
    if offset is not None:
        lines.append(f'Audio offset before correction · {offset*1000:+.1f} ms')
    if timing.get('status') == 'Compatible after verified timing correction':
        lines.append(f"Verified residual duration difference · {timing['duration_delta']*1000:+.1f} ms")
    lines.extend(filter(None, (timing.get('status'), timing.get('reason'), verified.get('share'))))
    return '\n'.join(lines)


def request_type(track):
    if track.get('manual_request'):
        return MANUAL_REQUEST + (' / Automatic' if track.get('automatic_request') else '')
    return 'Automatic'


def track_values(track, now, settings):
    item = track['item']
    op = track.get('transfer', {})
    waiting = track['status'] == 'waiting'
    downloading = track['status'] == 'downloading'
    elapsed = now - op['submitted'] if waiting else 0
    size, received = op.get('size'), op.get('bytes', 0)
    if size:
        progress = f'{100 * min(received, size) / size:.0f}%'
    else:
        progress = f'{received / 1048576:.2f} MiB' if received else ''
    speed = op.get('speed', 0) if downloading and now - op['last_progress'] <= 5 else 0
    attempt = track['attempt_count'] or ''
    return (item['artist'], item['title'], STATUS[track['status']], op.get('peer', ''),
            duration(elapsed) if waiting else '',
            duration(op.get('wait_limit', settings['candidate_wait']) - elapsed) if waiting else '',
            attempt, f'{speed / 1024:.1f} KiB/s' if downloading else '', progress, track['reason'],
            request_type(track), *file_values(track), track['path'])


def saved_settings(cfg):
    try:
        return Settings(**cfg.get(SETTINGS_KEY, {}))
    except (ValueError, TypeError):
        return Settings()


def staged_upgrades(state):
    for track in state['tracks']:
        verified = track.get('verified') or {}
        ready = (track['status'] == 'review' and verified.get('applicable')
                 and verified.get('staged') and Path(verified['staged']).is_file())
        applied = track['status'] == 'upgraded' and (track.get('action') or {}).get('after_hash')
        if ready or applied:
            yield track['path'], track['fingerprint']


def queue_catalog(inventory, manual, staged=(), exclusions=()):
    """Only current, eligible files and explicit requests enter the draft queue."""
    measured = {t['path']: t for t in inventory if 'item' in t}
    requests = []
    for request in manual:
        try:
            sync.check_review_destination(Path(request['path']), request['fingerprint'])
        except (OSError, RuntimeError, ValueError):
            continue
        track = measured.get(request['path'])
        if track and (not track.get('automatic_eligible') or track.get('excluded')):
            request = {**request, **track, 'item': request['item'], 'manual_request': True}
        requests.append(request)
    automatic = [t for t in measured.values() if t.get('automatic_eligible', t.get('priority', 0) >= 2)
                 and not t.get('excluded') and (t['path'], t['fingerprint']) not in staged]
    return [({**t, 'user_excluded': True} if t['path'] in exclusions else t)
            for t in merge_requests(requests + automatic)]


def draft_selected(tracks, exclusions):
    return [t for t in tracks if t['path'] not in exclusions]


def draft_status(track, excluded):
    if track.get('manual_request'):
        status = 'Manual + automatic' if track.get('automatic_request') else 'Manual'
    else:
        status = 'Automatic'
    return f'{status} · excluded' if excluded else status


class Controller:
    def __init__(self, cfg, *, store=None, discover=audio.scan_library, scheduler=Scheduler):
        self.commands, self.events = Queue(), Queue()
        self.catalog_cancel = threading.Event()
        self.thread = threading.Thread(target=self.run, args=(cfg, store, discover, scheduler),
                                       name='overnight-controller', daemon=True)
        self.thread.start()

    def send(self, name, *args):
        if name == 'shutdown':
            self.catalog_cancel.set()
        self.commands.put((name, args))

    def run(self, cfg, store, discover, scheduler_type):
        scheduler = None
        shutdown = None
        next_tick = 0
        manual_library = None
        library_cfg = cfg
        try:
            store = store or Store()
            with store.exclusive():
                tracks = []

                def catalog(event='catalog', *, remeasure=True):
                    nonlocal tracks
                    manual = store.manual_requests()
                    if remeasure:
                        if discover is audio.scan_library:
                            measured = discover(cfg, progress=lambda i, n: self.events.put(('catalog_progress', (i, n))),
                                               cancel=self.catalog_cancel.is_set,
                                               reference_paths=[t['path'] for t in manual])
                            if not self.catalog_cancel.is_set():
                                tracks = measured
                        else:
                            tracks = discover(cfg)
                    sessions = list(store.list_sessions())
                    staged = set()
                    for session_id, _, _ in sessions:
                        try:
                            saved = store.latest(session_id)
                        except ValueError:
                            continue
                        if saved:
                            staged.update(staged_upgrades(saved))
                    queue = queue_catalog(tracks, manual, staged, store.draft_exclusions())
                    self.events.put((event, (queue, sessions)))

                try:
                    latest = store.latest()
                except ValueError as exc:
                    self.events.put(('error', str(exc)))
                    latest = None
                if latest and latest['mode'] != 'ended':
                    scheduler = scheduler_type(store, latest, cfg)
                    scheduler.restore()
                    catalog(remeasure=False)
                    self.events.put(('snapshot', scheduler.snapshot()))
                else:
                    catalog()

                while True:
                    try:
                        name, args = self.commands.get(timeout=.5)
                    except Empty:
                        name, args = '', ()
                    try:
                        if name == 'catalog':
                            if args:
                                cfg = {**cfg, 'output_dir': args[0]}
                                library_cfg = cfg
                                manual_library = None
                                self.catalog_cancel.clear()
                            catalog('folder_catalog' if args else 'catalog')
                        elif name == 'set_target':
                            cfg = {**cfg, SETTINGS_KEY: asdict(args[0])}
                            catalog('target_catalog')
                        elif name == 'exclude':
                            store.set_draft_exclusions(*args)
                        elif name in ('start', 'load', 'new'):
                            if scheduler and scheduler.state['mode'] != 'ended':
                                raise ValueError('Stop or finish the loaded session before opening another')
                            cfg = {**cfg, **sync.config_load(), 'output_dir': cfg['output_dir']}
                            if name == 'start':
                                tracks, scope, settings, eligible_count, automatic, *order = args
                                changed = []
                                for track in tracks:
                                    path = Path(track['path'])
                                    try:
                                        sync.check_review_destination(path, track['fingerprint'])
                                        if track.get('file_identity') and track['file_identity'] != sync.quality_identity(path):
                                            changed.append(path.name)
                                    except (OSError, RuntimeError, ValueError):
                                        changed.append(path.name)
                                if changed:
                                    catalog()
                                    raise ValueError(f'{len(changed)} selected file(s) moved or changed. Review the refreshed list.')
                                with sync.runtime.use_tools(cfg.get('tools', {})):
                                    sync.need_tools('ffmpeg', 'ffprobe')
                                tolerance = sync.soulseek_setting(cfg, 'soulseek_shorter_tolerance', allow_zero=True)
                                state = create_session(tracks, scope, settings, DEFAULT_ENDPOINT, time.time(),
                                                       eligible_count=eligible_count, automatic=automatic,
                                                       tolerance=tolerance, order=order[0] if order else QUEUE_AUTO)
                                state['library_root'] = cfg['output_dir']
                            elif name == 'load':
                                state = store.latest(args[0])
                                if state is None:
                                    raise ValueError('The saved session is unavailable')
                            else:
                                state = None
                            if scheduler:
                                scheduler.close()
                            if name == 'start':
                                store.save(state, consume_requests=True)
                            scheduler = scheduler_type(store, state, cfg) if state else None
                            if name == 'load':
                                scheduler.restore()
                            if name == 'new':
                                catalog()
                                self.events.put(('snapshot', None))
                        elif name == 'mark_replaced' and shutdown is None:
                            if scheduler:
                                raise ValueError('Open a new session before marking files as already replaced')
                            audio.mark_manually_replaced(args[0])
                            catalog('marked_replaced')
                        elif name in ('lookup', 'quality_review', 'add_manual', 'remove_manual') and shutdown is None:
                            if scheduler:
                                raise ValueError('Open a new session to change the overnight queue')
                            if name == 'lookup':
                                query, paths, playlist = args
                                sync.ensure_tables()
                                if manual_library is None:
                                    manual_library = ManualLibrary(library_cfg, store.root, self.catalog_cancel)
                                with sync.runtime.use_tools(cfg.get('tools', {})):
                                    results, errors = manual_library.files(
                                        query, paths, playlist, progress=lambda current, total:
                                        self.events.put(('lookup_progress', (current, total))))
                                self.events.put(('lookup', (results, errors, bool(paths or playlist is not None))))
                            elif name == 'quality_review':
                                review = [t for t in tracks if t.get('priority') == 1 and 'item' in t]
                                stale = sum(t['analysis']['status'] in ('Stale library path', 'Missing file')
                                            for t in tracks if 'item' not in t and t.get('analysis'))
                                errors = [f'{stale} stale or missing paths excluded from the queue'] if stale else []
                                self.events.put(('lookup', (review, errors, False)))
                            elif name == 'add_manual':
                                store.add_manual_requests(args[0])
                                store.set_draft_exclusions([t['path'] for t in args[0]], False)
                                catalog('manual_queue', remeasure=False)
                            else:
                                store.remove_manual_requests(args[0])
                                catalog('manual_queue', remeasure=False)
                        elif name == 'shutdown' and shutdown is None:
                            shutdown = time.monotonic() + 10
                            if scheduler:
                                scheduler.stop()
                        elif name == 'open':
                            sync.runtime.open_folder(args[0])
                        elif name and scheduler and shutdown is None:
                            if name == 'resume':
                                sync.need_tools('ffmpeg', 'ffprobe')
                                scheduler.configure(args[0])
                                scheduler.resume()
                            elif name == 'configure':
                                scheduler.configure(args[0])
                            elif name in ('pause', 'stop'):
                                getattr(scheduler, name)()
                            else:
                                scheduler.command(name, *args)
                        if scheduler and (name or (scheduler.state['mode'] != 'ended' and time.monotonic() >= next_tick)):
                            scheduler.tick()
                            self.events.put(('snapshot', scheduler.snapshot()))
                            next_tick = time.monotonic() + 1
                    except Exception as exc:
                        self.events.put(('lookup_error' if name in ('lookup', 'quality_review') else 'error', str(exc)))
                        next_tick = time.monotonic() + 2
                    if shutdown is not None and (not scheduler or scheduler.state['mode'] == 'ended'
                                                 or time.monotonic() >= shutdown):
                        if scheduler:
                            scheduler.close(finalize=True)
                            scheduler = None
                        return
        except Exception as exc:
            self.events.put(('error', str(exc)))
        finally:
            try:
                if scheduler:
                    scheduler.close()
            finally:
                self.events.put(('closed', None))


class OvernightWindow:
    def __init__(self, root, tk, ttk, messagebox, cfg, *, can_run=lambda: True):
        self.tk, self.ttk, self.messagebox = tk, ttk, messagebox
        self.window = tk.Toplevel(root)
        self.window.title('Overnight Quality Upgrade')
        self.window.geometry('1240x790')
        self.window.minsize(760, 450)
        self.window.protocol('WM_DELETE_WINDOW', self.window.withdraw)
        self.closing = False
        self.can_run = can_run
        self.starting = False
        self.choosing_folder = False
        self.closed = False
        self.input_error = ''
        self.state = None
        self.catalog = []
        self.sessions = []
        self.hidden_tracks = set()
        self.catalog_target = automatic_target(cfg)
        self.pending_target = None
        self.rows = {}
        self.lookup_rows = {}
        self.looking_up = False
        self.browser_dir = sync.DEST
        body = ttk.Frame(self.window, padding=12)
        body.pack(fill='both', expand=True)
        heading = ttk.Frame(body)
        heading.pack(fill='x')
        self.library_path = tk.StringVar(value=cfg['output_dir'])
        self.choose = ttk.Button(heading, text='Choose folder', command=self.choose_library)
        self.choose.pack(side='right')
        ttk.Label(heading, textvariable=self.library_path, font=('TkDefaultFont', 13, 'bold')).pack(side='left')
        self.metric_labels = [tk.StringVar(value='0') for _ in range(3)]
        metrics = ttk.Frame(body)
        metrics.pack(fill='x', pady=(5, 2))
        for column, (label, value) in enumerate(zip(('Needs upgrade', 'Upgrades ready', 'Deferred queues'),
                                                   self.metric_labels)):
            metrics.columnconfigure(column, weight=1, uniform='overnight-summary')
            ttk.Label(metrics, text=label).grid(row=0, column=column, sticky='w')
            ttk.Label(metrics, textvariable=value, font=('TkDefaultFont', 19, 'bold'),
                      **({'foreground': '#16834e'} if column == 1 else {})).grid(row=1, column=column, sticky='w')
        ttk.Separator(body).pack(fill='x', pady=3)
        self.setup = ttk.Frame(body)
        self.setup_visible = False
        self.setup.columnconfigure(1, weight=1)
        top = ttk.Frame(self.setup)
        top.grid(row=2, column=0, columnspan=2, sticky='w', pady=(4, 0))
        ttk.Label(top, text='Saved session').pack(side='left')
        self.history = ttk.Combobox(top, width=24, state='readonly')
        self.history.pack(side='left', padx=6)
        self.load = ttk.Button(top, text='Load Session', command=self.load_session)
        self.load.pack(side='left')
        self.new = ttk.Button(top, text='New Session', command=self.new_session)
        self.new.pack(side='left', padx=6)

        self.selection = ttk.LabelFrame(self.setup, text='Playlist or library', padding=6)
        self.selection.grid(row=0, column=0, rowspan=2, sticky='nsw', padx=(0, 8))
        self.all_tracks = tk.BooleanVar(value=True)
        ttk.Checkbutton(self.selection, text='All eligible tracks', variable=self.all_tracks,
                        command=self.refresh_eligible).pack(anchor='w')
        self.scope = tk.Listbox(self.selection, height=4, width=24, selectmode='extended', exportselection=False)
        self.scope.pack(fill='both', expand=True)
        self.scope.bind('<<ListboxSelect>>', self.refresh_eligible)
        options = ttk.LabelFrame(self.setup, text='Session settings', padding=6)
        options.grid(row=0, column=1, sticky='ew')
        self.fields = {}
        for row, (key, label, _, _) in enumerate(FIELDS):
            self.fields[key] = tk.StringVar()
            ttk.Label(options, text=label).grid(row=row, column=0, sticky='w')
            ttk.Entry(options, width=9, textvariable=self.fields[key]).grid(row=row, column=1, padx=8)
        self.set_fields(asdict(saved_settings(cfg)))
        self.apply_settings = ttk.Button(options, text='Apply Settings', command=self.configure)
        self.apply_settings.grid(row=0, column=2, sticky='w')
        safety = ttk.Frame(self.setup)
        safety.grid(row=1, column=1, sticky='w', pady=(6, 0))
        ttk.Label(safety, text='Library safety').pack(side='left', padx=(0, 6))
        ttk.Label(safety, text='Every replacement requires approval').pack(side='left')
        order_row = ttk.Frame(body)
        order_row.pack(fill='x', pady=(4, 2))
        ttk.Label(order_row, text='Priority order').pack(side='left', padx=(0, 8))
        self.order = tk.StringVar(value=QUEUE_AUTO)
        self.order_box = ttk.Combobox(order_row, state='readonly', textvariable=self.order,
                                      values=QUEUE_ORDERS)
        self.order_box.pack(side='left', fill='x', expand=True)
        self.order_box.bind('<<ComboboxSelected>>', self.refresh_eligible)

        self.manual = ttk.LabelFrame(body, text='Manually Add Songs', padding=6)
        self.manual_visible = False
        sources = ttk.Frame(self.manual)
        sources.pack(fill='x')
        self.query = tk.StringVar()
        ttk.Label(sources, text='Artist or song title').pack(side='left')
        self.query_input = ttk.Entry(sources, textvariable=self.query, width=24)
        self.query_input.pack(side='left', padx=5)
        self.query_input.bind('<Return>', self.search_library)
        self.lookup_buttons = []
        for label, command in (('Search Library', self.search_library), ('Browse Files', self.browse_files),
                               ('Add Folder', self.browse_folder), ('Quality Review', self.quality_review)):
            button = ttk.Button(sources, text=label, command=command)
            button.pack(side='left', padx=(0, 5))
            self.lookup_buttons.append(button)
        actions = ttk.Frame(self.manual)
        actions.pack(fill='x', pady=(4, 2))
        self.playlist = ttk.Combobox(actions, width=19, state='readonly',
                                     values=[p['name'] for p in cfg['playlists']])
        self.playlist.pack(side='left', padx=(0, 5))
        if cfg['playlists']:
            self.playlist.current(0)
        self.playlist_button = ttk.Button(actions, text='Select Playlist Folder', command=self.browse_playlist)
        self.playlist_button.pack(side='left', padx=(0, 5))
        self.add_manual = ttk.Button(actions, text='Add Selected to Queue', command=self.enqueue_selected)
        self.add_manual.pack(side='left', padx=(0, 5))
        self.remove_manual = ttk.Button(actions, text='Remove Selected from Queue', command=self.remove_selected)
        self.remove_manual.pack(side='left')
        self.lookup_message = tk.StringVar(value='Search, or choose files or a folder to select songs.')
        ttk.Label(self.manual, textvariable=self.lookup_message).pack(anchor='w', pady=(2, 0))
        results = ttk.Frame(self.manual)
        results.pack(fill='x')
        self.lookup_tree = self.make_table(
            results, ('Artist', 'Title', 'Filename', 'Format', 'Bitrate', 'Quality', 'Location'),
            (135, 165, 210, 62, 82, 95, 420), height=4)
        self.lookup_tree.bind('<<TreeviewSelect>>', self.update_buttons)

        navigation = ttk.Frame(body)
        navigation.pack(fill='x', pady=4)
        for label, action in (('Session settings', self.toggle_setup), ('Add songs', self.toggle_manual),
                              ('Move up', lambda: self.move_priority(-1)),
                              ('Move down', lambda: self.move_priority(1)),
                              ('Remove', self.exclude_selected), ('Scan library', self.rescan_quality),
                              ('Cancel library scan', lambda: self.controller.catalog_cancel.set())):
            ttk.Button(navigation, text=label, command=action).pack(side='left', padx=(0, 4))

        buttons = self.session_buttons = ttk.Frame(body)
        buttons.pack(fill='x', pady=6)
        self.buttons = {}
        advanced_actions = ttk.Frame(self.setup)
        advanced_actions.grid(row=3, column=0, columnspan=2, sticky='w')
        for index, (label, command) in enumerate((
                ('Start', self.start), ('Pause', lambda: self.controller.send('pause')),
                ('Resume', self.resume), ('Stop', lambda: self.controller.send('stop')),
                ('Cancel Track', self.cancel_track), ('Mark Already Replaced', self.mark_replaced),
                ('Reports Folder', lambda: self.controller.send('open', sync.REPORT_DIR)))):
            button = ttk.Button(buttons if index < 5 else advanced_actions, text=label, command=command)
            button.pack(side='left', padx=(0, 5))
            self.buttons[label] = button
        self.banner = tk.StringVar(value='Measuring library audio…')
        self.banner_label = ttk.Label(body, textvariable=self.banner, wraplength=1100)
        self.banner_label.pack(anchor='w')
        self.summary = tk.StringVar(value='')
        ttk.Label(body, textvariable=self.summary, wraplength=1100).pack(anchor='w')
        self.progress = ttk.Progressbar(body, mode='determinate')
        self.progress.pack(fill='x', pady=(3, 1))
        table = ttk.Frame(body)
        columns = ('Include', *SUMMARY_COLUMNS, 'Status')
        widths = (35, 210, 108, 150, 115, 84, 74, 200)
        self.tree = self.make_table(table, columns, widths, displaycolumns=DRAFT_COLUMNS)
        self.tree.column('Include', anchor='center', minwidth=28)
        self.tree.heading('Include', text=UNCHECKED, anchor='center', command=self.toggle_all_tracks)
        self.tree.bind('<Button-1>', self.click_track_checkbox)
        self.tree.bind('<Double-1>', self.toggle_track)
        self.tree.bind('<space>', self.toggle_track)
        self.tree.bind('<<TreeviewSelect>>', self.update_buttons)
        file_actions = ttk.Frame(body)
        file_actions.pack(side='bottom', fill='x', pady=(3, 0))
        self.buttons['Review Upgrades'] = ttk.Button(file_actions, text='Review Upgrades', command=self.review)
        self.buttons['Review Upgrades'].pack(side='right')
        for label, action in (('Listen', 'listen'), ('Open folder', 'folder'), ('Spectrogram', 'spectrum'),
                              ('Details', 'details')):
            ttk.Button(file_actions, text=label, command=lambda name=action: self.inspect_selection(name)).pack(side='left', padx=3)
        self.measurement_confidence = tk.StringVar()
        ttk.Label(file_actions, textvariable=self.measurement_confidence).pack(side='left', padx=6)
        table.pack(fill='both', expand=True, pady=(6, 0))
        self.controller = Controller(cfg)
        self.refresh_eligible()
        self.window.after(100, self.poll)

    def inspection_track(self):
        track = self.selected_track()
        if not track and not self.state:
            selected = set(self.tree.selection())
            track = next((item for item in self.catalog if item['path'] in selected), None)
        return track

    def inspect_selection(self, action):
        track = self.inspection_track()
        if not track:
            return
        path = Path(track['path'])
        if action == 'details':
            original = track.get('analysis') or {}
            shelf = original.get('shelf') or {}
            coverage = (f'{shelf["matching"]} of {shelf["sampled"]} excerpts, '
                        f'{shelf["drop_db"]:.0f} dB drop' if shelf else '')
            fields = (track.get('current_quality'), track.get('bitrate_method'), coverage,
                      original.get('diagnostic'), track.get('reason'))
            self.messagebox.showinfo(path.name, '\n'.join(dict.fromkeys(filter(None, fields))), parent=self.window)
            return
        if action != 'spectrum':
            self.controller.send('open', path.parent if action == 'folder' else path)
            return

        def render():
            try:
                with sync.runtime.use_tools(sync.config_load().get('tools', {})):
                    preview = sync.spectrogram(path, path.stem, duration=track.get('current_duration') or None)
                if not preview:
                    raise ValueError(f'No spectrogram could be rendered for {path.name}.')
                sync.runtime.open_folder(preview)
            except (OSError, RuntimeError, ValueError) as error:
                self.controller.events.put(('error', str(error)))

        threading.Thread(target=render, daemon=True).start()

    def toggle_setup(self):
        self.setup_visible = not self.setup_visible
        if self.setup_visible:
            self.setup.pack(fill='x', before=self.session_buttons, pady=4)
        else:
            self.setup.pack_forget()

    def toggle_manual(self):
        self.manual_visible = not self.manual_visible
        if self.manual_visible and not self.state:
            self.manual.pack(fill='x', before=self.session_buttons, pady=4)
        else:
            self.manual.pack_forget()

    def rescan_quality(self):
        if not self.active:
            self.controller.catalog_cancel.clear()
            self.controller.send('catalog')

    def choose_library(self):
        folder = filedialog.askdirectory(parent=self.window, initialdir=self.library_path.get(), mustexist=True)
        if folder:
            self.library_path.set(str(Path(folder).resolve()))
            self.hidden_tracks.clear()
            self.catalog = []
            self.choosing_folder = True
            self.refresh()
            self.controller.catalog_cancel.set()
            self.controller.send('catalog', self.library_path.get())

    def exclude_selected(self):
        if not self.state:
            self.set_excluded(self.tree.selection(), True)

    def move_priority(self, step):
        if self.state:
            return
        picked = set(self.tree.selection())
        if picked:
            tracks = self.scope_tracks()
            indexes = range(1, len(tracks)) if step < 0 else range(len(tracks) - 2, -1, -1)
            for i in indexes:
                j = i + step
                if tracks[i]['path'] in picked and tracks[j]['path'] not in picked:
                    tracks[i], tracks[j] = tracks[j], tracks[i]
            visible = {track['path'] for track in tracks}
            tracks.extend(track for track in self.catalog if track['path'] not in visible)
            for position, track in enumerate(tracks):
                track['manual_priority'] = position
            self.order.set(QUEUE_MANUAL)
            self.refresh_eligible()

    def make_table(self, table, columns, widths, **options):
        ttk = self.ttk
        tree = ttk.Treeview(table, columns=columns, show='headings', selectmode='extended', **options)
        for col, width in zip(columns, widths):
            tree.heading(col, text=col)
            tree.column(col, width=width, stretch=False)
        vertical = ttk.Scrollbar(table, command=tree.yview)
        horizontal = ttk.Scrollbar(table, orient='horizontal', command=tree.xview)
        tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        tree.grid(row=0, column=0, sticky='nsew')
        vertical.grid(row=0, column=1, sticky='ns')
        horizontal.grid(row=1, column=0, sticky='ew')
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        return tree

    @property
    def active(self):
        return self.starting or bool(not self.closed and self.state and (
            self.state['mode'] != 'ended' or
            any(t.get('action') and not t['action'].get('error') for t in self.state['tracks'])))

    def show(self):
        self.window.deiconify()
        self.window.lift()

    def shutdown(self):
        if not self.closing:
            self.closing = True
            self.controller.send('shutdown')

    def poll(self):
        try:
            while True:
                name, data = self.controller.events.get_nowait()
                if name in ('catalog', 'folder_catalog', 'marked_replaced', 'manual_queue', 'target_catalog'):
                    if self.choosing_folder and name != 'folder_catalog':
                        continue
                    self.choosing_folder = False
                    if name != 'catalog':
                        self.starting = False
                    if name == 'target_catalog':
                        self.catalog_target, self.pending_target = self.pending_target, None
                    self.set_catalog(*data)
                    if name == 'marked_replaced':
                        self.banner.set('Marked as already replaced for future sessions')
                elif name == 'catalog_progress':
                    self.banner.set(f'Measuring library audio · {data[0]:,}/{data[1]:,}')
                    self.progress.configure(maximum=max(1, data[1]), value=data[0])
                elif name == 'lookup':
                    self.show_lookup(*data)
                elif name == 'lookup_progress':
                    current, total = data
                    self.lookup_message.set(f'Reading local audio file {current:,} of {total:,}…')
                elif name == 'lookup_error':
                    self.looking_up = False
                    self.lookup_message.set(data)
                    self.update_buttons()
                elif name == 'snapshot':
                    if data and (not self.state or self.state['id'] != data['id']):
                        self.set_fields(data['settings'])
                        self.order.set(data.get('order', QUEUE_AUTO))
                    elif not data:
                        settings = saved_settings(sync.config_load())
                        self.set_fields(asdict(settings))
                        self.catalog_target = settings.effective_quality_kbps
                        self.order.set(QUEUE_AUTO)
                    self.starting = False
                    self.state = data
                    if data and data.get('library_root'):
                        self.library_path.set(data['library_root'])
                    self.refresh()
                elif name == 'closed':
                    self.closed = True
                    self.update_buttons()
                else:
                    self.starting = False
                    self.choosing_folder = False
                    self.pending_target = None
                    self.show_error(data)
                    self.update_buttons()
        except Empty:
            pass
        self.window.after(150, self.poll)

    def set_fields(self, values):
        defaults = asdict(Settings())
        for key, _, _, units in FIELDS:
            value = values.get(key, defaults[key]) / units
            self.fields[key].set(str(int(value)) if value.is_integer() else repr(value))

    def read_settings(self):
        values = {}
        for key, label, convert, units in FIELDS:
            try:
                values[key] = convert(self.fields[key].get()) * units
            except ValueError:
                raise ValueError(f'Enter a valid value for {label.lower()}.') from None
        return Settings(**values)

    def persist_settings(self, settings):
        cfg = sync.config_load()
        cfg[SETTINGS_KEY] = asdict(settings)
        sync.config_save(cfg)

    def show_error(self, message):
        self.input_error = message
        self.banner.set(message)

    def configure(self):
        try:
            settings = self.read_settings()
            self.persist_settings(settings)
            self.input_error = ''
            if self.state:
                self.controller.send('configure', settings)
            elif self.rescan_target(settings):
                return
            self.banner.set('Session settings saved')
        except (OSError, ValueError) as exc:
            self.show_error(str(exc))

    def rescan_target(self, settings):
        if settings.effective_quality_kbps == self.catalog_target:
            return False
        self.pending_target = settings.effective_quality_kbps
        self.starting = True
        self.banner.set('Measuring eligibility for the updated quality target…')
        self.update_buttons()
        self.controller.send('set_target', settings)
        return True

    def set_catalog(self, tracks, sessions):
        self.hidden_tracks.update(t['path'] for t in tracks if t.get('user_excluded'))
        manual_positions = {t['path']: t['manual_priority'] for t in self.catalog if 'manual_priority' in t}
        for track in tracks:
            if track['path'] in manual_positions:
                track['manual_priority'] = manual_positions[track['path']]
        self.catalog, self.sessions = tracks, sessions
        names = sorted({p for track in tracks for p in track['playlists']})
        previous = set(self.selected_scope())
        self.scope.configure(state='normal')
        self.scope.delete(0, 'end')
        for index, name in enumerate(names):
            self.scope.insert('end', name)
            if name in previous:
                self.scope.selection_set(index)
        self.scope.configure(state='disabled' if self.all_tracks.get() else 'normal')
        self.history.configure(values=[f'{datetime.fromtimestamp(started):%Y-%m-%d %H:%M} · {identifier[:6]}'
                                       for identifier, started, _ in sessions])
        if sessions:
            self.history.current(0)
        if not self.state:
            self.refresh()

    def selected_scope(self):
        return [self.scope.get(index) for index in self.scope.curselection()]

    def scope_tracks(self):
        selected = set(self.selected_scope())
        return order_requests(
            [t for t in self.catalog if t.get('manual_request') or self.all_tracks.get()
             or selected.intersection(t['playlists'])], self.order.get())

    def refresh_eligible(self, _event=None):
        self.scope.configure(state='disabled' if self.all_tracks.get() else 'normal')
        if not self.state:
            self.refresh()

    def refresh(self):
        columns = SESSION_COLUMNS if self.state else DRAFT_COLUMNS
        if tuple(self.tree['displaycolumns']) != columns:
            self.tree.configure(displaycolumns=columns, selectmode='browse' if self.state else 'extended')
        if self.state:
            self.selection.grid_remove()
            self.manual.pack_forget()
            self.order_box.configure(state='disabled')
            state = self.state
            tracks = state['tracks']
            mode = state['mode']
            message = ('Saved session · Resume to reconnect' if state['awaiting_resume'] else
                       state.get('backend_error') or MODE[mode])
            self.banner.set(self.input_error or message)
            progress = state.get('queue_progress', {})
            phase = ('Pass 1 of 2 · Immediate downloads' if state.get('schedule_pass', 2) == 1 else
                     'Pass 2 of 2 · Deferred queues')
            self.summary.set(f'{phase}    {progress.get("searched", 0)} / {len(tracks)} searched'
                             f'    · {progress.get("immediate", 0)} immediate'
                             f'    · {progress.get("no_upgrade", 0)} without upgrade')
            self.progress.configure(maximum=max(len(tracks), 1), value=progress.get('searched', 0))
            for var, count in zip(self.metric_labels, (state.get('eligible_count', len(tracks)),
                                                      progress.get('ready', 0), progress.get('waiting', 0))):
                var.set(str(count))
            rows = {t['id']: ('', *quality_columns(t), self.track_status(t))
                    for t in tracks}
        else:
            self.selection.grid()
            if self.manual_visible and not self.manual.winfo_manager():
                self.manual.pack(fill='x', pady=(2, 0), before=self.session_buttons)
            self.order_box.configure(state='readonly')
            tracks = self.scope_tracks()
            selected = len(draft_selected(tracks, self.hidden_tracks))
            header = UNCHECKED if not selected else CHECKED if selected == len(tracks) else MIXED
            self.tree.heading('Include', text=header)
            self.banner.set(self.input_error or 'Use the header checkbox to select or clear all tracks in this list')
            manual_count = sum(bool(t.get('manual_request')) for t in tracks)
            automatic_count = sum(t.get('automatic_eligible', bool(t.get('priority'))) for t in tracks)
            self.summary.set(f'{automatic_count} eligible · {manual_count} manual · {selected} selected')
            for var, count in zip(self.metric_labels, (automatic_count, 0, 0)):
                var.set(str(count))
            rows = {}
            for track in tracks:
                path = track['path']
                excluded = path in self.hidden_tracks
                rows[path] = (UNCHECKED if excluded else CHECKED, *quality_columns(track),
                              draft_status(track, excluded))
        for key in self.rows.keys() - rows.keys():
            self.tree.delete(key)
        reorder = tuple(self.rows) != tuple(rows)
        for index, (key, values) in enumerate(rows.items()):
            if key not in self.rows:
                self.tree.insert('', 'end', iid=key, values=values)
            elif self.rows[key] != values:
                self.tree.item(key, values=values)
            if reorder:
                self.tree.move(key, '', index)
        self.rows = rows
        self.update_buttons()

    @staticmethod
    def track_status(track):
        status = track['status']
        if status == 'pending':
            if track.get('quick_deferred'):
                return 'Deferred queue'
            if track.get('available_now'):
                return 'Available now'
        if status == 'review' and not track['verified'].get('applicable'):
            return 'Alternate for review'
        return STATUS[status]

    def selected_track(self):
        selected = self.tree.selection()
        if selected and self.state:
            return next((t for t in self.state['tracks'] if t['id'] == selected[0]), None)
        return None

    def update_buttons(self, _event=None):
        mode = self.state['mode'] if self.state else ''
        track = self.selected_track() or {}
        inspection = self.inspection_track() or {}
        confidence = inspection.get('quality_confidence')
        method = inspection.get('bitrate_method')
        self.measurement_confidence.set(method if method and method.startswith('Unknown') else
                                        f'Confidence · {confidence}' if confidence else '')
        self.choose.configure(state='disabled' if self.active or self.choosing_folder else 'normal')
        available = not (self.starting or self.closed or self.closing or self.looking_up)
        draft = available and not self.state
        for widget in (self.query_input, *self.lookup_buttons):
            widget.configure(state='normal' if draft else 'disabled')
        self.playlist.configure(state='readonly' if draft else 'disabled')
        self.playlist_button.configure(state='normal' if draft and self.playlist.current() >= 0 else 'disabled')
        self.add_manual.configure(state='normal' if draft and self.lookup_tree.selection() else 'disabled')
        self.remove_manual.configure(state='normal' if draft and self.manual_selection() else 'disabled')
        self.load.configure(state='normal' if available and not self.active and self.sessions else 'disabled')
        self.new.configure(state='normal' if available and mode == 'ended' else 'disabled')
        self.apply_settings.configure(state='normal' if available and mode != 'stopping' else 'disabled')
        enabled = {'Start': not mode and bool(draft_selected(self.scope_tracks(), self.hidden_tracks)),
                   'Pause': mode == 'running',
                   'Resume': mode in ('paused', 'ended') and self.state and any(
                       t['status'] in ('pending', 'paused', 'searching', 'waiting', 'downloading', 'verifying')
                       for t in self.state['tracks']),
                   'Stop': mode in ('running', 'paused', 'draining'),
                   'Review Upgrades': self.state and any(t['status'] in ('review', 'upgraded') for t in self.state['tracks']),
                   'Cancel Track': self.active and track.get('status') in (
                       'pending', 'searching', 'waiting', 'downloading', 'paused'),
                   'Mark Already Replaced': not mode and bool(self.automatic_selection()),
                   'Reports Folder': bool(self.state and self.state.get('report'))}
        for label, button in self.buttons.items():
            button.configure(state='normal' if available and enabled[label] else 'disabled')

    def click_track_checkbox(self, event):
        if (not self.state and self.tree.identify_region(event.x, event.y) == 'cell'
                and self.tree.identify_column(event.x) == '#1'):
            self.toggle_inclusion(self.tree.identify_row(event.y))
            return 'break'

    def toggle_all_tracks(self):
        if self.state or self.starting:
            return
        paths = {track['path'] for track in self.scope_tracks()}
        self.set_excluded(paths, not bool(paths & self.hidden_tracks))

    def set_excluded(self, paths, excluded):
        if excluded:
            self.hidden_tracks.update(paths)
        else:
            self.hidden_tracks.difference_update(paths)
        self.controller.send('exclude', tuple(paths), excluded)
        self.refresh()

    def toggle_track(self, event):
        if event.type == self.tk.EventType.ButtonPress:
            if not self.state and self.tree.identify_column(event.x) == '#1':
                return 'break'
            key = self.tree.identify_row(event.y)
        else:
            key = self.tree.focus()
        return self.toggle_inclusion(key)

    def toggle_inclusion(self, key):
        if not self.state and not self.starting and key in self.rows:
            self.set_excluded((key,), key not in self.hidden_tracks)
            return 'break'

    def lookup(self, query='', paths=(), playlist=None):
        if self.starting or self.state or self.looking_up or self.closing or self.closed:
            return
        self.lookup_message.set('Reading local audio files…')
        self.looking_up = True
        self.update_buttons()
        self.controller.send('lookup', query, paths, playlist)

    def search_library(self, _event=None):
        self.lookup(self.query.get())

    def quality_review(self):
        if not (self.starting or self.state or self.looking_up or self.closing or self.closed):
            self.looking_up = True
            self.update_buttons()
            self.controller.send('quality_review')

    def browse_files(self):
        paths = filedialog.askopenfilenames(
            parent=self.window, title='Select audio files', initialdir=self.browser_dir,
            filetypes=[('Audio files', tuple(f'*{ext}' for ext in sorted(sync.AUDIO_EXTS)))])
        if paths:
            self.browser_dir = Path(paths[0]).parent
            self.lookup(paths=paths)

    def browse_folder(self):
        folder = filedialog.askdirectory(parent=self.window, title='Select a folder of audio files',
                                         initialdir=self.browser_dir, mustexist=True)
        if folder:
            self.browser_dir = Path(folder)
            self.lookup(paths=(folder,))

    def browse_playlist(self):
        if self.playlist.current() >= 0:
            self.lookup(playlist=self.playlist.current())

    def show_lookup(self, results, errors, select_all):
        self.lookup_tree.delete(*self.lookup_tree.get_children())
        self.lookup_rows = {track['path']: track for track in results}
        for path, track in self.lookup_rows.items():
            item = track['item']
            self.lookup_tree.insert('', 'end', iid=path, values=(
                item['artist'], item['title'], *file_values(track), path))
        if select_all and self.lookup_rows:
            self.lookup_tree.selection_set(*self.lookup_rows)
        message = f'{len(results):,} matching audio files' if results else 'No matching audio files found'
        if errors:
            message += f' · {errors[0]}'
        self.lookup_message.set(message)
        self.looking_up = False
        self.update_buttons()

    def manual_selection(self):
        selected = set(self.tree.selection())
        return [t['path'] for t in self.catalog if t.get('manual_request') and t['path'] in selected]

    def enqueue_selected(self):
        paths = self.lookup_tree.selection()
        if self.starting or self.state or self.looking_up or not paths:
            return
        self.hidden_tracks.difference_update(paths)
        if self.order.get() != QUEUE_AUTO:
            self.tree.yview_moveto(0)
        self.input_error = ''
        self.starting = True
        self.update_buttons()
        self.controller.send('add_manual', [self.lookup_rows[path] for path in paths])

    def remove_selected(self):
        paths = self.manual_selection()
        if self.starting or self.state or not paths:
            return
        self.input_error = ''
        self.starting = True
        self.update_buttons()
        self.controller.send('remove_manual', paths)

    def start(self):
        if self.starting or not self.can_run():
            self.banner.set('Finish the current download before starting overnight work')
            return
        try:
            settings = self.read_settings()
            if settings.effective_quality_kbps != self.catalog_target:
                self.persist_settings(settings)
                self.rescan_target(settings)
                return
            tracks = draft_selected(self.scope_tracks(), self.hidden_tracks)
            if not tracks:
                raise ValueError('Select at least one eligible track')
            self.persist_settings(settings)
            scope = ['All eligible tracks'] if self.all_tracks.get() else self.selected_scope()
            self.input_error = ''
            self.starting = True
            self.banner.set('Preparing overnight session…')
            self.update_buttons()
            eligible = sum(t.get('automatic_eligible', not t.get('manual_request')) for t in self.scope_tracks())
            self.controller.send('start', tracks, scope, settings, eligible, False, self.order.get())
        except (OSError, ValueError) as exc:
            self.show_error(str(exc))

    def resume(self):
        if self.starting or not self.can_run():
            self.banner.set('Finish the current download before resuming overnight work')
            return
        try:
            settings = self.read_settings()
            self.persist_settings(settings)
            self.input_error = ''
            self.starting = True
            self.update_buttons()
            self.controller.send('resume', settings)
        except (OSError, ValueError) as exc:
            self.show_error(str(exc))

    def load_session(self):
        if self.starting or not self.can_run():
            return
        index = self.history.current()
        if index >= 0:
            self.input_error = ''
            self.starting = True
            self.update_buttons()
            self.controller.send('load', self.sessions[index][0])

    def new_session(self):
        self.input_error = ''
        self.starting = True
        self.update_buttons()
        self.controller.send('new')

    def cancel_track(self):
        track = self.selected_track()
        if track:
            self.controller.send('cancel', track['id'])

    def mark_replaced(self):
        paths = self.automatic_selection()
        if self.state or self.starting or not paths:
            return
        self.input_error = ''
        self.starting = True
        self.update_buttons()
        self.controller.send('mark_replaced', paths)

    def automatic_selection(self):
        selected = set(self.tree.selection())
        return [t['path'] for t in self.catalog if t['path'] in selected and
                (not t.get('manual_request') or t.get('automatic_request'))]

    def review(self):
        from tkinter import filedialog

        window = self.tk.Toplevel(self.window)
        window.title('Review Overnight Upgrades')
        window.geometry('740x480')
        window.minsize(560, 330)
        window.columnconfigure(0, weight=1)
        window.rowconfigure(0, weight=1)
        window.rowconfigure(1, weight=2)
        rows = [t for t in self.state['tracks'] if t['status'] in ('review', 'upgraded')]
        listing_frame = self.ttk.Frame(window)
        listing_frame.grid(row=0, column=0, sticky='nsew', padx=8, pady=6)
        listing_frame.columnconfigure(0, weight=1)
        listing_frame.rowconfigure(0, weight=1)
        listing = self.tk.Listbox(listing_frame, exportselection=False, height=1)
        listing.grid(row=0, column=0, sticky='nsew')
        bar = self.ttk.Scrollbar(listing_frame, orient='vertical', command=listing.yview)
        bar.grid(row=0, column=1, sticky='ns')
        listing.configure(yscrollcommand=bar.set)
        for track in rows:
            item = track['item']
            listing.insert('end', f'{item["artist"]} – {item["title"]} · {STATUS[track["status"]]} · {request_type(track)}')

        detail_frame = self.ttk.Frame(window)
        detail_frame.grid(row=1, column=0, sticky='nsew', padx=8, pady=6)
        detail_frame.columnconfigure(0, weight=1)
        detail_frame.rowconfigure(0, weight=1)
        detail = self.tk.Text(detail_frame, wrap='word', height=1, width=1, state='disabled')
        detail.grid(row=0, column=0, sticky='nsew')
        bar = self.ttk.Scrollbar(detail_frame, orient='vertical', command=detail.yview)
        bar.grid(row=0, column=1, sticky='ns')
        detail.configure(yscrollcommand=bar.set)

        controls = self.ttk.Frame(window)
        controls.grid(row=2, column=0, sticky='ew', padx=8, pady=(0, 8))
        for column in range(4):
            controls.columnconfigure(column, weight=1)
        status = self.tk.StringVar()
        note = self.ttk.Label(controls, textvariable=status, justify='left')
        note.grid(row=0, column=0, columnspan=4, sticky='ew', pady=(0, 4))
        controls.bind('<Configure>', lambda event: note.configure(wraplength=max(1, event.width - 8)))

        def picked():
            selection = listing.curselection()
            return rows[selection[0]] if selection else None

        def show(_event=None):
            track = picked()
            reviewed = bool(track and track['status'] == 'review')
            staged = bool(track and Path(track['verified']['staged']).is_file())
            action = (track or {}).get('action') or {}
            ready = reviewed and staged and track['verified'].get('applicable') and track['verified'].get('aligned')
            busy = bool(action and not action.get('error'))
            if ready and not busy:
                message = 'Review the comparison and choose whether to apply the staged MP3.'
            elif busy:
                message = 'A publication action is in progress.'
            elif reviewed and staged:
                message = 'This candidate needs separate review. Save it as an alternate if useful.'
            elif reviewed:
                message = 'The staged MP3 is missing.'
            else:
                message = track['reason'] if track else 'Select a track to compare.'
            status.set(shorten(message, width=150, placeholder='…'))
            for button, enabled in ((original_button, track), (candidate_button, staged), (staging_button, staged),
                                    (apply_button, ready and not busy),
                                    (retain_button, reviewed and not action),
                                    (alternate_button, reviewed and staged and track['verified'].get('alternate')),
                                    (retry_button, reviewed and not action)):
                button.configure(state='normal' if enabled else 'disabled')
            detail.configure(state='normal')
            detail.delete('1.0', 'end')
            if track:
                extra = f'\nCandidates attempted · {track.get("attempt_count", 0)}'
                if track.get('alternate_path'):
                    extra += f'\nSaved alternate · {track["alternate_path"]}'
                detail.insert('1.0', review_details(track) + extra)
                detail.tag_configure('spec_header', font=('TkDefaultFont', 11, 'bold'), foreground='#512b81')
                for heading in ('[EXISTING LIBRARY FILE]', '[DOWNLOADED SOURCE]',
                                '[STAGED MP3 FOR REPLACEMENT]', 'TIMING / CUE REVIEW'):
                    start = '1.0'
                    while True:
                        found = detail.search(heading, start, stopindex='end')
                        if not found:
                            break
                        detail.tag_add('spec_header', found, f'{found}+{len(heading)}c')
                        start = f'{found}+{len(heading)}c'
            detail.configure(state='disabled')

        def open_audio(kind):
            track = picked()
            if track:
                candidate = Path(track['verified']['staged'])
                path = Path(track['path']) if kind == 'original' else candidate if kind == 'candidate' else candidate.parent
                self.controller.send('open', path)

        def action(name):
            track = picked()
            if track is None:
                return
            if name == 'search_again' and not self.can_run():
                status.set('Finish the current download before continuing.')
                return
            args = ()
            if name == 'apply':
                timing = track['verified'].get('timing_alignment', {})
                prompt = 'Replace this library file with the verified MP3 and retain a recoverable backup?'
                if timing.get('status') not in ('Verified compatible', 'Compatible after verified timing correction'):
                    prompt += '\n\nTiming differs or could not be verified. Cues and beatgrids may need adjustment.'
                if not self.messagebox.askyesno('Overnight Quality Upgrade', prompt, parent=window):
                    return
            elif name == 'save_alternate':
                path = Path(track['path'])
                destination = filedialog.asksaveasfilename(parent=window, initialdir=str(path.parent),
                    initialfile=f'{path.stem} (Alternate).mp3', defaultextension='.mp3',
                    filetypes=[('MP3 audio', '*.mp3')])
                if not destination:
                    return
                args = (destination,)
            self.controller.send(name, track['id'], *args)
            window.destroy()

        def button(row, column, label, command):
            widget = self.ttk.Button(controls, text=label, command=command)
            widget.grid(row=row, column=column, sticky='ew', padx=2, pady=2)
            return widget

        original_button = button(1, 0, 'Open Existing File', lambda: open_audio('original'))
        candidate_button = button(1, 1, 'Preview Candidate', lambda: open_audio('candidate'))
        staging_button = button(1, 2, 'Open Staging Folder', lambda: open_audio('folder'))
        retry_button = button(1, 3, 'Search Again', lambda: action('search_again'))
        apply_button = button(2, 0, 'Apply Upgrade', lambda: action('apply'))
        alternate_button = button(2, 1, 'Save Alternate', lambda: action('save_alternate'))
        retain_button = button(2, 2, 'Retain Existing File', lambda: action('retain'))
        listing.bind('<<ListboxSelect>>', show)
        selected = self.selected_track()
        for index, row in enumerate(rows):
            if (selected and row['id'] == selected['id']) or (not selected and index == 0):
                listing.selection_set(index)
                listing.see(index)
                break
        show()
        return window
