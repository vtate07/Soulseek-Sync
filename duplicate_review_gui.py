"""Tk review window for the existing Library Duplicates menu."""

from datetime import datetime
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
import queue
import shutil
import sys
import threading

from duplicate_references import find_references
from duplicate_waveform import METHOD as WAVEFORM
from duplicate_scan import (EXACT, HIGH, TIERS, connected_groups, measure_quality,
                            quality_recommendation, review_decisions, trash_candidate, unchanged)
from quality_display import bitrate_label, duration_label


HIGH_RECALL = 'High recall'
EXHAUSTIVE = 'Exhaustive'
CANDIDATES = 'Candidates'
DISMISSED = 'Dismissed / kept'
REVIEWED_AUDIO = 'Reviewed with waveform'
UNMATCHED = 'Unmatched'


def track_details(track):
    metadata, quality = track.metadata, track.quality

    def number(value, unit, digits=0):
        return f'{value:,.{digits}f} {unit}' if value else 'Unknown'

    def date(value):
        return datetime.fromtimestamp(value).astimezone().strftime('%Y-%m-%d %H:%M %Z') if value else 'Unknown'

    peaks = quality.get('channel_peaks', ())
    clipping = ', '.join(f"ch {i}: {peak.get('clipping', 'unknown')} ({peak.get('peak', 0):.3f} peak)"
                         for i, peak in enumerate(peaks, 1))
    codec = metadata.get('codec') or 'unknown codec'
    return '\n'.join((
        track.path.name,
        f"Duration  {number(track.duration, 's', 2)}",
        f"Declared bitrate  {number(metadata.get('kbps'), 'kbps', 1)}",
        str(track.path),
        f"Format  {track.path.suffix[1:].upper()} · {codec} · {metadata.get('container') or 'unknown container'}",
        f"Sample rate  {number(metadata.get('sample_rate'), 'Hz')}    Bit depth  {number(metadata.get('bit_depth'), 'bit')}",
        f'Estimated source  {quality.get("source_quality") or "Unavailable"}',
        f"Spectral cutoff  {number(quality.get('cutoff_hz'), 'Hz')}",
        f'Clipping  {clipping or "Unavailable"}',
        f'Size  {track.size:,} bytes',
        f'Created  {date(track.created)}    Modified  {date(track.modified)}',
        f'Downloaded  {track.downloaded or "Unknown"}',
        f'Tag title  {track.tags.get("title") or "Unavailable"}',
        f'Audio quality  {quality.get("status") or "Unavailable"}',
        quality.get('reason') or '',
        *[f'{method} · {error}' for method, error in track.errors.items()],
    ))


def review_rows(result, view=CANDIDATES, tier='All confidence tiers', search='', skipped=frozenset(),
                removed=frozenset()):
    """Feed every detected pair into the default review, including weak evidence."""
    search = search.casefold().strip()
    for pair in result.pairs(dismissed=view in (DISMISSED, REVIEWED_AUDIO), unmatched=view == UNMATCHED):
        if (pair.left in removed or pair.right in removed or
                view == CANDIDATES and pair.key in skipped or
                view == REVIEWED_AUDIO and WAVEFORM not in pair.evidence or
                view != UNMATCHED and tier != 'All confidence tiers' and pair.tier != tier):
            continue
        if search and not any(search in str(result.tracks[i].path).casefold() for i in pair.key):
            continue
        yield pair


@dataclass(frozen=True)
class ReviewGroup:
    anchor: int
    files: tuple
    pairs: tuple

    @property
    def label(self):
        tiers = {pair.tier for pair in self.pairs}
        preferred = min(tiers, key=lambda tier: TIERS.index(tier) if tier in TIERS else len(TIERS))
        return f'{preferred} · mixed evidence' if len(tiers) > 1 else preferred


