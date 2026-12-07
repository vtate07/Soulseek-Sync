"""Tk review window for the existing Library Duplicates menu."""

from collections import Counter
from datetime import datetime
from itertools import islice
from pathlib import Path
import queue
import shutil
import sys
import threading

from duplicate_references import find_references
from duplicate_waveform import METHOD as WAVEFORM
from duplicate_scan import TIERS, measure_quality, quality_recommendation, review_decision, trash_candidate


PAGE_SIZE = 160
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


class DuplicateReview:
    def __init__(self, app, folder):
        from tkinter import font

        self.app, self.engine, self.runtime = app, app.engine, app.runtime
        self.root = Path(folder)
        self.cache_path = self.engine.DATA / 'duplicates.sqlite3'
        self.result = None
        self.busy = False
        self.quality_busy = False
        self.page = 0
        self.skipped, self.removed = set(), set()
        self.visible = []
        self.canceled = threading.Event()
        self.preview_cancel = threading.Event()
        self.messages = queue.Queue()

        tk, ttk = app.tk, app.ttk
        window = self.window = tk.Toplevel(app.root)
        window.title('Library Duplicates')
        window.geometry('1190x850')
        window.minsize(850, 625)
        window.bind('<Destroy>', self.close)
        main = ttk.Frame(window, padding=12)
        main.pack(fill='both', expand=True)

        scan_controls = ttk.Frame(main)
        scan_controls.pack(fill='x')
        self.path = tk.StringVar(value=str(folder))
        ttk.Label(scan_controls, textvariable=self.path, wraplength=720).pack(side='left', fill='x', expand=True)
        ttk.Button(scan_controls, text='Choose folder', command=self.choose_folder).pack(side='right')
        self.mode = tk.StringVar(value=HIGH_RECALL)
        self.duration_only = tk.BooleanVar()
        self.scan_button = ttk.Button(scan_controls, text='Scan', command=self.scan)
        self.scan_button.pack(side='right', padx=5)

        options = ttk.Frame(main)
        options.pack(fill='x', pady=(5, 0))
        ttk.Combobox(options, textvariable=self.mode, values=(HIGH_RECALL, EXHAUSTIVE), state='readonly',
                     width=14).pack(side='left')
        ttk.Checkbutton(options, text='Include duration-only pairs', variable=self.duration_only).pack(side='left', padx=8)
        self.stop_button = ttk.Button(options, text='Cancel scan', command=self.canceled.set, state='disabled')
        self.stop_button.pack(side='left')
        ttk.Button(options, text='Setup and modes', command=self.help).pack(side='right')
        self.report_button = ttk.Button(options, text='Open scan report', state='disabled',
                                       command=lambda: self.background(lambda: self.runtime.open_folder(self.result.report)))
        self.report_button.pack(side='right', padx=5)
        self.status = tk.StringVar()
        ttk.Label(main, textvariable=self.status, wraplength=1080).pack(anchor='w', pady=(5, 2))
        self.progress = ttk.Progressbar(main, maximum=1)
        self.progress.pack(fill='x', pady=(0, 8))

        filters = ttk.Frame(main)
        filters.pack(fill='x')
        self.view = tk.StringVar(value=CANDIDATES)
        self.tier = tk.StringVar(value='All confidence tiers')
        self.sort = tk.StringVar(value='Confidence')
        self.search = tk.StringVar()
        for variable, values, width in (
                (self.view, (CANDIDATES, DISMISSED, REVIEWED_AUDIO, UNMATCHED), 21),
                (self.tier, ('All confidence tiers', *TIERS), 27),
                (self.sort, ('Confidence', 'Group', 'Similarity score', 'Duration difference', 'Filename'), 20)):
            widget = ttk.Combobox(filters, values=values, width=width, textvariable=variable, state='readonly')
            widget.pack(side='left', padx=(0, 5))
            widget.bind('<<ComboboxSelected>>', lambda _: self.refresh(reset=True))
        search = ttk.Entry(filters, textvariable=self.search, width=30)
        search.pack(side='left', fill='x', expand=True)
        search.bind('<Return>', lambda _: self.refresh(reset=True))
        ttk.Button(filters, text='Filter paths', command=lambda: self.refresh(reset=True)).pack(side='left', padx=5)
        ttk.Button(filters, text='Show skipped', command=self.reset_skips).pack(side='right')

        confidence_controls = ttk.Frame(main)
        confidence_controls.pack(fill='x', pady=(4, 0))
        self.confidence_buttons = []
        for i, tier in enumerate(('All confidence tiers', *TIERS)):
            button = ttk.Button(confidence_controls, command=lambda value=tier: self.show_tier(value), state='disabled')
            button.grid(row=i // 5, column=i % 5, padx=(0, 4), sticky='w')
            self.confidence_buttons.append(button)
        self.reviewed_audio_button = ttk.Button(confidence_controls, text='Reviewed with waveform (0)',
                                                state='disabled', command=self.show_reviewed_audio)
        self.reviewed_audio_button.grid(row=1, column=4, sticky='w')

        table = ttk.Frame(main)
        table.pack(fill='both', expand=True, pady=(5, 2))
        self.tree = ttk.Treeview(table, show='headings', selectmode='browse',
                                 columns=('group', 'tier', 'a', 'b', 'score', 'title_score'), height=9)
        for key, label, width in (('group', 'Group', 65), ('tier', 'Confidence', 220),
                                   ('a', 'File A', 325), ('b', 'File B', 325), ('score', 'Name score', 95), ('title_score', 'Title score', 95)):
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width, stretch=key in ('a', 'b'))
        for orient, position, command in (('vertical', {'row': 0, 'column': 1, 'sticky': 'ns'}, self.tree.yview),
                                           ('horizontal', {'row': 1, 'column': 0, 'sticky': 'ew'}, self.tree.xview)):
            scrollbar = ttk.Scrollbar(table, orient=orient, command=command)
            scrollbar.grid(**position)
            self.tree.configure(**{'yscrollcommand' if orient == 'vertical' else 'xscrollcommand': scrollbar.set})
        self.tree.grid(row=0, column=0, sticky='nsew')
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self.tree.bind('<<TreeviewSelect>>', self.show_pair)

        paging = ttk.Frame(main)
        paging.pack(fill='x')
        self.page_label = tk.StringVar()
        self.previous = ttk.Button(paging, text='Previous', command=lambda: self.change_page(-1))
        self.previous.pack(side='left')
        self.next = ttk.Button(paging, text='Next', command=lambda: self.change_page(1))
        self.next.pack(side='left', padx=5)
        ttk.Label(paging, textvariable=self.page_label).pack(side='left', padx=5)

        pair_panel = ttk.Frame(main)
        pair_panel.pack(fill='both', expand=True)
        pair_panel.columnconfigure(0, weight=1, uniform='file')
        pair_panel.columnconfigure(1, weight=1, uniform='file')
        pair_panel.rowconfigure(0, weight=1)
        self.detail, self.file_buttons = [], []
        self.track_summary_font = font.nametofont('TkDefaultFont', root=window).copy()
        self.track_summary_font.configure(weight='bold')
        for i, label in enumerate(('File A', 'File B')):
            panel = ttk.LabelFrame(pair_panel, text=label, padding=5)
            panel.grid(row=0, column=i, sticky='nsew', padx=(0, 4) if i == 0 else (4, 0))
            details = self.text_panel(panel, 12)
            details.tag_configure('track_summary', font=self.track_summary_font, spacing3=3)
            self.detail.append(details)
            actions = ttk.Frame(panel)
            actions.pack(fill='x', pady=(4, 0))
            buttons = []
            for title, action in (('Listen', self.listen), ('Open folder', self.open_location),
                                  ('Spectrogram', self.spectrogram), ('Move to Trash…', self.confirm_trash)):
                button = ttk.Button(actions, text=title, state='disabled', command=lambda a=action, n=i: a(n))
                button.pack(side='left', padx=(0, 5))
                buttons.append(button)
            self.file_buttons.append(buttons)
        self.evidence = self.text_panel(main, 5)

        decisions = ttk.Frame(main)
        decisions.pack(fill='x', pady=(4, 0))
        self.decision_buttons = []
        for label, action in (('Keep both', lambda: self.decide('Keep both')),
                              ('Dismiss as not a duplicate', lambda: self.decide('Dismissed as not a duplicate')),
                              ('Skip', self.skip), ('Restore pair', lambda: self.decide(None))):
            button = ttk.Button(decisions, text=label, state='disabled', command=action)
            button.pack(side='left', padx=(0, 5))
            self.decision_buttons.append(button)
        ttk.Button(decisions, text='Stop audio', command=lambda: self.preview_cancel.set()).pack(side='right')
        self.window.after(100, self.poll)
        self.scan()

    def text_panel(self, panel, height):
        frame = self.app.ttk.Frame(panel)
        frame.pack(fill='both', expand=True)
        widget = self.app.tk.Text(frame, height=height, width=40, wrap='word', state='disabled')
        scrollbar = self.app.ttk.Scrollbar(frame, command=widget.yview)
        widget.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        widget.pack(side='left', fill='both', expand=True)
        return widget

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

    def help(self):
        self.app.messagebox.showinfo(
            'Duplicate checker setup',
            'Both modes compare all base titles, filenames and available tags. High recall searches indexed audio alignments.\n\n'
            'Waveform alignment also checks sampled sections, including recordings with opposite polarity.\n\n'
            'Exhaustive also searches fixed offsets for unseeded audio pairs. Large libraries can take hours.\n\n'
            'Install FFmpeg and Chromaprint (on macOS: brew install ffmpeg chromaprint). '
            'Install Python dependencies into the app environment with '
            'python -m pip install -r requirements-duplicates.txt. '
            'Restart DJ Sync after setup. The scan runs locally.',
            parent=self.window)

    def scan(self):
        if self.busy:
            return
        self.canceled.clear()
        self.busy = True
        self.scan_button.configure(state='disabled')
        self.stop_button.configure(state='normal')
        self.status.set('Enumerating the selected library…')
        self.show_pair()
        options = {'exhaustive': self.mode.get() == EXHAUSTIVE, 'duration_only': self.duration_only.get()}

        def worker():
            try:
                result = self.engine.library_duplicates(self.root, canceled=self.canceled.is_set,
                                                        progress=lambda *args: self.messages.put(('progress', args)),
                                                        cache_path=self.cache_path, **options)
                self.messages.put(('scan', result))
            except KeyboardInterrupt:
                self.messages.put(('cancel', None))
            except Exception as exc:
                self.messages.put(('scan error', str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def poll(self):
        latest = None
        while True:
            try:
                kind, payload = self.messages.get_nowait()
            except queue.Empty:
                break
            if kind == 'progress':
                latest = payload
                continue
            if kind in ('scan', 'cancel', 'scan error'):
                latest = None
                self.busy = False
                self.scan_button.configure(state='normal')
                self.stop_button.configure(state='disabled')
                if kind == 'scan':
                    self.result = payload
                    self.removed.clear()
                    self.skipped.clear()
                    self.view.set(CANDIDATES)
                    self.tier.set('All confidence tiers')
                    self.search.set('')
                    self.report_button.configure(state='normal' if payload.report else 'disabled')
                    self.refresh(reset=True)
                    self.summary()
                elif kind == 'cancel':
                    self.status.set('Scan cancelled.')
                    self.show_pair()
                else:
                    self.status.set(f'Scan could not finish. {payload}')
                    self.show_pair()
            elif kind == 'error':
                self.app.messagebox.showerror('Library Duplicates', payload, parent=self.window)
            elif kind == 'status':
                self.status.set(payload)
            elif kind == 'references':
                self.ask_trash(*payload)
            elif kind == 'quality':
                track, analysis, error = payload
                if error:
                    track.errors['Quality'] = error
                else:
                    track.quality = analysis
                self.show_pair()
            elif kind == 'quality done':
                self.quality_busy = False
                self.show_pair()
        if latest:
            label, done, total = latest
            self.progress.configure(maximum=max(total or done, 1), value=done)
            self.status.set(f'{label} · {done:,}' + (f' / {total:,}' if total is not None else ''))
        self.window.after(100, self.poll)

    def summary(self):
        stats = self.result.stats
        parts = [f"{stats['unique_candidate_pairs']:,} candidate pairs · {stats['groups']:,} groups",
                 f"{stats['analyzed']:,}/{stats['discovered']:,} files analyzed",
                 f"{stats['metadata_failures']:,} without metadata"]
        dismissed = sum(key in self.result.candidates for key in self.result.decisions)
        if dismissed:
            parts.append(f'{dismissed:,} dismissed or kept (see review filter)')
        reviewed = sum(1 for _ in review_rows(self.result, REVIEWED_AUDIO, removed=self.removed))
        self.reviewed_audio_button.configure(text=f'Reviewed with waveform ({reviewed:,})',
                                             state='normal' if reviewed else 'disabled')
        parts.extend(f"{method} {counts['successes']:,}/{stats['discovered']:,}"
                     for method, counts in stats['fingerprints'].items())
        if stats['warnings']:
            parts.append('Some analysis was limited. See scan report or setup.')
        self.status.set(' · '.join(parts))
        self.progress.configure(maximum=1, value=1)
        active = [pair for pair in self.result.candidates.values()
                  if pair.key not in self.result.decisions and not (set(pair.key) & self.removed)]
        counts = Counter(pair.tier for pair in active)
        labels = ('All', 'Exact', 'Confirmed audio', 'Likely', 'Possible', 'Same title',
                  'Audio partial', 'Alternate', 'Weak')
        quantities = (len(active), *(counts[tier] for tier in TIERS))
        for button, title, count in zip(self.confidence_buttons, labels, quantities):
            button.configure(text=f'{title} ({count:,})', state='normal')

    def show_reviewed_audio(self):
        self.view.set(REVIEWED_AUDIO)
        self.tier.set('All confidence tiers')
        self.search.set('')
        self.refresh(reset=True)

    def show_tier(self, tier):
        self.view.set(CANDIDATES)
        self.tier.set(tier)
        self.refresh(reset=True)

    def change_page(self, delta):
        self.page = max(0, self.page + delta)
        self.refresh()

    def reset_skips(self):
        self.skipped.clear()
        self.refresh(reset=True)

    def refresh(self, *, reset=False):
        if reset:
            self.page = 0
        rows = self.tree.get_children()
        if rows:
            self.tree.delete(*rows)
        self.visible.clear()
        if self.result is None:
            self.show_pair()
            return
        view = self.view.get()
        pairs = review_rows(self.result, view, self.tier.get(), self.search.get(), self.skipped, self.removed)
        offset = self.page * PAGE_SIZE
        if view == UNMATCHED:
            page = list(islice(pairs, offset, offset + PAGE_SIZE + 1))
            more = len(page) > PAGE_SIZE
            page = page[:PAGE_SIZE]
        else:
            sort = self.sort.get()
            sort_key = {
                'Confidence': lambda pair: (TIERS.index(pair.tier), self.result.groups[pair.left], -pair.name_score),
                'Group': lambda pair: (self.result.groups[pair.left], TIERS.index(pair.tier)),
                'Similarity score': lambda pair: -pair.name_score,
                'Duration difference': lambda pair: (pair.duration_difference is None, pair.duration_difference or 0),
                'Filename': lambda pair: self.result.tracks[pair.left].path.name.casefold(),
            }[sort]
            ordered = sorted(pairs, key=sort_key)
            more = len(ordered) > offset + PAGE_SIZE
            page = ordered[offset:offset + PAGE_SIZE]
        if not page and self.page and view != UNMATCHED:
            self.page = max(0, (len(ordered) - 1) // PAGE_SIZE)
            self.refresh()
            return
        self.visible.extend(page)
        for i, pair in enumerate(page):
            a, b = (self.result.tracks[index].path.name for index in pair.key)
            decision = self.result.decisions.get(pair.key)
            tier = f'{pair.tier} · {decision}' if decision else pair.tier
            group = self.result.groups[pair.left] if pair.key in self.result.candidates else '—'
            self.tree.insert('', 'end', iid=str(i), values=(group, tier, a, b,
                                                            f'{pair.name_score:.0f}' if pair.name_score else '—',
                                                            f'{pair.title_score:.0f}' if pair.title_score else '—'))
        if page:
            self.tree.selection_set('0')
        self.page_label.set(f'{offset + 1:,}–{offset + len(page):,}' if page else 'No pairs in this view')
        self.previous.configure(state='normal' if self.page else 'disabled')
        self.next.configure(state='normal' if more else 'disabled')
        self.show_pair()

    def selection(self):
        items = self.tree.selection()
        return self.visible[int(items[0])] if items and int(items[0]) < len(self.visible) else None

    @staticmethod
    def set_text(widget, value, *, highlight_summary=False):
        widget.configure(state='normal')
        widget.delete('1.0', 'end')
        widget.insert('1.0', value)
        if highlight_summary:
            widget.tag_add('track_summary', '1.0', '4.0')
        widget.configure(state='disabled')

    def show_pair(self, _event=None):
        pair = self.selection()
        active = bool(pair and not self.busy)
        candidate = bool(active and pair.key in self.result.candidates)
        dismissed = bool(candidate and pair.key in self.result.decisions)
        for side, buttons in enumerate(self.file_buttons):
            for button in buttons[:3]:
                button.configure(state='normal' if active else 'disabled')
            can_trash = (candidate and not dismissed and sys.platform == 'darwin' and
                         pair.key[side] not in self.result.keepers)
            buttons[3].configure(state='normal' if can_trash else 'disabled')
        for button, enabled in zip(self.decision_buttons,
                                   (candidate and not dismissed, candidate and not dismissed,
                                    candidate and not dismissed, dismissed)):
            button.configure(state='normal' if enabled else 'disabled')
        if pair:
            a, b = (self.result.tracks[i] for i in pair.key)
            for widget, track in zip(self.detail, (a, b)):
                self.set_text(widget, track_details(track), highlight_summary=True)
            lines = [f'Classification · {pair.tier}']
            lines.extend(f'{method} · {reason}' for method, reasons in pair.evidence.items() for reason in reasons)
            lines.extend(pair.audio_status)
            if pair.key in self.result.candidates:
                lines.append(quality_recommendation(a, b, pair))
            elif pair.duration_difference is not None:
                lines.append(f'Duration difference · {pair.duration_difference:.2f} seconds')
            self.set_text(self.evidence, '\n'.join(lines))
            if active and not self.quality_busy:
                self.window.after(240, self.analyze_pair_quality, self.result, pair.key)
        else:
            for widget in (*self.detail, self.evidence):
                self.set_text(widget, '')

    def background(self, action):
        def worker():
            try:
                action()
            except KeyboardInterrupt:
                pass
            except Exception as exc:
                self.messages.put(('error', str(exc)))
        threading.Thread(target=worker, daemon=True).start()

    def analyze_pair_quality(self, result, key):
        pair = self.selection()
        if self.busy or self.quality_busy or result is not self.result or not pair or pair.key != key:
            return
        selected = [result.tracks[i] for i in key if result.tracks[i].metadata
                    and not result.tracks[i].quality and 'Quality' not in result.tracks[i].errors]
        if not selected:
            return
        self.quality_busy = True

        def analyze():
            try:
                with self.runtime.use_cancellation(self.canceled.is_set):
                    config = self.engine.config_load()
                    for track in selected:
                        try:
                            data = measure_quality(track, cache_path=self.cache_path,
                                                   identity=self.engine.quality_identity, tools=config.get('tools', {}),
                                                   preset=config.get('quality_preset'))
                            self.messages.put(('quality', (track, data, '')))
                        except Exception as exc:
                            self.messages.put(('quality', (track, None, str(exc))))
            except Exception as exc:
                for track in selected:
                    self.messages.put(('quality', (track, None, str(exc))))
            finally:
                self.messages.put(('quality done', None))

        self.background(analyze)

    def selected_track(self, side):
        return self.result.tracks[self.selection().key[side]]

    def open_location(self, side):
        path = self.selected_track(side).path.parent
        self.background(lambda: self.runtime.open_folder(path))

    def listen(self, side):
        file = self.selected_track(side).path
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

    def spectrogram(self, side):
        track = self.selected_track(side)

        def render():
            with self.runtime.use_tools(self.engine.config_load().get('tools', {})), \
                    self.runtime.use_cancellation(self.canceled.is_set):
                path = self.engine.spectrogram(track.path, track.path.stem,
                                               duration=track.quality.get('decoded_duration') or track.duration or None)
            if path is None:
                raise ValueError(f'Unable to render a spectrogram for {track.path.name}.')
            self.runtime.open_folder(path)

        self.background(render)

    def decide(self, action):
        pair = self.selection()
        a, b = (self.result.tracks[i] for i in pair.key)
        if action and not self.app.messagebox.askyesno(action, f'{action} for this pair?\n\n{a.path}\n{b.path}',
                                                       parent=self.window):
            return

        def apply():
            review_decision(self.cache_path, a, b, action, identity=self.engine.quality_identity)
            if action:
                self.result.decisions[pair.key] = action
            else:
                self.result.decisions.pop(pair.key, None)
            self.refresh(reset=True)
            self.summary()

        self.app._guard(apply, self.window)

    def skip(self):
        self.skipped.add(self.selection().key)
        self.refresh()

    def confirm_trash(self, side):
        pair = self.selection()
        selected = pair.key[side]
        result = self.result

        def lookup():
            refs, warnings = find_references(result.tracks[selected].path, result.root, self.engine.config_load())
            self.messages.put(('references', (result, pair, selected, refs, warnings)))
        self.background(lookup)

    def ask_trash(self, result, pair, selected, references, warnings):
        if self.busy or result is not self.result or selected in self.removed or pair.key in result.decisions:
            return
        path = result.tracks[selected].path
        other = result.tracks[pair.right if selected == pair.left else pair.left].path
        message = f'Move this file to Trash?\n\n{path}\n\nKeep this file\n{other}'
        if references:
            message += '\n\nThis file is referenced by a DJ library or playlist.\n' + '\n'.join(references)
        if warnings:
            message += '\n\nSome references could not be checked.\n' + '\n'.join(warnings[:3])
        message += '\n\nCheck other DJ libraries for cue, beatgrid and playlist references before confirming.'
        if not self.app.messagebox.askyesno('Move audio file to Trash', message, parent=self.window):
            return

        def move():
            trash_candidate(result, pair, selected, cache_path=self.cache_path,
                            identity=self.engine.quality_identity, move=self.runtime.move_to_trash)
            self.removed.add(selected)
            self.refresh(reset=True)
            self.summary()
            self.status.set(f'Moved to Trash · {path}')

        self.app._guard(move, self.window)
