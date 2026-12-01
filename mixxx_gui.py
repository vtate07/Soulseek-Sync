"""Tk window for the user-driven Mixxx to Rekordbox workflow."""
from pathlib import Path
import queue
import threading

from mixxx_changes import INITIAL, REVIEW_STATES, SYNC, preview_changes, review_version
from mixxx_library import list_playlists, locate_database
from mixxx_manifest import Manifest
from mixxx_sync import discard_export, export_changes, library_key, recover_export


IMPORT_HELP = """1. In Rekordbox 7, enable rekordbox xml under Preferences → View → Layout → Media Browser. Under Advanced → Database → rekordbox xml → Imported Library, choose rekordbox.xml, then refresh the XML browser.

2. In rekordbox xml → All Tracks, select the new tracks or the tracks with cue or approved grid changes listed in import-notes.txt. Choose Import To Collection. For existing tracks, accept the metadata update prompt when shown. Import selected playlists separately and check their order and repeated entries. For a changed playlist, compare it with the existing playlist and replace or edit the local playlist manually if needed.

3. Turn off Auto Analysis before importing. Keep BPM/Grid analysis disabled to protect imported or manually corrected grids. If you need waveforms, analyze with other analysis options and leave BPM/Grid and KEY deselected when preserving those values.

4. Verify the actual Collection tracks, cue slots, grids and playlist order. Use Mark Import Completed only after checking the results. Use Rekordbox to export to DJ devices."""


