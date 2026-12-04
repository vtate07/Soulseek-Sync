"""Tk dashboard for the background overnight controller."""
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from textwrap import shorten
from queue import Empty, Queue
import threading
import time
from tkinter import filedialog

import overnight_audio as audio
from overnight_library import approval_blocker
from overnight_backend import DEFAULT_ENDPOINT
from overnight_selection import MANUAL_REQUEST, ManualLibrary
from overnight_upgrade import (QUEUE_AUTO, QUEUE_ORDERS, SETTINGS_KEY, Scheduler, Settings, Store,
                               create_session, merge_requests, order_requests)
import soulseek_dj_sync as sync


FIELDS = (
    ('candidate_wait', 'Maximum candidate wait (minutes)', float, 60),
    ('concurrent_songs', 'Concurrent songs', int, 1),
    ('hours', 'Session duration (hours)', float, 1),
    ('inactivity', 'Transfer inactivity timeout (minutes)', float, 60),
)
STATUS = {
    'pending': 'Pending', 'searching': 'Searching', 'waiting': 'Waiting for download',
    'downloading': 'Downloading', 'verifying': 'Verifying', 'review': 'Ready for review',
    'upgraded': 'Upgraded', 'deferred': 'Deferred', 'failed': 'Failed', 'paused': 'Paused',
    'canceled': 'Canceled', 'rolled back': 'Rolled back',
}
MODE = {'running': 'Running', 'paused': 'Paused · monitoring existing jobs',
        'draining': 'Finishing active downloads', 'stopping': 'Stopping', 'ended': 'Session finished'}


