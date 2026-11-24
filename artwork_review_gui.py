"""Desktop queue for one-track-at-a-time artwork review."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import os
from pathlib import Path
import queue
import threading
import webbrowser

import artwork_discovery as discovery
import artwork_tags as tags
import youtube_api
from artwork_search import ArtworkSearch, Lookup


FILTERS = ('All tracks', 'Missing artwork', 'Low-confidence matches',
           'Existing artwork', 'Marked for replacement', 'Skipped', 'Approved')


@dataclass(eq=False)
class Review:
    track: tags.Track
    outcome: str = ''
    needs_replacement: bool = False
    searched: bool = False
    attempted_url: str = ''
    videos: list = field(default_factory=list)
    selected: int = 0
    confirmed: bool = False
    release: str = ''
    image_ref: str = ''
    image_remote: bool = False
    cover: discovery.Cover | None = None
    cover_preview: bytes = b''
    reviewed: bool = False
    lookup_result: Lookup | None = None
    candidate_index: int = 0

    @property
    def discovery_status(self):
        return self.lookup_result.status if self.lookup_result else 'Ready to search'

    @property
    def video(self):
        return self.videos[self.selected] if self.videos else None

    def matches(self, filter_name):
        if filter_name == 'Missing artwork':
            return not self.track.has_cover
        if filter_name == 'Low-confidence matches':
            if self.cover:
                return self.cover.confidence != 'High'
            return not self.confirmed and not (self.video and all(discovery.match_hint(self.track, self.video)))
        if filter_name == 'Existing artwork':
            return self.track.has_cover
        if filter_name == 'Marked for replacement':
            return self.track.has_cover and self.needs_replacement
        if filter_name in ('Skipped', 'Approved'):
            return self.outcome == filter_name
        return True


def scan(folder, cancelled):
    reviews = []
    errors = []
    for directory, subdirs, names in os.walk(folder, onerror=lambda exc: errors.append(str(exc))):
        if cancelled.is_set():
            break
        subdirs.sort(key=str.casefold)
        for name in sorted(names, key=str.casefold):
            if cancelled.is_set():
                return reviews, errors
            path = Path(directory, name)
            if path.suffix.lower() != '.mp3' or path.is_symlink() or not path.is_file():
                continue
            try:
                reviews.append(Review(tags.inspect_track(path)))
            except (OSError, ValueError) as exc:
                errors.append(f'{path.relative_to(folder)} — {exc}')
    return reviews, errors


class ArtworkReview:
    def __init__(self, app):
        self.app = app
        self.tk, self.ttk = tk, ttk = app.tk, app.ttk
        self.data_dir = Path(app.engine.DATA) / 'YouTube Updater'
        self.search = ArtworkSearch(Path(app.engine.DATA) / 'Artwork Review')
        self.window = tk.Toplevel(app.root)
        self.window.title('Artwork Review')
        height = max(700, min(930, self.window.winfo_screenheight() - 85))
        self.window.geometry(f'1100x{height}')
        self.window.minsize(1010, 700)
        self.window.protocol('WM_DELETE_WINDOW', self.window.withdraw)
        self.window.bind('<Alt-Left>', lambda _: self.move(-1))
        self.window.bind('<Alt-Right>', lambda _: self.move(1))
        self.reviews = []
        self.current = None
        self.generation = 0
        self.video_generation = 0
        self.image_generation = 0
        self.cancel_scan = threading.Event()
        self.results = queue.Queue()
        self.busy_write = False
        self.pending_video = False
        self.replacement = None
        self.images = {}
        self.logo = None
        self.batch_cancel = None
        self.resume_rows = []
        self.restart_batch = False
        self.youtube_session = threading.Event()
        self.list_images = {}
        self.visible_rows = {}

        self.filter = tk.StringVar(master=self.window, value='Missing artwork')
        self.folder = tk.StringVar(master=self.window)
        self.counter = tk.StringVar(master=self.window)
        self.heading = tk.StringVar(master=self.window)
        self.path = tk.StringVar(master=self.window)
        self.status = tk.StringVar(master=self.window)
        self.video_status = tk.StringVar(master=self.window)
        self.url = tk.StringVar(master=self.window)
        self.release = tk.StringVar(master=self.window)
        self.flag = tk.BooleanVar(master=self.window)
        self.youtube_enabled = tk.BooleanVar(master=self.window, value=self.search.cache.setting('youtube'))
        self.auto_find = tk.BooleanVar(master=self.window, value=self.search.cache.setting('auto-find', True))
        self.batch_status = tk.StringVar(master=self.window)
        self.cover_details = tk.StringVar(master=self.window)
        self.bulk_mark = tk.BooleanVar(master=self.window)
        self.source = tk.StringVar(master=self.window)
        self.sources = []
        self.scanning = False

        body = ttk.Frame(self.window, padding=14)
        body.pack(fill='both', expand=True)
        top = ttk.Frame(body)
        top.pack(fill='x')
        self.button(top, 'Choose Library Folder…', self.choose_folder)
        ttk.Label(top, textvariable=self.folder).pack(side='left', padx=8)
        self.unreadable = ttk.Button(top, text='Scan Details', command=self.scan_details)
        self.unreadable.pack(side='right')
        self.unreadable.state(['disabled'])
        self.scan_errors = []
        discover = ttk.Frame(body)
        discover.pack(fill='x', pady=(8, 0))
        self.find_button = self.button(discover, 'Find Artwork for All', self.find_all)
        self.resume_button = self.button(discover, 'Retry Failed / Resume', self.resume_search)
        self.cancel_button = self.button(discover, 'Cancel Search', self.cancel_search)
        ttk.Checkbutton(discover, text='Automatically find artwork after scanning', variable=self.auto_find,
                        command=self.set_automatic).pack(side='left', padx=6)
        self.button(discover, 'Source Diagnostics…', self.source_diagnostics)
        progress_row = ttk.Frame(body)
        progress_row.pack(fill='x', pady=(4, 0))
        self.progress = ttk.Progressbar(progress_row, mode='determinate', length=140)
        self.progress.pack(side='left', padx=(0, 10))
        ttk.Label(progress_row, textvariable=self.batch_status, wraplength=900).pack(side='left')
        controls = ttk.Frame(body)
        controls.pack(fill='x', pady=(8, 2))
        selector = ttk.Combobox(controls, textvariable=self.filter, values=FILTERS, state='readonly', width=25)
        selector.pack(side='left', padx=(0, 8))
        selector.bind('<<ComboboxSelected>>', lambda _: self.refresh_filter())
        self.previous = self.button(controls, 'Previous', lambda: self.move(-1))
        self.next = self.button(controls, 'Next', lambda: self.move(1))
        ttk.Label(controls, textvariable=self.counter).pack(side='left', padx=8)
        self.flag_button = ttk.Checkbutton(controls, text='Mark for replacement', variable=self.flag,
                                           command=self.set_flag)
        self.flag_button.pack(side='right')
        listing = ttk.Frame(body)
        listing.pack(fill='x', pady=(1, 5))
        style = ttk.Style(self.window)
        style.configure('Artwork.Treeview', rowheight=42)
        self.track_list = ttk.Treeview(
            listing, columns=('track', 'release', 'source', 'confidence', 'state'),
            height=3, selectmode='browse', style='Artwork.Treeview')
        for name, label, width in (('#0', 'Cover', 55), ('track', 'Track', 255), ('release', 'Release', 215),
                                   ('source', 'Source', 190), ('confidence', 'Confidence', 90),
                                   ('state', 'Discovery / review', 180)):
            self.track_list.heading(name, text=label)
            self.track_list.column(name, width=width, minwidth=45, stretch=name not in ('#0', 'confidence'))
        self.track_list.pack(side='left', fill='x', expand=True)
        scroll = ttk.Scrollbar(listing, orient='vertical', command=self.track_list.yview)
        scroll.pack(side='right', fill='y')
        self.track_list.configure(yscrollcommand=scroll.set)
        self.track_list.bind('<<TreeviewSelect>>', self.select_track)
        ttk.Label(body, textvariable=self.heading, font='TkHeadingFont', wraplength=850).pack(anchor='w')
        ttk.Label(body, textvariable=self.path, wraplength=870).pack(anchor='w', pady=(2, 7))

        panels = ttk.Frame(body)
        panels.pack(fill='both', expand=True)
        panels.columnconfigure((0, 1), weight=1, uniform='panels')
        panels.rowconfigure(0, weight=1)
        art = ttk.LabelFrame(panels, text='MP3 artwork', padding=10)
        art.grid(row=0, column=0, sticky='nsew', padx=(0, 7))
        art.columnconfigure((0, 1), weight=1, uniform='covers')
        ttk.Label(art, text='Existing cover').grid(row=0, column=0)
        ttk.Label(art, text='Proposed cover').grid(row=0, column=1)
        self.existing = ttk.Label(art, anchor='center', wraplength=185)
        self.existing.grid(row=1, column=0, sticky='nsew')
        self.proposed = ttk.Label(art, anchor='center', wraplength=185)
        self.proposed.grid(row=1, column=1, sticky='nsew')
        art.rowconfigure(1, weight=1)
        self.local_button = ttk.Button(art, text='Choose Image…', command=self.choose_image)
        self.local_button.grid(row=2, column=0, pady=5)
        self.remote_button = ttk.Button(art, text='Use Release Image URL…', command=self.choose_remote_image)
        self.remote_button.grid(row=2, column=1, pady=5)
        ttk.Label(art, text='Choose an image you have permission to embed.', wraplength=390).grid(
            row=3, column=0, columnspan=2)
        ttk.Label(art, textvariable=self.cover_details, wraplength=440).grid(row=4, column=0, columnspan=2)
        self.other_cover = ttk.Button(art, text='Try Another Candidate', command=self.next_candidate)
        self.other_cover.grid(row=5, column=0, columnspan=2, pady=(2, 0))

        video_panel = ttk.LabelFrame(panels, text='Video identification', padding=10)
        video_panel.grid(row=0, column=1, sticky='nsew', padx=(7, 0))
        bar = ttk.Frame(video_panel)
        bar.pack(fill='x')
        self.youtube_brand = ttk.Button(bar, text='YouTube', command=self.open_video)
        self.youtube_brand.pack(side='left', padx=(0, 5))
        self.button(bar, 'Open Search', lambda: self.current and
                    webbrowser.open(discovery.youtube_search_url(self.current.track)))
        self.button(bar, 'Search API', self.search_current)
        self.button(bar, 'YouTube Settings…', self.youtube_privacy)
        url_row = ttk.Frame(video_panel)
        url_row.pack(fill='x', pady=5)
        entry = ttk.Entry(url_row, textvariable=self.url)
        entry.pack(side='left', fill='x', expand=True, padx=(0, 5))
        entry.bind('<Return>', lambda _: self.lookup())
        self.button(url_row, 'Preview URL', self.lookup)
        self.video_picker = ttk.Combobox(video_panel, state='disabled')
        self.video_picker.pack(fill='x')
        self.video_picker.bind('<<ComboboxSelected>>', self.select_video)
        ttk.Label(video_panel, textvariable=self.video_status, wraplength=420).pack(anchor='w', pady=(4, 0))
        self.thumbnail = ttk.Label(video_panel, anchor='center', cursor='hand2')
        self.thumbnail.pack(fill='both', expand=True)
        self.thumbnail.bind('<Button-1>', lambda _: self.open_video())
        self.confirm_button = ttk.Button(video_panel, text='Confirm Recording and Version', command=self.confirm)
        self.confirm_button.pack(pady=(2, 0))

        sources = ttk.Frame(body)
        sources.pack(fill='x', pady=(8, 0))
        ttk.Label(sources, text='Release').pack(side='left', padx=(0, 6))
        self.release_entry = ttk.Entry(sources, textvariable=self.release, width=25)
        self.release_entry.pack(side='left', padx=(0, 8))
        self.source_picker = ttk.Combobox(sources, textvariable=self.source, state='disabled', width=37)
        self.source_picker.pack(side='left', fill='x', expand=True, padx=(0, 6))
        self.open_source = self.button(sources, 'Find Release Artwork', self.open_release)
        commands = ttk.Frame(body)
        commands.pack(fill='x', pady=(8, 0))
        self.approve_button = self.button(commands, 'Approve and Save', self.approve)
        self.skip_button = self.button(commands, 'Skip', self.skip)
        self.bulk_check = ttk.Checkbutton(commands, text='Reviewed for bulk approval',
                                         variable=self.bulk_mark, command=self.mark_reviewed)
        self.bulk_check.pack(side='left', padx=8)
        self.bulk_button = self.button(commands, 'Approve Reviewed High-Confidence Covers…', self.approve_bulk)
        ttk.Label(body, textvariable=self.status, wraplength=865).pack(anchor='w', pady=(4, 0))
        self.load_track(None)
        self.window.after(60, self.poll)
        self.load_logo()

    def button(self, parent, text, action):
        result = self.ttk.Button(parent, text=text, command=action)
        result.pack(side='left', padx=(0, 5))
        return result

    def work(self, job, done, failed=None, *, writing=False):
        def run():
            try:
                self.results.put((done, job()))
            except Exception as exc:
                self.results.put((failed or self.status.set, str(exc)))
        threading.Thread(target=run, daemon=not writing).start()

    def poll(self):
        while True:
            try:
                callback, value = self.results.get_nowait()
            except queue.Empty:
                break
            callback(value)
        self.window.after(60, self.poll)

    def load_logo(self):
        logo_path = Path(__file__).with_name('youtube-attribution.png')
        if logo_path.is_file():
            self.logo = self.tk.PhotoImage(master=self.window, file=str(logo_path))
            self.youtube_brand.configure(image=self.logo, text='')

    def choose_folder(self, *, initial=None):
        if self.busy_write:
            return
        folder = initial or self.app.filedialog.askdirectory(
            parent=self.window, initialdir=self.folder.get() or self.app.library_root, mustexist=True)
        if not folder:
            return
        root = Path(folder).expanduser().resolve()
        if not root.is_dir():
            self.status.set('Choose an existing library folder.')
            return
        self.cancel_search()
        self.resume_rows = []
        self.restart_batch = False
        self.cancel_scan.set()
        cancel = self.cancel_scan = threading.Event()
        self.scanning = True
        self.folder.set(str(root))
        self.status.set('Scanning MP3 tags…')
        self.scan_errors = []
        self.unreadable.state(['disabled'])
        previous = {row.track.path: row for row in self.reviews}
        old_path = self.current.track.path if self.current else None
        self.reviews = []
        self.sync_list()
        self.load_track(None)

        def scanned(result):
            if cancel.is_set():
                return
            rows, self.scan_errors = result
            self.scanning = False
            self.reviews = [previous[row.track.path] if row.track.path in previous and
                            previous[row.track.path].track.identity == row.track.identity else row for row in rows]
            if self.scan_errors:
                self.unreadable.state(['!disabled'])
            self.status.set(f'{len(rows)} MP3s ready · {len(self.scan_errors)} unreadable')
            self.refresh_filter(next((row for row in self.reviews if row.track.path == old_path), None))
            self.maybe_auto_find()

        def failed(message):
            if not cancel.is_set():
                self.scanning = False
                self.status.set(message)
                self.refresh_filter()

        def scan_library():
            rows, errors = scan(root, cancel)
            if not cancel.is_set():
                tags.enrich_tracks([row.track for row in rows], getattr(self.app.engine, 'DATABASE', None))
            return rows, errors

        self.work(scan_library, scanned, failed)

    def scan_details(self):
        self.app.messagebox.showinfo('Artwork Scan Details', '\n'.join(self.scan_errors[:15]) +
                                     ('\n…' if len(self.scan_errors) > 15 else ''), parent=self.window)

    def set_automatic(self):
        self.search.cache.set_setting('auto-find', self.auto_find.get())
        self.maybe_auto_find()

    def configured_key(self):
        if self.youtube_enabled.get():
            try:
                return discovery.api_key(self.data_dir)
            except (OSError, ValueError) as exc:
                self.batch_status.set(str(exc))
        return ''

    def maybe_auto_find(self):
        if self.auto_find.get() and self.reviews and not self.scanning:
            if self.batch_cancel:
                self.restart_batch = self.batch_cancel.is_set()
            elif not self.busy_write:
                self.start_batch(self.filtered())

    def find_all(self):
        self.start_batch(self.filtered())

    def cancel_search(self):
        if self.batch_cancel:
            self.restart_batch = False
            self.batch_cancel.set()
            self.batch_status.set('Stopping after the current request…')
            self.navigation()

    def resume_search(self):
        self.start_batch(self.resume_rows)

    def start_batch(self, rows):
        if self.scanning or self.batch_cancel or self.busy_write:
            return
        rows = [row for row in rows if row.outcome != 'Approved']
        if not rows:
            self.batch_status.set('No tracks to search in this view.')
            return
        key = self.configured_key()
        token = self.cancel_scan
        cancelled = self.batch_cancel = threading.Event()
        youtube_session = self.youtube_session
        youtube_enabled = self.youtube_enabled.get()
        local_art = [row.track for row in self.reviews if row.track.has_cover]
        self.progress.configure(maximum=len(rows), value=0)
        self.batch_status.set(f'Searching 0 of {len(rows)} tracks…')
        self.resume_rows = rows
        completed = set()
        self.navigation()

        def progress(index, source):
            if token is self.cancel_scan and self.batch_cancel is cancelled and not cancelled.is_set():
                self.batch_status.set(f'{index + 1}/{len(rows)} · Searching {source} · {self.search_summary()}')

        def update(item):
            index, result = item
            if token is not self.cancel_scan:
                return
            completed.add(index)
            row = rows[index]
            previous = row.cover
            if not result.candidates and result.retryable and row.lookup_result:
                result.candidates = row.lookup_result.candidates
            row.lookup_result = result
            if result.videos is not None and not youtube_session.is_set() and not (
                row.attempted_url or row.confirmed or (row is self.current and self.pending_video)
            ):
                row.videos = result.videos
                row.searched = True
                row.selected = discovery.preferred_index(row.track, row.videos) if row.videos else 0
                if row is self.current:
                    self.url.set(discovery.video_url(row.video.id) if row.video else '')
                    self.render_video()
            index = next((i for i, (cover, _) in enumerate(result.candidates) if cover == previous), 0)
            self.select_candidate(row, index)
            self.progress.configure(value=len(completed))
            self.batch_status.set(f'Processed {len(completed)}/{len(rows)} · {self.search_summary()}')

        def done(message=None):
            self.batch_cancel = None
            if token is self.cancel_scan:
                self.resume_rows = [row for index, row in enumerate(rows)
                                    if index not in completed or row.lookup_result and row.lookup_result.retryable]
                state = 'Search cancelled' if cancelled.is_set() else 'Search finished'
                self.batch_status.set(f'{state} · {len(completed)}/{len(rows)} · {self.search_summary()}'
                                      + (f' · {message}' if message else ''))
            self.navigation()
            if self.restart_batch:
                self.restart_batch = False
                self.maybe_auto_find()

        def deliver(*result):
            self.results.put((update, result))

        tracks = [row.track for row in rows]
        self.work(lambda: self.search.batch(
            tracks, key=key, cancelled=cancelled, youtube_session=youtube_session,
            youtube_enabled=youtube_enabled, local_art=local_art, deliver=deliver,
            progress=lambda index, source: self.results.put((lambda item: progress(*item), (index, source)))),
            done, done)

    def search_summary(self):
        results = [row.lookup_result for row in self.reviews if row.lookup_result]
        found = sum(bool(result.candidates) for result in results)
        multiple = sum(len(result.candidates) > 1 for result in results)
        temporary = sum(result.retryable for result in results)
        missing = sum(not result.candidates and not result.retryable for result in results)
        return f'{len(self.reviews)} scanned · {found} with art · {multiple} multiple · {missing} without art · {temporary} delayed'

    def source_diagnostics(self):
        dialog = self.tk.Toplevel(self.window)
        dialog.title('Artwork Source Diagnostics')
        dialog.geometry('880x520')
        text = self.tk.Text(dialog, wrap='word', padx=10, pady=10)
        scroll = self.ttk.Scrollbar(dialog, command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        text.pack(fill='both', expand=True)
        results = [(row, row.lookup_result) for row in self.reviews if row.lookup_result]
        statuses = Counter(result.status for _, result in results)
        issues = Counter((source, message) for _, result in results for source, message, _ in result.issues)
        text.insert('end', self.search_summary() + '\n\n')
        for label, count in statuses.items():
            text.insert('end', f'{count} · {label}\n')
        for (source, message), count in issues.items():
            text.insert('end', f'{count} · {source} · {message}\n')
        for row, result in results:
            text.insert('end', f'\n{row.track.artist} — {row.track.title} · {result.status}\n')
            for edition in result.editions:
                text.insert('end', f'  Matching release · {edition.title} · {edition.id}\n')
            for source, message, _ in result.issues:
                text.insert('end', f'  {source} · {message}\n')
            for source, query, status in result.trace:
                text.insert('end', f'  {source} · {status} · {query}\n')
        text.configure(state='disabled')

    def select_candidate(self, row, index):
        candidate = row.lookup_result.candidates[index] if row.lookup_result and row.lookup_result.candidates else (None, b'')
        if candidate != (row.cover, row.cover_preview):
            row.cover, row.cover_preview = candidate
            row.reviewed = False
            self.list_images.pop(str(id(row)), None)
        row.candidate_index = index
        if row is self.current:
            self.show_discovered_cover()
            self.render_sources()
        self.sync_list(row)
        self.navigation()

    def next_candidate(self):
        row = self.current
        if row and row.lookup_result and len(row.lookup_result.candidates) > 1 and not self.busy_write:
            row.image_ref = ''
            self.image_generation += 1
            self.replacement = None
            self.select_candidate(row, (row.candidate_index + 1) % len(row.lookup_result.candidates))

    def filtered(self):
        return [row for row in self.reviews if row.matches(self.filter.get())]

    def sync_list(self, changed=None):
        rows = {str(id(row)): row for row in self.filtered()}
        if rows.keys() != self.visible_rows.keys():
            self.track_list.delete(*self.track_list.get_children())
            self.list_images.clear()
            self.visible_rows = rows
            for key, row in rows.items():
                self.track_list.insert('', 'end', iid=key)
                self.update_list_row(row)
        elif changed and str(id(changed)) in rows:
            self.update_list_row(changed)
        if self.current and str(id(self.current)) in rows:
            key = str(id(self.current))
            if self.track_list.selection() != (key,):
                self.track_list.selection_set(key)
                self.track_list.see(key)

    def update_list_row(self, row):
        key = str(id(row))
        if row.cover_preview and key not in self.list_images:
            photo = self.tk.PhotoImage(master=self.window, data=row.cover_preview, format='png')
            scale = max(1, (max(photo.height(), photo.width()) + 35) // 36)
            self.list_images[key] = photo.subsample(scale)
        artwork = row.cover
        state = row.outcome or ('Reviewed' if row.reviewed else row.discovery_status)
        self.track_list.item(key, image=self.list_images.get(key, ''), values=(
            ' — '.join(filter(None, (row.track.artist, row.track.title))), artwork.release if artwork else '',
            artwork.source if artwork else ('YouTube · video only' if row.video else ''),
            artwork.confidence if artwork else '', state))

    def select_track(self, _):
        selection = self.track_list.selection()
        row = self.visible_rows.get(selection[0]) if selection else None
        if row and row is not self.current and not self.busy_write:
            self.load_track(row)

    def refresh_filter(self, preferred=None):
        if self.busy_write:
            return
        rows = self.filtered()
        selected = preferred or self.current
        self.load_track(selected if selected in rows else (rows[0] if rows else None))

    def move(self, step):
        if self.busy_write:
            return
        rows = self.filtered()
        if not rows:
            self.load_track(None)
        elif self.current not in rows:
            self.load_track(rows[0] if step > 0 else rows[-1])
        else:
            index = rows.index(self.current) + step
            if 0 <= index < len(rows):
                self.load_track(rows[index])

    def navigation(self):
        rows = self.filtered()
        index = rows.index(self.current) if self.current in rows else -1
        self.counter.set(f'{index + 1} / {len(rows)}' if index >= 0 else f'{len(rows)} in filter')
        self.previous.state(['!disabled'] if rows and index != 0 and not self.busy_write else ['disabled'])
        self.next.state(['!disabled'] if rows and index < len(rows) - 1 and not self.busy_write else ['disabled'])
        self.skip_button.state(['!disabled'] if self.current and not self.busy_write else ['disabled'])
        row = self.current
        enabled = row and (self.replacement or (row.cover_preview and not row.image_ref and row.outcome != 'Approved'))
        enabled = enabled and not self.busy_write
        self.approve_button.state(['!disabled'] if enabled else ['disabled'])
        self.local_button.state(['!disabled'] if self.current and not self.busy_write else ['disabled'])
        self.remote_button.state(['!disabled'] if self.current and not self.busy_write else ['disabled'])
        self.other_cover.state(['!disabled'] if row and row.lookup_result and
                               len(row.lookup_result.candidates) > 1 and not self.busy_write else ['disabled'])
        self.flag_button.state(['!disabled'] if self.current and self.current.track.has_cover else ['disabled'])
        self.bulk_mark.set(bool(row and row.reviewed))
        self.bulk_check.state(['!disabled'] if self.bulk_eligible(row) and not self.busy_write else ['disabled'])
        self.bulk_button.state(['!disabled'] if self.bulk_rows() and not self.busy_write else ['disabled'])
        can_find = rows and not (self.scanning or self.batch_cancel or self.busy_write)
        self.find_button.state(['!disabled'] if can_find else ['disabled'])
        self.resume_button.state(['!disabled'] if not (self.scanning or self.batch_cancel or self.busy_write)
                                 and self.resume_rows else ['disabled'])
        self.cancel_button.state(['!disabled'] if self.batch_cancel and not self.batch_cancel.is_set()
                                 else ['disabled'])

    def set_image(self, widget, data, empty):
        image = self.tk.PhotoImage(master=self.window, data=data, format='png') if data else None
        self.images[widget] = image
        widget.configure(image=image or '', text='' if image else empty)

    def load_track(self, row):
        if self.current:
            self.current.release = self.release.get()
        self.current = row
        self.generation += 1
        token = self.generation
        self.replacement = None
        self.pending_video = False
        self.url.set((row.attempted_url or (discovery.video_url(row.video.id) if row.video else '')) if row else '')
        self.release.set(row.release if row else '')
        self.flag.set(bool(row and row.needs_replacement))
        self.set_image(self.existing, b'', 'No embedded cover')
        self.show_discovered_cover()
        self.sync_list()
        self.navigation()
        self.render_video()
        if not row:
            self.heading.set('' if self.scanning else 'No tracks in this view')
            self.path.set('')
            return
        track = row.track
        self.heading.set(' — '.join(filter(None, (track.artist, track.title))))
        relative = track.path.relative_to(self.folder.get())
        self.path.set(f'{relative}' + (f'  ·  {row.outcome}' if row.outcome else ''))
        if track.has_cover:
            self.set_image(self.existing, b'', 'Loading cover…')
            def existing(data):
                if self.generation == token:
                    self.set_image(self.existing, data, 'Cover preview unavailable')
            self.work(lambda: tags.image_preview(tags.existing_image(track)), existing,
                      lambda _: existing(b''))
        if row.image_ref:
            self.preview_image(row.image_ref, remote=row.image_remote)

    def show_discovered_cover(self):
        row = self.current
        artwork = row.cover if row else None
        if row and row.image_ref:
            self.cover_details.set('Authorized release image URL' if row.image_remote
                                   else f'Local image · {Path(row.image_ref).name}')
            return
        self.cover_details.set(f'{artwork.release} · {artwork.source} · {artwork.confidence} confidence\n'
                               f'{artwork.evidence} · {row.candidate_index + 1}/{len(row.lookup_result.candidates)}'
                               if artwork else (row.discovery_status if row else ''))
        preview = row.cover_preview if artwork and row.outcome != 'Approved' else b''
        self.set_image(self.proposed, preview, 'Choose a JPEG or PNG')

    def set_flag(self):
        if self.current:
            self.current.needs_replacement = self.flag.get()
            self.sync_list(self.current)
            self.navigation()

    def edit_key(self):
        from tkinter import simpledialog
        try:
            settings = youtube_api.load_settings(self.data_dir)
            value = simpledialog.askstring('Optional YouTube API Key',
                                           'Paste a YouTube Data API key for public search. Leave blank to clear.',
                                           parent=self.window, show='•')
            if value is not None:
                youtube_api.save_settings(self.data_dir, value.strip(), settings['client_file'])
                if value.strip():
                    self.maybe_auto_find()
        except (OSError, ValueError) as exc:
            self.status.set(str(exc))

    def youtube_privacy(self):
        dialog = self.tk.Toplevel(self.window)
        dialog.title('YouTube Settings')
        dialog.transient(self.window)
        body = self.ttk.Frame(dialog, padding=14)
        body.pack(fill='both', expand=True)
        self.ttk.Label(body, wraplength=480, justify='left', text=(
            'By using the YouTube features in Artwork Review, you agree to the YouTube Terms of Service. '
            'When enabled, Artwork Review uses YouTube API Services to send artists and track '
            'titles in the selected review queue for searches and video IDs for previews. '
            'The best public video result is cached locally for up to seven days. Video thumbnails '
            'are displayed in memory for review. This feature uses no Google sign-in or browser cookies. '
            'An API key entered here is stored on this computer and can be cleared in API Key. '
            'Turning previews off clears the video results. Browser links use your browser’s settings.'
        )).pack(anchor='w', pady=(0, 10))
        self.ttk.Checkbutton(body, text='Enable previews and API search', variable=self.youtube_enabled,
                             command=self.toggle_youtube).pack(anchor='w', pady=(0, 8))
        self.button(body, 'API Key…', self.edit_key)
        self.button(body, 'YouTube Terms of Service', lambda: webbrowser.open('https://www.youtube.com/t/terms'))
        self.button(body, 'Google Privacy Policy', lambda: webbrowser.open('https://policies.google.com/privacy'))

    def toggle_youtube(self):
        if self.youtube_enabled.get():
            if not self.app.messagebox.askyesno(
                'Enable YouTube previews?',
                'Artwork Review will send search terms for the selected review queue and requested video IDs to '
                'YouTube. The best public video result is cached locally for up to seven days. '
                'By enabling this, you agree to the YouTube Terms of Service and the Artwork Review privacy '
                'policy under Terms & Privacy.', parent=self.window,
            ):
                self.youtube_enabled.set(False)
                return
            self.youtube_session = threading.Event()
            self.search.cache.set_setting('youtube', True)
            self.maybe_auto_find()
        else:
            self.youtube_session.set()
            self.cancel_search()
            self.search.cache.set_setting('youtube', False)
            self.search.cache.clear_youtube()
            row = self.current
            if row:
                row.release = ''
                self.release.set('')
            for review in self.reviews:
                review.videos = []
                review.confirmed = review.searched = False
                review.release = ''
            self.load_track(row)
            self.maybe_auto_find()

    def search_current(self):
        row = self.current
        if not row or self.pending_video:
            return
        if not self.youtube_enabled.get():
            self.video_status.set('Enable YouTube previews and API search first.')
            return
        key = self.configured_key()
        if not key:
            self.video_status.set('Add an API key for automatic search, or paste a YouTube link.')
            return
        cancel = self.youtube_session
        self.request_videos(lambda: self.search.video(row.track, key, cancel, preferred_only=False),
                            'Searching YouTube…', manual=False)

    def lookup(self):
        if not self.current:
            return
        if not self.youtube_enabled.get():
            self.video_status.set('Enable YouTube previews and API search first.')
            return
        try:
            self.current.attempted_url = self.url.get().strip()
            ident = discovery.video_id(self.current.attempted_url)
        except ValueError as exc:
            self.video_status.set(str(exc))
            return
        try:
            key = discovery.api_key(self.data_dir)
        except (OSError, ValueError):
            key = ''
        self.request_videos(lambda: [discovery.lookup_video(ident, key)], 'Loading YouTube preview…', manual=True)

    def request_videos(self, operation, status, *, manual):
        row = self.current
        track_token = self.generation
        self.video_generation += 1
        video_token = self.video_generation
        self.pending_video = True
        self.video_status.set(status)
        self.confirm_button.state(['disabled'])
        self.video_picker.configure(state='disabled')

        def active():
            return self.generation == track_token and self.video_generation == video_token

        def done(videos):
            if not active():
                return
            self.pending_video = False
            if not manual:
                row.searched = True
            if not videos:
                self.render_video()
                self.video_status.set('No YouTube videos found. Try the browser search or a pasted URL.')
                return
            self.choose_recording(row, videos, 0 if manual else discovery.preferred_index(row.track, videos))
            self.sync_list(row)

        def failed(message):
            if active():
                self.pending_video = False
                if not manual:
                    row.searched = True
                self.render_video()
                self.video_status.set(message)

        self.work(operation, done, failed)

    def choose_recording(self, row, videos, index):
        previous = row.video
        row.videos, row.selected = videos, index
        if not previous or previous.id != row.video.id:
            row.confirmed = False
            self.release.set('')
            row.release = ''
        self.url.set(discovery.video_url(row.video.id))
        self.render_video()
        self.navigation()

    def select_video(self, _):
        if self.current and not self.pending_video:
            self.choose_recording(self.current, self.current.videos, self.video_picker.current())

    def render_video(self):
        row = self.current
        video = row.video if row else None
        self.video_generation += 1
        token = self.video_generation
        self.set_image(self.thumbnail, b'', '')
        values = [f'{item.title} — {item.channel}' for item in row.videos] if row else []
        self.video_picker.configure(values=values, state='readonly' if values else 'disabled')
        if values:
            self.video_picker.current(row.selected)
        else:
            self.video_picker.set('')
        self.confirm_button.configure(text='Recording and Version Confirmed' if row and row.confirmed
                                      else 'Confirm Recording and Version')
        self.confirm_button.state(['!disabled'] if video and not row.confirmed else ['disabled'])
        self.render_sources()
        if not video:
            self.video_status.set('Paste a YouTube video URL or open a search.' if row else '')
            return
        exact, official = discovery.match_hint(row.track, video)
        match = ('Recording confirmed' if row.confirmed else
                 'Matching title and version · possible official upload' if exact and official else
                 'Check the recording and version')
        self.video_status.set(f'{video.title}\n{video.channel} · {match}')
        def show(data):
            if self.video_generation == token:
                self.set_image(self.thumbnail, data, 'Open on YouTube to view the video')
        self.work(lambda: discovery.thumbnail_preview(video), show, lambda _: show(b''))

    def open_video(self):
        if self.current:
            try:
                ident = discovery.video_id(self.url.get())
            except ValueError:
                if self.current.video:
                    ident = self.current.video.id
                else:
                    webbrowser.open(discovery.youtube_search_url(self.current.track))
                    return
            webbrowser.open(discovery.video_url(ident))
        else:
            webbrowser.open('https://www.youtube.com/')

    def confirm(self):
        row = self.current
        if row and row.video and not self.pending_video:
            row.confirmed = True
            row.release = discovery.release_hint(row.track, row.video)
            self.release.set(row.release)
            self.render_video()
            self.navigation()
            self.status.set('Recording confirmed. Check the artist or label release for the matching cover.')

    def render_sources(self):
        row = self.current
        self.sources = self.release_sources()
        self.source_picker.configure(values=[label for label, _ in self.sources],
                                     state='readonly' if self.sources else 'disabled')
        if self.sources:
            self.source_picker.current(0)
        else:
            self.source.set('')
        self.release_entry.state(['!disabled'] if row and row.confirmed else ['disabled'])
        self.open_source.state(['!disabled'] if self.sources else ['disabled'])

    def release_sources(self):
        row = self.current
        sources = []
        if row and row.cover and row.cover.source == discovery.CATALOG:
            sources.append(('Proposed edition · Cover Art Archive',
                            f'https://musicbrainz.org/release/{row.cover.reference}/cover-art'))
        if row:
            sources.extend(discovery.release_links(row.track, row.video if row.confirmed else None,
                                                  self.release.get() if row.confirmed else ''))
        return sources

    def open_release(self):
        row = self.current
        index = self.source_picker.current()
        if row and 0 <= index < len(self.sources):
            row.release = self.release.get()
            webbrowser.open(self.release_sources()[index][1])

    def choose_image(self):
        if not self.current or self.busy_write:
            return
        filename = self.app.filedialog.askopenfilename(
            parent=self.window, title='Choose replacement cover',
            filetypes=[('JPEG and PNG images', '*.jpg *.jpeg *.png'), ('All files', '*')])
        if filename:
            self.preview_image(filename)

    def choose_remote_image(self):
        from tkinter import simpledialog
        if not self.current or self.busy_write:
            return
        url = simpledialog.askstring(
            'Authorized Release Artwork',
            'Enter a direct JPEG or PNG URL if the source permits downloading and embedding this cover. '
            'Continuing confirms you have that permission.', parent=self.window)
        if url and url.strip():
            self.preview_image(url.strip(), remote=True)

    def preview_image(self, reference, *, remote=False):
        row = self.current
        self.image_generation += 1
        token = (self.generation, self.image_generation)
        self.replacement = None
        row.image_ref, row.image_remote = reference, remote
        row.reviewed = False
        self.show_discovered_cover()
        self.sync_list(row)
        self.navigation()
        self.set_image(self.proposed, b'', 'Loading cover…')

        def loaded(result):
            if token == (self.generation, self.image_generation):
                self.replacement, data = result
                self.set_image(self.proposed, data, '')
                self.navigation()

        def failed(message):
            if token == (self.generation, self.image_generation):
                row.image_ref = ''
                self.show_discovered_cover()
                self.status.set(message)
                self.navigation()

        source = discovery.release_image if remote else tags.local_image
        self.work(lambda: source(reference), loaded, failed)

    def skip(self):
        if self.current and not self.busy_write:
            self.current.outcome = 'Skipped'
            self.current.reviewed = False
            self.sync_list(self.current)
            self.status.set('Skipped. Use Previous or the Skipped filter to revisit.')
            self.advance()

    @staticmethod
    def bulk_eligible(row):
        return bool(row and row.cover and row.cover.confidence == 'High' and row.cover_preview
                    and not row.image_ref and row.outcome not in ('Skipped', 'Approved'))

    def bulk_rows(self):
        return [row for row in self.filtered() if row.reviewed and self.bulk_eligible(row)]

    def mark_reviewed(self):
        if self.bulk_eligible(self.current):
            self.current.reviewed = self.bulk_mark.get()
            self.sync_list(self.current)
            self.navigation()

    def approve_bulk(self):
        rows = self.bulk_rows()
        if not rows or not self.writable_now():
            return
        reviewed = [(row, row.cover, row.cover_preview) for row in rows]
        if self.app.messagebox.askyesno(
                'Approve reviewed covers?',
                f'Embed the covers for {len(rows)} reviewed high-confidence tracks in this view? '
                'Continue only if you have permission to embed each cover.',
                parent=self.window):
            if any(not row.reviewed or not self.bulk_eligible(row) or
                   row.cover != cover or row.cover_preview != preview for row, cover, preview in reviewed):
                self.status.set('A cover changed during review. Review the current proposal before approving.')
            elif self.writable_now():
                self.save_covers([(row, cover, None) for row, cover, _ in reviewed], bulk=True)

    def approve(self):
        row, image = self.current, self.replacement
        cover = row.cover if row and row.cover_preview and not row.image_ref and row.outcome != 'Approved' else None
        shown = row.cover_preview if cover else b''
        if not row or not (image or cover) or not self.writable_now():
            return
        if cover and not image and not self.app.messagebox.askyesno(
                'Approve release cover?',
                f'Embed the cover for {cover.release} from {cover.source}? '
                'Continue only if you have permission to embed this cover.',
                parent=self.window):
            return
        if cover and (row.cover != cover or row.cover_preview != shown):
            self.status.set('This cover changed during review. Review the current proposal before approving.')
        elif self.writable_now():
            self.save_covers([(row, cover, image)], bulk=False)

    def writable_now(self):
        if self.busy_write:
            return False
        if self.app.worker.busy or any(window and window.active for window in
                                      (self.app.overnight_window, self.app.youtube_window)):
            self.status.set('Wait for the active library job to finish before saving artwork.')
            return False
        return True

    def save_covers(self, choices, *, bulk):
        # Freeze both the approved cover and the identity the reviewer saw.
        approved = [(row, row.track, cover, image, row.cover_preview) for row, cover, image in choices]
        self.busy_write = True
        self.navigation()
        self.status.set(f'Saving {len(approved)} approved cover(s)…')

        def save():
            updates, failures = [], []
            for row, track, cover, image, shown in approved:
                try:
                    if image is None and cover.source == discovery.CATALOG:
                        image = discovery.catalog_artwork(cover, preview=False)
                    elif image is None:
                        image, preview = discovery.local_image(cover.reference)
                        if preview != shown:
                            raise ValueError('The proposed image changed. Find and review it again.')
                    tags.replace_cover(track, image)
                    updates.append((row, tags.inspect_track(track.path)))
                except Exception as exc:
                    failures.append(f'{track.path.name} — {exc}')
            return updates, failures

        def saved(result):
            updates, failures = result
            self.busy_write = False
            for row, track in updates:
                row.track = track
                row.outcome = 'Approved'
                row.image_ref = ''
                row.needs_replacement = row.reviewed = False
                self.sync_list(row)
            self.status.set(f'{len(updates)} cover(s) saved'
                            + (f' · {len(failures)} failed' if failures else '.'))
            if failures:
                self.app.messagebox.showerror('Artwork Save Results', '\n'.join(failures[:15]),
                                              parent=self.window)
            if bulk or not updates:
                self.refresh_filter()
            else:
                self.advance()

        def failed(message):
            self.busy_write = False
            self.status.set(message)
            self.navigation()

        self.work(save, saved, failed, writing=True)

    def advance(self):
        row = self.current
        after = self.reviews.index(row) + 1
        matches = set(self.filtered())
        next_row = next((candidate for candidate in self.reviews[after:] if candidate in matches), None)
        prior = next((candidate for candidate in reversed(self.reviews[:after - 1]) if candidate in matches), None)
        self.load_track(next_row or (row if row in matches else prior))