class MixxxWindow:
    def __init__(self, app):
        self.app = app
        self.tk, self.ttk = tk, ttk = app.tk, app.ttk
        self.manifest = Manifest(app.engine.DATA / 'Mixxx Rekordbox Sync' / 'manifest.sqlite3')
        settings = app.engine.config_load().get('mixxx_rekordbox', {})
        default = locate_database()
        source = settings.get('database') or (str(default) if default else '')
        self.database = tk.StringVar(value=source)
        self.output = tk.StringVar(value=settings.get('output', ''))
        self.mode = tk.StringVar(value=INITIAL)
        self.copy_audio = tk.BooleanVar(value=False)
        self.complete_library = tk.BooleanVar(value=False)
        self.status = tk.StringVar()
        self.summary = tk.StringVar()
        self.receipt = tk.StringVar()
        self.review = tk.StringVar()
        self.grid_info = tk.StringVar()
        self.pending = self.plan = self.last_xml = None
        self.groups = {}
        self.included_tracks, self.included_playlists, self.approved_grids = set(), set(), set()
        self.pilot_ready = self.busy = False
        self.results = queue.SimpleQueue()

        window = self.window = tk.Toplevel(app.root)
        window.title('Mixxx → Rekordbox Sync')
        window.geometry('1050x730')
        window.minsize(800, 610)
        window.protocol('WM_DELETE_WINDOW', window.withdraw)
        body = ttk.Frame(window, padding=12)
        body.pack(fill='both', expand=True)

        paths = ttk.Frame(body)
        paths.pack(fill='x')
        paths.columnconfigure(1, weight=1)
        self.input_controls = []
        for row, label, value, command, button in (
            (0, 'Mixxx database', self.database, self._choose_db, 'Choose…'),
            (1, 'XML output folder', self.output, self._choose_output, 'Choose…'),
        ):
            ttk.Label(paths, text=label).grid(row=row, column=0, sticky='w', padx=(0, 10))
            ttk.Entry(paths, textvariable=value, state='readonly').grid(row=row, column=1, sticky='ew', pady=2)
            control = ttk.Button(paths, text=button, command=command)
            control.grid(row=row, column=2, padx=(6, 0))
            self.input_controls.append(control)
        refresh = ttk.Button(paths, text='Refresh', command=self._load)
        refresh.grid(row=0, column=3, padx=(6, 0))
        self.input_controls.append(refresh)
        copy = ttk.Checkbutton(paths, text='Copy audio to export folder (new tracks)', variable=self.copy_audio)
        copy.grid(row=2, column=1, sticky='w', pady=(2, 6))
        self.input_controls.append(copy)

        panes = ttk.Panedwindow(body, orient='horizontal')
        panes.pack(fill='both', expand=True, pady=6)
        scope = ttk.Frame(panes, padding=(0, 0, 8, 0), width=275)
        content = ttk.Frame(panes)
        panes.add(scope, weight=0)
        panes.add(content, weight=1)
        ttk.Label(scope, text='Mixxx playlists and crates').pack(anchor='w')
        self.scope = self._tree(scope, (('list', 'Playlist or crate', 215), ('count', 'Tracks', 52)),
                                selectmode='extended')
        self.scope.bind('<<TreeviewSelect>>', self._scope_changed)
        self.all_button = ttk.Checkbutton(scope, text='Complete Mixxx library', variable=self.complete_library,
                                          command=self._scope_changed)
        self.all_button.pack(anchor='w', pady=(5, 0))
        self.pilot_hint = ttk.Label(scope, text='', wraplength=245)
        self.pilot_hint.pack(anchor='w')

        actions = ttk.Frame(content)
        actions.pack(fill='x')
        for mode in (INITIAL, SYNC):
            control = ttk.Radiobutton(actions, text=mode, value=mode, variable=self.mode,
                                      command=self._invalidate)
            control.pack(side='left', padx=(0, 8))
            self.input_controls.append(control)
        self.preview_button = ttk.Button(actions, text='Preview', command=self._preview)
        self.preview_button.pack(side='left')
        ttk.Label(content, textvariable=self.summary, wraplength=700).pack(anchor='w', pady=6)
        tabs = ttk.Notebook(content)
        tabs.pack(fill='both', expand=True)
        changes_tab, grid_tab = ttk.Frame(tabs, padding=6), ttk.Frame(tabs, padding=6)
        tabs.add(changes_tab, text='Changes')
        tabs.add(grid_tab, text='Beatgrid Review')
        self.changes = self._tree(changes_tab, (('export', 'Export', 65), ('item', 'Track / playlist', 255),
                                               ('change', 'Change', 320)))
        self.changes.bind('<ButtonRelease-1>', self._toggle_click)
        self.changes.bind('<space>', self._toggle_focused)
        self.changes.bind('<<TreeviewSelect>>', self._details)
        ttk.Label(changes_tab, text='Click Export or press Space on a selected change to include or exclude it.',
                  wraplength=680).pack(anchor='w', pady=(4, 2))
        details_frame = ttk.Frame(changes_tab)
        details_frame.pack(fill='x')
        self.detail = tk.Text(details_frame, height=6, wrap='word', state='disabled', takefocus=False,
                              highlightthickness=0, borderwidth=0, relief='flat')
        scroll = ttk.Scrollbar(details_frame, orient='vertical', command=self.detail.yview)
        self.detail.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        self.detail.pack(side='left', fill='x', expand=True)

        self.grids = self._tree(grid_tab, (('track', 'Track', 250), ('bpm', 'BPM', 55),
                                          ('state', 'Review', 120), ('warning', 'Grid / timing issue', 235)))
        self.grids.bind('<<TreeviewSelect>>', self._grid_details)
        ttk.Label(grid_tab, textvariable=self.grid_info, wraplength=675).pack(anchor='w', pady=4)
        grid_ops = ttk.Frame(grid_tab)
        grid_ops.pack(fill='x')
        self.review_box = ttk.Combobox(grid_ops, state='disabled', width=16, values=REVIEW_STATES,
                                       textvariable=self.review)
        self.review_box.bind('<<ComboboxSelected>>', self._save_review)
        self.review_box.pack(side='left', padx=(0, 5))
        self.open_track = ttk.Button(grid_ops, text='Open Track Folder', command=self._open_track)
        self.open_track.pack(side='left', padx=(0, 5))
        self.approve = ttk.Button(grid_ops, text='Approve Grid…', command=self._approve_grid)
        self.approve.pack(side='left', padx=(0, 5))
        self.reconcile_button = ttk.Button(grid_ops, text='Reconcile Audio…', command=self._reconcile)
        self.reconcile_button.pack(side='left')

        ttk.Label(body, textvariable=self.status, wraplength=1000).pack(anchor='w', pady=3)
        ttk.Label(body, textvariable=self.receipt, wraplength=1000).pack(anchor='w')
        footer = ttk.Frame(body)
        footer.pack(fill='x', pady=(5, 0))
        self.export_button = ttk.Button(footer, text='Generate XML', command=self._export)
        self.export_button.pack(side='left', padx=(0, 5))
        self.open_button = ttk.Button(footer, text='Open XML Folder', command=self._open_xml)
        self.open_button.pack(side='left', padx=(0, 5))
        self.confirm = ttk.Button(footer, text='Mark Import Completed', command=self._confirm_import)
        self.confirm.pack(side='left', padx=(0, 5))
        self.discard = ttk.Button(footer, text='Discard Pending…', command=self._discard)
        self.discard.pack(side='left', padx=(0, 5))
        self.recover = ttk.Button(footer, text='Recover Export', command=self._recover)
        self.recover.pack(side='left', padx=(0, 5))
        ttk.Button(footer, text='Rekordbox Import Help', command=self._help).pack(side='right')
        self._load()

    def _tree(self, parent, columns, selectmode='browse'):
        frame = self.ttk.Frame(parent)
        frame.pack(fill='both', expand=True)
        tree = self.ttk.Treeview(frame, columns=[key for key, _, _ in columns], show='headings',
                                selectmode=selectmode)
        for key, label, width in columns:
            tree.heading(key, text=label)
            tree.column(key, width=width, minwidth=45, stretch=width >= 200)
        scroll = self.ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        tree.pack(side='left', fill='both', expand=True)
        return tree

    def show(self):
        self.window.deiconify()
        self.window.lift()

    def _save_paths(self):
        def save():
            config = self.app.engine.config_load()
            config['mixxx_rekordbox'] = {'database': self.database.get(), 'output': self.output.get()}
            self.app.engine.config_save(config)
        self.app._guard(save, self.window)

    def _choose_db(self):
        source = self.app.filedialog.askopenfilename(parent=self.window, title='Select a Mixxx SQLite database',
                                                     filetypes=(('SQLite database', '*.sqlite'), ('All files', '*')))
        if source:
            self.database.set(source)
            self.last_xml = None
            self._save_paths()
            self._load()

    def _choose_output(self):
        folder = self.app.filedialog.askdirectory(parent=self.window, title='Select the XML output folder',
                                                  initialdir=self.output.get() or str(Path.home()), mustexist=True)
        if folder:
            self.output.set(folder)
            self._save_paths()
            self._states()

    def _library(self):
        return library_key(self.database.get())

    def _run(self, notice, work, receive):
        if self.busy:
            return
        self.busy = True
        self.status.set(notice)
        self._states()

        def run():
            try:
                self.results.put((receive, work(), None))
            except Exception as exc:
                self.results.put((receive, None, exc))

        threading.Thread(target=run, name='Mixxx sync', daemon=True).start()
        self.window.after(75, self._poll)

    def _poll(self):
        try:
            receive, value, error = self.results.get_nowait()
        except queue.Empty:
            self.window.after(75, self._poll)
            return
        self.busy = False
        if error:
            self.status.set(str(error))
            if self.database.get():
                try:
                    self.pending = self.manifest.pending(self._library())
                except Exception:
                    pass
        else:
            self.app._guard(lambda: receive(value), self.window)
        self._states()

    def _load(self):
        selected = self.scope.selection()
        self._invalidate()
        self.groups = {}
        self.pending = None
        self.scope.delete(*self.scope.get_children())
        if not self.database.get():
            self.status.set('Mixxx database was not found. Choose mixxxdb.sqlite or the five-track pilot copy.')
            self._states()
            return
        database, library = self.database.get(), self._library()

        def load():
            return (list_playlists(database), self.manifest.pending(library),
                    self.manifest.pilot_ready(), self.manifest.last_confirmed_xml(library))

        def loaded(value):
            self.groups, self.pending, self.pilot_ready, self.last_xml = value
            self.mode.set(SYNC if self.last_xml else INITIAL)
            for key, item in self.groups.items():
                title = f'{item.name} (crate)' if item.kind == 'crate' else item.name
                self.scope.insert('', 'end', iid=key, values=(title, len(item.members)))
            self.scope.selection_set(*(key for key in selected if key in self.groups))
            self.status.set('Select one or more playlists, then preview.')
            if self.pending and self.pending['status'] == 'pending':
                self.last_xml = Path(self.pending['xml'])

        self._run('Reading Mixxx playlists…', load, loaded)

    def _scope_changed(self, _event=None):
        if self.plan is not None:
            current = (self.complete_library.get(), self.scope.selection())
            if self.plan_scope != current:
                self._invalidate()
        self._states()

    def _invalidate(self):
        self.plan = None
        self.changes.delete(*self.changes.get_children())
        self.grids.delete(*self.grids.get_children())
        self.summary.set('')
        self._details()
        self._states()

    def _preview(self):
        scope, selected = self.complete_library.get(), self.scope.selection()
        database, library, mode = self.database.get(), self._library(), self.mode.get()
        self._invalidate()

        def preview():
            if scope and not self.manifest.pilot_ready():
                raise ValueError('Confirm the five-track initial import and cue-only sync before using the complete library.')
            state = self.manifest.load(library)
            return preview_changes(database, selected, scope, state, mode)

        def loaded(plan):
            if (scope, selected) != (self.complete_library.get(), self.scope.selection()):
                self.status.set('Selection changed. Preview the current selection.')
                return
            self.plan, self.plan_scope = plan, (scope, selected)
            self.included_tracks = {i for i, row in plan.tracks.items() if row.automatic}
            self.included_playlists = {key for key, row in plan.playlists.items()
                                       if not row.blocked and row.reason != 'Unchanged'}
            self.approved_grids.clear()
            self.summary.set('   ·   '.join(f'{name} {count}' for name, count in plan.counts().items()))
            self._render()
            if mode == INITIAL and self.included_tracks:
                self.status.set('Review the selection. If these paths already exist in Rekordbox, check for prior grid corrections before importing.')
            elif self.included_tracks or self.included_playlists:
                self.status.set('Review warnings and choose what to include.')
            else:
                self.status.set('Review the changes and beatgrid warnings. No changes are selected for export.')

        self._run('Comparing the Mixxx snapshot with confirmed imports…', preview, loaded)

    def _render(self):
        self.changes.delete(*self.changes.get_children())
        self.grids.delete(*self.grids.get_children())
        for key, item in self.plan.playlists.items():
            include = 'Yes' if key in self.included_playlists else ('—' if item.blocked or item.reason == 'Unchanged' else 'No')
            self.changes.insert('', 'end', iid=key, values=(include, item.name, item.reason))
        for identifier, row in self.plan.tracks.items():
            included = identifier in self.included_tracks or identifier in self.approved_grids
            include = 'Yes' if included else ('No' if row.automatic else '—')
            reason = ' · '.join(row.reasons) or 'Unchanged'
            self.changes.insert('', 'end', iid=identifier, values=(include, row.track.label, reason))
        ordered = sorted(self.plan.tracks.items(), key=lambda pair: (
            not bool(pair[1].grid_changed or pair[1].can_reconcile or pair[1].track.grid['kind'] != 'fixed'
                     or self.plan.review_status(pair[1]) == 'Needs Review'
                     or any('timing' in w or 'BPM' in w for w in pair[1].track.warnings)),
            pair[1].track.label.casefold()))
        for identifier, row in ordered:
            note = ('Beatgrid Changed — Review Required' if row.grid_changed else
                    ('Audio changed — review required' if row.can_reconcile else next(iter(row.track.warnings), '')))
            bpm = row.track.grid.get('bpm', row.track.bpm)
            self.grids.insert('', 'end', iid=identifier,
                              values=(row.track.label, f'{bpm:g}' if bpm else '—', self.plan.review_status(row), note))
        self._details()

    def _toggle_click(self, event):
        if self.changes.identify_column(event.x) == '#1':
            self._toggle(self.changes.identify_row(event.y))

    def _toggle_focused(self, _event):
        self._toggle(self.changes.focus())
        return 'break'

    def _toggle(self, key):
        if not self.plan or self.busy:
            return
        if key in self.plan.playlists:
            row = self.plan.playlists[key]
            if row.blocked or row.reason == 'Unchanged':
                return
            included = self.included_playlists
        else:
            row = self.plan.tracks.get(key)
            if not row:
                return
            if key in self.approved_grids and not row.automatic:
                self.approved_grids.remove(key)
                self.changes.set(key, 'export', '—')
                self._states()
                return
            if not row.automatic:
                return
            included = self.included_tracks
        included.symmetric_difference_update({key})
        self.changes.set(key, 'export', 'Yes' if key in included or key in self.approved_grids else 'No')
        self._details()
        self._states()

    def _details(self, _event=None):
        lines = []
        if self.plan:
            selection = self.changes.selection()
            if selection and selection[0] in self.plan.tracks:
                row = self.plan.tracks[selection[0]]
                lines.extend([row.track.label, row.track.path, *row.reasons, *row.warnings])
                lines.extend(f'Unsupported: {value}' for value in row.track.unsupported)
            elif selection and selection[0] in self.plan.playlists:
                group = self.plan.playlists[selection[0]]
                lines.append(f'{group.name} · {len(group.members)} entries · {group.reason}')
                if group.blocked:
                    lines.append('This playlist is withheld until all audio entries are available.')
                elif self.mode.get() == SYNC and group.reason != 'Unchanged':
                    lines.append('Import the playlist separately, then verify its membership and order in Rekordbox.')
            lines.extend(self.plan.warnings)
            lines.extend(self.plan.removed_tracks)
        self.detail.configure(state='normal')
        self.detail.delete('1.0', 'end')
        self.detail.insert('1.0', '\n'.join(filter(None, lines)))
        self.detail.configure(state='disabled')

    def _selected_grid(self):
        selection = self.grids.selection()
        return self.plan.tracks.get(selection[0]) if self.plan and selection else None

    @staticmethod
    def _describe_grid(grid, bpm):
        if grid['kind'] == 'fixed':
            return f'{grid["bpm"]:g} BPM at {grid["start"]:.6f} s · 4/4 assumed'
        return f'{grid.get("format", grid["kind"])} grid · track BPM {bpm or "unknown"}'

    def _grid_details(self, _event=None):
        row = self._selected_grid()
        self.grid_info.set('')
        self.review.set('')
        if row:
            current = self._describe_grid(row.track.grid, row.track.bpm)
            if row.grid_changed:
                old = self._describe_grid(row.previous['grid'], row.previous['bpm'])
                current = f'Mixxx now — {current}\nLast confirmed Mixxx grid — {old}'
            if row.id in self.approved_grids:
                current += '\nReplacement approved for this export.'
            detail = next((warning for warning in row.warnings if 'timing' in warning or 'BPM' in warning), '')
            self.grid_info.set(current + (f'\n{detail}' if detail else ''))
            self.review.set(self.plan.review_status(row))
        self._states()

    def _save_review(self, _event=None):
        row = self._selected_grid()
        if row and self.review.get() in REVIEW_STATES:
            value = {'state': self.review.get(), 'version': review_version(row.track)}

            def save():
                self.manifest.set_review(self._library(), row.id, value)
                self.plan.reviews[row.id] = value
                self.grids.set(row.id, 'state', value['state'])
            self.app._guard(save, self.window)

    def _approve_grid(self):
        row = self._selected_grid()
        if not row or not row.can_export_grid:
            return
        if row.id in self.approved_grids:
            self.approved_grids.remove(row.id)
        elif self.app.messagebox.askyesno('Approve beatgrid replacement',
                                          f'{row.track.label}\n\nApplying this grid may overwrite Rekordbox corrections. '
                                          'Grid replacement through XML is unverified. Include this grid for manual testing?',
                                          parent=self.window):
            self.approved_grids.add(row.id)
        checked = row.id in self.included_tracks or row.id in self.approved_grids
        self.changes.set(row.id, 'export', 'Yes' if checked else ('No' if row.automatic else '—'))
        self._grid_details()

    def _reconcile(self):
        row = self._selected_grid()
        if not row or not row.can_reconcile or self.pending:
            return
        if not self.app.messagebox.askyesno('Reconcile Collection audio',
                f'Confirm that exactly one Rekordbox Collection entry points to:\n{row.track.path}\n\n'
                'Use Rekordbox Relocate if needed and check its waveform, cue timing and grid. '
                'Record this path in the sync history?', parent=self.window):
            return

        def save():
            self.manifest.reconcile(self._library(), self.plan.revision, row.id, row.track.as_source())
            self._preview()
        self.app._guard(save, self.window)

    def _open_track(self):
        row = self._selected_grid()
        if row and row.track.media:
            self.app._guard(lambda: self.app.runtime.open_folder(Path(row.track.path).parent), self.window)

    def _export(self):
        library, plan, folder, copy = self._library(), self.plan, self.output.get(), self.copy_audio.get()
        tracks, playlists, grids = map(set, (self.included_tracks, self.included_playlists, self.approved_grids))

        def run():
            xml = export_changes(self.manifest, library, plan, tracks, playlists, grids, folder, copy)
            return xml, self.manifest.pending(library)

        self._run('Writing and validating the Rekordbox export…', run, self._exported)

    def _exported(self, result):
        self.last_xml, self.pending = result
        self.status.set('XML verified. Import the selected changes in Rekordbox, then confirm the result.')
        self._help()

    def _recover(self):
        library, identifier = self._library(), self.pending['id']

        def run():
            xml = recover_export(self.manifest, library, identifier)
            return xml, self.manifest.pending(library)

        self._run('Recovering the staged export…', run, self._exported)

    def _open_xml(self):
        if self.last_xml:
            self.app._guard(lambda: self.app.runtime.open_folder(self.last_xml.parent), self.window)

    def _confirm_import(self):
        library, identifier = self._library(), self.pending['id']
        if not self.app.messagebox.askyesno('Confirm Rekordbox import',
                'Did you verify all requested changes in the actual Collection, including cue positions, '
                'playlist order and any grids that should stay intact? A partial import should stay pending.',
                parent=self.window):
            return

        def confirm():
            self.manifest.complete(library, identifier)
            return self.manifest.pilot_ready()

        def confirmed(ready):
            self.pending, self.pilot_ready = None, ready
            self.mode.set(SYNC)
            self._invalidate()
            self.status.set('Import recorded. Preview Sync Changes to check for later edits.')

        self._run('Recording your import confirmation…', confirm, confirmed)

    def _discard(self):
        if not self.app.messagebox.askyesno('Discard unimported export',
                'Discard this receipt only if you did not import its XML. Do not import this XML after discarding it.',
                parent=self.window):
            return
        library, pending = self._library(), self.pending

        def discard():
            discard_export(self.manifest, library, pending)
            return self.manifest.last_confirmed_xml(library)

        def discarded(last_xml):
            self.pending, self.last_xml = None, last_xml
            self._invalidate()
            self.status.set('Unimported export discarded. Preview again when ready.')

        self._run('Discarding the pending receipt…', discard, discarded)

    def _help(self):
        self.app.messagebox.showinfo('Import in Rekordbox 7', IMPORT_HELP, parent=self.window)

    def _states(self):
        for widget in self.input_controls:
            widget.configure(state='disabled' if self.busy else 'normal')
        self.all_button.configure(state='normal' if self.pilot_ready and not self.busy else 'disabled')
        self.pilot_hint.configure(text='' if self.pilot_ready else 'Available after the five-track initial and cue-sync imports are confirmed.')
        self.scope.state(['disabled' if self.busy or self.complete_library.get() else '!disabled'])
        ready = bool(self.database.get() and (self.complete_library.get() or self.scope.selection()))
        staged = self.pending and self.pending['status'] == 'staged'
        pending = self.pending and self.pending['status'] == 'pending'
        row = self._selected_grid()
        selected = self.plan and (self.included_tracks or self.included_playlists or self.approved_grids)
        for button, enabled in (
            (self.preview_button, ready), (self.export_button, selected and self.output.get() and not self.pending),
            (self.confirm, pending), (self.open_button, self.last_xml and not staged),
            (self.discard, self.pending), (self.recover, staged),
            (self.open_track, row and row.track.media),
            (self.approve, row and row.can_export_grid and not self.pending),
            (self.reconcile_button, row and row.can_reconcile and not self.pending),
        ):
            button.configure(state='normal' if enabled and not self.busy else 'disabled')
        self.approve.configure(text='Undo Grid Approval' if row and row.id in self.approved_grids else 'Approve Grid…')
        self.review_box.configure(state='readonly' if row and not self.busy else 'disabled')
        self.receipt.set(f'Pending import — {self.pending["xml"]}' if pending else (
            'Interrupted export · recover it before importing or discard if unused.' if staged else (
                f'Last XML — {self.last_xml}' if self.last_xml else '')))
