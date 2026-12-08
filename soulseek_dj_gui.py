"""Small Tk frontend for the existing CLI; importing this module needs no display."""
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import tempfile
import threading

import quality_scan_gui
from quality_display import bitrate_label, duration_label


TOOLS = ("sockseek", "ffmpeg", "ffprobe", "yt-dlp")
PLAYLIST_FOLDER_SETTING = 'last_custom_playlist_folder'
TERMINAL = {"COMPLETED", "EXISTING", "FALLBACK", "REVIEW", "LAST_RESORT", "FAILED", "STOPPED", "UNAVAILABLE"}
STATE_LABELS = {'METADATA': 'Reading metadata', 'CHECKING': 'Checking', 'SEARCHING': 'Searching',
                'DOWNLOADING': 'Downloading', 'VALIDATING': 'Validating', 'ANALYZING': 'Analyzing',
                'SAVING': 'Saving', 'RETRYING': 'Failed — trying another candidate',
                'CORRUPT_RETRY': 'Failed — corrupt or incomplete; retrying',
                'FAKE_SKIPPED': 'Skipped — confirmed fake-quality transcode', 'YOUTUBE': 'YouTube fallback',
                'SOUNDCLOUD': 'SoundCloud fallback',
                'COMPLETED': 'Downloaded — Passed', 'EXISTING': 'Already downloaded', 'FALLBACK': 'Downloaded — Passed',
                'REVIEW': 'Downloaded — Review suggested', 'LAST_RESORT': 'Downloaded — Last resort, upgrade prioritized',
                'UNAVAILABLE': 'Unavailable / skipped', 'FAILED': 'Failed — no usable candidate', 'STOPPED': 'Stopped', 'PENDING': 'Waiting'}


def add_playlist(cfg, name, url, validate):
    name, url = name.strip(), url.strip()
    if not name or not validate(url):
        raise ValueError("Enter a name and a valid YouTube/SoundCloud playlist URL.")
    if any(p["name"].casefold() == name.casefold() for p in cfg.get("playlists", [])):
        raise ValueError("Playlist names must be unique (ignoring case).")
    cfg.setdefault("playlists", []).append({"name": name, "url": url})


def build_command(engine, mode, source, folder, events, cancel, limit="", excluded_file=None,
                  playlist_output_dir=None, limit_from_end=False):
    command = [sys.executable, "-u", str(engine), "--events-file", str(events),
               "--cancel-file", str(cancel)]
    if excluded_file is not None:
        command += ['--excluded-users-file', str(excluded_file)]
    if mode == "YouTube Replacement":
        return command + ["_replace-review", "--track", source]
    if not source.strip() or not folder.strip():
        raise ValueError("Select a source and destination folder.")
    if mode in {"Saved Playlist", "Playlist URL"}:
        command += ["playlist", source.strip()]
        if playlist_output_dir is not None:
            if not str(playlist_output_dir).strip():
                raise ValueError("Select a destination folder.")
            command += ['--output-dir', str(playlist_output_dir)]
            if mode == "Playlist URL":
                command.append('--custom-destination')
        if str(limit).strip():
            try:
                number = int(limit)
            except ValueError:
                raise ValueError("Track count must be a positive whole number.") from None
            if number <= 0:
                raise ValueError("Track count must be a positive whole number.")
            command += ["--limit", str(number)]
            if limit_from_end:
                command.append("--last")
    elif mode == "Single Song":
        command += ["song", source.strip(), "--output-dir", folder]
    else:
        raise ValueError("Unknown job mode.")
    return command


class JobModel:
    def __init__(self):
        self.tracks = {}
        self.progress = {}
        self.summary = {}

    def apply(self, event):
        kind = event.get("event")
        if kind == "queue":
            for track in event.get("tracks", []):
                self.tracks.setdefault(track["index"], {}).update(track)
            self.progress["total"] = event.get("total", len(self.tracks))
        elif kind in {"track", "source"}:
            if not isinstance(event.get('index'), int):
                return
            track = self.tracks.setdefault(event["index"], {})
            track.update(event)
        elif kind == "progress":
            self.progress.update(event)
        elif kind == "summary":
            self.summary.update(event)
        elif kind == "replacement_finished":
            for track in self.tracks.values():
                replacement = track.get('replacement')
                if not replacement or any(replacement[key] != event[key] for key in ('path', 'fingerprint')):
                    continue
                state = event['state']
                track.update(state=state, source='YouTube', replacement=None,
                             detail='Replaced with YouTube audio · ' + Path(event['path']).name)
                for key in ('final_filename', 'download_started_at', 'download_completed_at',
                            'download_elapsed_seconds', 'avg_transfer_bytes_per_second', 'track_elapsed_seconds'):
                    track[key] = event.get(key)
                if state == 'COMPLETED':
                    if 'accepted' in self.summary:
                        self.summary['accepted'] += 1
                    if 'review' in self.summary:
                        self.summary['review'] -= 1
        elif kind == 'cancelled':
            for track in self.tracks.values():
                if track.get('state', 'PENDING') not in TERMINAL:
                    track['state'] = 'STOPPED'
            self.progress.update(active=0, pending=0)

    def counters(self):
        states = [t.get("state", "PENDING") for t in self.tracks.values()]
        derived = {"completed": sum(s in {"COMPLETED", "EXISTING", 'FALLBACK'} for s in states),
                   "active": sum(s not in TERMINAL | {"PENDING"} for s in states),
                   "pending": states.count("PENDING"), "review": states.count("REVIEW") + states.count("LAST_RESORT"),
                   "failed": states.count("FAILED"), "unavailable": states.count("UNAVAILABLE"),
                   "already present": states.count("EXISTING"),
                   "fallback sources": sum(t.get('source') in ('YouTube', 'SoundCloud') and
                                           t.get('state') in TERMINAL - {'FAILED', 'STOPPED', 'UNAVAILABLE', 'EXISTING'}
                                           for t in self.tracks.values())}
        for key in ("completed", "active", "pending", "failed"):
            if key in self.progress:
                derived[key] = self.progress[key]
        if 'completed' in self.progress:
            derived['completed'] = max(0, derived['completed'] - derived['review'])
        for key, source in (("completed", "accepted"), ("review", "review"), ("failed", "failed")):
            if source in self.summary:
                derived[key] = self.summary[source]
        return derived


