"""Two-panel artwork review for the DJ library."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
from urllib.parse import urlencode
import webbrowser

import artwork_clipboard as clipboard
import artwork_discovery as discovery
from artwork_search import ArtworkSearch, Lookup
import artwork_tags as tags
import youtube_api
from artist_credits import normalize, strip_track_prefix
from library_filenames import normalize_title, split_filename


FILTERS = ('All tracks', 'Missing artwork', 'Existing artwork', 'Selected for update', 'Skipped', 'Approved')


VIDEO_THUMBNAIL = (96, 54)
VIDEO_ROW_HEIGHT = 62


def google_images_url(track):
    if track is None:
        return ''

    def usable(value):
        return value if normalize(value) not in {'', 'unknown', 'unknown artist', 'unknown title',
                                                  'untitled', 'untitled track', 'various artists'} else ''

    def tidy(value):
        value = re.sub(r'\.(?:mp3|flac|wav|wave|aif|aiff|m4a|aac|ogg|opus|wma)$', '', value, flags=re.I)
        value = re.sub(r'\s+(?:dirty|downloaded(?:\s+from\s+\S+)?)$', '', value, flags=re.I)
        value = normalize_title(strip_track_prefix(value))
        return re.sub(r'[()\[\]{}]', ' ', value)

    artist, title = usable(track.artist), usable(track.title)
    if not artist or not title:
        part_artist, part_title = split_filename(track.path.stem, title)
        artist, title = artist or part_artist, title or part_title
    query = ' '.join(' '.join(filter(None, (tidy(artist), tidy(title)))).split())
    return 'https://www.google.com/search?' + urlencode({'tbm': 'isch', 'q': query}) if usable(query) else ''


@dataclass(eq=False)
class Review:
    track: tags.Track
    included: bool = True
    outcome: str = ''
    existing: bytes = b''
    proposal: tuple | None = None
    lookup: Lookup | None = None
    scan_proposals: list = field(default_factory=list)
    videos: list = field(default_factory=list)
    manual_videos: dict = field(default_factory=dict)
    video_proposals: dict = field(default_factory=dict)
    reference: discovery.Video | None = None
    terms: str = ''
    revision: int = 0
    cover_revision: int = 0
    video_state: str = ''
    cover_state: str = ''
    cover_pending: bool = False

    @property
    def queued(self):
        return self.included and self.proposal is not None and self.outcome != 'Approved'

    def matches(self, filter_name):
        return {
            'Missing artwork': not self.track.has_cover,
            'Existing artwork': self.track.has_cover,
            'Selected for update': self.queued,
            'Skipped': self.outcome == 'Skipped',
            'Approved': self.outcome == 'Approved',
        }.get(filter_name, True)


def scan(folder, cancelled):
    reviews, errors = [], []
    for directory, subdirs, names in os.walk(folder, onerror=lambda exc: errors.append(str(exc))):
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
                errors.append(f'{path.relative_to(folder)} · {exc}')
    return reviews, errors


class ArtworkReview:
    def __init__(self, app):
        self.app = app
        self.tk, self.ttk = tk, ttk = app.tk, app.ttk
        self.data_dir = Path(app.engine.DATA) / 'YouTube Updater'
        self.art_dir = Path(app.engine.DATA) / 'Artwork Review'
        self.search = ArtworkSearch(self.art_dir)
        self.window = tk.Toplevel(app.root)
        self.window.title('Artwork Review')
        self.window.geometry(f'1240x{min(875, max(700, self.window.winfo_screenheight() - 85))}')
        self.window.minsize(920, 570)
        self.window.protocol('WM_DELETE_WINDOW', self.window.withdraw)
        self.folder = tk.StringVar(master=self.window)
        self.filter = tk.StringVar(master=self.window, value=FILTERS[0])
        self.status = tk.StringVar(master=self.window)
        self.video_status = tk.StringVar(master=self.window)
        self.cover_status = tk.StringVar(master=self.window)
        self.heading = tk.StringVar(master=self.window)
        self.query = tk.StringVar(master=self.window)
        self.auto_find = tk.BooleanVar(master=self.window, value=self.search.cache.setting('auto-find', True))
        self.youtube_enabled = tk.BooleanVar(master=self.window, value=self.search.cache.setting('youtube'))
        self.rows = []
        self.by_path = {}
        self.current = None
        self.cancel_folder = threading.Event()
        self.cancel_art = None
        self.video_cancel = threading.Event()
        self.video_queue = deque()
        self.video_running = None
        self.video_blocked = False
        self.thumbnail_job = threading.Event()
        self.thumbnails = {}
        self.row_images = {}
        self.gallery_images = {}
        self.video_cards = {}
        self.gallery_snapshot = (None, ())
        self.gallery_bindtag = f'ArtworkVideoWheel:{self.window}'
        self.aqua = self.window.tk.call('tk', 'windowingsystem') == 'aqua'
        self.copy_menu = tk.Menu(self.window, tearoff=False)
        self.results = queue.Queue()
        self.scanning = False
        self.busy_write = False
        self.scan_errors = []
        self.retry_rows = []

        body = ttk.Frame(self.window, padding=8)
        body.pack(fill='both', expand=True)
        toolbar = ttk.Frame(body)
        toolbar.pack(fill='x')
        self.button(toolbar, 'Choose Library Folder…', self.choose_folder)
        self.find_button = self.button(toolbar, 'Find Artwork for All', self.find_all)
        self.cancel_button = self.button(toolbar, 'Cancel Search', self.cancel)
        self.button(toolbar, 'Settings…', self.settings).pack_configure(side='right')
        self.button(toolbar, 'Details…', self.details).pack_configure(side='right')
        self.button(toolbar, 'Standardize Filenames', lambda: self.app.standardize_filenames(
                    self.folder.get() or None)).pack_configure(side='right')
        ttk.Label(body, textvariable=self.folder).pack(anchor='w', pady=(4, 0))
        progress = ttk.Frame(body)
        progress.pack(fill='x', pady=(2, 4))
        self.progress = ttk.Progressbar(progress, length=135)
        self.progress.pack(side='left', padx=(0, 8))
        ttk.Label(progress, textvariable=self.status, wraplength=1020).pack(side='left', fill='x')

        panes = ttk.Panedwindow(body, orient='horizontal')
        panes.pack(fill='both', expand=True)
        left = ttk.Frame(panes, padding=(0, 0, 9, 0), width=480)
        right = ttk.Frame(panes, padding=(9, 0, 0, 0), width=690)
        panes.add(left, weight=37)
        panes.add(right, weight=63)
        self.window.after_idle(lambda: panes.sashpos(0, int(panes.winfo_width() * .37)))
        selector = ttk.Combobox(left, textvariable=self.filter, values=FILTERS, state='readonly', width=20)
        selector.pack(anchor='w', pady=(0, 5))
        selector.bind('<<ComboboxSelected>>', lambda _: self.refresh_list())
        table = ttk.Frame(left)
        table.pack(fill='both', expand=True)
        ttk.Style(self.window).configure('CoverBrowser.Treeview', rowheight=44)
        self.track_list = ttk.Treeview(table, columns=('track', 'status'), style='CoverBrowser.Treeview',
                                       selectmode='extended', height=9)
        self.track_list.heading('#0', text='Current → New')
        self.track_list.column('#0', width=81, minwidth=81, stretch=False)
        self.track_list.heading('track', text='Track')
        self.track_list.column('track', width=250, minwidth=125)
        self.track_list.heading('status', text='Artwork')
        self.track_list.column('status', width=102, minwidth=77, stretch=False)
        self.track_list.pack(side='left', fill='both', expand=True)
        scroll = ttk.Scrollbar(table, command=self.track_list.yview)
        scroll.pack(side='right', fill='y')
        self.track_list.configure(yscrollcommand=scroll.set)
        self.track_list.bind('<<TreeviewSelect>>', self.select_track)
        self.track_list.bind('<Button-1>', self.toggle_row_check, add='+')
        self.track_list.bind('<Button-2>', self.copy_row_menu)
        self.track_list.bind('<Button-3>', self.copy_row_menu)
        self.track_list.bind('<Control-Button-1>', self.copy_row_menu)

        controls = ttk.Frame(left)
        controls.pack(fill='x', pady=(6, 0))
        self.update_button = self.button(controls, 'Update Selected Covers (0)', self.update_covers)
        self.button(controls, 'Include', lambda: self.include(True))
        self.button(controls, 'Skip', lambda: self.include(False))

        self.track_heading = ttk.Label(right, textvariable=self.heading, anchor='w')
        self.track_heading.pack(fill='x')
        search = ttk.Frame(right)
        search.pack(fill='x', pady=(2, 0))
        entry = ttk.Entry(search, textvariable=self.query)
        entry.pack(side='left', fill='x', expand=True, padx=(0, 4))
        entry.bind('<Return>', lambda _: self.search_current())
        self.button(search, 'Search', self.search_current)
        self.button(search, 'Paste YouTube Link…', self.paste_video)

        browser = ttk.Frame(right)
        browser.pack(fill='x', pady=(2, 0))
        self.button(browser, 'Open YouTube Search', self.open_search)
        self.google_images_button = self.button(browser, 'Search Google Images', self.open_google_images)

        video_actions = ttk.Frame(right)
        video_actions.pack(fill='x')
        self.open_video_button = self.button(video_actions, 'Open Selected Video', self.open_selected_video)
        self.next_video_button = self.button(video_actions, 'Try Another Candidate', self.next_video)
        self.video_cover_button = self.button(video_actions, 'Use Video Thumbnail', self.use_video_thumbnail)
        self.video_message = ttk.Label(right, textvariable=self.video_status, wraplength=500)
        self.video_message.pack(fill='x', pady=(2, 0))

        cover_status = ttk.Frame(right, height=36)
        cover_status.pack(side='bottom', fill='x')
        cover_status.pack_propagate(False)
        self.cover_message = ttk.Label(cover_status, textvariable=self.cover_status, wraplength=500)
        self.cover_message.pack(fill='both', expand=True)
        cover_panel = ttk.Frame(right)
        cover_panel.pack(side='bottom', fill='x', pady=(4, 0))
        preview_cell = ttk.Frame(cover_panel, width=72, height=68)
        preview_cell.pack(side='left', padx=(0, 6))
        preview_cell.pack_propagate(False)
        self.proposed_preview = ttk.Label(preview_cell, text='Cover', anchor='center')
        self.proposed_preview.pack(fill='both', expand=True)
        self.proposed_photo = None
        self.proposed_preview.bind('<Button-2>', self.copy_proposal_menu)
        self.proposed_preview.bind('<Button-3>', self.copy_proposal_menu)
        self.proposed_preview.bind('<Control-Button-1>', self.copy_proposal_menu)
        cover_bar = ttk.Frame(cover_panel)
        cover_bar.pack(side='left', fill='x', expand=True)
        self.use_button = ttk.Button(cover_bar, text='Use Proposed Cover', command=self.use_selected_cover)
        self.use_button.grid(row=0, column=0, sticky='w', padx=(0, 5))
        self.copy_button = ttk.Button(cover_bar, text='Copy Image', command=self.copy_image)
        self.copy_button.grid(row=1, column=2, sticky='w', padx=(0, 5))
        for label, command, cell in (
                ('Paste Image', self.paste_image, (0, 1)),
                ('Next Release Cover', self.next_candidate, (0, 2)),
                ('Choose Local Image…', self.choose_image, (1, 0)),
                ('Use Image URL…', self.choose_image_url, (1, 1))):
            ttk.Button(cover_bar, text=label, command=command).grid(row=cell[0], column=cell[1],
                                                                   sticky='w', padx=(0, 5), pady=2)
        drop_label = ttk.Label(cover_bar, text='Drop a JPEG or PNG here')
        try:
            clipboard.enable_drop(cover_panel, self.drop_image)
            clipboard.enable_drop(self.proposed_preview, self.drop_image)
            clipboard.enable_drop(drop_label, self.drop_image)
            drop_label.grid(row=2, column=0, columnspan=3, sticky='w')
        except (ImportError, RuntimeError, tk.TclError):
            pass
        if self.window.tk.call('tk', 'windowingsystem') == 'aqua':
            self.window.bind('<Command-v>', self.paste_shortcut, add='+')
        gallery = ttk.Frame(right)
        gallery.pack(fill='both', expand=True, pady=(3, 0))
        self.canvas = tk.Canvas(gallery, highlightthickness=0, height=120, yscrollincrement=4)
        self.canvas.pack(side='left', fill='both', expand=True)
        scroll = ttk.Scrollbar(gallery, command=self.canvas.yview)
        scroll.pack(side='right', fill='y')
        self.canvas.configure(yscrollcommand=scroll.set)
        self.gallery = ttk.Frame(self.canvas)
        self.gallery_id = self.canvas.create_window((0, 0), anchor='nw', window=self.gallery)
        self.gallery.bind('<Configure>', lambda _: self.canvas.configure(scrollregion=self.canvas.bbox('all')))
        self.canvas.bind('<Configure>', self.resize_gallery)
        for sequence in ('<MouseWheel>', '<Button-4>', '<Button-5>'):
            self.window.bind_class(self.gallery_bindtag, sequence, self.gallery_wheel)
        self.bind_gallery_wheel(gallery, self.canvas, self.gallery, scroll)
        self.controls()
        self.window.after(40, self.poll)

    def button(self, container, label, command):
        button = self.ttk.Button(container, text=label, command=command)
        button.pack(side='left', padx=(0, 5))
        return button

    def work(self, job, done, failed=None, *, writing=False):
        def run():
            try:
                self.results.put((done, job()))
            except Exception as exc:
                self.results.put((failed or self.status.set, str(exc)))
        threading.Thread(target=run, daemon=not writing).start()

    def poll(self):
        for _ in range(100):
            try:
                callback, value = self.results.get_nowait()
            except queue.Empty:
                break
            callback(value)
        self.window.after(40, self.poll)

    def controls(self):
        def state(button, enabled):
            button.state(['!disabled' if enabled else 'disabled'])
        pending = sum(row.queued for row in self.rows)
        self.update_button.configure(text=f'Update Selected Covers ({pending})')
        state(self.update_button, pending and not self.busy_write and not self.scanning)
        state(self.find_button, self.rows and not self.scanning and not self.cancel_art and not self.busy_write)
        state(self.cancel_button, bool(self.scanning or self.cancel_art or self.video_queue or self.video_running))
        state(self.use_button, self.current and self.current.proposal
              and not self.busy_write and not self.current.cover_pending)
        if self.current:
            pending_videos = len(self.video_queue) + bool(self.video_running)
            tail = f' · {pending_videos} YouTube lookups pending' if pending_videos else ''
            self.video_status.set(self.current.video_state + tail)
        state(self.copy_button, self.current and self.current.proposal and not self.busy_write)
        state(self.google_images_button, bool(google_images_url(self.current.track if self.current else None)))
        state(self.open_video_button, self.current and self.current.reference)
        state(self.video_cover_button, self.current and self.current.reference and not self.busy_write)
        state(self.next_video_button, self.current and self.current.videos and not self.busy_write)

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
        self.cancel()
        self.cancel_folder.set()
        token = self.cancel_folder = threading.Event()
        self.video_cancel = threading.Event()
        self.cancel_art = None
        self.folder.set(str(root))
        previous = {row.track.path: row for row in self.rows}
        self.rows = []
        self.retry_rows = []
        self.current = None
        self.scanning = True
        self.refresh_list()
        self.show_current()
        self.status.set('Scanning embedded artwork…')
        self.controls()

        def read():
            rows, errors = scan(root, token)
            if not token.is_set():
                tags.enrich_tracks([row.track for row in rows], getattr(self.app.engine, 'DATABASE', None))
            return rows, errors

        def loaded(result):
            if token.is_set():
                return
            self.scanning = False
            rows, self.scan_errors = result
            self.rows = [previous[row.track.path] if row.track.path in previous
                         and previous[row.track.path].track.identity == row.track.identity else row for row in rows]
            self.status.set(f'{len(self.rows)} MP3s scanned · {len(self.scan_errors)} unreadable')
            self.refresh_list()
            self.read_existing(self.rows, token)
            if self.auto_find.get():
                self.find_all()

        def failed(message):
            if not token.is_set():
                self.scanning = False
                self.status.set(message)
                self.controls()

        self.work(read, loaded, failed)

    def read_existing(self, rows, token):
        def read():
            for row in rows:
                if token.is_set():
                    break
                if not row.track.has_cover or row.existing:
                    continue
                identity = row.track.identity
                try:
                    picture = tags.image_preview(tags.existing_image(row.track))
                    self.results.put((show, (row, identity, picture)))
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    self.results.put((show, (row, identity, str(exc))))

        def show(item):
            row, identity, picture = item
            if token.is_set() or row.track.identity != identity:
                return
            if isinstance(picture, bytes):
                row.existing = picture
                self.update_row(row)
            else:
                self.scan_errors.append(f'{row.track.path.name} · {picture}')
        self.work(read, lambda _: None)

    def refresh_list(self):
        current = self.current
        selected = self.track_list.selection()
        self.track_list.delete(*self.track_list.get_children())
        self.row_images.clear()
        self.by_path = {str(row.track.path): row for row in self.rows if row.matches(self.filter.get())}
        for key, row in self.by_path.items():
            self.track_list.insert('', 'end', iid=key)
            self.update_row(row)
        key = str(current.track.path) if current else ''
        if key not in self.by_path:
            key = next(iter(self.by_path), '')
        if key:
            self.track_list.selection_set([k for k in selected if k in self.by_path] or (key,))
            self.track_list.focus(key)
            self.track_list.see(key)
        self.set_current(self.by_path.get(key))
        self.controls()

    def photo(self, data, size=None):
        photo = self.tk.PhotoImage(master=self.window, data=data, format='png')
        if size:
            scale = max(1, (max(photo.width(), photo.height()) + size - 1) // size)
            return photo.subsample(scale)
        return photo

    def update_row(self, row):
        key = str(row.track.path)
        if key not in self.by_path:
            return
        pair = self.tk.PhotoImage(master=self.window, width=80, height=40)
        for data, x in ((row.existing, 1), (row.proposal[1] if row.proposal else b'', 41)):
            if data:
                image = self.photo(data, 38)
                pair.tk.call(str(pair), 'copy', str(image), '-to', x, (40 - image.height()) // 2)
        self.row_images[key] = pair
        state = ('✓ Queued' if row.queued else row.outcome or ('Ready to add' if row.proposal else
                 'Finding cover…' if row.cover_pending else 'Embedded' if row.track.has_cover else 'Missing'))
        self.track_list.item(key, image=pair, values=(f'{row.track.artist or "Unknown artist"}\n{row.track.title}', state))

    def highlighted(self):
        return [self.by_path[key] for key in self.track_list.selection() if key in self.by_path]

    def select_track(self, _):
        selected = self.highlighted()
        row = self.by_path.get(self.track_list.focus())
        if selected:
            self.set_current(row if row in selected else selected[-1])

    def toggle_row_check(self, event):
        if self.track_list.identify_column(event.x) == '#2':
            row = self.by_path.get(self.track_list.identify_row(event.y))
            if row and row.proposal and not self.busy_write:
                self.include(not row.queued, [row])
                return 'break'
        return None

    def include(self, include, rows=None):
        if self.busy_write:
            return
        for row in self.highlighted() if rows is None else rows:
            row.included = include
            row.outcome = '' if include else 'Skipped'
            self.update_row(row)
        if self.filter.get() in ('Selected for update', 'Skipped', 'Approved'):
            self.refresh_list()
        self.controls()

    def set_current(self, row):
        if row is self.current:
            return
        self.current = row
        self.query.set((row.terms or discovery.youtube_query(row.track)) if row else '')
        self.show_current()
        if row and not row.videos:
            self.queue_video(row, front=True)

    def configured_key(self):
        if self.youtube_enabled.get():
            try:
                return discovery.api_key(self.data_dir)
            except (OSError, ValueError) as exc:
                self.video_status.set(str(exc))
        return ''

    def bind_gallery_wheel(self, *widgets):
        for widget in widgets:
            widget.bindtags((self.gallery_bindtag, *widget.bindtags()))

    def resize_gallery(self, event):
        self.canvas.itemconfigure(self.gallery_id, width=event.width)
        width = max(75, event.width - VIDEO_THUMBNAIL[0] - 22)
        for _, title in self.video_cards.values():
            title.configure(wraplength=width)
        for label in (self.track_heading, self.cover_message, self.video_message):
            label.configure(wraplength=event.width)

    def show_current(self):
        row = self.current
        self.heading.set(f'{row.track.artist} — {row.track.title}' if row else 'Select a track')
        self.video_status.set(row.video_state if row else '')
        self.refresh_proposal(row)
        self.controls()
        previous_row, _ = self.gallery_snapshot
        snapshot = (row, tuple(row.videos) if row else ())
        if snapshot == self.gallery_snapshot:
            self.highlight_video()
            return

        position = self.canvas.yview()[0] if row is previous_row else 0
        self.gallery_snapshot = snapshot
        self.thumbnail_job.set()
        thumb = self.thumbnail_job = threading.Event()
        for child in self.gallery.winfo_children():
            child.destroy()
        self.video_cards.clear()
        self.gallery_images.clear()
        missing = []
        for video in snapshot[1]:
            card = self.tk.Frame(self.gallery, height=VIDEO_ROW_HEIGHT, borderwidth=0, highlightthickness=2)
            card.pack(fill='x', pady=(0, 1))
            card.pack_propagate(False)
            cell = self.ttk.Frame(card, width=VIDEO_THUMBNAIL[0], height=VIDEO_THUMBNAIL[1])
            cell.pack(side='left', padx=(2, 7))
            cell.pack_propagate(False)
            image = self.ttk.Label(cell, text='Loading…', anchor='center')
            image.pack(fill='both', expand=True)
            description = self.ttk.Frame(card)
            description.pack(side='left', fill='both', expand=True, padx=(0, 4))
            channel = self.ttk.Label(description, text=' · '.join(filter(None, (video.channel, video.duration))))
            channel.pack(side='bottom', anchor='w')
            title = self.ttk.Label(description, text=video.title, justify='left',
                                   wraplength=max(75, self.canvas.winfo_width() - VIDEO_THUMBNAIL[0] - 22))
            title.pack(side='top', anchor='w')
            self.video_cards[video.id] = card, title
            widgets = (card, cell, image, description, title, channel)
            self.bind_gallery_wheel(*widgets)
            for widget in widgets:
                widget.bind('<Button-1>', lambda _, item=video: self.choose_reference(item))

            key = (video.id, video.thumbnail)
            if key in self.thumbnails:
                self.show_thumbnail(image, self.thumbnails[key])
            else:
                missing.append((key, video, image))
        self.highlight_video()

        def restore():
            if not thumb.is_set():
                self.canvas.configure(scrollregion=self.canvas.bbox('all'))
                self.canvas.yview_moveto(position)

        self.window.after_idle(restore)
        if missing:
            def read():
                for key, video, widget in missing:
                    if thumb.is_set():
                        break
                    self.results.put((display, (key, widget, discovery.thumbnail_preview(video))))

            def display(item):
                key, widget, data = item
                if thumb.is_set():
                    return
                if data:
                    if len(self.thumbnails) >= 120:
                        self.thumbnails.pop(next(iter(self.thumbnails)))
                    self.thumbnails[key] = data
                self.show_thumbnail(widget, data)
            self.work(read, lambda _: None)

    def highlight_video(self):
        selected = self.current.reference if self.current else None
        background = self.ttk.Style(self.window).lookup('TFrame', 'background')
        for ident, (card, _) in self.video_cards.items():
            color = '#3478d4' if selected and selected.id == ident else background
            card.configure(background=background, highlightbackground=color, highlightcolor=color)

    def show_thumbnail(self, label, data):
        if data:
            photo = self.photo(data, size=VIDEO_THUMBNAIL[0])
            if photo.height() > VIDEO_THUMBNAIL[1]:
                photo = photo.subsample((photo.height() + VIDEO_THUMBNAIL[1] - 1) // VIDEO_THUMBNAIL[1])
            self.gallery_images[label] = photo
            label.configure(image=photo, text='')
        else:
            label.configure(text='No preview')

    def gallery_wheel(self, event):
        delta = getattr(event, 'delta', 0)
        if event.num in (4, 5):
            units = -8 if event.num == 4 else 8
        elif self.aqua:
            units = -max(-20, min(20, delta))
        else:
            units = -int(delta / 120) * 8 if abs(delta) >= 120 else -1 if delta > 0 else int(delta < 0)
        if units:
            self.canvas.yview_scroll(units, 'units')
        return 'break'

    def queue_video(self, row, *, front=False, force=False):
        key = self.configured_key()
        if not key:
            row.video_state = 'Use browser search or paste a link. Automatic results need an API key and preview consent.'
            if row is self.current:
                self.video_status.set(row.video_state)
            return
        cached = self.search.cached_videos(row.track, row.terms)
        if cached is not None and not force:
            self.receive_videos(row, cached)
            return
        if self.video_blocked:
            row.video_state = 'Automatic search paused. Press Search to retry this track.'
            if row is self.current:
                self.video_status.set(row.video_state)
            return
        if self.video_running and self.video_running[:2] == (row, row.revision):
            return
        self.video_queue = deque(other for other in self.video_queue if other is not row)
        (self.video_queue.appendleft if front else self.video_queue.append)(row)
        row.video_state = 'Loading YouTube results…' if front else 'Queued for YouTube search'
        if row is self.current:
            self.video_status.set(row.video_state)
        self.kick_video()

    def receive_videos(self, row, videos):
        row.videos = [*row.manual_videos.values(), *(video for video in videos if video.id not in row.manual_videos)]
        row.video_state = f'{len(row.videos)} results' if row.videos else 'No matching videos. Try editing the search.'
        if row is self.current:
            self.show_current()

    def kick_video(self):
        if self.video_running or not self.video_queue or self.video_blocked:
            self.controls()
            return
        key = self.configured_key()
        if not key:
            self.video_queue.clear()
            self.controls()
            return
        row = self.video_queue.popleft()
        token = self.video_cancel
        request = self.video_running = (row, row.revision, token)
        terms = row.terms

        def finish(videos=None, error=''):
            if self.video_running is request:
                self.video_running = None
            if not token.is_set() and row in self.rows and row.revision == request[1]:
                if error:
                    row.video_state = error
                    self.video_blocked = True
                    self.video_queue.clear()
                    if row is self.current:
                        self.video_status.set(error)
                else:
                    self.receive_videos(row, videos)
            self.kick_video()

        self.work(lambda: self.search.video(row.track, key, token, query=terms), finish,
                  lambda error: finish(error=error))
        self.controls()

    def search_current(self):
        row = self.current
        if row:
            typed = self.query.get().strip()
            terms = '' if typed == discovery.youtube_query(row.track) else typed
            if terms != row.terms:
                row.revision += 1
                row.terms = terms
                row.videos = list(row.manual_videos.values())
                self.show_current()
            self.video_blocked = False
            if self.video_cancel.is_set():
                self.video_cancel = threading.Event()
            self.queue_video(row, front=True)

    def open_search(self):
        if self.current:
            webbrowser.open(discovery.youtube_search_url(self.current.track, self.query.get()))
        else:
            webbrowser.open('https://www.youtube.com/')

    def open_google_images(self):
        url = google_images_url(self.current.track if self.current else None)
        if url:
            webbrowser.open(url)

    def open_selected_video(self):
        if self.current and self.current.reference:
            webbrowser.open(discovery.video_url(self.current.reference.id))

    def use_video_thumbnail(self):
        row = self.current
        if row and row.reference and not self.busy_write:
            video = row.reference
            self.manual_image(lambda: discovery.video_thumbnail_image(video), 'YouTube video thumbnail',
                              apply=True)

    def next_video(self):
        row = self.current
        if row and row.videos:
            index = next((i for i, video in enumerate(row.videos) if row.reference and video.id == row.reference.id), -1)
            self.choose_reference(row.videos[(index + 1) % len(row.videos)])

    def paste_video(self):
        from tkinter import simpledialog
        row = self.current
        if not row or self.busy_write:
            return
        if not self.youtube_enabled.get() and not self.enable_youtube():
            return
        url = simpledialog.askstring('Paste YouTube Link', 'YouTube video URL', parent=self.window)
        if not url:
            return
        try:
            ident = discovery.video_id(url)
        except ValueError as exc:
            self.video_status.set(str(exc))
            return
        token = self.cancel_folder
        consent = self.video_cancel
        row.video_state = 'Loading pasted video…'
        self.video_status.set(row.video_state)

        def loaded(video):
            if token.is_set() or consent.is_set():
                return
            row.manual_videos[video.id] = video
            row.videos = [video, *(item for item in row.videos if item.id != video.id)]
            row.video_state = f'{len(row.videos)} results'
            self.choose_reference(video, row=row)

        def failed(message):
            if not token.is_set() and not consent.is_set():
                row.video_state = message
                if row is self.current:
                    self.video_status.set(message)
        key = self.configured_key()
        self.work(lambda: discovery.lookup_video(ident, key), loaded, failed)

    @staticmethod
    def cover_line(row):
        if not row:
            return ''
        if row.cover_pending:
            return row.cover_state or 'Finding release artwork…'
        if row.proposal:
            cover = row.proposal[0]
            return ' · '.join(filter(None, (cover.release, cover.source)))
        return row.cover_state or 'Select a video or choose a cover image.'

    def choose_reference(self, video, *, row=None):
        row = row or self.current
        if not row or self.busy_write:
            return
        row.reference = video
        row.cover_revision += 1
        revision = row.cover_revision
        row.proposal = None
        row.outcome = ''
        row.included = True
        selection = discovery.selected_release(row.track, video)
        if video.id in row.video_proposals:
            self.set_proposal(row, row.video_proposals[video.id])
            if row is self.current:
                self.show_current()
            return
        if not selection:
            row.cover_pending = False
            row.cover_state = 'This video does not verify the same recording or mix. Choose a permitted image or another result.'
            self.update_row(row)
            if row is self.current:
                self.show_current()
            return
        row.cover_pending = True
        row.cover_state = 'Finding a permitted image for this release…'
        self.update_row(row)
        if row is self.current:
            self.show_current()
        token = self.cancel_folder
        if self.video_cancel.is_set():
            self.video_cancel = threading.Event()
        consent = self.video_cancel
        library = tuple(item.track for item in self.rows if item.track.has_cover)

        def finish(result):
            if token.is_set() or consent.is_set() or row.cover_revision != revision:
                return
            row.cover_pending = False
            if isinstance(result, Lookup):
                row.lookup = result
                if result.candidates:
                    row.video_proposals[video.id] = result.candidates[0]
                    self.set_proposal(row, result.candidates[0])
                    return
                detail = next((message for _, message, _ in result.issues), '')
                status = 'Release artwork lookup failed.' if detail else 'No matching release cover found.'
            else:
                detail = str(result)
                status = 'Release artwork lookup failed.'
            row.cover_state = (status + ' Paste, drop, or choose an image you have permission to use.')
            if detail:
                row.cover_state += ' ' + detail
            self.update_row(row)
            if row is self.current:
                self.refresh_proposal(row)
            self.controls()

        self.work(lambda: self.search.lookup_video(selection, library, consent), finish, finish)

    def set_proposal(self, row, proposal):
        row.proposal = proposal
        row.cover_pending = False
        self.update_row(row)
        if row is self.current:
            self.refresh_proposal(row)
        self.controls()

    def refresh_proposal(self, row):
        self.cover_status.set(self.cover_line(row))
        self.proposed_photo = self.photo(row.proposal[1], size=64) if row and row.proposal else None
        self.proposed_preview.configure(image=self.proposed_photo or '',
                                        text='' if self.proposed_photo else 'Cover')

    @staticmethod
    def read_proposal(proposal):
        cover, shown, *manual = proposal
        return manual[0] if manual else discovery.proposal_image(cover, shown=shown)

    def copy_image(self, row=None, *, existing=False):
        row = row or self.current
        if not row or (not row.track.has_cover if existing else not row.proposal):
            return
        track, proposal = row.track, row.proposal

        def copy():
            data = tags.existing_image(track) if existing else self.read_proposal(proposal)
            clipboard.copy_image(data)

        self.work(copy, lambda _: self.cover_status.set('Image copied to the clipboard.'), self.cover_status.set)

    def copy_row_menu(self, event):
        row = self.by_path.get(self.track_list.identify_row(event.y))
        if row and (row.track.has_cover or row.proposal):
            items = []
            if row.track.has_cover:
                items.append(('Copy Current Cover', lambda: self.copy_image(row, existing=True)))
            if row.proposal:
                items.append(('Copy Proposed Cover', lambda: self.copy_image(row)))
            return self.show_copy_menu(event, items)
        return None

    def copy_proposal_menu(self, event):
        if self.current and self.current.proposal:
            return self.show_copy_menu(event, [('Copy Image', self.copy_image)])
        return None

    def show_copy_menu(self, event, items):
        menu = self.copy_menu
        menu.delete(0, 'end')
        for label, command in items:
            menu.add_command(label=label, command=command)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return 'break'

    def paste_shortcut(self, event):
        if event.widget.winfo_class() in ('Entry', 'TEntry', 'TCombobox', 'Text', 'Spinbox', 'TSpinbox'):
            return None
        self.paste_image()
        return 'break'

    def paste_image(self):
        if self.current and not self.busy_write:
            self.manual_image(clipboard.paste_image, 'Clipboard image')

    def drop_image(self, paths):
        if not self.current or self.busy_write:
            return False
        if len(paths) != 1 or Path(paths[0]).suffix.lower() not in ('.jpg', '.jpeg', '.png'):
            self.cover_status.set('Drop one JPEG or PNG file for the selected track.')
            return False
        self.manual_image(lambda: tags.local_image(paths[0]), 'Dropped image')
        return True

    def next_candidate(self):
        row = self.current
        if not row or self.busy_write:
            return
        if row.videos:
            index = next((i for i, video in enumerate(row.videos)
                          if row.reference and video.id == row.reference.id), -1)
            if index + 1 < len(row.videos):
                self.choose_reference(row.videos[index + 1])
                return
        elif row.scan_proposals:
            index = row.scan_proposals.index(row.proposal) if row.proposal in row.scan_proposals else -1
            if index + 1 < len(row.scan_proposals):
                self.set_proposal(row, row.scan_proposals[index + 1])
                return
        self.cover_status.set('End of candidates. Edit the search terms or paste another video link.')

    def choose_image(self):
        if self.current and not self.busy_write:
            path = self.app.filedialog.askopenfilename(parent=self.window,
                        filetypes=[('Cover images', '*.jpg *.jpeg *.png')])
            if path:
                self.manual_image(lambda: tags.local_image(path), 'Local image')

    def choose_image_url(self):
        from tkinter import simpledialog
        if self.current and not self.busy_write:
            url = simpledialog.askstring('Permitted Release Image',
                'Enter a direct HTTPS image URL you have permission to embed.', parent=self.window)
            if url and url.strip():
                self.manual_image(lambda: discovery.release_image(url.strip()), 'Authorized image URL')

    def manual_image(self, read, source, *, apply=False):
        row = self.current
        row.cover_revision += 1
        revision = row.cover_revision
        row.cover_pending = True
        row.cover_state = 'Loading image…'
        self.cover_status.set(row.cover_state)
        self.controls()

        def finish(result):
            if row not in self.rows or row.cover_revision != revision:
                return
            row.cover_pending = False
            if isinstance(result, tuple):
                row.included = True
                row.outcome = ''
                cover = discovery.Cover('', source, '', '', '')
                self.set_proposal(row, (cover, result[1], result[0]))
                if apply:
                    self.save_covers([row])
            else:
                row.cover_state = result
                if row is self.current:
                    self.cover_status.set(result)
                self.controls()
        self.work(read, finish, finish)

    def use_selected_cover(self):
        row = self.current
        if not row or self.busy_write:
            return
        if row.proposal and not row.cover_pending:
            self.save_covers([row])

    def schedule_videos(self, rows):
        if self.video_cancel.is_set():
            self.video_cancel = threading.Event()
        if self.current:
            self.queue_video(self.current, front=True)
        for row in (row for row in rows if row is not self.current and not row.videos):
            self.queue_video(row)

    def find_all(self):
        if self.cancel_art or self.scanning or self.busy_write:
            return
        self.video_blocked = False
        candidates = [row for row in self.rows if row.matches(self.filter.get())]
        self.schedule_videos(candidates)
        work_rows = [row for row in candidates if not row.track.has_cover and row.reference is None
                     and row.outcome != 'Approved']
        if not work_rows:
            self.controls()
            return
        if self.retry_rows:
            retries = set(self.retry_rows)
            work_rows = [row for row in work_rows if row in retries] or work_rows
        if not work_rows:
            return
        token = self.cancel_art = threading.Event()
        folder = self.cancel_folder
        local_art = [row.track for row in self.rows if row.track.has_cover]
        self.progress.configure(maximum=len(work_rows), value=0)
        self.retry_rows = []
        count = 0

        def deliver(index, result):
            def update(_):
                nonlocal count
                if token.is_set() or folder.is_set():
                    return
                count += 1
                row = work_rows[index]
                row.lookup = result
                if result.retryable:
                    self.retry_rows.append(row)
                if row.reference is None and not row.cover_revision:
                    row.scan_proposals = result.candidates
                    if result.candidates and row.proposal is None:
                        self.set_proposal(row, result.candidates[0])
                self.progress.configure(value=count)
                self.status.set(f'Artwork {count}/{len(work_rows)} · {sum(r.queued for r in self.rows)} queued')
            self.results.put((update, None))

        def finish(message=None):
            if self.cancel_art is token:
                self.cancel_art = None
                if token.is_set():
                    self.retry_rows.extend(work_rows[count:])
                self.status.set(message or (f'Artwork search cancelled · {count}/{len(work_rows)}' if token.is_set()
                                else f'Artwork search complete · {sum(r.queued for r in self.rows)} queued'
                                     f' · {len(self.retry_rows)} retryable'))
                self.controls()
        self.work(lambda: self.search.batch([row.track for row in work_rows], key='', cancelled=token,
                                            youtube_session=self.video_cancel, local_art=local_art, deliver=deliver),
                  finish, finish)
        self.controls()

    def cancel(self):
        if self.scanning:
            self.cancel_folder.set()
            self.scanning = False
            self.status.set('Folder scan cancelled.')
        if self.cancel_art:
            self.cancel_art.set()
        self.video_cancel.set()
        self.video_queue.clear()
        for row in self.rows:
            if row.cover_pending and row.reference:
                row.cover_revision += 1
                row.cover_pending = False
                row.cover_state = 'Release lookup cancelled.'
        self.controls()

    def writable(self):
        return not (self.busy_write or self.app.worker.busy or any(
            window and (getattr(window, 'active', False) or getattr(window, 'busy', False))
            for window in (self.app.overnight_window, self.app.youtube_window,
                           getattr(self.app, 'filename_window', None))))

    def update_covers(self):
        self.save_covers([row for row in self.rows if row.queued and not row.cover_pending])

    def save_covers(self, rows):
        if not self.writable():
            self.status.set('Wait for the active library job before updating covers.')
            return
        choices = [(row, row.track, row.proposal) for row in rows]
        if not choices:
            return
        self.busy_write = True
        self.controls()
        self.status.set(f'Updating {len(choices)} covers…')

        def save():
            updated, errors = [], []
            for row, track, proposal in choices:
                try:
                    image = self.read_proposal(proposal)
                    thumbnail = tags.replace_cover(track, image, backup_dir=self.art_dir / 'Backups')
                    verified = tags.inspect_track(track.path)
                    verified.source_file, verified.source_url = track.source_file, track.source_url
                    updated.append((row, verified, thumbnail))
                except (OSError, ValueError, RuntimeError) as exc:
                    errors.append(f'{track.path.name} · {exc}')
            return updated, errors

        def saved(result):
            updated, errors = result
            self.busy_write = False
            for row, track, preview in updated:
                row.track, row.existing = track, preview
                row.proposal = None
                row.outcome = 'Approved'
            self.refresh_list()
            self.refresh_proposal(self.current)
            self.status.set(f'{len(updated)} cover(s) updated · {len(errors)} failed')
            if errors:
                self.app.messagebox.showerror('Artwork update', '\n'.join(errors[:15]), parent=self.window)

        def failed(message):
            self.busy_write = False
            self.status.set(message)
            self.controls()
        self.work(save, saved, failed, writing=True)

    def enable_youtube(self):
        if self.youtube_enabled.get():
            return True
        approved = self.app.messagebox.askyesno('Enable YouTube previews?',
            'Artwork Review uses YouTube API Services. YouTube receives track searches and selected video IDs. '
            'Search metadata is cached locally for up to seven days. By enabling it you agree to the YouTube '
            'Terms of Service and Google Privacy Policy available in Settings.', parent=self.window)
        if approved:
            self.youtube_enabled.set(True)
            self.video_cancel = threading.Event()
            self.search.cache.set_setting('youtube', True)
        return approved

    def settings(self):
        dialog = self.tk.Toplevel(self.window)
        dialog.title('Artwork Settings')
        dialog.transient(self.window)
        body = self.ttk.Frame(dialog, padding=12)
        body.pack()
        self.ttk.Checkbutton(body, text='Automatically find artwork and videos after scanning',
            variable=self.auto_find, command=lambda: self.search.cache.set_setting('auto-find', self.auto_find.get())).pack(anchor='w')
        enabled = self.tk.BooleanVar(master=dialog, value=self.youtube_enabled.get())

        def toggle():
            if enabled.get():
                enabled.set(self.enable_youtube())
                if enabled.get():
                    self.schedule_videos(self.rows if self.auto_find.get() else [])
            else:
                self.youtube_enabled.set(False)
                self.search.cache.set_setting('youtube', False)
                self.video_cancel.set()
                self.video_queue.clear()
                self.search.cache.clear_youtube()
                self.thumbnails.clear()
                for row in self.rows:
                    row.videos = []
                    row.manual_videos.clear()
                    row.reference = None
                    row.cover_revision += 1
                    row.cover_pending = False
                    row.video_state = ''
                self.show_current()
        self.ttk.Checkbutton(body, text='Enable YouTube previews and API searches', variable=enabled,
                            command=toggle).pack(anchor='w', pady=(4, 8))
        self.button(body, 'Optional API Key…', lambda: self.edit_key(dialog))
        self.button(body, 'YouTube Terms', lambda: webbrowser.open('https://www.youtube.com/t/terms'))
        self.button(body, 'Google Privacy Policy', lambda: webbrowser.open('https://policies.google.com/privacy'))

    def edit_key(self, parent):
        from tkinter import simpledialog
        try:
            settings = youtube_api.load_settings(self.data_dir)
            value = simpledialog.askstring('YouTube API Key', 'Public API key. Leave blank to clear.',
                                           parent=parent, show='•')
            if value is not None:
                youtube_api.save_settings(self.data_dir, value.strip(), settings['client_file'])
                self.video_blocked = False
                if self.current and self.configured_key():
                    self.search_current()
                    if self.auto_find.get():
                        self.schedule_videos(self.rows)
        except (OSError, ValueError) as exc:
            self.status.set(str(exc))

    def details(self):
        dialog = self.tk.Toplevel(self.window)
        dialog.title('Artwork Details')
        dialog.geometry('840x530')
        text = self.tk.Text(dialog, wrap='word', padx=10, pady=10)
        scroll = self.ttk.Scrollbar(dialog, command=text.yview)
        scroll.pack(side='right', fill='y')
        text.configure(yscrollcommand=scroll.set)
        text.pack(fill='both', expand=True)
        for error in self.scan_errors:
            text.insert('end', error + '\n')
        for row in self.rows:
            if row.lookup:
                text.insert('end', f'\n{row.track.title} · {row.lookup.status}\n')
                for source, message, _ in row.lookup.issues:
                    text.insert('end', f'  {source} · {message}\n')
        text.configure(state='disabled')
