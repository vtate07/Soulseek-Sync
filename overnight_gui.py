"""Tk dashboard for the background overnight controller."""
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
import threading
import time

import overnight_audio as audio
from overnight_backend import DEFAULT_ENDPOINT
from overnight_upgrade import SETTINGS_KEY, Scheduler, Settings, Store, create_session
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
REVIEW = 'Review before replacing'
AUTOMATIC = 'Automatically apply safe upgrades'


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
            attempt, f'{speed / 1024:.1f} KiB/s' if downloading else '', progress, track['reason'])


def saved_settings(cfg):
    try:
        return Settings(**cfg.get(SETTINGS_KEY, {}))
    except (ValueError, TypeError):
        return Settings()


class Controller:
    def __init__(self, cfg, *, store=None, discover=audio.eligible_tracks, scheduler=Scheduler):
        self.commands, self.events = Queue(), Queue()
        self.thread = threading.Thread(target=self.run, args=(cfg, store, discover, scheduler),
                                       name='overnight-controller', daemon=True)
        self.thread.start()

    def send(self, name, *args):
        self.commands.put((name, args))

    def run(self, cfg, store, discover, scheduler_type):
        scheduler = None
        shutdown = None
        next_tick = 0
        try:
            store = store or Store()
            with store.exclusive():
                def catalog():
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
                    self.events.put(('catalog', ([t for t in tracks if t['path'] not in staged], sessions)))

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
                                tracks, scope, settings, eligible_count, automatic = args
                                sync.need_tools('ffmpeg', 'ffprobe')
                                tolerance = sync.soulseek_setting(cfg, 'soulseek_shorter_tolerance', allow_zero=True)
                                state = create_session(tracks, scope, settings, DEFAULT_ENDPOINT, time.time(),
                                                       eligible_count=eligible_count, automatic=automatic,
                                                       tolerance=tolerance)
                            elif name == 'load':
                                state = store.latest(args[0])
                                if state is None:
                                    raise ValueError('The saved session is unavailable')
                            else:
                                state = None
                            if scheduler:
                                scheduler.close()
                            scheduler = scheduler_type(store, state, cfg) if state else None
                            if name == 'load':
                                scheduler.restore()
                            if name == 'new':
                                catalog()
                                self.events.put(('snapshot', None))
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
                        self.events.put(('error', str(exc)))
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
        self.window.geometry('1240x705')
        self.window.minsize(820, 540)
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
        self.application = tk.StringVar(value=REVIEW)
        self.safety_box = ttk.Combobox(safety, state='readonly', width=32, textvariable=self.application,
                                      values=(REVIEW, AUTOMATIC))
        self.safety_box.pack(side='left')

        buttons = ttk.Frame(body)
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
                   'Attempt', 'Speed', 'Progress', 'Details')
        widths = (135, 165, 135, 95, 82, 82, 65, 86, 75, 270)
        self.tree = ttk.Treeview(table, columns=columns, show='headings', selectmode='browse')
        for col, width in zip(columns, widths):
            self.tree.heading(col, text=col)
            self.tree.column(col, width=width, stretch=col == 'Details')
        vertical = ttk.Scrollbar(table, command=self.tree.yview)
        horizontal = ttk.Scrollbar(table, orient='horizontal', command=self.tree.xview)
        self.tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.tree.grid(row=0, column=0, sticky='nsew')
        vertical.grid(row=0, column=1, sticky='ns')
        horizontal.grid(row=1, column=0, sticky='ew')
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        self.tree.bind('<Double-1>', self.toggle_track)
        self.tree.bind('<space>', self.toggle_track)
        self.tree.bind('<<TreeviewSelect>>', self.update_buttons)
        self.controller = Controller(cfg)
        self.refresh_eligible()
        self.window.after(100, self.poll)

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
                if name == 'catalog':
                    self.set_catalog(*data)
                elif name == 'snapshot':
                    if data and (not self.state or self.state['id'] != data['id']):
                        self.set_fields(data['settings'])
                        self.application.set(AUTOMATIC if data['automatic'] else REVIEW)
                    elif not data:
                        self.set_fields(asdict(saved_settings(sync.config_load())))
                        self.application.set(REVIEW)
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
        return [t for t in self.catalog if self.all_tracks.get() or selected.intersection(t['playlists'])]

    def refresh_eligible(self, _event=None):
        self.scope.configure(state='disabled' if self.all_tracks.get() else 'normal')
        if not self.state:
            self.refresh()

    def refresh(self):
        if self.state:
            self.selection.grid_remove()
            self.safety_box.configure(state='disabled')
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
            self.safety_box.configure(state='readonly')
            tracks = self.scope_tracks()
            selected = sum(t['path'] not in self.hidden_tracks for t in tracks)
            self.banner.set(self.input_error or 'Double-click a track or press Space to include or exclude it')
            self.summary.set(f'{len(tracks)} eligible · {selected} selected')
            rows = {}
            for track in tracks:
                item, path = track['item'], track['path']
                flag = ('Excluded' if path in self.hidden_tracks else
                        'Upgrade prioritized' if track.get('priority') else 'Included')
                rows[path] = (item['artist'], item['title'], flag, '', '', '', '', '',
                              track.get('priority_evidence', ''), ', '.join(track['playlists']))
        for key in self.rows.keys() - rows.keys():
            self.tree.delete(key)
        for key, values in rows.items():
            if key not in self.rows:
                self.tree.insert('', 'end', iid=key, values=values)
            elif self.rows[key] != values:
                self.tree.item(key, values=values)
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
        available = not (self.starting or self.closed or self.closing)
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
                                 self.application.get() == AUTOMATIC)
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
        window = self.tk.Toplevel(self.window)
        window.title('Review Overnight Upgrades')
        window.geometry('780x470')
        rows = [t for t in self.state['tracks'] if t['status'] in ('review', 'upgraded')]
        listing = self.tk.Listbox(window, exportselection=False)
        listing.pack(fill='both', expand=True, padx=8, pady=8)
        for track in rows:
            item = track['item']
            listing.insert('end', f'{item["artist"]} – {item["title"]} · {STATUS[track["status"]]}')
        detail = self.tk.StringVar(value='Select a track. You can audition the MP3 in its staging folder.')
        self.ttk.Label(window, textvariable=detail, wraplength=740).pack(anchor='w', padx=8, pady=8)
        def picked():
            index = listing.curselection()
            return rows[index[0]] if index else None
        def show(_event):
            track = picked()
            if track:
                verified = track['verified']
                detail.set(f'{quality(verified["original"])} → {quality(verified["replacement"])}\n'
                           f'{verified["quality"]}\n{verified.get("alignment", "")}\n{track["path"]}')
        listing.bind('<<ListboxSelect>>', show)
        def open_staging():
            track = picked()
            if track:
                self.controller.send('open', Path(track['verified']['staged']).parent)
        def mutate(action):
            track = picked()
            if not track:
                return
            if action == 'apply' and track['status'] != 'review' or action == 'rollback' and track['status'] != 'upgraded':
                return
            if action == 'apply' and track['verified'].get('improved') is False:
                detail.set(track['verified']['alignment'])
                return
            prompt = ('Replace the original at its existing path? Confirm the recording and check cues in your DJ app. '
                      'The original will be backed up.' if action == 'apply' else
                      'Restore the original MP3 from its rollback copy?')
            if not self.can_run():
                detail.set('Finish the current download before applying or rolling back an upgrade')
                return
            if self.messagebox.askyesno('Overnight Quality Upgrade', prompt, parent=window):
                self.starting = True
                self.controller.send(action, track['id'])
                window.destroy()
        controls = self.ttk.Frame(window)
        controls.pack(pady=8)
        for label, command in (('Open Staging Folder', open_staging), ('Apply Upgrade', lambda: mutate('apply')),
                               ('Rollback', lambda: mutate('rollback'))):
            self.ttk.Button(controls, text=label, command=command).pack(side='left', padx=4)
        track = self.selected_track()
        for index, row in enumerate(rows):
            if track and row['id'] == track['id']:
                listing.selection_set(index)
                show(None)
                break