def duration(seconds):
    seconds = max(0, round(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f'{hours}h {minutes:02d}m {seconds:02d}s' if hours else f'{minutes}m {seconds:02d}s'


def quality(meta):
    if not meta:
        return 'Unknown'
    cutoff = meta.get('cutoff_hz')
    return f'{meta["codec"].upper()} {meta["kbps"]:.0f} kbps' + (f' / {cutoff / 1000:.1f} kHz' if cutoff else '')


def file_values(track):
    path = Path(track['path'])
    kbps = track.get('current_kbps')
    verified = track.get('verified') or track.get('compared') or {}
    measured = verified.get('quality_comparison', {}).get('original', {})
    status = measured.get('status') or track.get('current_quality')
    if status in (None, 'Not analyzed') and verified.get('original'):
        status = 'Analysis unavailable'
    return (path.name, track.get('current_format') or path.suffix[1:].upper(),
            f'{kbps:.0f} kbps' if kbps else '', status or '')


def review_details(track):
    verified = track['verified']
    comparison = verified.get('quality_comparison', {})
    timing = verified.get('timing_alignment', {})
    initial = verified.get('initial_timing', {})
    original = verified.get('original', {})
    source = verified.get('candidate', {})
    replacement = verified.get('replacement', {})

    def describe(label, meta, verdict):
        duration = meta.get('duration')
        length = f' · {duration:.3f} s' if duration is not None else ''
        lines = [f'{label} · Encoded {quality(meta)}{length} · {verdict.get("status") or "Analysis unavailable"}']
        if verdict:
            tier = verdict.get('source_quality') or sync.audio_quality.source_quality(verdict)
            lines.append(f'Suspected quality · {tier}')
        if ceiling := verdict.get('spectral_ceiling'):
            lines.append(f"Spectral ceiling · ~{ceiling['edge_hz']/1000:.2f} kHz across "
                         f"{ceiling['matching']} of {ceiling['sampled']} excerpts")
        if verdict.get('high_band_db') is not None:
            lines.append(f"High-band energy · {verdict['high_band_db']:.1f} dB relative to 11–15.5 kHz")
        return '\n'.join(lines)

    lines = [
        describe('Original', original, comparison.get('original', {})),
        describe('Source', source, comparison.get('source', {})),
        describe('Staged MP3', replacement, comparison.get('replacement', {})),
    ]
    if 'duration_delta' in initial:
        delta = initial['duration_delta']
        lines.append(f'Duration difference · {delta*1000:+.1f} ms')
    offset = initial.get('offset')
    if offset is not None:
        lines.append(f'Audio offset before correction · {offset*1000:+.1f} ms')
    if timing.get('status') == 'Compatible after verified timing correction':
        lines.append(f"Verified residual duration difference · {timing['duration_delta']*1000:+.1f} ms")
    lines.extend(filter(None, (comparison.get('assessment'), timing.get('status'),
                               verified.get('decision'), verified.get('alignment'), verified.get('share'))))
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
            duration(elapsed) if waiting else '', duration(settings['candidate_wait'] - elapsed) if waiting else '',
            attempt, f'{speed / 1024:.1f} KiB/s' if downloading else '', progress, track['reason'],
            request_type(track), *file_values(track), track['path'])


def saved_settings(cfg):
    try:
        return Settings(**cfg.get(SETTINGS_KEY, {}))
    except (ValueError, TypeError):
        return Settings()


class Controller:
    def __init__(self, cfg, *, store=None, discover=audio.eligible_tracks, scheduler=Scheduler):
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
                def catalog(event='catalog'):
                    tracks = discover(cfg)
                    sessions = list(store.list_sessions())
                    staged = set()
                    for session_id, _, _ in sessions:
                        try:
                            saved = store.latest(session_id)
                        except ValueError:
                            continue
                        staged.update(t['path'] for t in saved['tracks'] if
                                      t['status'] == 'upgraded' or
                                      (t['status'] == 'review' and Path(t['verified']['staged']).is_file()) or
                                      bool((t.get('action') or {}).get('after_hash')))
                    queue = merge_requests([t for t in tracks if t['path'] not in staged] + store.manual_requests())
                    self.events.put((event, (queue, sessions)))

                catalog()
                try:
                    latest = store.latest()
                except ValueError as exc:
                    self.events.put(('error', str(exc)))
                    latest = None
                if latest and latest['mode'] != 'ended':
                    scheduler = scheduler_type(store, latest, cfg)
                    scheduler.restore()
                    self.events.put(('snapshot', scheduler.snapshot()))

                while True:
                    try:
                        name, args = self.commands.get(timeout=.5)
                    except Empty:
                        name, args = '', ()
                    try:
                        if name in ('start', 'load', 'new'):
                            if scheduler and scheduler.state['mode'] != 'ended':
                                raise ValueError('Stop or finish the loaded session before opening another')
                            cfg = {**cfg, **sync.config_load()}
                            if name == 'start':
                                tracks, scope, settings, eligible_count, automatic, *order = args
                                with sync.runtime.use_tools(cfg.get('tools', {})):
                                    sync.need_tools('ffmpeg', 'ffprobe')
                                tolerance = sync.soulseek_setting(cfg, 'soulseek_shorter_tolerance', allow_zero=True)
                                state = create_session(tracks, scope, settings, DEFAULT_ENDPOINT, time.time(),
                                                       eligible_count=eligible_count, automatic=automatic,
                                                       tolerance=tolerance, order=order[0] if order else QUEUE_AUTO)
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
                        elif name in ('lookup', 'add_manual', 'remove_manual') and shutdown is None:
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
                            elif name == 'add_manual':
                                store.add_manual_requests(args[0])
                                catalog('manual_queue')
                            else:
                                store.remove_manual_requests(args[0])
                                catalog('manual_queue')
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
                        self.events.put(('lookup_error' if name == 'lookup' else 'error', str(exc)))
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
        self.window.minsize(820, 600)
        self.window.protocol('WM_DELETE_WINDOW', self.window.withdraw)
        self.closing = False
        self.can_run = can_run
        self.starting = False
        self.closed = False
        self.input_error = ''
        self.state = None
        self.catalog = []
        self.sessions = []
        self.hidden_tracks = set()
        self.rows = {}
        self.lookup_rows = {}
        self.looking_up = False
        self.browser_dir = sync.DEST
        body = ttk.Frame(self.window, padding=12)
        body.pack(fill='both', expand=True)
        top = ttk.Frame(body)
        top.pack(fill='x')
        ttk.Label(top, text='Saved session').pack(side='left')
        self.history = ttk.Combobox(top, width=24, state='readonly')
        self.history.pack(side='left', padx=6)
        self.load = ttk.Button(top, text='Load Session', command=self.load_session)
        self.load.pack(side='left')
        self.new = ttk.Button(top, text='New Session', command=self.new_session)
        self.new.pack(side='left', padx=6)

        self.setup = ttk.Frame(body)
        self.setup.pack(fill='x', pady=6)
        self.setup.columnconfigure(1, weight=1)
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
        ttk.Label(options, text='Queue order').grid(row=1, column=2, sticky='w', padx=6)
        self.order = tk.StringVar(value=QUEUE_AUTO)
        self.order_box = ttk.Combobox(options, state='readonly', width=23, textvariable=self.order,
                                      values=QUEUE_ORDERS)
        self.order_box.grid(row=2, column=2, rowspan=2, sticky='nw', padx=6)
        self.order_box.bind('<<ComboboxSelected>>', self.refresh_eligible)

        self.manual = ttk.LabelFrame(body, text='Manually Add Songs', padding=6)
        self.manual.pack(fill='x', pady=(2, 0))
        sources = ttk.Frame(self.manual)
        sources.pack(fill='x')
        self.query = tk.StringVar()
        ttk.Label(sources, text='Artist or song title').pack(side='left')
        self.query_input = ttk.Entry(sources, textvariable=self.query, width=24)
        self.query_input.pack(side='left', padx=5)
        self.query_input.bind('<Return>', self.search_library)
        self.lookup_buttons = []
        for label, command in (('Search Library', self.search_library), ('Browse Files', self.browse_files),
                               ('Add Folder', self.browse_folder)):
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

        buttons = self.session_buttons = ttk.Frame(body)
        buttons.pack(fill='x', pady=6)
        self.buttons = {}
        for label, command in (
                ('Start', self.start), ('Pause', lambda: self.controller.send('pause')),
                ('Resume', self.resume), ('Stop', lambda: self.controller.send('stop')),
                ('Review Upgrades', self.review), ('Cancel Track', self.cancel_track),
                ('Reports Folder', lambda: self.controller.send('open', sync.REPORT_DIR))):
            button = ttk.Button(buttons, text=label, command=command)
            button.pack(side='left', padx=(0, 5))
            self.buttons[label] = button
        self.banner = tk.StringVar(value='Reading download history…')
        self.banner_label = ttk.Label(body, textvariable=self.banner, wraplength=1100)
        self.banner_label.pack(anchor='w')
        self.summary = tk.StringVar(value='')
        ttk.Label(body, textvariable=self.summary, wraplength=1100).pack(anchor='w')
        table = ttk.Frame(body)
        table.pack(fill='both', expand=True, pady=(6, 0))
        columns = ('Artist', 'Title', 'Status', 'Peer', 'Wait elapsed', 'Wait left',
                   'Attempt', 'Speed', 'Progress', 'Details', 'Request type', 'Filename', 'Format',
                   'Bitrate', 'Original quality', 'Location')
        widths = (120, 155, 125, 95, 82, 82, 65, 86, 75, 315, 205, 200, 64, 82, 108, 390)
        display = ('Artist', 'Title', 'Status', 'Request type', 'Filename', 'Format', 'Original quality', 'Bitrate',
                   'Details', 'Peer', 'Wait elapsed', 'Wait left', 'Attempt', 'Speed', 'Progress', 'Location')
        self.tree = self.make_table(table, columns, widths, displaycolumns=display)
        self.tree.bind('<Double-1>', self.toggle_track)
        self.tree.bind('<space>', self.toggle_track)
        self.tree.bind('<<TreeviewSelect>>', self.update_buttons)
        self.controller = Controller(cfg)
        self.refresh_eligible()
        self.window.after(100, self.poll)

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
                if name in ('catalog', 'manual_queue'):
                    if name != 'catalog':
                        self.starting = False
                    self.set_catalog(*data)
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
                        self.set_fields(asdict(saved_settings(sync.config_load())))
                    self.starting = False
                    self.state = data
                    self.refresh()
                elif name == 'closed':
                    self.closed = True
                    self.update_buttons()
                else:
                    self.starting = False
                    self.show_error(data)
                    self.update_buttons()
        except Empty:
            pass
        self.window.after(150, self.poll)

    def set_fields(self, values):
        for key, _, _, units in FIELDS:
            value = values[key] / units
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
            if self.state:
                self.controller.send('configure', settings)
            self.input_error = ''
            self.banner.set('Session settings saved')
        except (OSError, ValueError) as exc:
            self.show_error(str(exc))

    def set_catalog(self, tracks, sessions):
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
        self.tree.configure(selectmode='browse' if self.state else 'extended')
        if self.state:
            self.selection.grid_remove()
            self.manual.pack_forget()
            self.order_box.configure(state='disabled')
            now = time.time()
            state = self.state
            tracks = state['tracks']
            counts = Counter(t['status'] for t in tracks)
            mode = state['mode']
            message = ('Saved session · Resume to reconnect' if state['awaiting_resume'] else
                       state.get('backend_error') or MODE[mode])
            self.banner.set(self.input_error or message)
            left = state['ends'] - now if mode in ('running', 'paused') else 0
            outcome = (f'{counts["upgraded"]} upgraded · {counts["review"]} ready for review · '
                       f'{counts["failed"]} failed · {counts["deferred"]} deferred · {counts["canceled"]} canceled')
            progress = (f'{len(tracks)} selected · {counts["searching"]} searching · {counts["waiting"]} waiting · '
                        f'{counts["downloading"]} downloading · {counts["verifying"]} verifying')
            clock = f' · {duration(left)} remaining' if mode in ('running', 'paused') else ''
            self.summary.set(f'{progress}\n{outcome}{clock}')
            rows = {t['id']: track_values(t, now, state['settings']) for t in tracks}
        else:
            self.selection.grid()
            if not self.manual.winfo_manager():
                self.manual.pack(fill='x', pady=(2, 0), before=self.session_buttons)
            self.order_box.configure(state='readonly')
            tracks = self.scope_tracks()
            selected = sum(t['path'] not in self.hidden_tracks for t in tracks)
            self.banner.set(self.input_error or 'Double-click a track or press Space to include or exclude it')
            manual_count = sum(bool(t.get('manual_request')) for t in tracks)
            self.summary.set(f'{len(tracks)} queued · {manual_count} manual · {selected} selected')
            rows = {}
            for track in tracks:
                item, path = track['item'], track['path']
                flag = ('Excluded' if path in self.hidden_tracks else
                        'Upgrade prioritized' if track.get('priority') else 'Included')
                rows[path] = (item['artist'], item['title'], flag, '', '', '', '', '', '',
                              track.get('priority_evidence') or ', '.join(track['playlists']),
                              request_type(track), *file_values(track), path)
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

    def selected_track(self):
        selected = self.tree.selection()
        if selected and self.state:
            return next((t for t in self.state['tracks'] if t['id'] == selected[0]), None)
        return None

    def update_buttons(self, _event=None):
        mode = self.state['mode'] if self.state else ''
        track = self.selected_track() or {}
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
        enabled = {'Start': not mode and any(t['path'] not in self.hidden_tracks for t in self.scope_tracks()),
                   'Pause': mode == 'running',
                   'Resume': mode in ('paused', 'ended') and self.state and any(
                       t['status'] in ('pending', 'paused', 'searching', 'waiting', 'downloading', 'verifying')
                       for t in self.state['tracks']),
                   'Stop': mode in ('running', 'paused', 'draining'),
                   'Review Upgrades': self.state and any(t['status'] in ('review', 'upgraded') for t in self.state['tracks']),
                   'Cancel Track': self.active and track.get('status') in (
                       'pending', 'searching', 'waiting', 'downloading', 'paused'),
                   'Reports Folder': bool(self.state and self.state.get('report'))}
        for label, button in self.buttons.items():
            button.configure(state='normal' if available and enabled[label] else 'disabled')

    def toggle_track(self, event):
        if self.state or self.starting:
            return
        key = self.tree.identify_row(event.y) if event.type == self.tk.EventType.ButtonPress else self.tree.focus()
        if key:
            self.hidden_tracks.symmetric_difference_update({key})
            self.refresh()

    def lookup(self, query='', paths=(), playlist=None):
        if self.starting or self.state or self.looking_up or self.closing or self.closed:
            return
        self.lookup_message.set('Reading local audio files…')
        self.looking_up = True
        self.update_buttons()
        self.controller.send('lookup', query, paths, playlist)

    def search_library(self, _event=None):
        self.lookup(self.query.get())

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
            tracks = [t for t in self.scope_tracks() if t['path'] not in self.hidden_tracks]
            if not tracks:
                raise ValueError('Select at least one eligible track')
            self.persist_settings(settings)
            scope = ['All eligible tracks'] if self.all_tracks.get() else self.selected_scope()
            self.input_error = ''
            self.starting = True
            self.banner.set('Preparing overnight session…')
            self.update_buttons()
            self.controller.send('start', tracks, scope, settings, len(self.scope_tracks()),
                                 False, self.order.get())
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
        self.hidden_tracks.clear()
        self.input_error = ''
        self.starting = True
        self.update_buttons()
        self.controller.send('new')

    def cancel_track(self):
        track = self.selected_track()
        if track:
            self.controller.send('cancel', track['id'])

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
            blocker = approval_blocker(track) if track else 'Select a track to compare.'
            if track and track.get('action') and not track['action'].get('error'):
                blocker = 'A publication action is in progress.'
            if track and not blocker and not self.can_run():
                blocker = 'Finish the current download before applying the upgrade.'
            status.set(shorten(blocker, width=150, placeholder='…') if blocker else
                       'Verified quality gain and timing. Apply Upgrade to approve.')
            reviewed = bool(track and track['status'] == 'review')
            staged = bool(track and Path(track['verified']['staged']).is_file())
            for button, enabled in ((original_button, track), (candidate_button, staged), (staging_button, staged),
                                    (apply_button, reviewed and not blocker),
                                    (retain_button, reviewed and not track.get('action')),
                                    (alternate_button, reviewed and staged and track['verified'].get('alternate')),
                                    (retry_button, reviewed and not track.get('action')),
                                    (rollback_button, track and track['status'] == 'upgraded')):
                button.configure(state='normal' if enabled else 'disabled')
            detail.configure(state='normal')
            detail.delete('1.0', 'end')
            if track:
                extra = f'\nCandidates attempted · {track.get("attempt_count", 0)}'
                if track.get('alternate_path'):
                    extra += f'\nSaved alternate · {track["alternate_path"]}'
                explanation = f'Apply unavailable · {blocker}\n\n' if blocker else ''
                detail.insert('1.0', explanation + review_details(track) + extra)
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
            if name in ('apply', 'rollback', 'search_again') and not self.can_run():
                status.set('Finish the current download before continuing.')
                return
            args = ()
            if name in ('apply', 'rollback'):
                if name == 'apply' and approval_blocker(track):
                    show()
                    return
                prompt = ('Replace the original at its existing path? The original will be backed up.'
                          if name == 'apply' else 'Restore the original from its rollback copy?')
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
        rollback_button = button(2, 3, 'Rollback', lambda: action('rollback'))
        listing.bind('<<ListboxSelect>>', show)
        selected = self.selected_track()
        for index, row in enumerate(rows):
            if (selected and row['id'] == selected['id']) or (not selected and index == 0):
                listing.selection_set(index)
                listing.see(index)
                break
        show()
        return window
