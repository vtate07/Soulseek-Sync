"""Preview, apply and undo filename-only changes."""

from dataclasses import replace
from pathlib import Path
import queue
import threading

import artwork_discovery as discovery
from artwork_search import ArtworkSearch
import artwork_tags as tags
import library_filenames as filenames


class FilenameReview:
    def __init__(self, app, initial=None):
        self.app = app
        tk, self.ttk = app.tk, app.ttk
        self.window = tk.Toplevel(app.root)
        self.window.title('Standardize Filenames')
        self.window.geometry('1130x650')
        self.window.minsize(820, 480)
        self.manifest_dir = Path(app.engine.DATA) / 'Filename Renames'
        self.search = ArtworkSearch(Path(app.engine.DATA) / 'Artwork Review')
        self.status = tk.StringVar(master=self.window, value='Choose the tracks you want to preview.')
        self.results = queue.Queue()
        self.cancel = threading.Event()
        self.databases = filenames.mixxx_databases()
        self.references = set()
        self.reference_errors = []
        self.rows = {}
        self.chosen = set()
        self.target = None
        self.busy = False

        body = self.ttk.Frame(self.window, padding=12)
        body.pack(fill='both', expand=True)
        top = self.ttk.Frame(body)
        top.pack(fill='x')
        self.button(top, 'Default Music Library', lambda: self.load(app.library_root))
        self.button(top, 'Choose Folder…', self.choose_folder)
        self.button(top, 'Choose Track…', self.choose_track)
        self.button(top, 'Locate Mixxx Database…', self.choose_mixxx)
        self.button(top, 'Undo From Manifest…', self.choose_undo)
        self.ttk.Label(body, textvariable=self.status, wraplength=1050).pack(anchor='w', pady=8)
        table = self.ttk.Frame(body)
        table.pack(fill='both', expand=True)
        self.tree = self.ttk.Treeview(table, show='headings', selectmode='extended',
                                     columns=('check', 'old', 'new', 'source', 'reference'), height=12)
        for key, label, width in (('check', 'Apply', 51), ('old', 'Current name', 300), ('new', 'Proposed name', 308),
                                   ('source', 'Identity evidence', 180), ('reference', 'Mixxx', 130)):
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width, minwidth=48, stretch=key in ('old', 'new'))
        self.tree.pack(side='left', fill='both', expand=True)
        scroll = self.ttk.Scrollbar(table, command=self.tree.yview)
        scroll.pack(side='right', fill='y')
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind('<Button-1>', self.toggle)
        self.tree.bind('<Double-Button-1>', lambda e: self.edit() if self.tree.identify_column(e.x) != '#1' else None)
        actions = self.ttk.Frame(body)
        actions.pack(fill='x', pady=(8, 0))
        self.button(actions, 'Include Highlighted', lambda: self.include(True))
        self.button(actions, 'Exclude Highlighted', lambda: self.include(False))
        self.button(actions, 'Edit Proposed Name…', self.edit)
        self.button(actions, 'Check YouTube Credits…', self.video_evidence)
        self.apply_button = self.button(actions, 'Apply Selected (0)', self.apply)
        self.controls()
        self.window.protocol('WM_DELETE_WINDOW', self.close)
        self.window.after(50, self.poll)
        if initial:
            self.load(initial)

    def button(self, frame, label, command):
        button = self.ttk.Button(frame, text=label, command=command)
        button.pack(side='left', padx=(0, 6))
        return button

    def controls(self):
        self.apply_button.configure(text=f'Apply Selected ({len(self.chosen)})')
        self.apply_button.state(['!disabled'] if self.chosen and not self.busy else ['disabled'])

    def close(self):
        if not self.busy:
            self.cancel.set()
            self.window.destroy()

    def work(self, fn, done, *, writing=False):
        self.busy = True
        self.controls()

        def run():
            try:
                self.results.put((done, fn()))
            except Exception as exc:
                self.results.put((self.status.set, str(exc)))
        threading.Thread(target=run, daemon=not writing).start()

    def poll(self):
        try:
            callback, result = self.results.get_nowait()
        except queue.Empty:
            pass
        else:
            self.busy = False
            callback(result)
            self.controls()
        self.window.after(50, self.poll)

    def choose_folder(self):
        if not self.busy:
            path = self.app.filedialog.askdirectory(parent=self.window, initialdir=self.app.library_root)
            if path:
                self.load(path)

    def choose_track(self):
        if not self.busy:
            path = self.app.filedialog.askopenfilename(parent=self.window, initialdir=self.app.library_root,
                         filetypes=[('Audio', ' '.join('*' + ext for ext in sorted(filenames.AUDIO)))])
            if path:
                self.load(path)

    def choose_mixxx(self):
        if self.busy:
            return
        path = self.app.filedialog.askopenfilename(parent=self.window,
                    filetypes=[('Mixxx database', '*.sqlite *.sqlite3 *.db'), ('All files', '*')])
        if path:
            database = Path(path).resolve()
            if database not in self.databases:
                self.databases.append(database)
            if self.target:
                self.load(self.target)
            else:
                self.status.set(f'Mixxx database added · {database.name}')

    def load(self, target):
        if self.busy:
            return
        target = Path(target).expanduser()
        if target.is_symlink() or not target.exists():
            self.status.set('Choose an existing folder or audio file.')
            return
        self.target = target = target.resolve()
        self.rows.clear()
        self.chosen.clear()
        self.tree.delete(*self.tree.get_children())
        self.status.set(f'Reading filenames and tags · {target}')

        def scan():
            refs, errors = filenames.mixxx_references(self.databases)
            rows, scan_errors = filenames.scan(target, getattr(self.app.engine, 'DATABASE', None), refs, self.cancel)
            return refs, errors, rows, scan_errors

        def ready(result):
            self.references, self.reference_errors, rows, scan_errors = result
            self.rows = {str(row.path): row for row in rows}
            for key, row in self.rows.items():
                self.tree.insert('', 'end', iid=key)
                if row.safe_default:
                    self.chosen.add(key)
                self.refresh(key)
            note = (f'{sum(row.referenced for row in rows)} referenced by Mixxx' if self.databases
                    else 'Mixxx database unavailable')
            errors = self.reference_errors + scan_errors
            self.status.set(f'{len(rows)} proposed changes · {note} · Rekordbox links require review'
                            + (f' · {len(errors)} scan errors, first: {errors[0]}' if errors else ''))
        self.work(scan, ready)

    def refresh(self, key):
        row = self.rows[key]
        reference = 'Referenced' if row.referenced else 'Unknown' if not self.databases or self.reference_errors else ''
        self.tree.item(key, values=('✓' if key in self.chosen else '□', row.path.name,
                                    row.name or 'Needs manual name', row.issue or (
                                        'Title/BPM tags' if row.name == row.path.name else row.evidence), reference))

    def include(self, yes, keys=None):
        if self.busy:
            return
        for key in keys if keys is not None else self.tree.selection():
            if yes and self.rows[key].name:
                self.chosen.add(key)
            else:
                self.chosen.discard(key)
            self.refresh(key)
        self.controls()

    def toggle(self, event):
        key = self.tree.identify_row(event.y)
        if key and self.tree.identify_column(event.x) == '#1':
            self.include(key not in self.chosen, (key,))
            return 'break'
        return None

    def edit(self):
        from tkinter import simpledialog
        selection = self.tree.selection()
        if self.busy or len(selection) != 1:
            return
        key = selection[0]
        row = self.rows[key]
        value = simpledialog.askstring('Edit Proposed Filename', f'Keep the {row.path.suffix} extension.',
                                      initialvalue=row.name or row.path.name, parent=self.window)
        if value and value.strip():
            row.name = value.strip()
            row.evidence = 'Manually edited'
            row.issue = ''
            self.include(True, [key])

    def video_evidence(self):
        from tkinter import simpledialog
        selection = self.tree.selection()
        if self.busy or len(selection) != 1:
            return
        row = self.rows[selection[0]]
        try:
            key = discovery.api_key(Path(self.app.engine.DATA) / 'YouTube Updater')
        except (OSError, ValueError) as exc:
            self.status.set(str(exc))
            return
        if not key or not self.search.cache.setting('youtube'):
            self.status.set('Enable YouTube previews and enter an API key in Artwork Review settings.')
            return
        terms = simpledialog.askstring('Check YouTube Credits', 'Search artist, title and mix.',
                                       initialvalue=Path(row.name or row.path.name).stem, parent=self.window)
        if not terms:
            return
        proposed = Path(row.name or row.path.name).stem
        artist, title = filenames.split_filename(proposed)
        track = tags.Track(row.path, row.identity, artist, title, '', '', '', False)
        self.work(lambda: self.search.video(track, key, self.cancel, query=terms), lambda videos: self.show_evidence(row, videos))

    def show_evidence(self, row, videos):
        panel = self.app.tk.Toplevel(self.window)
        panel.title('YouTube Credit Evidence')
        panel.geometry('760x370')
        text = self.app.tk.Text(panel, wrap='word', padx=12, pady=12)
        text.pack(fill='both', expand=True)
        text.insert('end', 'Compare the original title and credited artist before using Edit Proposed Name. '
                           'Channel names may identify the uploader.\n\n')
        for video in videos:
            text.insert('end', f'{video.title}\n{video.channel} · {discovery.video_url(video.id)}\n\n')
        if not videos:
            text.insert('end', 'No results.')
        text.configure(state='disabled')

    def confirm(self, count, referenced, action):
        notes = ('This can change filenames and title or BPM tags. '
                 'Mixxx or Rekordbox may rely on the current paths. Close DJ software before proceeding. ')
        if referenced:
            notes += f'{referenced} selected path(s) appear in Mixxx and may require relinking to retain cues and playlists. '
        if not self.databases or self.reference_errors:
            notes += 'Mixxx coverage is incomplete. '
        notes += 'Rekordbox references cannot be checked here. No DJ database will be edited.'
        return self.app.messagebox.askyesno(action, f'{count} file(s).\n\n{notes}', parent=self.window)

    def active_job(self):
        return self.app.worker.busy or any(window and (getattr(window, 'active', False) or
                    getattr(window, 'busy_write', False)) for window in (
                        self.app.overnight_window, self.app.youtube_window, getattr(self.app, 'artwork_window', None)))

    def apply(self):
        if self.busy or not self.chosen:
            return
        if self.active_job():
            self.status.set('Wait for the active library job first.')
            return
        refs, errors = filenames.mixxx_references(self.databases)
        self.reference_errors = errors
        rows = [replace(self.rows[k]) for k in self.rows if k in self.chosen]
        linked = sum(r.referenced or filenames.path_key(r.path) in refs for r in rows)
        if linked:
            self.status.set('Deselect files referenced by Mixxx before applying changes.')
            return
        if not self.confirm(len(rows), linked, 'Apply Selected Renames?'):
            return
        self.status.set('Applying selected renames…')

        def saved(manifest):
            self.chosen.clear()
            self.rows.clear()
            self.tree.delete(*self.tree.get_children())
            self.status.set(f'{len(rows)} updated · Undo manifest: {manifest.name}')
        self.work(lambda: filenames.apply(rows, self.manifest_dir, refs), saved, writing=True)

    def choose_undo(self):
        import json
        if self.busy or self.active_job():
            return
        choice = self.app.filedialog.askopenfilename(parent=self.window, initialdir=self.manifest_dir,
                    filetypes=[('Rename manifests', 'rename-*.json')])
        if not choice:
            return
        manifest = Path(choice).resolve()
        if manifest.parent != self.manifest_dir.resolve():
            self.status.set('Choose a manifest from the Filename Renames folder.')
            return
        try:
            entries = json.loads(manifest.read_text(encoding='utf-8'))['entries']
            refs, self.reference_errors = filenames.mixxx_references(self.databases)
            linked = sum(filenames.path_key(entry['new']) in refs for entry in entries)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.status.set(str(exc))
            return
        if linked:
            self.status.set('Undo is blocked because Mixxx references a renamed file.')
            return
        if not self.confirm(len(entries), linked, 'Undo These Renames?'):
            return
        self.work(lambda: filenames.undo(manifest, refs),
                  lambda failures: self.status.set(' · '.join(failures[:5]) if failures else 'Original filenames restored.'),
                  writing=True)
