"""Tk dashboard for Overnight Quality Upgrade. Tk stays on the GUI thread."""
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
import threading
import time

import overnight_audio as audio
from overnight_backend import SockseekDaemon
from overnight_upgrade import Scheduler, Settings, Store, create_session
import soulseek_dj_sync as sync


FIELDS = (
    ('hours', 'Session hours', float), ('queued', 'Queued tracks', int),
    ('active', 'Active downloads', int), ('per_peer', 'Requests per peer', int),
    ('tolerance', 'Shorter tolerance (s)', float), ('monitor', 'Queue poll (min)', float),
    ('reevaluate', 'Reevaluate (min)', float), ('retry', 'Search retry (min)', float),
    ('inactivity', 'Inactivity (min)', float), ('switch_fraction', 'Switch improvement (%)', float),
    ('switch_seconds', 'Minimum time saved (min)', float),
)
MINUTE_FIELDS = {'monitor', 'reevaluate', 'retry', 'inactivity', 'switch_seconds'}


def duration(seconds):
    if seconds is None:
        return 'Unknown'
    seconds = max(0, round(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f'{hours}h {minutes}m' if hours else f'{minutes}m {seconds:02d}s'


def quality(meta):
    if not meta:
        return 'Unknown'
    cutoff = meta.get('cutoff_hz')
    return f'{meta["codec"].upper()} {meta["kbps"]:.0f} kbps' + (f' / {cutoff / 1000:.1f} kHz' if cutoff else '')


def track_values(track):
    op = track.get('transfer') or {}
    item, verified = track['item'], track.get('verified', {})
    retry = track.get('next_search')
    size = op.get('candidate', {}).get('size')
    received = op.get('sample_bytes', op.get('bytes', 0))
    progress = f'{100 * min(received, size) / size:.0f}%' if size else ('Unknown' if op else '')
    position = op.get('position')
    rating = track.get('estimate')
    eta = duration(rating['total']) if rating and rating['wait'] is not None and rating['transfer'] is not None else 'Unknown'
    if track['status'] == 'downloading' and size and op.get('speed'):
        eta = duration((size - received) / op['speed'])
    return (f'{item["artist"]} – {item["title"]}',
            'YouTube · ' + quality(verified.get('original') or track.get('original')),
            quality(verified.get('replacement')) if verified else 'MP3 320 kbps + spectral gain',
            'Awaiting approval' if track['status'] == 'review' else track['status'].capitalize(),
            op.get('peer', ''), (position if position is not None else 'Unknown') if op else '',
            duration(rating['wait']) if rating else '', eta if op else '',
            f'{size / 1048576:.1f} MiB' if size else '',
            f'{op["speed"] / 1024:.0f} KiB/s' if op.get('speed') else '',
            progress, len(track['attempts']),
            datetime.fromtimestamp(retry).strftime('%H:%M') if retry and track['status'] in ('pending', 'searching', 'paused') else '',
            track['reason'])


class Controller:
    def __init__(self, cfg, *, store=None, discover=audio.eligible_tracks, scheduler=Scheduler):
        self.commands, self.events = Queue(), Queue()
        self.thread = threading.Thread(target=self.run, args=(cfg, store, discover, scheduler),
                                       name='overnight-scheduler', daemon=True)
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
                    # Keep unresolved, already verified originals out of new sessions.
                    staged = set()
                    for session_id, _, _ in store.list_sessions():
                        try:
                            saved = store.latest(session_id)
                        except ValueError:
                            continue
                        staged.update(t['path'] for t in saved['tracks'] if t['status'] == 'upgraded' or
                                      (t['status'] == 'review' and Path(t['verified']['staged']).is_file()))
                    self.events.put(('catalog', ([t for t in tracks if t['path'] not in staged],
                                                  list(store.list_sessions()))))
                catalog()
                try:
                    latest = store.latest()
                except ValueError as exc:
                    self.events.put(('error', str(exc)))
                    latest = None
                if latest and latest['mode'] != 'ended':
                    scheduler = scheduler_type(store, latest, cfg)
                    scheduler.pause()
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
                            if name == 'start':
                                tracks, scope, settings, endpoint, eligible_count = args
                                sync.need_tools('ffmpeg', 'ffprobe')
                                SockseekDaemon(endpoint).identity()
                                state = create_session(tracks, scope, settings, endpoint, time.time(),
                                                       eligible_count=eligible_count)
                            elif name == 'load':
                                state = store.latest(args[0])
                                if not state:
                                    raise ValueError('The saved session is unavailable')
                            else:
                                state = None
                            if scheduler:
                                scheduler.close()
                            scheduler = scheduler_type(store, state, cfg) if state else None
                            if name == 'load':
                                scheduler.pause()
                            catalog()
                            self.events.put(('snapshot', scheduler.snapshot() if scheduler else None))
                        elif name == 'shutdown':
                            shutdown = time.monotonic() + 10
                            if scheduler:
                                scheduler.stop()
                        elif name == 'open':
                            sync.runtime.open_folder(args[0])
                        elif name and scheduler:
                            if name in ('resume', 'pause', 'stop'):
                                getattr(scheduler, name)()
                            elif name == 'report':
                                path = scheduler.report()
                                self.events.put(('message', f'Report saved to {path}'))
                            else:
                                scheduler.command(name, *args)
                        if scheduler and (name or (scheduler.state['mode'] != 'ended' and time.monotonic() >= next_tick)):
                            scheduler.tick()
                            self.events.put(('snapshot', scheduler.snapshot()))
                            next_tick = time.monotonic() + 1
                    except Exception as exc:
                        self.events.put(('error', str(exc)))
                        next_tick = time.monotonic() + 5
                    if shutdown and (not scheduler or scheduler.state['mode'] == 'ended'
                                     or time.monotonic() >= shutdown):
                        return
        except Exception as exc:
            self.events.put(('error', str(exc)))
        finally:
            if scheduler:
                scheduler.close()
            self.events.put(('closed', None))


class OvernightWindow:
    def __init__(self, root, tk, ttk, messagebox, cfg, *, can_run=lambda: True):
        self.tk, self.ttk, self.messagebox = tk, ttk, messagebox
        self.window = tk.Toplevel(root)
        self.window.title('Overnight Quality Upgrade')
        self.window.geometry('1120x740')
        self.window.minsize(820, 540)
        self.window.protocol('WM_DELETE_WINDOW', self.window.withdraw)
        self.closing = False
        self.can_run = can_run
        self.starting = False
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
        self.history = ttk.Combobox(top, width=30, state='readonly')
        self.history.pack(side='left', padx=6)
        self.load = ttk.Button(top, text='Load Session', command=self.load_session)
        self.load.pack(side='left')
        self.new = ttk.Button(top, text='New Session', command=lambda: self.controller.send('new'))
        self.new.pack(side='left', padx=6)
        self.banner = tk.StringVar(value='Reading download history…')
        ttk.Label(top, textvariable=self.banner, wraplength=640).pack(side='left', padx=6)

        self.setup = ttk.Frame(body)
        self.setup.pack(fill='x', pady=6)
        selection = ttk.LabelFrame(self.setup, text='Playlist scope', padding=6)
        selection.pack(side='left', fill='y')
        self.all_tracks = tk.BooleanVar(value=True)
        ttk.Checkbutton(selection, text='All eligible tracks', variable=self.all_tracks,
                        command=self.refresh_eligible).pack(anchor='w')
        self.scope = tk.Listbox(selection, height=5, width=24, selectmode='extended', exportselection=False)
        self.scope.pack(fill='both', expand=True)
        self.scope.bind('<<ListboxSelect>>', self.refresh_eligible)
        options = ttk.LabelFrame(self.setup, text='Session settings', padding=6)
        options.pack(side='left', fill='both', expand=True, padx=(8, 0))
        defaults = asdict(Settings())
        self.fields = {}
        for index, (key, label, _) in enumerate(FIELDS):
            col, row = divmod(index, 4)
            value = defaults[key] / 60 if key in MINUTE_FIELDS else defaults[key]
            if key == 'switch_fraction':
                value *= 100
            self.fields[key] = tk.StringVar(value=str(value))
            ttk.Label(options, text=label).grid(row=row, column=col * 2, sticky='w')
            ttk.Entry(options, width=7, textvariable=self.fields[key]).grid(row=row, column=col * 2 + 1, padx=(4, 12))
        self.endpoint = tk.StringVar(value='http://127.0.0.1:5030')
        ttk.Label(options, text='Sockseek daemon').grid(row=4, column=0, sticky='w')
        ttk.Entry(options, textvariable=self.endpoint, width=25).grid(row=4, column=1, columnspan=3, sticky='w')
        self.application = tk.StringVar(value='Review before replacing')
        ttk.Combobox(options, state='readonly', width=28, textvariable=self.application,
                     values=('Review before replacing', 'Automatically apply safe upgrades')).grid(
                         row=5, column=0, columnspan=2, sticky='w')
        self.finish_active = tk.BooleanVar(value=True)
        ttk.Checkbutton(options, text='Finish active downloads at session end', variable=self.finish_active).grid(
            row=5, column=2, columnspan=4, sticky='w')

        buttons = ttk.Frame(body)
        buttons.pack(fill='x', pady=6)
        self.buttons = {}
        for label, command in (
                ('Start', self.start), ('Pause', lambda: self.controller.send('pause')),
                ('Resume', self.resume), ('Stop', lambda: self.controller.send('stop')),
                ('Review Upgrades', self.review), ('Candidates', self.candidates),
                ('Cancel Track', self.cancel_track), ('Save Report', lambda: self.controller.send('report')),
                ('Reports Folder', lambda: self.controller.send('open', sync.REPORT_DIR))):
            button = ttk.Button(buttons, text=label, command=command)
            button.pack(side='left', padx=(0, 5))
            self.buttons[label] = button
        self.summary = tk.StringVar(value='')
        ttk.Label(body, textvariable=self.summary, wraplength=1080).pack(anchor='w')
        table = ttk.Frame(body)
        table.pack(fill='both', expand=True, pady=(6, 0))
        columns = ('Song', 'Existing source and quality', 'Target quality', 'Status', 'Peer', 'Position',
                   'Est. wait', 'Est. completion', 'Size', 'Actual speed', 'Progress', 'Attempts', 'Next search', 'Details')
        widths = (235, 175, 170, 115, 110, 75, 85, 105, 90, 95, 70, 70, 90, 290)
        self.tree = ttk.Treeview(table, columns=columns, show='headings', selectmode='browse')
        for col, width in zip(columns, widths):
            self.tree.heading(col, text=col)
            self.tree.column(col, width=width, stretch=False)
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
        return self.starting or bool(self.state and (self.state['mode'] != 'ended' or
                                                       any(t.get('action') and not t['action'].get('error')
                                                           for t in self.state['tracks'])))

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
                    self.starting = False
                    self.state = data
                    self.refresh()
                elif name == 'closed':
                    self.banner.set('Overnight worker closed')
                else:
                    self.starting = False
                    self.banner.set(data)
                    self.update_buttons()
        except Empty:
            pass
        self.window.after(150, self.poll)

    def set_catalog(self, tracks, sessions):
        self.catalog, self.sessions = tracks, sessions
        names = sorted({p for track in tracks for p in track['playlists']})
        previous = set(self.selected_scope())
        self.scope.delete(0, 'end')
        for index, name in enumerate(names):
            self.scope.insert('end', name)
            if name in previous:
                self.scope.selection_set(index)
        self.history.configure(values=[f'{datetime.fromtimestamp(started):%Y-%m-%d %H:%M} · {identifier[:6]}'
                                       for identifier, started, _ in sessions])
        if sessions:
            self.history.current(0)
        if not self.state:
            self.banner.set('Double-click a track to include or exclude it')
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
            self.setup.pack_forget()
            now = time.time()
            state = self.state
            tracks = state['tracks']
            counts = Counter(t['status'] for t in tracks)
            self.banner.set(state.get('backend_error') or state['mode'].capitalize())
            runtime = state.get('ended', now) - state['window_start']
            left = state['ends'] - now if state['mode'] in ('running', 'paused') else 0
            unavailable = sum(t['status'] == 'paused' and t.get('search_result', '').startswith('No matching')
                              for t in tracks)
            self.summary.set(f'{state.get("eligible_count", len(tracks))} eligible · {len(tracks)} selected · '
                             f'{counts["upgraded"]} upgraded · {counts["review"]} awaiting approval · '
                             f'{counts["downloading"]} downloading · {counts["queued"]} queued · '
                             f'{sum(bool(t.get("search")) for t in tracks)} searching · {counts["verifying"]} verifying · '
                             f'{counts["failed"]} failed · {unavailable} unavailable · {counts["paused"]} paused · '
                             f'{duration(runtime)} elapsed · {duration(left)} remaining')
            rows = {t['id']: track_values(t) for t in tracks}
        else:
            self.setup.pack(fill='x', pady=6, after=self.setup.master.winfo_children()[0])
            tracks = self.scope_tracks()
            selected = sum(t['path'] not in self.hidden_tracks for t in tracks)
            self.summary.set(f'{len(tracks)} eligible · {selected} selected')
            rows = {}
            for track in tracks:
                item, path = track['item'], track['path']
                flag = 'Excluded' if path in self.hidden_tracks else 'Included'
                rows[path] = (f'{item["artist"]} – {item["title"]}', 'YouTube fallback', 'MP3 320 kbps + spectral gain',
                              flag, '', '', '', '', '', '', '', '', '', ', '.join(track['playlists']))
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
        self.load.configure(state='disabled' if self.active or not self.sessions else 'normal')
        self.new.configure(state='normal' if mode == 'ended' else 'disabled')
        enabled = {'Start': not mode and bool(self.scope_tracks()),
                   'Pause': mode == 'running', 'Resume': mode in ('paused', 'ended') and bool(self.state and any(
                       t['status'] not in ('upgraded', 'review', 'cancelled', 'failed', 'rolled back')
                       for t in self.state['tracks'])),
                   'Stop': mode in ('running', 'paused', 'draining'),
                   'Review Upgrades': self.state and any(t['status'] in ('review', 'upgraded') for t in self.state['tracks']),
                   'Candidates': bool(track), 'Cancel Track': self.active and track.get('status') in (
                       'pending', 'searching', 'queued', 'interrupted', 'connecting', 'downloading', 'paused'),
                   'Save Report': bool(self.state), 'Reports Folder': bool(self.state and self.state.get('report'))}
        for label, button in self.buttons.items():
            button.configure(state='normal' if enabled[label] else 'disabled')

    def toggle_track(self, event):
        if self.state:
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
            settings = {}
            for key, _, convert in FIELDS:
                value = convert(self.fields[key].get())
                settings[key] = value * 60 if key in MINUTE_FIELDS else value / 100 if key == 'switch_fraction' else value
            settings = Settings(**settings, finish_active=self.finish_active.get(),
                                automatic=self.application.get() == 'Automatically apply safe upgrades')
            tracks = [t for t in self.scope_tracks() if t['path'] not in self.hidden_tracks]
            if not tracks:
                raise ValueError('Select at least one eligible track')
            scope = ['All eligible tracks'] if self.all_tracks.get() else self.selected_scope()
            self.starting = True
            self.controller.send('start', tracks, scope, settings, self.endpoint.get().strip(), len(self.scope_tracks()))
        except ValueError as exc:
            self.banner.set(str(exc))

    def resume(self):
        if self.can_run():
            self.starting = True
            self.controller.send('resume')
        else:
            self.banner.set('Finish the current download before resuming overnight work')

    def load_session(self):
        if self.starting or not self.can_run():
            return
        index = self.history.current()
        if index >= 0:
            self.starting = True
            self.controller.send('load', self.sessions[index][0])

    def cancel_track(self):
        track = self.selected_track()
        if track:
            self.controller.send('cancel', track['id'])

    def candidates(self):
        track = self.selected_track()
        if not track:
            return
        window = self.tk.Toplevel(self.window)
        window.title('Soulseek candidates')
        window.geometry('850x455')
        op = track.get('transfer', {})
        explanation = op.get('selection') or track.get('search_result') or track['reason']
        self.ttk.Label(window, text=explanation, wraplength=760).pack(anchor='w', padx=8, pady=8)
        choices = track['alternatives']
        listing = self.tk.Listbox(window, exportselection=False)
        listing.pack(fill='both', expand=True, padx=8)
        for choice in choices:
            rating = choice['estimate']
            listing.insert('end', f'{choice["peer"]} · {choice["file"]} · {rating["reason"]}')
        attempts = self.tk.StringVar(value='\n'.join(f'{a["peer"]}: {a.get("reason", a.get("result", "in progress"))}'
                                                    for a in track['attempts'][-4:]))
        self.ttk.Label(window, textvariable=attempts, wraplength=780).pack(anchor='w', padx=8, pady=8)
        def choose():
            selected = listing.curselection()
            if selected:
                self.controller.send('choose', track['id'], choices[selected[0]]['key'])
                window.destroy()
        self.ttk.Button(window, text='Use Selected Candidate', command=choose).pack(pady=6)

    def review(self):
        window = self.tk.Toplevel(self.window)
        window.title('Review Overnight Upgrades')
        window.geometry('780x470')
        rows = [t for t in self.state['tracks'] if t['status'] in ('review', 'upgraded')]
        listing = self.tk.Listbox(window, exportselection=False)
        listing.pack(fill='both', expand=True, padx=8, pady=8)
        for track in rows:
            item = track['item']
            listing.insert('end', f'{item["artist"]} – {item["title"]} · {track["status"]}')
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