def group_review_rows(pairs):
    """Group confirmed recordings, then show every remaining direct relationship.

    Weak links between recordings do not merge entire sections of the library.
    A file can appear in several groups, sharing one removal selection.
    """
    pairs = tuple(pairs)
    links = defaultdict(list)
    for pair in pairs:
        for index in pair.key:
            links[index].append(pair)
    recording = connected_groups((p.key for p in pairs if p.tier in (EXACT, HIGH)), lambda: None)
    cohorts = defaultdict(list)
    for index, group in recording.items():
        cohorts[group].append(index)
    covered = set()
    for indices in cohorts.values():
        edges = {p.key: p for index in indices for p in links[index] if p.key not in covered}
        if edges:
            covered.update(edges)
            files = sorted({i for a, b in edges for i in (a, b)})
            yield ReviewGroup(indices[0], tuple(files), tuple(edges.values()))
    for index, edges in links.items():
        remaining = tuple(p for p in edges if p.key not in covered)
        if not remaining:
            continue
        files = {i for p in remaining for i in p.key}
        internal = {p.key: p for i in files for p in links[i]
                    if p.key not in covered and p.left in files and p.right in files}
        covered.update(internal)
        yield ReviewGroup(index, tuple(sorted(files)), tuple(internal.values()))


def planned_removals(result, selected, removed=()):
    """A deletion needs a surviving file linked by direct, active evidence."""
    selected, removed = set(selected), set(removed)
    available = {}
    for pair in result.pairs():
        for index, other in (pair.key, pair.key[::-1]):
            if index in selected and other not in selected | removed:
                previous = available.get(index)
                if previous is None or TIERS.index(pair.tier) < TIERS.index(previous.tier):
                    available[index] = pair
    for index in selected:
        if index not in available or index in result.keepers:
            raise ValueError(f'Keep a directly matched copy before removing {result.tracks[index].path.name}.')
    return available


