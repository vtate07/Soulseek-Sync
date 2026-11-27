"""Tk window for the read-only playlist download comparison."""

from dataclasses import dataclass
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import threading
import time

import playlist_downloads as audit
import playlist_download_sources as sources
from library_filenames import AUDIO, fingerprint
from youtube_extended_gui import edit_spotify_client_id

SAVED, SINGLE, URL, IMPORT = 'Saved Playlist', 'Single Song', 'Playlist URL', 'Imported Track List'
SCOPE_FOLDER, SCOPE_LIBRARY = 'Selected folder', 'Full music library'


@dataclass
class Comparison:
    key: str
    snapshot: sources.Snapshot
    scan: audit.Scan
    rows: list
    source_change: str
    single: bool
    aliases: dict


class PlaylistDownloads:
    def __init__(self, app):
        self.app = app
        self.tk, self.ttk = tk, ttk = app.tk, app.ttk
        self.window = window = tk.Toplevel(app.root)
        window.title('Check Playlist Downloads')
        window.geometry('1180x755')
        window.minsize(880, 630)
        window.protocol('WM_DELETE_WINDOW', self.close)
        window.bind('<Destroy>', self._destroyed)
        self.store = audit.AuditStore(app.engine.DATA / 'playlist-download-checks.sqlite3')
        self.library = Path(app.engine.config_load()['output_dir']).expanduser()
        self.result = None
        self.running = None
        self.messages = queue.Queue()
        self.mode = tk.StringVar(value=SAVED)
        self.saved = tk.StringVar(value=app.playlist.get())
        self.artist, self.title, self.track_url = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self.url, self.imported, self.folder = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self.scope = tk.StringVar(value=SCOPE_FOLDER)
        self.status = tk.StringVar(value='Choose a source and a download folder.')
        self.counts = tk.StringVar()
        self.filter = tk.StringVar(value='All')
        self.selected_key = None
        self.visible = {}
        self.details_files = {}
        frame = ttk.Frame(window, padding=12)
        frame.pack(fill='both', expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(5, weight=1)

        source = ttk.Frame(frame)
        source.grid(row=0, column=0, sticky='ew')
        ttk.Label(source, text='Source').pack(side='left', padx=(0, 8))
        mode_picker = ttk.Combobox(source, textvariable=self.mode, values=(SAVED, SINGLE, URL, IMPORT),
                                   state='readonly', width=21)
        mode_picker.pack(side='left')
        mode_picker.bind('<<ComboboxSelected>>', self._mode_changed)
        ttk.Button(source, text='Spotify Client ID…', command=self._spotify_settings).pack(side='right')

        source_inputs = ttk.Frame(frame)
        source_inputs.grid(row=1, column=0, sticky='ew', pady=(6, 0))
        source_inputs.columnconfigure(0, weight=1)
        self.inputs = {name: ttk.Frame(source_inputs) for name in (SAVED, SINGLE, URL, IMPORT)}
        self.saved_picker = ttk.Combobox(self.inputs[SAVED], textvariable=self.saved, state='readonly')
        self.saved_picker.pack(fill='x', expand=True)
        self.saved_picker.bind('<<ComboboxSelected>>', self._saved_changed)
        single_input = self.inputs[SINGLE]
        for label, variable, width in [('Artist', self.artist, 18), ('Title', self.title, 26),
                                       ('or Track URL', self.track_url, 24)]:
            ttk.Label(single_input, text=label).pack(side='left', padx=(0, 6))
            ttk.Entry(single_input, textvariable=variable, width=width).pack(side='left', fill='x', expand=True,
                                                                            padx=(0, 10))
        ttk.Label(self.inputs[URL], text='Spotify, YouTube, or SoundCloud URL').pack(side='left', padx=(0, 8))
        url_entry = ttk.Entry(self.inputs[URL], textvariable=self.url)
        url_entry.pack(side='left', fill='x', expand=True)
        url_entry.bind('<FocusOut>', self._url_changed)
        ttk.Entry(self.inputs[IMPORT], textvariable=self.imported, state='readonly').pack(side='left', fill='x', expand=True)
        ttk.Button(self.inputs[IMPORT], text='Choose M3U/CSV…', command=self._browse_import).pack(side='left', padx=(8, 0))

        target = ttk.Frame(frame)
        target.grid(row=2, column=0, sticky='ew', pady=6)
        ttk.Label(target, text='Download folder').pack(side='left', padx=(0, 8))
        ttk.Entry(target, textvariable=self.folder).pack(side='left', fill='x', expand=True)
        ttk.Button(target, text='Browse…', command=self._browse_folder).pack(side='left', padx=6)
        ttk.Combobox(target, textvariable=self.scope, values=(SCOPE_FOLDER, SCOPE_LIBRARY), state='readonly',
                     width=19).pack(side='left', padx=(0, 6))
        self.check_button = ttk.Button(target, text='Check Playlist', command=self.check)
        self.check_button.pack(side='left')
        self.cancel_button = ttk.Button(target, text='Cancel', command=self.cancel, state='disabled')
        self.cancel_button.pack(side='left', padx=(6, 0))

        status_line = ttk.Frame(frame)
        status_line.grid(row=3, column=0, sticky='ew', pady=(0, 4))
        self.progress = ttk.Progressbar(status_line, mode='indeterminate', length=105)
        ttk.Label(status_line, textvariable=self.status, wraplength=960).pack(side='left', fill='x', expand=True)
        toolbar = ttk.Frame(frame)
        toolbar.grid(row=4, column=0, sticky='ew', pady=(0, 5))
        ttk.Label(toolbar, textvariable=self.counts).pack(side='left')
        ttk.Label(toolbar, text='Show').pack(side='right', padx=6)
        filters = ttk.Combobox(toolbar, textvariable=self.filter, state='readonly', width=16,
                               values=('All', *audit.STATUSES[:-1], 'Extra Files'))
        filters.pack(side='right')
        filters.bind('<<ComboboxSelected>>', lambda _: self._render())

        self.tree = self._table(frame, 5, 13, (
            ('status', 'Status', 115), ('position', '#', 43), ('artist', 'Playlist artist', 130),
            ('title', 'Playlist title / version', 198), ('filename', 'Downloaded filename', 172),
            ('local', 'Detected local artist / title / version', 222), ('reason', 'Reason', 240),
            ('path', 'Local path', 375)), horizontal=True)
        self.tree.bind('<<TreeviewSelect>>', self._show_details)

        details = ttk.Frame(frame)
        details.grid(row=6, column=0, sticky='ew', pady=(7, 4))
        details.columnconfigure(0, weight=1, uniform='detail')
        details.columnconfigure(1, weight=2, uniform='detail')
        left = ttk.Frame(details)
        left.grid(row=0, column=0, sticky='nsew', padx=(0, 8))
        ttk.Label(left, text='Playlist entry').pack(anchor='w')
        self.detail = tk.Text(left, height=4, width=28, wrap='word', state='disabled', relief='flat')
        text_scroll = ttk.Scrollbar(left, command=self.detail.yview)
        self.detail.configure(yscrollcommand=text_scroll.set)
        text_scroll.pack(side='right', fill='y')
        self.detail.pack(side='left', fill='both', expand=True)
        right = ttk.Frame(details)
        right.grid(row=0, column=1, sticky='nsew')
        right.columnconfigure(0, weight=1)
        ttk.Label(right, text='Local candidates').grid(row=0, column=0, sticky='w')
        self.candidates = self._table(right, 1, 3, (
            ('name', 'File', 190), ('identity', 'Detected identity', 210), ('reason', 'Evidence and reason', 265)),
            horizontal=True, stretch=True)
        self.candidates.bind('<<TreeviewSelect>>', self._candidate_changed)
        self.candidates.bind('<Double-1>', lambda _: self._reveal())
        self.candidate_path = tk.StringVar()
        ttk.Entry(right, state='readonly', textvariable=self.candidate_path).grid(row=2, column=0, sticky='ew')

        actions = ttk.Frame(frame)
        actions.grid(row=7, column=0, sticky='ew')
        self.open_button = ttk.Button(actions, text='Show in Finder' if sys.platform == 'darwin' else 'Show File',
                                      command=self._reveal)
        self.confirm_button = ttk.Button(actions, text='Confirm Match', command=lambda: self._decide(True))
        self.reject_button = ttk.Button(actions, text='Reject Match', command=lambda: self._decide(False))
        self.choose_button = ttk.Button(actions, text='Choose Local File…', command=self._choose_file)
        for button in (self.open_button, self.confirm_button, self.reject_button, self.choose_button):
            button.pack(side='left', padx=(0, 5))
        self.send_button = ttk.Button(actions, text='Review Missing in Downloader', command=self._send_missing)
        self.send_button.pack(side='right')
        reports = ttk.Frame(frame)
        reports.grid(row=8, column=0, sticky='ew', pady=(5, 0))
        self.folder_button = ttk.Button(reports, text='Open Download Folder', command=self._open_folder)
        self.csv_button = ttk.Button(reports, text='Export CSV…', command=lambda: self._export('csv'))
        self.save_button = ttk.Button(reports, text='Save Results…', command=lambda: self._export('json'))
        self.folder_button.pack(side='left')
        self.save_button.pack(side='right')
        self.csv_button.pack(side='right', padx=(0, 5))
        self.refresh_sources()
        self._mode_changed()
        self._states()
        self.poll_id = window.after(60, self._poll)

    def _table(self, parent, row, height, columns, *, horizontal=False, stretch=False):
        frame = self.ttk.Frame(parent)
        frame.grid(row=row, column=0, sticky='nsew')
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        tree = self.ttk.Treeview(frame, columns=tuple(key for key, _, _ in columns), show='headings',
                                 height=height, selectmode='browse')
        for key, name, width in columns:
            tree.heading(key, text=name)
            tree.column(key, width=width, minwidth=40, stretch=stretch)
        vertical = self.ttk.Scrollbar(frame, command=tree.yview)
        tree.configure(yscrollcommand=vertical.set)
        tree.grid(row=0, column=0, sticky='nsew')
        vertical.grid(row=0, column=1, sticky='ns')
        if horizontal:
            bar = self.ttk.Scrollbar(frame, orient='horizontal', command=tree.xview)
            tree.configure(xscrollcommand=bar.set)
            bar.grid(row=1, column=0, sticky='ew')
        return tree

    def refresh_sources(self):
        settings = self.app.engine.config_load()
        self.library = Path(settings['output_dir']).expanduser()
        self.playlists = {item['name']: item for item in settings.get('playlists', ())}
        self.saved_picker.configure(values=list(self.playlists))
        if self.saved.get() not in self.playlists:
            self.saved.set(next(iter(self.playlists), ''))

    def _mode_changed(self, _=None):
        for frame in self.inputs.values():
            frame.grid_remove()
        self.inputs[self.mode.get()].grid(row=0, column=0, sticky='ew')
        self.selected_key = None
        if self.mode.get() == SAVED:
            self._saved_changed()
        elif self.mode.get() == URL:
            self.folder.set('')
            self._url_changed()
        elif self.mode.get() == IMPORT:
            self._import_folder()
        else:
            self.folder.set(str(self.library))

    def _error(self, error):
        self.app.messagebox.showerror('Check Playlist Downloads', str(error), parent=self.window)

    def _saved_changed(self, _=None):
        playlist = self.playlists.get(self.saved.get())
        if not playlist:
            self.folder.set('')
            return
        try:
            folder = audit.saved_folder(playlist, self.library, self.store, self.app.engine.DATABASE, self.app.engine.slug)
            self.selected_key = sources.playlist_source(playlist['url'])[1]
            self.folder.set(str(folder))
        except (ValueError, OSError, sqlite3.Error) as error:
            self.folder.set('')
            self.status.set(str(error))

    def _url_changed(self, _=None):
        if self.mode.get() != URL or not self.url.get().strip():
            return
        try:
            _, key = sources.playlist_source(self.url.get())
            if key != self.selected_key:
                remembered = self.store.folder(key)
                if remembered or self.selected_key:
                    self.folder.set(str(remembered or ''))
                self.selected_key = key
        except (ValueError, OSError, sqlite3.Error):
            return  # The Check action reports invalid or inaccessible sources.

    def _import_folder(self):
        path = self.imported.get()
        self.selected_key = 'import:' + path if path else None
        self.folder.set(str(self.store.folder(self.selected_key) or '') if path else '')

    def _browse_import(self):
        path = self.app.filedialog.askopenfilename(parent=self.window, title='Import Playlist Tracks',
                                                    filetypes=[('Track lists', '*.csv *.m3u *.m3u8')])
        if path:
            try:
                self.imported.set(str(Path(path).resolve()))
                self._import_folder()
            except (OSError, sqlite3.Error) as error:
                self._error(error)

    def _browse_folder(self):
        current = Path(self.folder.get() or self.library).expanduser()
        path = self.app.filedialog.askdirectory(parent=self.window, initialdir=str(current) if current.is_dir() else None,
                                                 mustexist=True, title='Choose Download Folder')
        if path:
            self.folder.set(path)
            if self.selected_key:
                try:
                    self.store.save_folder(self.selected_key, Path(path).resolve())
                except (OSError, sqlite3.Error) as error:
                    self._error(error)
        self._states()

    def _spotify_settings(self):
        try:
            edit_spotify_client_id(self.app.engine, self.window)
        except (OSError, ValueError) as error:
            self._error(error)

    def check(self):
        if self.running:
            return
        try:
            self._url_changed()
            mode = self.mode.get()
            settings = self.app.engine.config_load()
            root = Path(settings['output_dir']).expanduser()
            folder = Path(self.folder.get()) if self.folder.get().strip() else None
            full = self.scope.get() == SCOPE_LIBRARY
            engine = self.app.engine
            if not full and (folder is None or not folder.expanduser().is_dir()):
                raise ValueError('Choose an existing download folder or select Full music library.')
            if mode in (SAVED, URL):
                playlist = self.playlists.get(self.saved.get()) if mode == SAVED else {'url': self.url.get().strip()}
                if not playlist:
                    raise ValueError('Choose a saved playlist.')
                url = playlist['url']
                _, key = sources.playlist_source(url)

                def load(cancel, progress):
                    return sources.read_playlist(url, engine, settings, cancel, progress)

            elif mode == IMPORT:
                if not self.imported.get():
                    raise ValueError('Choose a CSV, M3U, or M3U8 track list.')
                path = Path(self.imported.get())
                key = 'import:' + str(path)

                def load(cancel, progress):
                    return sources.import_tracks(path)

            else:
                artist, title, url = self.artist.get(), self.title.get(), self.track_url.get().strip()
                key = 'single:' + (sources.track_source(url, engine)[1] if url else 'text')

                def load(cancel, progress):
                    return sources.read_single(artist, title, url, engine, settings, cancel)

            def work(cancel, progress):
                if folder and mode != SINGLE:
                    self.store.save_folder(key, folder.expanduser().resolve())
                snapshot = load(cancel, progress)
                scan = audit.scan_library(root, folder, full, self.store, engine.DATABASE, cancel, progress)
                aliases = settings.get('artist_aliases') or {}
                rows = audit.compare(snapshot, scan, self.store.decisions(key), aliases=aliases,
                                     include_extras=mode != SINGLE, progress=progress)
                self.app.runtime.check_cancelled()
                changed = 'Single song' if mode == SINGLE else self.store.save_listing(key, snapshot)
                return Comparison(key, snapshot, scan, rows, changed, mode == SINGLE, aliases)

            self.result = None
            self.counts.set('')
            self._render()
            self._start_worker(work, settings.get('tools', {}))
        except (OSError, ValueError, sqlite3.Error) as error:
            self._error(error)

    def _start_worker(self, work, tools=None):
        self.running = cancel = threading.Event()
        self.progress.pack(side='right', padx=(6, 0))
        self.progress.start(80)
        self.status.set('Starting comparison…')
        self._states()

        def run():
            last = 0

            def progress(message):
                nonlocal last
                now = time.monotonic()
                if now - last >= .09:
                    self.messages.put(('progress', message))
                    last = now

            try:
                with self.app.runtime.use_cancellation(cancel.is_set), self.app.runtime.use_tools(tools or {}):
                    result = work(cancel, progress)
                    self.app.runtime.check_cancelled()
                self.messages.put(('result', result))
            except KeyboardInterrupt:
                self.messages.put(('canceled', 'Comparison canceled.'))
            except Exception as error:
                self.messages.put(('canceled', 'Comparison canceled.') if cancel.is_set() else ('error', str(error)))

        threading.Thread(target=run, daemon=True).start()

    def _poll(self):
        while True:
            try:
                kind, value = self.messages.get_nowait()
            except queue.Empty:
                break
            if kind == 'progress':
                if self.running and not self.running.is_set():
                    self.status.set(value)
                continue
            if kind == 'action_error':
                self._error(value)
                continue
            self.running = None
            self.progress.stop()
            self.progress.pack_forget()
            if kind == 'result':
                self.result = value
                counts = audit.summary(value.rows)
                self.counts.set('   ·   '.join(f'{status} {count:,}' for status, count in counts.items()))
                text = [value.snapshot.title, value.source_change, *value.snapshot.warnings, *value.scan.warnings]
                if value.scan.full and value.scan.folder and not value.scan.folder.is_relative_to(value.scan.root):
                    text.append('The download folder is outside the selected library scope.')
                self.status.set(' · '.join(text))
                self.check_button.configure(text='Recheck Playlist')
                self._render()
            else:
                self.status.set(value)
            self._states()
        self.poll_id = self.window.after(60, self._poll)

    def _render(self):
        children = self.tree.get_children()
        previous = self.tree.selection()
        self.tree.delete(*children)
        self.visible.clear()
        status = self.filter.get()
        status = audit.EXTRA if status == 'Extra Files' else status
        if self.result:
            for index, row in enumerate(self.result.rows):
                if status != 'All' and status != row.status:
                    continue
                fields = audit.row_fields(row)
                title = fields['playlist_title'] or fields['original_title']
                if fields['playlist_version'] and fields['playlist_version'].casefold() not in title.casefold():
                    title = f"{title} [{fields['playlist_version']}]"
                iid = str(index)
                self.visible[iid] = row
                self.tree.insert('', 'end', iid=iid, values=(row.status, fields['position'], fields['playlist_artist'],
                                 title, fields['filename'], self._identity(row.local), row.reason, fields['path']))
        if previous and previous[0] in self.visible:
            self.tree.selection_set(previous[0])
            self.tree.see(previous[0])
        elif self.visible:
            self.tree.selection_set(next(iter(self.visible)))
        self._show_details()

    @staticmethod
    def _identity(evidence):
        if not evidence:
            return ''
        title = evidence.title
        version = ' / '.join(evidence.versions)
        if version and version.casefold() not in title.casefold():
            title = f'{title} [{version}]'
        return ' — '.join(filter(None, (evidence.artist, title)))

    def _row(self):
        return next((self.visible.get(key) for key in self.tree.selection()), None)

    def _show_details(self, _=None):
        row = self._row()
        self.candidates.delete(*self.candidates.get_children())
        self.details_files.clear()
        text = ''
        if row:
            track = row.track or {}
            title = track.get('original_title') or track.get('title', '')
            artist = track.get('original_artist') or track.get('artist', '')
            duration = sources.seconds(track.get('seconds'))
            label = ' — '.join(filter(None, (artist, title)))
            runtime = f' · {duration / 60:.0f} min' if duration >= 3600 else (
                f' · {int(duration) // 60}:{int(duration) % 60:02d}' if duration else '')
            text = '\n'.join(filter(None, (label + runtime, track.get('source_url', ''), row.reason)))
            for index, candidate in enumerate(row.candidates):
                iid = str(index)
                self.details_files[iid] = candidate.file
                location = (' · elsewhere' if self.result and not self.result.scan.full and
                            not audit._local_to(candidate.file, self.result.scan.folder) else '')
                self.candidates.insert('', 'end', iid=iid, values=(candidate.file.path.name + location,
                                       self._identity(candidate.evidence), candidate.reason))
                if candidate is row.best:
                    self.candidates.selection_set(iid)
            if row.extra:
                self.details_files['extra'] = row.extra
                self.candidates.insert('', 'end', iid='extra', values=(row.extra.path.name,
                                       self._identity(row.extra.detail), str(row.extra.path)))
                self.candidates.selection_set('extra')
        self.detail.configure(state='normal')
        self.detail.delete('1.0', 'end')
        self.detail.insert('1.0', text)
        self.detail.configure(state='disabled')
        self._candidate_changed()

    def _selected_file(self):
        return next((self.details_files.get(key) for key in self.candidates.selection()), None)

    def _candidate_changed(self, _=None):
        file = self._selected_file()
        self.candidate_path.set(str(file.path) if file else '')
        self._states()

    def _states(self):
        row, file = self._row(), self._selected_file()
        idle = not self.running
        can_choose = idle and bool(row and row.track)
        for button, enabled in ((self.check_button, idle), (self.cancel_button, not idle),
                                (self.open_button, bool(file)), (self.choose_button, can_choose),
                                (self.confirm_button, can_choose and bool(file)),
                                (self.reject_button, can_choose and bool(file)),
                                (self.csv_button, idle and bool(self.result)),
                                (self.save_button, idle and bool(self.result)),
                                (self.send_button, idle and row and row.status == audit.MISSING and
                                 row.track.get('artist') and row.track.get('title'))):
            button.configure(state='normal' if enabled else 'disabled')

    def _decision(self, file, confirm):
        row, result = self._row(), self.result
        if self.running or not row or not row.track or not result or not file:
            return
        try:
            if file.path.is_symlink() or ':'.join(map(str, fingerprint(file.path))) != file.fingerprint:
                raise ValueError('The file changed since it was scanned. Recheck the playlist before reviewing it.')
        except (ValueError, OSError) as error:
            self._error(error)
            return

        def work(cancel, progress):
            self.store.decide(result.key, audit.track_key(row.track), file.fingerprint, confirm)
            rows = audit.compare(result.snapshot, result.scan, self.store.decisions(result.key),
                                 aliases=result.aliases, include_extras=not result.single, progress=progress)
            return Comparison(result.key, result.snapshot, result.scan, rows, result.source_change, result.single,
                              result.aliases)

        self._start_worker(work)

    def _decide(self, confirm):
        self._decision(self._selected_file(), confirm)

    def _choose_file(self):
        if not self.result:
            return
        path = self.app.filedialog.askopenfilename(parent=self.window, title='Confirm Another Local File',
                                                    initialdir=str(self.result.scan.folder or self.result.scan.root),
                                                    filetypes=[('Audio files', ' '.join('*' + ext for ext in sorted(AUDIO)))])
        if path:
            file = next((file for file in self.result.scan.files if file.path == Path(path).resolve()), None)
            if file:
                self._decision(file, True)
            else:
                self._error('This file is outside the scanned scope or was added after the check. Choose its folder and recheck.')

    def _launch(self, action):
        def run():
            try:
                action()
            except (OSError, subprocess.SubprocessError) as error:
                self.messages.put(('action_error', str(error)))

        threading.Thread(target=run, daemon=True).start()

    def _reveal(self):
        file = self._selected_file()
        if file:
            if sys.platform == 'darwin':
                self._launch(lambda: subprocess.run(['open', '-R', str(file.path)], check=True, timeout=10))
            else:
                self._launch(lambda: self.app.runtime.open_folder(file.path.parent))

    def _open_folder(self):
        folder = self.result.scan.folder if self.result else None
        folder = folder or Path(self.folder.get() or self.library).expanduser()
        if not folder.is_dir():
            self._error('The download folder is unavailable.')
            return
        self._launch(lambda: self.app.runtime.open_folder(folder))

    def _export(self, extension):
        if not self.result:
            return
        path = self.app.filedialog.asksaveasfilename(parent=self.window, defaultextension='.' + extension,
                                                     filetypes=[(extension.upper(), '*.' + extension)],
                                                     initialfile='playlist-download-check.' + extension)
        if not path:
            return
        try:
            path = Path(path)
            if path.suffix.casefold() != '.' + extension:
                raise ValueError(f'Save the report as a .{extension} file.')
            if extension == 'csv':
                audit.export_csv(path, self.result.rows)
            else:
                audit.save_results(path, self.result.snapshot, self.result.scan, self.result.rows,
                                   self.result.source_change)
            self.status.set('Saved ' + str(path))
        except (OSError, ValueError) as error:
            self._error(error)

    def _send_missing(self):
        row, app = self._row(), self.app
        if not (row and row.status == audit.MISSING) or app.worker.busy:
            if app.worker.busy:
                self._error('Finish the active download before opening this track in the downloader.')
            return
        track = row.track
        uri = track.get('uri') or ''
        source = (track.get('source_url') or uri) if uri and not uri.startswith('https://open.spotify.com/') else ''
        if not source:
            source = track['artist'] + ' - ' + track['title']
        app.mode.set(SINGLE)
        app._mode_changed()
        folder = str(self.result.scan.folder or self.result.scan.root)
        app.single_playlist.set('Custom folder')
        app.folders[SINGLE] = folder
        app._set_folder(folder)
        app.source.set(source)
        app._states()
        app.root.deiconify()
        app.root.lift()

    def cancel(self):
        if self.running:
            self.running.set()
            self.status.set('Canceling comparison…')
            self.cancel_button.configure(state='disabled')

    def close(self):
        self.cancel()
        self.window.after_cancel(self.poll_id)
        self.window.destroy()

    def _destroyed(self, event):
        if event.widget is self.window and self.running:
            self.running.set()