class WorkerController:
    """Own one subprocess, bounded human logs, and an independent JSONL channel."""
    def __init__(self):
        self.process = None
        self.control_dir = None
        self.logs = queue.Queue(maxsize=2000)
        self.reader = None
        self.offset = 0
        self.partial = b""
        self.excluded_users = set()

    @property
    def busy(self):
        return self.process is not None

    def start(self, engine, mode, source, folder, limit="", playlist_output_dir=None, limit_from_end=False):
        if self.busy:
            raise RuntimeError("A job is already running.")
        self.control_dir = tempfile.TemporaryDirectory(prefix="dj-sync-")
        self.events_path = Path(self.control_dir.name) / "events.jsonl"
        self.cancel_path = Path(self.control_dir.name) / "cancel"
        excluded_file = Path(self.control_dir.name) / 'excluded-users.json'
        self.offset, self.partial = 0, b""
        try:
            excluded_file.write_text(json.dumps(sorted(self.excluded_users)), encoding='utf-8')
            command = build_command(engine, mode, source, folder, self.events_path,
                                    self.cancel_path, limit, excluded_file=excluded_file,
                                    playlist_output_dir=playlist_output_dir, limit_from_end=limit_from_end)
            options = ({"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                        | getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt"
                       else {"start_new_session": True})
            self.process = subprocess.Popen(command, stdout=subprocess.PIPE,
                                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                             env={**os.environ, 'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1'}, **options)
        except Exception:
            self.control_dir.cleanup()
            self.control_dir = None
            raise
        self.reader = threading.Thread(target=self._read_logs, args=(self.process.stdout,), daemon=True)
        self.reader.start()

    def _read_logs(self, stream):
        try:
            # Bound even a tool's very long, unterminated progress line.
            while True:
                line = stream.readline(8192)
                if not line:
                    break
                text = line.decode("utf-8", errors="replace")
                try:
                    self.logs.put_nowait(text)
                except queue.Full:
                    try:
                        self.logs.get_nowait()
                    except queue.Empty:
                        pass
                    self.logs.put_nowait(text)
        finally:
            stream.close()

    def cancel(self):
        if self.busy:
            self.cancel_path.touch()

    def force(self, runtime):
        if self.busy:
            process = self.process
            def stop():
                try:
                    if os.name != 'nt' and process.poll() is None:
                        # The engine's SIGTERM handler lets its runtime reap tools
                        # in their separate groups before the worker is stopped.
                        process.send_signal(signal.SIGTERM)
                        try:
                            process.wait(timeout=5)
                            return
                        except subprocess.TimeoutExpired:
                            pass
                    runtime.stop_process_tree(process)
                except (OSError, subprocess.SubprocessError) as exc:
                    try:
                        self.logs.put_nowait('Could not stop worker: ' + str(exc) + '\n')
                    except queue.Full:
                        pass
            thread = threading.Thread(target=stop, daemon=True)
            thread.start()
            return thread

    def shutdown(self, runtime):
        """Last-resort cleanup when the window/terminal exits unexpectedly."""
        if not self.busy:
            return
        try:
            self.cancel()
            self.process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            thread = self.force(runtime)
            if thread:
                thread.join(timeout=9)
        if self.reader:
            self.reader.join(timeout=1)
        self.poll()

    def _events(self, final=False):
        if not self.events_path.exists():
            return []
        with self.events_path.open("rb") as stream:
            stream.seek(self.offset)
            chunk = stream.read(256 * 1024)
            self.offset += len(chunk)
            at_end = not stream.read(1)
        lines = (self.partial + chunk).split(b"\n")
        self.partial = lines.pop()
        if final and at_end and self.partial:
            lines.append(self.partial)
            self.partial = b""
        if len(self.partial) > 1024 * 1024:
            self.partial = b""
        events = []
        for line in lines:
            try:
                event = json.loads(line)
                if isinstance(event, dict) and isinstance(event.get("event"), str):
                    events.append(event)
            except (ValueError, UnicodeDecodeError):
                pass
        return events

    def poll(self):
        """Return events, log chunks, exit status; cleanup only after pipe EOF."""
        logs = []
        for _ in range(2000):
            try:
                logs.append(self.logs.get_nowait())
            except queue.Empty:
                break
        if not self.busy:
            return [], logs, None
        code = self.process.poll()
        done = code is not None and not self.reader.is_alive()
        events = self._events(final=done)
        for event in events:
            if event.get('event') == 'peer_excluded' and isinstance(event.get('username'), str):
                self.excluded_users.add(event['username'].casefold())
        # Large event files may require several bounded polls after process exit.
        if done and self.offset >= (self.events_path.stat().st_size if self.events_path.exists() else 0):
            self.reader.join(timeout=0)
            while not self.logs.empty():
                logs.append(self.logs.get_nowait())
            self.process = None
            self.control_dir.cleanup()
            self.control_dir = None
            return events, logs, code
        return events, logs, None


class Application:
    def __init__(self, root, tk, ttk, dialogs, engine, runtime):
        self.root, self.tk, self.ttk = root, tk, ttk
        self.filedialog, self.messagebox = dialogs
        self.engine, self.runtime = engine, runtime
        self.worker, self.model = WorkerController(), JobModel()
        self.actions = queue.Queue()
        self.closing = False
        self.youtube_window = None
        self.overnight_window = None
        self.artwork_window = None
        self.filename_window = None
        self.closing_updater = False
        self.replacing = False
        self.notice = ""
        cfg = engine.config_load()
        root.title("Soulseek DJ Sync")
        root.geometry("960x680")
        root.minsize(620, 460)
        self.mode = tk.StringVar(value="Saved Playlist")
        self.current_mode = 'Saved Playlist'
        self.playlist = tk.StringVar()
        self.single_playlist = tk.StringVar()
        self.saved_target = tk.StringVar(value='Own playlist folder')
        self.source = tk.StringVar()
        self.playlist_url = tk.StringVar()
        self.url_destination = tk.StringVar(value='default')
        self.custom_playlist_folder = cfg.get(PLAYLIST_FOLDER_SETTING, '')
        self.library_root = cfg['output_dir']
        self.folder = tk.StringVar(value=cfg["output_dir"])
        self.folders = {'Saved Playlist': cfg['output_dir'], 'Single Song': cfg['output_dir']}
        self.setting_folder = False
        self.limit = tk.StringVar()
        self.limit_side = tk.StringVar(value='First')
        self.status = tk.StringVar(value="Ready")
        frame = ttk.Frame(root, padding=12)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(7, weight=1)
        self.controls = []
        ttk.Label(frame, text='Download').grid(row=0, column=0, sticky='w', padx=(0, 10), pady=4)
        modes = ttk.Frame(frame)
        modes.grid(row=0, column=1, sticky='w')
        self.mode_buttons = []
        for name in ('Saved Playlist', 'Single Song', 'Playlist URL'):
            button = ttk.Radiobutton(modes, text=name, value=name, variable=self.mode,
                                     style='Toolbutton', command=self._mode_changed)
            button.pack(side='left', padx=(0, 6))
            self.mode_buttons.append(button)
            self.controls.append(button)
        overnight = ttk.Button(modes, text='Overnight Quality Upgrade', command=self.overnight)
        overnight.pack(side='left')
        self.controls.append(overnight)
        self.playlist_label = ttk.Label(frame, text='Source Playlist')
        self.playlist_label.grid(row=1, column=0, sticky='w', padx=(0, 10), pady=4)
        self.playlist_box = ttk.Combobox(frame, textvariable=self.playlist, state='readonly')
        self.playlist_box.grid(row=1, column=1, sticky='ew', pady=4)
        self.playlist_box.bind('<<ComboboxSelected>>', self._playlist_selected)
        self.controls.append(self.playlist_box)
        self.manage_button = ttk.Button(frame, text="Manage", command=self.manage)
        self.manage_button.grid(row=1, column=2, padx=(6, 0))
        self.controls.append(self.manage_button)
        self.url_label = ttk.Label(frame, text='Playlist URL')
        self.url_label.grid(row=1, column=0, sticky='w', padx=(0, 10), pady=4)
        self.url_entry = ttk.Entry(frame, textvariable=self.playlist_url)
        self.url_entry.grid(row=1, column=1, columnspan=2, sticky='ew', pady=4)
        self.controls.append(self.url_entry)
        self.target_label = ttk.Label(frame, text='Save to Playlist')
        self.target_label.grid(row=2, column=0, sticky='w', padx=(0, 10), pady=4)
        self.target_box = ttk.Combobox(frame, textvariable=self.saved_target, state='readonly')
        self.target_box.grid(row=2, column=1, sticky='ew', pady=4)
        self.target_box.bind('<<ComboboxSelected>>', self._saved_target_selected)
        self.controls.append(self.target_box)
        self.source_label = ttk.Label(frame, text='Song / YouTube / SoundCloud URL')
        self.source_label.grid(row=2, column=0, sticky='w', padx=(0, 10), pady=4)
        self.source_entry = ttk.Entry(frame, textvariable=self.source)
        self.source_entry.grid(row=2, column=1, sticky='ew', pady=4)
        self.controls.append(self.source_entry)
        self.destination_label = ttk.Label(frame, text='Download destination')
        self.destination_label.grid(row=2, column=0, sticky='w', padx=(0, 10), pady=4)
        self.destination_options = ttk.Frame(frame)
        self.destination_options.grid(row=2, column=1, columnspan=2, sticky='w')
        for label, value in (('Default music library', 'default'), ('Custom folder', 'custom')):
            option = ttk.Radiobutton(self.destination_options, text=label, value=value,
                                     variable=self.url_destination, command=self._url_destination_selected)
            option.pack(side='left', padx=(0, 12))
            self.controls.append(option)
        self.folder_label = ttk.Label(frame, text='Library root')
        self.folder_label.grid(row=3, column=0, sticky='w', padx=(0, 10), pady=4)
        self.folder_entry = ttk.Entry(frame, textvariable=self.folder)
        self.folder_entry.grid(row=3, column=1, sticky='ew', pady=4)
        self.controls.append(self.folder_entry)
        self.browse_button = ttk.Button(frame, text="Browse", command=self.browse)
        self.browse_button.grid(row=3, column=2, padx=(6, 0))
        self.controls.append(self.browse_button)
        self.limit_entry = self._row(frame, 4, "Track count (optional)", ttk.Entry(frame, textvariable=self.limit))
        self.limit_side_box = ttk.Combobox(frame, textvariable=self.limit_side, values=('First', 'Last'),
                                          width=7, state='readonly')
        self.limit_side_box.grid(row=4, column=2, padx=(6, 0))
        self.controls.append(self.limit_side_box)
        actions = ttk.Frame(frame)
        actions.grid(row=5, column=0, columnspan=3, sticky="w", pady=8)
        for label, command in (("Start", self.start), ("Tool Paths", self.tools),
                               ('YouTube Replacement Finder', self.youtube_extended),
                               ('Audio Quality', lambda: quality_scan_gui.show(self))):
            button = ttk.Button(actions, text=label, command=command)
            button.pack(side="left", padx=(0, 6))
            self.controls.append(button)
        self.cancel_button = ttk.Button(actions, text="Cancel", command=self.cancel)
        self.cancel_button.pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="Open Folder", command=self.open_folder).pack(side="left")
        ttk.Label(frame, textvariable=self.status, wraplength=850).grid(row=6, column=0, columnspan=3, sticky="w")
        table = ttk.Frame(frame)
        table.grid(row=7, column=0, columnspan=3, sticky="nsew", pady=8)
        self.tree = ttk.Treeview(table, columns=("song", "source", "type", "bitrate", "length", "status"),
                                 show="headings", selectmode="browse")
        self.tree.bind('<<TreeviewSelect>>', self._update_replace_button)
        self.tree.tag_configure("not_downloaded", foreground="#dc8f65")
        for name, width in (("song", 230), ("source", 92), ("type", 55), ("bitrate", 102),
                            ("length", 61), ("status", 310)):
            self.tree.heading(name, text=name.title())
            self.tree.column(name, width=width, minwidth=60)
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        horizontal = ttk.Scrollbar(table, orient='horizontal', command=self.tree.xview)
        self.tree.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
        self.tree.grid(row=0, column=0, sticky='nsew')
        scroll.grid(row=0, column=1, sticky='ns')
        horizontal.grid(row=1, column=0, sticky='ew')
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        table_actions = ttk.Frame(frame)
        table_actions.grid(row=8, column=0, columnspan=3, sticky="w")
        self.replace_button = ttk.Button(table_actions, text="Replace with YouTube", command=self.replace_review)
        self.replace_button.pack(side="left", padx=(0, 10))
        ttk.Button(table_actions, text='Review / Retry missed', command=self.review_missed).pack(side='left', padx=(0, 8))
        self.show_details = tk.BooleanVar(value=False)
        ttk.Checkbutton(table_actions, text="Details (last 2000 lines)", variable=self.show_details,
                        command=self.toggle_details).pack(side="left")
        artwork = ttk.Menubutton(table_actions, text='Library Cleanup & Artwork')
        library_menu = tk.Menu(artwork, tearoff=False)
        library_menu.add_command(label='Artwork Review', command=self.artwork_review)
        library_menu.add_command(label='Standardize Filenames', command=self.standardize_filenames)
        library_menu.add_command(label='Check Playlist Downloads', command=self.check_playlist_downloads)
        library_menu.add_command(label='Check Library Duplicates', command=self.check_library_duplicates)
        library_menu.add_command(label='Convert audio to MP3', command=self.convert_all_flac)
        artwork.configure(menu=library_menu)
        artwork.pack(side='left', padx=(10, 0))
        self.controls.append(artwork)
        self.log = tk.Text(frame, height=9, state="disabled", wrap="word")
        self._refresh_playlists()
        self._states()
        self.folder.trace_add('write', self._folder_changed)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(100, self.poll)
        root.after(200, self.check_tools)

    def _row(self, frame, row, label, widget):
        self.ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
        widget.grid(row=row, column=1, sticky="ew", pady=4)
        self.controls.append(widget)
        return widget

    def _states(self):
        playlist = self.mode.get() == 'Saved Playlist'
        by_url = self.mode.get() == 'Playlist URL'
        default_url_folder = by_url and self.url_destination.get() == 'default'
        for widget in (self.source_label, self.source_entry):
            widget.grid_remove() if playlist or by_url else widget.grid()
        for widget in (self.target_label, self.target_box):
            widget.grid() if playlist else widget.grid_remove()
        for widget in (self.playlist_label, self.playlist_box, self.manage_button):
            widget.grid_remove() if by_url else widget.grid()
        for widget in (self.url_label, self.url_entry, self.destination_label, self.destination_options):
            widget.grid() if by_url else widget.grid_remove()
        self.playlist_label.configure(text='Source Playlist' if playlist else 'Save to Playlist')
        self.folder_label.configure(text='Library root' if default_url_folder or
                                    (playlist and self.saved_target.get() == 'Own playlist folder')
                                    else 'Destination folder')
        self.target_box.configure(values=['Own playlist folder', 'Custom folder'] + list(self.single_names))
        self.playlist_box.configure(textvariable=self.playlist if playlist else self.single_playlist,
                                    values=self.playlist_names if playlist else ['Custom folder'] + list(self.single_names))
        for widget in self.controls:
            widget.configure(state="disabled" if self.worker.busy else "normal")
        if not self.worker.busy:
            self.playlist_box.configure(state='readonly')
            self.target_box.configure(state='readonly')
            self.source_entry.configure(state="disabled" if playlist or by_url else "normal")
            self.limit_entry.configure(state="normal" if playlist or by_url else "disabled")
            self.limit_side_box.configure(state="readonly" if playlist or by_url else "disabled")
            if default_url_folder:
                self.folder_entry.configure(state='readonly')
                self.browse_button.configure(state='disabled')
        self.cancel_button.configure(state="normal" if self.worker.busy else "disabled")
        self._update_replace_button()

    def _selected_review(self):
        selection = self.tree.selection()
        if len(selection) == 1:
            track = self.model.tracks.get(int(selection[0]), {})
            if track.get('state') in ('REVIEW', 'LAST_RESORT'):
                return track.get('replacement')
        return None

    def _update_replace_button(self, event=None):
        enabled = not self.worker.busy and self._selected_review()
        self.replace_button.configure(state='normal' if enabled else 'disabled')

    def replace_review(self):
        self._guard(self._replace_review)

    def _replace_review(self):
        updater = self.youtube_window
        overnight = getattr(self, 'overnight_window', None)
        if self.worker.busy or (overnight is not None and overnight.active):
            return
        track = self._selected_review()
        if not track:
            return
        if updater is not None and updater.active:
            raise RuntimeError('Finish the active YouTube Replacement Finder job first.')
        self.worker.start(self.engine.__file__, 'YouTube Replacement', json.dumps(track), '')
        self.replacing = True
        self.notice = ''
        self._states()
        self.status.set('Starting YouTube replacement…')

    def _refresh_playlists(self):
        names = [p["name"] for p in self.engine.config_load().get("playlists", [])]
        self.playlist_names = names
        self.single_names = {'Playlist: ' + name: name for name in names}
        if self.playlist.get() not in names:
            self.playlist.set(names[0] if names else "")
        previous = self.single_playlist.get()
        if previous not in ['Custom folder'] + list(self.single_names):
            self.single_playlist.set('Playlist: ' + self.playlist.get() if names and not previous else 'Custom folder')
        if self.saved_target.get() not in ['Own playlist folder', 'Custom folder'] + list(self.single_names):
            self.saved_target.set('Custom folder')
        if self.mode.get() == 'Saved Playlist':
            self._saved_target_selected()
        self._playlist_selected()
        self._states()

    def _set_folder(self, folder):
        self.setting_folder = True
        try:
            self.folder.set(str(folder))
        finally:
            self.setting_folder = False

    def _folder_changed(self, *args):
        if self.setting_folder:
            return
        if self.mode.get() == 'Playlist URL':
            if self.url_destination.get() == 'custom':
                self.custom_playlist_folder = self.folder.get()
            return
        self.folders[self.mode.get()] = self.folder.get()
        if self.mode.get() == 'Single Song':
            self.single_playlist.set('Custom folder')
        elif self.saved_target.get() == 'Own playlist folder':
            self.library_root = self.folder.get()
        else:
            self.saved_target.set('Custom folder')

    def _mode_changed(self):
        self.folders[self.current_mode] = self.folder.get()
        self.current_mode = self.mode.get()
        if self.current_mode == 'Playlist URL':
            self._url_destination_selected()
            return
        self._set_folder(self.folders[self.current_mode])
        if self.current_mode == 'Saved Playlist':
            self._saved_target_selected()
        self._playlist_selected()
        self._states()

    def _url_destination_selected(self):
        folder = (self.custom_playlist_folder if self.url_destination.get() == 'custom'
                  else self.engine.config_load()['output_dir'])
        self._set_folder(folder)
        self._states()

    def _playlist_selected(self, event=None):
        name = self.single_names.get(self.single_playlist.get())
        if name:
            root = self.library_root
            self.folders['Single Song'] = str(Path(root).expanduser() / self.engine.slug(name)) if root.strip() else ''
            if self.mode.get() == 'Single Song':
                self._set_folder(self.folders['Single Song'])

    def _saved_target_selected(self, event=None):
        target = self.saved_target.get()
        name = self.single_names.get(target)
        if target == 'Own playlist folder':
            folder = self.library_root
        elif name:
            folder = str(Path(self.library_root).expanduser() / self.engine.slug(name)) if self.library_root.strip() else ''
        else:
            folder = self.folders['Saved Playlist']
        self.folders['Saved Playlist'] = folder
        if self.mode.get() == 'Saved Playlist':
            self._set_folder(folder)
        self.folder_label.configure(text='Library root' if self.mode.get() == 'Saved Playlist' and target == 'Own playlist folder'
                                    else 'Destination folder')

    def browse(self):
        if self.mode.get() == 'Playlist URL':
            if self.url_destination.get() == 'custom':
                self._guard(self._browse_playlist_folder)
            return
        folder = self.filedialog.askdirectory(parent=self.root, initialdir=self.folder.get() or None)
        if folder:
            self.folder.set(folder)

    def _browse_playlist_folder(self):
        initial = Path(self.custom_playlist_folder).expanduser()
        if not self.custom_playlist_folder or not initial.is_dir():
            initial = Path(self.engine.config_load()['output_dir']).expanduser()
        folder = self.filedialog.askdirectory(parent=self.root, initialdir=str(initial) if initial.is_dir() else None,
                                              mustexist=False)
        if folder:
            folder = str(self.engine.writable_playlist_folder(folder))
            self._remember_playlist_folder(folder)
            self.folder.set(folder)

    def _remember_playlist_folder(self, folder):
        cfg = self.engine.config_load()
        if cfg.get(PLAYLIST_FOLDER_SETTING) != folder:
            cfg[PLAYLIST_FOLDER_SETTING] = folder
            self.engine.config_save(cfg)

    def open_folder(self):
        folder = Path(self.folder.get()).expanduser()
        if not self.folder.get().strip() or not folder.is_dir():
            self.messagebox.showerror('Open Folder', 'This folder does not exist yet.', parent=self.root)
            return
        def open_selected():
            try:
                self.runtime.open_folder(folder)
            except Exception as exc:
                self.actions.put(str(exc))
        threading.Thread(target=open_selected, daemon=True).start()

    def manage(self):
        self._settings_dialog(False)

    def artwork_review(self):
        self._guard(self._open_artwork_review)

    def _open_artwork_review(self):
        if self.artwork_window is None:
            from artwork_review_gui import ArtworkReview
            self.artwork_window = ArtworkReview(self)
            self.artwork_window.choose_folder(initial=self.library_root)
        self.artwork_window.window.deiconify()
        self.artwork_window.window.lift()

    def standardize_filenames(self, initial=None):
        def open_review():
            from library_filenames_gui import FilenameReview
            if self.filename_window is None or not self.filename_window.window.winfo_exists():
                self.filename_window = FilenameReview(self, initial)
            else:
                self.filename_window.window.lift()
                if initial:
                    self.filename_window.load(initial)
        self._guard(open_review)

    def check_playlist_downloads(self):
        def open_comparison():
            from playlist_downloads_gui import PlaylistDownloads

            comparison = getattr(self, 'playlist_downloads_window', None)
            if comparison is None or not comparison.window.winfo_exists():
                self.playlist_downloads_window = PlaylistDownloads(self)
            else:
                comparison.refresh_sources()
                comparison.window.deiconify()
                comparison.window.lift()

        self._guard(open_comparison)

    def check_library_duplicates(self):
        from duplicate_review_gui import DuplicateReview

        existing = getattr(self, 'duplicate_window', None)
        if existing is not None and existing.window.winfo_exists():
            existing.window.lift()
            return
        folder = self.filedialog.askdirectory(parent=self.root, initialdir=self.library_root, mustexist=True)
        if folder:
            self.duplicate_window = DuplicateReview(self, folder)

    def convert_all_flac(self):
        existing = getattr(self, 'flac_window', None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            return
        folder = self.filedialog.askdirectory(parent=self.root, initialdir=self.library_root, mustexist=True)
        if not folder:
            return
        tk, ttk = self.tk, self.ttk
        window = self.flac_window = tk.Toplevel(self.root)
        window.title('Convert audio to MP3')
        window.geometry('900x480')
        frame = ttk.Frame(window, padding=12)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text=folder, wraplength=850).pack(anchor='w')
        delete_sources = tk.BooleanVar(value=False)
        delete_option = ttk.Checkbutton(frame, text='Move each verified FLAC original to Trash after conversion',
                                        variable=delete_sources)
        delete_option.pack(anchor='w', pady=(0, 4))
        status = tk.StringVar(value='Ready to convert.')
        ttk.Label(frame, textvariable=status, wraplength=850).pack(anchor='w', pady=(0, 8))
        progress = ttk.Progressbar(frame, mode='indeterminate')
        table = ttk.Frame(frame)
        table.pack(fill='both', expand=True)
        tree = ttk.Treeview(table, columns=('file', 'status'), show='headings', selectmode='browse')
        for key, heading, width in (('file', 'Filename', 340), ('status', 'Status', 510)):
            tree.heading(key, text=heading)
            tree.column(key, width=width)
        tree.tag_configure('Converted', foreground='#16803b')
        tree.tag_configure('Failed', foreground='#d23636')
        scroll = ttk.Scrollbar(table, command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side='left', fill='both', expand=True)
        scroll.pack(side='right', fill='y')

        error_details = {}
        details = ttk.Frame(frame)
        error_text = tk.Text(details, height=5, wrap='word', state='disabled')
        detail_scroll = ttk.Scrollbar(details, command=error_text.yview)
        error_text.configure(yscrollcommand=detail_scroll.set)
        error_text.pack(side='left', fill='both', expand=True)
        detail_scroll.pack(side='right', fill='y')

        def show_error_details(_event):
            selected = tree.selection()
            error = error_details.get(selected[0]) if selected else None
            if error is None:
                details.pack_forget()
                return
            error_text.configure(state='normal')
            error_text.delete('1.0', 'end')
            error_text.insert('1.0', error)
            error_text.configure(state='disabled')
            error_text.yview_moveto(0)
            details.pack(fill='x', before=stop, pady=(8, 0))

        canceled, results = threading.Event(), queue.Queue()
        counts = dict.fromkeys(('Converted', 'Failed'), 0)
        stop = ttk.Button(frame, text='Convert', command=lambda: start())
        stop.pack(anchor='w', pady=(8, 0))
        tree.bind('<<TreeviewSelect>>', show_error_details)
        window.bind('<Destroy>', lambda event: canceled.set() if event.widget is window else None)

        def convert(remove_originals):
            scan_errors = []
            try:
                with self.runtime.use_tools(self.engine.config_load().get('tools', {})), \
                        self.runtime.use_cancellation(canceled.is_set):
                    for row in self.engine.convert_library_mp3(
                            folder, delete_sources=remove_originals, on_scan_error=scan_errors.append):
                        if row[1] in ('Converted', 'Failed'):
                            results.put(('row', row))
                outcome = 'Stopped' if canceled.is_set() else ''
                if scan_errors:
                    outcome = f'Folder scan incomplete: {scan_errors[0]}'
            except KeyboardInterrupt:
                outcome = 'Stopped'
            except Exception as exc:
                outcome = f'Conversion interrupted: {exc}'
            results.put(('done', outcome))

        def poll():
            for _ in range(200):
                try:
                    kind, value = results.get_nowait()
                except queue.Empty:
                    break
                if kind == 'done':
                    progress.stop()
                    progress.pack_forget()
                    errors = counts['Failed']
                    summary = f"{counts['Converted']} converted · {errors} {'error' if errors == 1 else 'errors'}"
                    if value:
                        status.set(f'{summary}\n{value}')
                    elif sum(counts.values()):
                        status.set(summary)
                    else:
                        table.pack_forget()
                        status.set('No files need conversion.')
                    stop.configure(text='Close', command=window.destroy)
                    return
                path, state, detail = value
                counts[state] += 1
                label = state
                if state == 'Failed':
                    reason = next((line.strip() for line in detail.splitlines() if line.strip()), 'Unknown error')
                    if len(reason) > 60:
                        reason = reason[:59].rstrip() + '…'
                    label = f'Error: {reason}'
                item = tree.insert('', 'end', values=(path.name, label), tags=(state,))
                if state == 'Failed':
                    error_details[item] = detail.strip() or 'Unknown error'
            window.after(100, poll)

        def start():
            remove_originals = delete_sources.get()
            if remove_originals and not self.messagebox.askyesno('Confirm conversion',
                    'Move verified FLAC originals to Trash after saving their MP3 copies?', parent=window):
                return
            delete_option.configure(state='disabled')
            stop.configure(text='Stop', command=canceled.set)
            status.set('Converting audio…')
            progress.pack(fill='x', pady=(0, 8), before=table)
            progress.start()
            # Allow cancellation to clean up the partial MP3 even if the app closes.
            threading.Thread(target=convert, args=(remove_originals,), daemon=False).start()
            window.after(100, poll)

    def tools(self):
        self._settings_dialog(True)

    def youtube_extended(self):
        if self.worker.busy:
            return
        self._guard(self._open_youtube_extended)

    def overnight(self):
        if self.worker.busy:
            return
        self._guard(self._open_overnight)

    def _open_overnight(self):
        if self.overnight_window is None:
            from overnight_gui import OvernightWindow
            self.overnight_window = OvernightWindow(
                self.root, self.tk, self.ttk, self.messagebox, self.engine.config_load(),
                can_run=lambda: not self.worker.busy and not (self.youtube_window and self.youtube_window.active))
        self.overnight_window.show()

    def _open_youtube_extended(self):
        overnight = getattr(self, 'overnight_window', None)
        if overnight is not None and overnight.active:
            raise RuntimeError('Stop or finish the overnight session before opening YouTube Replacement Finder.')
        existing = getattr(self, 'youtube_window', None)
        if existing is not None and existing.active:
            existing.window.lift()
            existing.window.focus_force()
            return
        import youtube_extended_gui
        initial = None
        if self.mode.get() == 'Playlist URL':
            try:
                initial = youtube_extended_gui.source_playlist_url(self.playlist_url.get())
            except ValueError:
                pass
        elif self.mode.get() == 'Saved Playlist':
            matches = [p for p in self.engine.config_load().get('playlists', [])
                       if p['name'] == self.playlist.get() and self.engine.is_supported_playlist(p['url'])]
            if len(matches) == 1:
                initial = matches[0]['url']
        window = youtube_extended_gui.open_window(self.root, self.tk, self.ttk,
            (self.filedialog, self.messagebox), self.engine, self.runtime, initial_playlist=initial)
        self.youtube_window = window
        def cleared(event):
            if event.widget is window.window and self.youtube_window is window:
                self.youtube_window = None
        window.window.bind('<Destroy>', cleared, add='+')

    def _settings_dialog(self, tools):
        if self.worker.busy:
            return
        tk, ttk = self.tk, self.ttk
        dialog = tk.Toplevel(self.root)
        dialog.title("Tool Paths" if tools else "Saved Playlists")
        dialog.transient(self.root)
        dialog.grab_set()
        body = ttk.Frame(dialog, padding=12)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        if tools:
            variables = {}
            cfg = self.engine.config_load()
            for row, name in enumerate((*TOOLS, 'fpcalc', 'deno')):
                value = tk.StringVar(value=cfg.get("tools", {}).get(name, ""))
                variables[name] = value
                ttk.Label(body, text=name).grid(row=row, column=0, sticky="w")
                ttk.Entry(body, textvariable=value, width=48).grid(row=row, column=1, sticky="ew")
                def browse(value=value):
                    path = self.filedialog.askopenfilename(parent=dialog, title="Select executable")
                    if path:
                        value.set(path)
                ttk.Button(body, text="Browse", command=browse).grid(row=row, column=2)
            browser_setting = self.engine.YOUTUBE_AUTH_SETTING
            browsers = self.engine.YOUTUBE_AUTH_BROWSERS
            browser = tk.StringVar(value=cfg.get(browser_setting) or 'Off')
            ttk.Label(body, text='YouTube sign-in browser').grid(row=6, column=0, sticky='w')
            ttk.Combobox(body, textvariable=browser, values=('Off', *browsers), state='readonly').grid(
                row=6, column=1, sticky='ew')
            ttk.Label(body, text='Sign in to YouTube in your browser first. DJ Sync uses that existing '
                                 'session when YouTube requests sign-in. Install yt-dlp with EJS and Deno for JavaScript challenges.',
                      wraplength=475).grid(row=7, column=0, columnspan=3, sticky='w', pady=5)

            def save():
                cfg = self.engine.config_load()
                tools = cfg.setdefault('tools', {})
                for key, value in variables.items():
                    if value.get().strip():
                        tools[key] = value.get().strip()
                    else:
                        tools.pop(key, None)
                if browser.get() in browsers:
                    cfg[browser_setting] = browser.get()
                else:
                    cfg[browser_setting] = False
                self.engine.config_save(cfg)
                dialog.destroy()
                self.check_tools()
            ttk.Label(body, text="Blank uses automatic discovery. fpcalc is optional.").grid(
                row=8, column=0, columnspan=3, pady=8)
            ttk.Button(body, text="Save", command=lambda: self._guard(save, dialog)).grid(row=9, column=0)
        else:
            listing = tk.Listbox(body, width=60, exportselection=False)
            listing.grid(row=0, column=0, columnspan=3, sticky="ew")
            def refresh():
                listing.delete(0, "end")
                for item in self.engine.config_load().get("playlists", []):
                    listing.insert("end", item["name"])
                self._refresh_playlists()
            name, url = tk.StringVar(), tk.StringVar()
            for row, label, value in ((1, "Name", name), (2, "YouTube/SoundCloud Playlist URL", url)):
                ttk.Label(body, text=label).grid(row=row, column=0, sticky="w")
                ttk.Entry(body, textvariable=value, width=45).grid(row=row, column=1, columnspan=2, sticky="ew")
            def selected(event=None):
                choice = listing.curselection()
                playlists = self.engine.config_load().get('playlists', [])
                if choice and choice[0] < len(playlists):
                    name.set(playlists[choice[0]]['name'])
                    url.set(playlists[choice[0]]['url'])
            listing.bind('<<ListboxSelect>>', selected)
            def add():
                cfg = self.engine.config_load()
                add_playlist(cfg, name.get(), url.get(), self.engine.is_supported_playlist)
                self.engine.config_save(cfg)
                refresh()
            def remove():
                selected = listing.curselection()
                if selected:
                    cfg = self.engine.config_load()
                    del cfg["playlists"][selected[0]]
                    self.engine.config_save(cfg)
                    refresh()
            ttk.Button(body, text="Add", command=lambda: self._guard(add, dialog)).grid(row=3, column=1)
            ttk.Button(body, text="Remove Selected", command=lambda: self._guard(remove, dialog)).grid(row=3, column=2)
            refresh()
        ttk.Button(body, text="Close", command=dialog.destroy).grid(row=8 if tools else 6, column=1, pady=8)

    def _guard(self, callback, parent=None):
        try:
            callback()
        except Exception as exc:
            self.messagebox.showerror("DJ Sync", str(exc), parent=parent or self.root)

    def check_tools(self):
        if self.worker.busy:
            return True
        cfg = self.engine.config_load()
        missing = []
        for name in TOOLS:
            try:
                if name == "sockseek":
                    self.engine.find_sockseek()
                else:
                    self.runtime.find_executable(name, explicit=cfg.get("tools", {}).get(name) or None)
            except RuntimeError:
                missing.append(name)
        if missing:
            self.status.set("Missing tools: " + ", ".join(missing) + ". Install them or set Tool Paths.")
            return False
        self.status.set("Ready. Sockseek uses its existing external login configuration.")
        return True

    def review_missed(self):
        missed = [t for t in self.model.tracks.values() if t.get('state') in ('FAILED', 'UNAVAILABLE')]
        dialog = self.tk.Toplevel(self.root)
        dialog.title('Songs not downloaded')
        dialog.geometry('750x380')
        table = self.ttk.Treeview(dialog, columns=('song', 'reason'), show='headings')
        for key, width in (('song', 260), ('reason', 475)):
            table.heading(key, text=key.title())
            table.column(key, width=width)
        table.pack(fill='both', expand=True)
        for i, row in enumerate(missed):
            table.insert('', 'end', iid=str(i), values=(row.get('title'), row.get('detail')))
        def retry():
            selected = table.selection()
            if not selected or self.worker.busy:
                return
            row = missed[int(selected[0])]
            query = row.get('retry_query') or row.get('title')
            if not query or query.startswith('['):
                self.messagebox.showinfo('Retry', 'Enter the artist and title in Single Song to retry this entry.')
                return
            dialog.destroy()
            self.model = JobModel()
            self.tree.delete(*self.tree.get_children())
            self.worker.start(self.engine.__file__, 'Single Song', query, row.get('retry_folder') or self.folder.get())
            self._states()
        self.ttk.Button(dialog, text='Retry selected', command=lambda: self._guard(retry)).pack(pady=5)

    def start(self):
        self._guard(self._start)

    def _start(self):
        updater = getattr(self, 'youtube_window', None)
        overnight = getattr(self, 'overnight_window', None)
        if overnight is not None and overnight.active:
            raise RuntimeError('Stop or finish the overnight session before starting a Soulseek download.')
        if self.worker.busy or (updater is not None and updater.active) or not self.check_tools():
            return
        cfg = self.engine.config_load()
        mode = self.mode.get()
        playlist_mode = mode == "Saved Playlist"
        by_url = mode == "Playlist URL"
        source = self.source.get()
        if playlist_mode:
            matches = [p for p in cfg.get('playlists', []) if p['name'].casefold() == self.playlist.get().casefold()]
            if len(matches) != 1:
                raise ValueError('Choose one uniquely named playlist. Use Manage to add or correct saved playlists.')
            source = matches[0]['url']
        elif by_url:
            from youtube_extended_gui import source_playlist_url
            from soundcloud_support import is_soundcloud_playlist
            source = self.playlist_url.get().strip()
            if not is_soundcloud_playlist(source):
                source = source_playlist_url(source)
        folder = self.folder.get().strip()
        if folder:
            folder = str(Path(folder).expanduser().resolve())
        playlist_output_dir = None
        if playlist_mode:
            playlist_output_dir = str(Path(folder) / self.engine.slug(matches[0]['name'])) if folder else ''
            if self.saved_target.get() != 'Own playlist folder':
                playlist_output_dir = folder
        elif by_url and self.url_destination.get() == 'custom':
            folder = str(self.engine.writable_playlist_folder(folder))
            playlist_output_dir = folder
        build_command(self.engine.__file__, mode, source, folder, "events", "cancel", self.limit.get(),
                      playlist_output_dir=playlist_output_dir)
        if by_url:
            from spotify_source import CLIENT_ID_SETTING, playlist_id
            if playlist_id(source) and not cfg.get(CLIENT_ID_SETTING):
                from youtube_extended_gui import edit_spotify_client_id
                if not edit_spotify_client_id(self.engine, self.root):
                    return
            if playlist_output_dir is not None:
                self._remember_playlist_folder(folder)
                self.custom_playlist_folder = folder
        if playlist_mode and self.saved_target.get() == 'Own playlist folder':
            self.library_root = folder
            cfg["output_dir"] = folder
            self.engine.config_save(cfg)
        self._set_folder(folder)
        self.folders[mode] = folder
        if playlist_mode or by_url:
            options = {'limit_from_end': True} if self.limit_side.get() == 'Last' and self.limit.get().strip() else {}
            self.worker.start(self.engine.__file__, mode, source, folder, self.limit.get(),
                              playlist_output_dir=playlist_output_dir, **options)
        else:
            self.worker.start(self.engine.__file__, mode, source, folder, self.limit.get())
        self.model = JobModel()
        self.notice = ""
        self.tree.delete(*self.tree.get_children())
        self._states()
        self.status.set("Starting...")

    def cancel(self):
        self.worker.cancel()
        self.status.set("Cancelling safely; waiting for the worker to finish...")
        self.cancel_button.configure(state="disabled")

    def toggle_details(self):
        if self.show_details.get():
            self.log.grid(row=9, column=0, columnspan=3, sticky="ew")
        else:
            self.log.grid_remove()

    def poll(self):
        if hasattr(self, 'actions'):
            for _ in range(10):
                try:
                    message = self.actions.get_nowait()
                except queue.Empty:
                    break
                self.messagebox.showerror('Open Folder', message, parent=self.root)
        events, logs, code = self.worker.poll()
        if logs:
            self.log.configure(state="normal")
            self.log.insert("end", "".join(logs))
            self.log.delete("1.0", "end-2001l")
            self.log.delete("1.0", "end-500000c")
            self.log.see("end")
            self.log.configure(state="disabled")
        for event in events:
            self.model.apply(event)
            if event["event"] in {"error", "cancelled"}:
                self.notice = event.get("message", event["event"])
            elif event['event'] == 'replacement_progress':
                self.notice = event['detail']
            elif event['event'] == 'replacement_finished':
                self.notice = 'Replaced with YouTube audio'
                if event['state'] == 'REVIEW':
                    self.notice += ' | Review still recommended'
        if events:
            for index, track in self.model.tracks.items():
                state = track.get('state', 'PENDING')
                detail = str(track.get('detail', ''))
                if track.get('final_filename') and track['final_filename'] not in detail:
                    detail = ' · '.join(filter(None, (track['final_filename'], detail)))
                if state == 'DOWNLOADING' and track.get('avg_transfer_bytes_per_second'):
                    detail += f" · {track['avg_transfer_bytes_per_second'] / 1048576:.1f} MiB/s"
                label = STATE_LABELS.get(state, state)
                if state in ('COMPLETED', 'FALLBACK', 'REVIEW', 'LAST_RESORT') and track.get('source') in ('YouTube', 'SoundCloud'):
                    label = 'Fallback' if state in ('COMPLETED', 'FALLBACK') else 'Fallback · ' + label
                status = ' · '.join(filter(None, (label, detail)))
                values = (track.get('title', ''), track.get('source', ''), track.get('file_type', '—'),
                          bitrate_label(track, {'estimated_source_kbps': track.get('source_kbps')}),
                          duration_label(track.get('duration')), status)
                tags = ('not_downloaded',) if state in ('FAILED', 'UNAVAILABLE') else ()
                if self.tree.exists(str(index)):
                    self.tree.item(str(index), values=values, tags=tags)
                else:
                    self.tree.insert('', 'end', iid=str(index), values=values, tags=tags)
            counts = " | ".join(f"{k.title()}: {v}" for k, v in self.model.counters().items())
            self.status.set(counts + (f" | {self.notice}" if self.notice else ""))
        if code is not None:
            replacing = getattr(self, 'replacing', False)
            self.replacing = False
            self._states()
            suffix = "" if replacing else self.model.summary.get("report_path", "")
            outcome = 'Finished' if code == 0 else 'Cancelled' if code == 130 else 'Finished with errors; see Details'
            self.status.set(outcome + ' | ' + self.status.get() + (f" | Report: {suffix}" if suffix else ""))
            if self.closing:
                self.root.destroy()
                return
        self.root.after(100, self.poll)

    def close(self):
        overnight = getattr(self, 'overnight_window', None)
        if overnight is not None and overnight.controller.thread.is_alive():
            overnight.shutdown()
            self.root.after(150, self.close)
            return
        updater = getattr(self, 'youtube_window', None)
        if updater is not None and updater.active:
            updater.close()
            if updater.active:
                if not getattr(self, 'closing_updater', False):
                    self.closing_updater = True
                    self.root.after(100, self._wait_for_updater)
                return
        if not self.worker.busy:
            self.root.destroy()
        elif not self.closing:
            if self.messagebox.askyesno("Cancel Job", "Cancel the job and close after it finishes?\nDownloaded files are preserved.", parent=self.root):
                self.closing = True
                self.cancel()
                self.root.after(5000, self._offer_force)

    def _wait_for_updater(self):
        updater = getattr(self, 'youtube_window', None)
        if updater is not None and updater.active:
            self.root.after(100, self._wait_for_updater)
        else:
            self.closing_updater = False
            self.close()

    def _offer_force(self):
        if self.worker.busy and self.closing:
            if self.messagebox.askyesno("Still Cancelling", "The worker is still stopping. Force stop its process tree?\nThis can leave partial files; existing music is not deleted.", parent=self.root):
                self._guard(lambda: self.worker.force(self.runtime))
            else:
                self.closing = False