class DuplicateReview:
    def __init__(self, app, folder):
        self.app, self.engine, self.runtime = app, app.engine, app.runtime
        self.root = Path(folder)
        self.cache_path = self.engine.DATA / 'duplicates.sqlite3'
        self.result = None
        self.busy = self.quality_busy = False
        self.marked, self.removed = set(), set()
        self.groups, self.rows, self.file_rows = {}, {}, defaultdict(list)
        self.messages = queue.Queue()
        self.canceled, self.preview_cancel = threading.Event(), threading.Event()
        tk, ttk = app.tk, app.ttk
        self.window = tk.Toplevel(app.root)
        self.window.title('Library Duplicates')
        self.window.geometry('1080x660')
        self.window.minsize(690, 400)
        self.window.bind('<Destroy>', self.close)
        main = ttk.Frame(self.window, padding=8)
        main.pack(fill='both', expand=True)

        top = ttk.Frame(main)
        top.pack(fill='x')
        self.path = tk.StringVar(value=str(folder))
        ttk.Entry(top, textvariable=self.path, state='readonly').pack(side='left', fill='x', expand=True)
        ttk.Button(top, text='Choose folder', command=self.choose_folder).pack(side='left', padx=3)
        self.mode = tk.StringVar(value=HIGH_RECALL)
        ttk.Combobox(top, values=(HIGH_RECALL, EXHAUSTIVE), textvariable=self.mode,
                     width=12, state='readonly').pack(side='left', padx=3)
        self.scan_button = ttk.Button(top, text='Scan', command=self.scan)
        self.scan_button.pack(side='left')
        self.stop_button = ttk.Button(top, text='Cancel', command=self.canceled.set, state='disabled')
        self.stop_button.pack(side='left', padx=3)
        self.duration_only = tk.BooleanVar()
        ttk.Button(top, text='Settings', command=self.settings).pack(side='left')

        self.status = tk.StringVar()
        ttk.Label(main, textvariable=self.status).pack(anchor='w')
        self.progress = ttk.Progressbar(main, maximum=1, length=80)
        self.progress.pack(fill='x')
        filters = ttk.Frame(main)
        filters.pack(fill='x', pady=4)
        self.view, self.tier, self.sort, self.search = (tk.StringVar(value=value) for value in
            (CANDIDATES, 'All confidence tiers', 'Confidence', ''))
        for variable, values, width in (
                (self.view, (CANDIDATES, DISMISSED, REVIEWED_AUDIO, UNMATCHED), 19),
                (self.tier, ('All confidence tiers', *TIERS), 22),
                (self.sort, ('Confidence', 'Song', 'Most files', 'Largest files'), 12)):
            widget = ttk.Combobox(filters, values=values, textvariable=variable, width=width, state='readonly')
            widget.pack(side='left', padx=(0, 4))
            widget.bind('<<ComboboxSelected>>', lambda _: self.refresh())
        search = ttk.Entry(filters, textvariable=self.search, width=16)
        search.pack(side='left', fill='x', expand=True)
        search.bind('<Return>', lambda _: self.refresh())
        ttk.Button(filters, text='Filter', command=self.refresh).pack(side='left', padx=3)

        footer = ttk.Frame(main)
        footer.pack(side='bottom', fill='x', pady=(4, 0))
        self.summary_text = tk.StringVar(value='Scan a library to review recordings.')
        ttk.Label(footer, textvariable=self.summary_text).pack(side='left', fill='x', expand=True)
        self.remove_button = ttk.Button(footer, text='Apply selected removals…', command=self.confirm_removal)
        self.remove_button.pack(side='right')
        buttons = ttk.Frame(main)
        buttons.pack(side='bottom', fill='x', pady=(4, 0))
        self.action_buttons = []
        for text, cmd in (('Keep / Remove', self.toggle), ('Listen', self.listen),
                          ('Open folder', self.open_location), ('Spectrogram', self.spectrogram),
                          ('Details', self.toggle_details), ('Dismiss group', self.dismiss_group)):
            button = ttk.Button(buttons, text=text, command=cmd, state='disabled')
            button.pack(side='left', padx=(0, 3))
            self.action_buttons.append(button)

        self.details = ttk.Frame(main)
        self.details_visible = False
        self.detail_choice = ttk.Combobox(self.details, state='readonly')
        self.detail_choice.pack(side='top', fill='x')
        self.detail_choice.bind('<<ComboboxSelected>>', lambda _: self.show_details())
        self.evidence = tk.Text(self.details, height=7, width=40, wrap='word', state='disabled')
        self.evidence.pack(fill='both', expand=True)
        pair_actions = ttk.Frame(self.details)
        pair_actions.pack(fill='x')
        for label, action in (('Dismiss match', 'Dismissed as not a duplicate'), ('Keep both', 'Keep both'),
                              ('Restore match', None)):
            ttk.Button(pair_actions, text=label, command=lambda value=action: self.decide_pair(value)).pack(side='left')
        ttk.Button(pair_actions, text='Measure quality', command=self.analyze_quality).pack(side='left')
        self.detail_pairs = ()

        panel = ttk.Frame(main)
        panel.pack(fill='both', expand=True)
        self.tree = ttk.Treeview(panel, columns=('selection', 'type', 'kbps', 'length', 'size'),
                                 show='tree headings', selectmode='browse')
        self.tree.heading('#0', text='Song / file path', anchor='w')
        self.tree.column('#0', width=390, minwidth=130)
        for key, width in (('selection', 72), ('type', 58), ('kbps', 112), ('length', 60), ('size', 76)):
            self.tree.heading(key, text=key.title() if key != 'kbps' else 'kbps')
            self.tree.column(key, width=width, stretch=False, anchor='center')
        self.tree.tag_configure('group', background=ttk.Style(self.window).lookup('TButton', 'background') or '#606060')
        scroll = ttk.Scrollbar(panel, command=self.tree.yview)
        scroll.pack(side='right', fill='y')
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(fill='both', expand=True)
        self.tree.bind('<<TreeviewSelect>>', self.selection_changed)
        self.tree.bind('<space>', lambda _: self.toggle())
        self.tree.bind('<Double-1>', self.click_selection)
        self.tooltip = None
        self.tree.bind('<Motion>', self.bitrate_tip)
        self.tree.bind('<Leave>', lambda _: self.hide_tip())
        self.window.after(100, self.poll)
        self.scan()

    def close(self, event):
        if event.widget is self.window:
            self.canceled.set()
            self.preview_cancel.set()

    def choose_folder(self):
        if self.busy:
            return
        folder = self.app.filedialog.askdirectory(parent=self.window, mustexist=True, initialdir=str(self.root))
        if folder:
            self.root = Path(folder)
            self.path.set(folder)
            self.scan()

    def settings(self):
        tk, ttk = self.app.tk, self.app.ttk
        dialog = tk.Toplevel(self.window)
        dialog.title('Duplicate scan settings')
        ttk.Checkbutton(dialog, text='Include duration-only leads', variable=self.duration_only).pack(anchor='w', padx=10, pady=8)
        ttk.Label(dialog, text='Both modes compare every title pair. Exhaustive also searches unseeded audio offsets.\n'
                  'Install FFmpeg, Chromaprint and requirements-duplicates.txt for acoustic matching.').pack(padx=10, pady=8)
        if self.result and self.result.report:
            ttk.Button(dialog, text='Open scan report',
                       command=lambda: self.runtime.open_folder(self.result.report)).pack(pady=5)

    def scan(self):
        if self.busy:
            return
        self.busy = True
        self.canceled.clear()
        self.scan_button.configure(state='disabled')
        self.stop_button.configure(state='normal')
        self.status.set('Enumerating the selected library…')
        self.selection_changed()
        options = dict(exhaustive=self.mode.get() == EXHAUSTIVE, duration_only=self.duration_only.get())

        def worker():
            try:
                result = self.engine.library_duplicates(self.root, canceled=self.canceled.is_set,
                                                        progress=lambda *args: self.messages.put(('progress', args)),
                                                        cache_path=self.cache_path, **options)
                self.messages.put(('scan', result))
            except KeyboardInterrupt:
                self.messages.put(('scan stopped', 'Scan canceled'))
            except Exception as exc:
                self.messages.put(('scan stopped', f'Scan failed · {exc}'))
        self.background(worker)

    def poll(self):
        latest = None
        while not self.messages.empty():
            kind, payload = self.messages.get_nowait()
            if kind == 'progress':
                latest = payload
            elif kind in ('scan', 'scan stopped'):
                latest = None
                self.busy = False
                self.scan_button.configure(state='normal')
                self.stop_button.configure(state='disabled')
                if kind == 'scan':
                    self.result = payload
                    self.marked.clear()
                    self.removed.clear()
                    self.view.set(CANDIDATES)
                    self.tier.set('All confidence tiers')
                    self.search.set('')
                    warning = ' · Some analysis incomplete' if payload.stats['warnings'] else ''
                    self.status.set(f"{payload.stats['analyzed']:,}/{payload.stats['discovered']:,} files analyzed · "
                                    f"{payload.stats['dismissed']:,} saved pair decisions{warning}")
                    self.refresh()
                else:
                    self.status.set(payload)
                    self.selection_changed()
            elif kind == 'quality':
                self.quality_busy = False
                track, measured = payload
                track.quality.update(measured)
                self.refresh_file_rows(set(i for i, row in enumerate(self.result.tracks) if row is track))
                self.show_details()
            elif kind == 'confirmation':
                self.apply_removals(*payload)
            elif kind == 'error':
                self.quality_busy = False
                self.app.messagebox.showerror('Library Duplicates', payload, parent=self.window)
        if latest:
            label, done, total = latest
            self.progress.configure(maximum=max(total or done, 1), value=done)
            self.status.set(f'{label} · {done:,}' + (f' / {total:,}' if total is not None else ''))
        self.window.after(100, self.poll)

    def background(self, action):
        def run():
            try:
                action()
            except KeyboardInterrupt:
                pass
            except Exception as exc:
                self.messages.put(('error', str(exc)))
        threading.Thread(target=run, daemon=True).start()

    def song(self, index):
        track = self.result.tracks[index]
        title = track.tags.get('title') or track.path.stem
        artist = track.tags.get('artist')
        return f'{title} — {artist}' if artist else title

    def refresh(self):
        self.hide_tip()
        self.tree.delete(*self.tree.get_children())
        self.groups, self.rows, self.file_rows = {}, {}, defaultdict(list)
        if not self.result:
            return
        pairs = review_rows(self.result, self.view.get(), self.tier.get(), self.search.get(), removed=self.removed)
        # The unmatched view can represent millions of pairs. Require a path
        # filter so investigating one file never creates an unbounded table.
        if self.view.get() == UNMATCHED and not self.search.get().strip():
            self.status.set('Enter a file path or name to inspect its unmatched pairs.')
            groups = []
        else:
            groups = list(group_review_rows(pairs))
        key = {
            'Confidence': lambda group: (min((TIERS.index(p.tier) for p in group.pairs if p.tier in TIERS),
                                             default=len(TIERS)), self.song(group.anchor).casefold()),
            'Song': lambda group: self.song(group.anchor).casefold(),
            'Most files': lambda group: -len(group.files),
            'Largest files': lambda group: -sum(self.result.tracks[i].size for i in group.files),
        }[self.sort.get()]
        for number, group in enumerate(sorted(groups, key=key)):
            header = f'g{number}'
            self.groups[header] = group
            self.tree.insert('', 'end', header, text=f'{self.song(group.anchor)}  |  {group.label}', open=True,
                             tags=('group',))
            for index in group.files:
                row = f'{header}:{index}'
                self.rows[row] = index
                self.file_rows[index].append(row)
                track = self.result.tracks[index]
                path = track.path.relative_to(self.result.root)
                self.tree.insert(header, 'end', row, text=str(path), values=self.values(index))
        self.update_summary()
        self.selection_changed()

    def values(self, index):
        track = self.result.tracks[index]
        quality = track.quality
        if (quality.get('spectral_ceiling') or quality.get('upconversion')) and not quality.get('estimated_source_kbps'):
            quality = {**quality, 'estimated_source_label': 'suspect source'}
        return ('Remove' if index in self.marked else 'Keep',
                track.path.suffix[1:].upper(), bitrate_label(track.metadata, quality),
                duration_label(track.duration), f'{track.size / 1_000_000:.1f} MB' if track.size else '—')

    def refresh_file_rows(self, indices):
        for index in indices:
            for row in self.file_rows.get(index, ()):
                if self.tree.exists(row):
                    self.tree.item(row, values=self.values(index))
        self.update_summary()

    def update_summary(self):
        if not self.result:
            self.remove_button.configure(state='disabled')
            return
        recordings = connected_groups((p.key for p in self.result.pairs()
                                       if p.tier in (EXACT, HIGH) and not set(p.key) & self.removed), lambda: None)
        extras = len(recordings) - len(set(recordings.values()))
        size = sum(self.result.tracks[i].size for i in self.marked)
        self.summary_text.set(f'{len(self.groups):,} groups · {extras:,} potential extra copies · '
                              f'{len(self.marked):,} selected · {size / 1_000_000:,.1f} MB')
        self.remove_button.configure(state='normal' if self.marked and not self.busy else 'disabled')

    def selected(self):
        selection = self.tree.selection()
        if not selection:
            return None, None
        row = selection[0]
        return self.groups.get(row.split(':', 1)[0]), self.rows.get(row)

    def selection_changed(self, _=None):
        group, index = self.selected()
        current = self.view.get() == CANDIDATES
        for button, enabled in zip(self.action_buttons, (index is not None and current, index is not None,
                                    index is not None, index is not None, group is not None, group is not None and current)):
            button.configure(state='normal' if enabled and not self.busy else 'disabled')
        self.update_summary()
        if self.details_visible:
            self.populate_details(group, index)

    def click_selection(self, event):
        if self.tree.identify_column(event.x) == '#1':
            row = self.tree.identify_row(event.y)
            if row in self.rows:
                self.tree.selection_set(row)
                self.toggle()
            return 'break'
        return None

    def toggle(self):
        _, index = self.selected()
        if index is None or self.busy or self.view.get() != CANDIDATES:
            return
        if index in self.result.keepers:
            self.status.set('This file is a keeper for a removal already applied.')
            return
        self.marked.symmetric_difference_update({index})
        self.refresh_file_rows((index,))

    def toggle_details(self):
        self.details_visible = not self.details_visible
        if self.details_visible:
            self.details.pack(side='bottom', fill='x', before=self.tree.master)
            self.selection_changed()
        else:
            self.details.pack_forget()

    def populate_details(self, group, index):
        self.detail_pairs = group.pairs if group else ()
        labels = [f'{self.result.tracks[p.left].path.name} ↔ {self.result.tracks[p.right].path.name}'
                  for p in self.detail_pairs]
        self.detail_choice.configure(values=labels)
        if labels:
            self.detail_choice.current(next((i for i, p in enumerate(self.detail_pairs) if index in p.key), 0))
        else:
            self.detail_choice.set('')
        self.show_details()

    def detail_pair(self):
        index = self.detail_choice.current()
        return self.detail_pairs[index] if 0 <= index < len(self.detail_pairs) else None

    def show_details(self):
        pair = self.detail_pair()
        _, index = self.selected()
        lines = []
        if index is not None:
            lines.append(track_details(self.result.tracks[index]))
        if pair:
            lines.append(pair.tier)
            if decision := self.result.decisions.get(pair.key):
                lines.append(decision)
            lines.extend(f'{method} · {value}' for method, values in pair.evidence.items() for value in values)
            lines.extend(pair.audio_status)
            if pair.key in self.result.candidates:
                lines.append(quality_recommendation(*(self.result.tracks[i] for i in pair.key), pair))
        self.evidence.configure(state='normal')
        self.evidence.delete('1.0', 'end')
        self.evidence.insert('1.0', '\n'.join(lines))
        self.evidence.configure(state='disabled')

    def analyze_quality(self):
        _, index = self.selected()
        if index is None or self.quality_busy or self.busy:
            return
        track = self.result.tracks[index]
        self.quality_busy = True
        def worker():
            cfg = self.engine.config_load()
            measured = measure_quality(track, cache_path=self.cache_path, identity=self.engine.quality_identity,
                                       tools=cfg.get('tools', {}), preset=cfg.get('quality_preset'))
            self.messages.put(('quality', (track, measured)))
        self.background(worker)

    def bitrate_tip(self, event):
        if self.tree.identify_column(event.x) != '#3':
            self.hide_tip()
            return
        if self.tooltip is not None or self.tree.identify_row(event.y) not in self.rows:
            return
        tk, ttk = self.app.tk, self.app.ttk
        self.tooltip = tk.Toplevel(self.window)
        self.tooltip.overrideredirect(True)
        self.tooltip.geometry(f'+{event.x_root + 12}+{event.y_root + 16}')
        ttk.Label(self.tooltip, text='Declared kbps → estimated source kbps, when supported.\n'
                  'A quality description is shown when a numeric estimate is unavailable.', padding=5).pack()

    def hide_tip(self):
        if self.tooltip is not None:
            self.tooltip.destroy()
            self.tooltip = None

    def decide_pair(self, action):
        pair = self.detail_pair()
        if pair:
            self.decide((pair,), action)

    def dismiss_group(self):
        group, _ = self.selected()
        if group:
            self.decide(group.pairs, 'Dismissed as not a duplicate')

    def decide(self, pairs, action):
        if self.busy:
            return
        pairs = [p for p in pairs if p.key in self.result.candidates and
                 (p.key in self.result.decisions) == (action is None)]
        if not pairs or action and not self.app.messagebox.askyesno(
                action, f'Apply this decision to {len(pairs)} match(es)?', parent=self.window):
            return
        def apply():
            review_decisions(self.cache_path, ((self.result.tracks[p.left], self.result.tracks[p.right]) for p in pairs),
                             action, identity=self.engine.quality_identity)
            for pair in pairs:
                if action:
                    self.result.decisions[pair.key] = action
                    self.marked.difference_update(pair.key)
                else:
                    self.result.decisions.pop(pair.key, None)
            self.refresh()
        self.app._guard(apply, self.window)

    def confirm_removal(self):
        if self.busy or not self.marked:
            return
        result = self.result
        selected = frozenset(self.marked)
        def prepare():
            plan = planned_removals(result, selected, self.removed)
            cfg = self.engine.config_load()
            referenced = [find_references(result.tracks[i].path, result.root, cfg) for i in selected]
            self.messages.put(('confirmation', (result, selected, plan, referenced)))
        self.background(prepare)

    def apply_removals(self, result, selected, plan, referenced):
        if self.result is not result or self.busy or selected != self.marked:
            return
        lines = [f'Move {len(selected)} selected file(s) to system Trash?']
        for index, (refs, warnings) in zip(selected, referenced):
            lines.append(str(result.tracks[index].path))
            lines.extend((*refs, *warnings))
        if not self.app.messagebox.askyesno('Confirm removals', '\n\n'.join(lines), parent=self.window):
            return
        def apply():
            try:
                paths = {i for pair in plan.values() for i in pair.key}
                if any(not unchanged(result.tracks[i], self.engine.quality_identity) for i in paths):
                    raise ValueError('Files have changed since the scan. Rescan before moving any files.')
                for index, pair in plan.items():
                    trash_candidate(result, pair, index, cache_path=self.cache_path,
                                    identity=self.engine.quality_identity, move=self.runtime.move_to_trash)
                    self.removed.add(index)
                    self.marked.discard(index)
            finally:
                self.refresh()
        self.app._guard(apply, self.window)

    def selected_track(self):
        _, index = self.selected()
        return self.result.tracks[index] if index is not None else None

    def open_location(self):
        path = self.selected_track().path.parent
        self.background(lambda: self.runtime.open_folder(path))

    def listen(self):
        file = self.selected_track().path
        self.preview_cancel.set()
        canceled = self.preview_cancel = threading.Event()

        def play():
            executable = shutil.which('ffplay')
            if not executable:
                with_ffmpeg = self.runtime.find_executable('ffmpeg',
                    explicit=self.engine.config_load().get('tools', {}).get('ffmpeg') or None)
                sibling = Path(with_ffmpeg).with_name('ffplay.exe' if sys.platform == 'win32' else 'ffplay')
                executable = str(sibling) if sibling.is_file() else None
            if executable:
                command = [executable, '-nodisp', '-autoexit', '-loglevel', 'error', str(file)]
            elif sys.platform == 'darwin':
                command = ['/usr/bin/afplay', str(file)]
            else:
                self.runtime.open_folder(file)
                return
            with self.runtime.use_cancellation(canceled.is_set):
                process = self.runtime.run_command(command, capture_output=True, text=True)
            if process.returncode:
                raise ValueError(process.stderr.strip() or f'Unable to play {file.name}.')

        self.background(play)

    def spectrogram(self):
        track = self.selected_track()

        def render():
            with self.runtime.use_tools(self.engine.config_load().get('tools', {})), \
                    self.runtime.use_cancellation(self.canceled.is_set):
                path = self.engine.spectrogram(track.path, track.path.stem,
                                               duration=track.quality.get('decoded_duration') or track.duration or None)
            if path is None:
                raise ValueError(f'Unable to render a spectrogram for {track.path.name}.')
            self.runtime.open_folder(path)

        self.background(render)