def main():
    try:
        import tkinter as tk
        from tkinter import ttk, filedialog, messagebox
    except ImportError:
        print("Tkinter is required. Install Python with Tcl/Tk (python.org on Windows/macOS),\n"
              "or install python3-tk using your Linux package manager.", file=sys.stderr)
        return 1
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"Cannot open the GUI: {exc}\nUse a graphical desktop and Python with Tcl/Tk; "
              "the soulseek_dj_sync.py CLI also works without a display.", file=sys.stderr)
        return 1
    try:
        import soulseek_dj_sync as engine
        import dj_sync_runtime as runtime
        app = Application(root, tk, ttk, (filedialog, messagebox), engine, runtime)
    except Exception as exc:
        root.destroy()
        print(f"Cannot start DJ Sync: {exc}", file=sys.stderr)
        return 1
    previous = {}
    def stop_window(signum, frame):
        root.quit()
    try:
        for name in ('SIGINT', 'SIGTERM', 'SIGHUP'):
            sig = getattr(signal, name, None)
            if sig is not None:
                previous[sig] = signal.signal(sig, stop_window)
        root.mainloop()
    finally:
        overnight = getattr(app, 'overnight_window', None)
        if overnight is not None:
            overnight.shutdown()
            overnight.controller.thread.join(timeout=12)
        updater = getattr(app, 'youtube_window', None)
        if updater is not None:
            updater.shutdown(timeout=25)
        app.worker.shutdown(runtime)
        try:
            root.destroy()
        except tk.TclError:
            pass
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return 0


if __name__ == "__main__":
    sys.exit(main())
