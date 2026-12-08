"""YouTube replacement review and opt-in playlist copying."""
from pathlib import Path
import queue
import re
import threading
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser
import soundcloud_matches
import soundcloud_support
from spotify_source import CLIENT_ID_SETTING as SPOTIFY_CLIENT_ID, playlist_id as spotify_playlist_id
from youtube_extended import (DEFAULT_MIN_DURATION_INCREASE, MAX_DURATION_INCREASE, PlanError,
                              candidate_is_eligible, is_youtube_music_video,
                              playlist_id as youtube_playlist_id, replacement_is_longer)


def edit_spotify_client_id(engine, parent):
    from tkinter import simpledialog

    settings = engine.config_load()
    value = simpledialog.askstring(
        'Spotify Client ID',
        'Enter your Spotify app Client ID. Register http://127.0.0.1:8765/callback '
        'as a redirect URI in that app. Leave the field blank and select OK to clear the saved ID.',
        initialvalue=settings.get(SPOTIFY_CLIENT_ID, ''),
        parent=parent,
    )
    if value is None:
        return None
    value = value.strip()
    if value and not re.fullmatch(r'[a-fA-F0-9]{32}', value):
        raise ValueError('Enter the 32-character Client ID from your Spotify developer app.')
    if value:
        settings[SPOTIFY_CLIENT_ID] = value
    else:
        settings.pop(SPOTIFY_CLIENT_ID, None)
    engine.config_save(settings)
    return value


def video_url(video_id):
    if not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError("A valid YouTube video ID is required.")
    return "https://www.youtube.com/watch?" + urlencode({"v": video_id})


def original_url(row):
    if row.get('uri') and soundcloud_support.is_soundcloud_track(row['uri']):
        return soundcloud_support.public_url(row['uri'])
    if row.get('video_id'):
        return video_url(row['video_id'])
    ident = row.get('spotify_track_id')
    if isinstance(ident, str) and re.fullmatch(r'[A-Za-z0-9]{22}', ident):
        return f'https://open.spotify.com/track/{ident}'
    raise ValueError("No original link is available.")


def playlist_url(value):
    parts = urlsplit(str(value).strip())
    ids = parse_qs(parts.query).get("list", [])
    if (parts.scheme not in {"http", "https"} or
            parts.netloc.lower() not in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"} or
            len(ids) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{10,150}", ids[0])):
        raise ValueError("Enter a YouTube playlist URL, not a SoundCloud source.")
    return "https://www.youtube.com/playlist?" + urlencode({"list": ids[0]})


def source_playlist_url(value):
    value = str(value).strip()
    if soundcloud_support.is_soundcloud_playlist(value):
        return soundcloud_support.public_url(value)
    ident = spotify_playlist_id(value)
    if ident:
        return f'https://open.spotify.com/playlist/{ident}'
    try:
        return playlist_url(value)
    except ValueError:
        raise ValueError('Enter a YouTube, SoundCloud, or Spotify playlist URL.') from None


def first_n(value):
    if not str(value).strip():
        return None
    if not re.fullmatch(r"[0-9]+", str(value).strip()) or not 1 <= int(value) <= 5000:
        raise ValueError("Track count must be a whole number from 1 to 5000.")
    return int(value)


def duration(seconds):
    if not isinstance(seconds, (int, float)) or seconds < 0:
        return "?"
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes}:{seconds:02d}"


def eligible(candidate):
    return candidate_is_eligible(candidate)


def proposal(row):
    from youtube_extended import candidate_rank
    candidates = [c for c in row.get('candidates', [])
                  if replacement_is_longer(row, c) and not is_youtube_music_video(c)]
    if row.get('keep_original'):
        return {}
    decision = row.get('decision')
    if decision:
        for candidate in candidates:
            if candidate.get('video_id') == decision:
                return candidate
        return {}
    return min((c for c in candidates if c.get('title_match') is not False),
               key=candidate_rank, default={})



def sync_summary(plan):
    if plan.get('source', {}).get('provider') != 'spotify':
        return ''
    rows = plan['rows']
    checked = plan.get('destination_check')
    present = sum(bool(row.get('destination_match')) for row in rows)
    missing = sum(bool(row.get('available') and not row.get('destination_match')) for row in rows)
    review = sum(bool(row.get('possible_existing')) for row in rows)
    extended = sum(bool(row.get('destination_match', {}).get('relation') == 'extended' or
                        eligible(proposal(row)) or row['state'] == 'ALREADY_EXTENDED') for row in rows)
    found = sum(bool(not row.get('destination_match') and
                     (row.get('video_id') or any(map(eligible, row['candidates'])))) for row in rows)
    unavailable = sum(row['state'] == 'UNAVAILABLE' for row in rows)
    destination = (f'Already present {present:,} · Missing {missing:,} · Possible existing matches {review:,}'
                   if checked == 'checked' else 'Existing entries could not be checked'
                   if checked == 'unavailable' else 'No destination playlist selected')
    if plan.get('destination_incomplete'):
        destination += ' · Some destination entries could not be checked'
    return (f'Source tracks {len(rows):,} · {destination} · Extended replacements {extended:,}'
            f' · Newly found {found:,} · Unavailable {unavailable:,}')

def confidence(candidate):
    return candidate.get('rating', '')


_CONFIDENCE_COLORS = {
    'Strong': ('#17663b', '#78d99b'),
    'Review': ('#855900', '#f5c451'),
    'Rejected': ('#a72530', '#ff9191'),
}
_KEEP_ORIGINAL = "None (keep original)"
_AUTOMATIC = "Automatic recommendation"


def artist_name(item):
    from youtube_extended import credit_info, video_identity
    identity = item.get('identity') or video_identity(item)
    credit = credit_info(identity)
    if not credit.primary and not item.get('identity') and item.get('artist_credit'):
        credit = credit_info({'artist': item['artist_credit']})
    return ' & '.join(credit.primary) or 'Unknown'


def describe_credits(item):
    from youtube_extended import credit_info, video_identity
    identity = item.get('identity') or video_identity(item)
    credit = credit_info(identity)
    parts = [' & '.join(credit.primary) or 'Unknown artist']
    if identity.get('credit_source'):
        parts.append(identity['credit_source'])
    if credit.featured:
        parts.append('Featured: ' + ', '.join(credit.featured))
    if identity.get('version'):
        parts.append('Remix/version: ' + identity['version'])
    if identity.get('source_conflict'):
        parts.append('Credits disagree')
    return ' · '.join(parts)


def error_text(error, job="Scan"):
    from youtube_api import AuthorizationError, INSTALL_HELP, QuotaError, YouTubeAPIError
    from youtube_extended import PlanError
    if isinstance(error, PlanError):
        return str(error)
    if job in {"Connect", "Copy", "Edit"}:
        if isinstance(error, ImportError):
            return INSTALL_HELP
        if isinstance(error, AuthorizationError):
            return str(error) + ". Use Connect Google to authorize playlist access."
        if isinstance(error, QuotaError):
            return "YouTube API quota reached. Resume the playlist action when quota is available."
        if isinstance(error, YouTubeAPIError):
            return str(error) + ". Resume the playlist action to check progress before continuing."
        return "Playlist operation failed. Check your Google connection and try again."
    # Never echo arbitrary server responses, credential paths, tokens, or API keys.
    name = type(error).__name__
    messages = {
        "FileNotFoundError": "yt-dlp is missing. Install it or select it in Tool Paths.",
        "UpdaterCancelled": "Cancelled. Load the saved scan to resume.",
    }
    return messages.get(name, "Metadata request failed. Check yt-dlp, connectivity and the public playlist URL, then resume the saved scan.")


class JobRunner:
    """One non-daemon worker; only queue messages cross the Tk thread boundary."""
    def __init__(self):
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.thread = None

    @property
    def busy(self):
        return self.thread is not None

    def start(self, name, operation):
        if self.busy:
            return False
        self.cancel.clear()

        def run():
            try:
                result = operation(self.cancel, lambda event: self.events.put(("progress", event)))
            except Exception as error:
                self.events.put(("error", (name, error)))
            else:
                self.events.put(("result", (name, result)))

        self.thread = threading.Thread(target=run, name="youtube-finder", daemon=False)
        self.thread.start()
        return True

    def drain(self):
        events = []
        # A queued result alone is not proof the worker has returned.
        if self.thread is not None and not self.thread.is_alive():
            self.thread.join()
            self.thread = None
        while True:
            try:
                events.append(self.events.get_nowait())
            except queue.Empty:
                return events


class Window:
    def __init__(self, parent, tk, ttk, dialogs, engine, runtime, initial_playlist=None):
        import youtube_api
        import youtube_finder
        import youtube_extended
        self.reader_module, self.workflow = youtube_finder, youtube_extended
        self.api_module = youtube_api
        self.engine, self.runtime = engine, runtime
        self.filedialog, self.messagebox = dialogs
        self.data_dir = Path(engine.DATA) / "YouTube Updater"
        self.runner = JobRunner()
        self.plan = None
        self.closing = False
        self.active = True
        self.controls = []
        self.candidates = []
        self.retry_insert = False
        self.top = tk.Toplevel(parent)
        self.window = self.top
        self.top.title("YouTube Replacement Finder")
        self.top.transient(parent)
        self.top.protocol("WM_DELETE_WINDOW", self.close)
        self.top.bind("<Destroy>", self._destroyed, add="+")
        self.top.geometry(f"1100x{min(940, max(550, self.top.winfo_screenheight() - 100))}")
        self.top.minsize(740, 550)
        self.top.columnconfigure(0, weight=1)
        self.top.rowconfigure(3, weight=1)
        self.source = tk.StringVar(self.top)
        self.limit = tk.StringVar(self.top)
        self.limit_side = tk.StringVar(self.top, value="First N")
        self.min_duration_increase = tk.StringVar(self.top, value=str(DEFAULT_MIN_DURATION_INCREASE))
        self.status = tk.StringVar(self.top, value="Scan a playlist to review replacements.")
        self.scan_status = tk.StringVar(self.top)
        self.scanning = False
        self.path_text = tk.StringVar(self.top, value="Plan: not saved yet")
        self.choice = tk.StringVar(self.top)
        self.credit_details = tk.StringVar(self.top)
        self.title = tk.StringVar(self.top)
        self.skip = tk.BooleanVar(self.top)
        self.force_full_rescan = tk.BooleanVar(self.top)
        self.prefer_extended = tk.BooleanVar(self.top)
        self.replacements_only = tk.BooleanVar(self.top)
        self.sync_summary = tk.StringVar(self.top)

        def frame(row):
            item = ttk.Frame(self.top, padding=(8, 4))
            item.grid(row=row, column=0, sticky="nsew")
            item.columnconfigure(1, weight=1)
            return item

        def entry(container, variable, row, column=1, **kwargs):
            widget = ttk.Entry(container, textvariable=variable, **kwargs)
            widget.grid(row=row, column=column, sticky="ew", padx=4, pady=3)
            self.controls.append((widget, "normal"))
            return widget

        def button(container, text, command, row, column):
            widget = ttk.Button(container, text=text, command=lambda: self._guard(command))
            widget.grid(row=row, column=column, padx=4, pady=3, sticky="ew")
            self.controls.append((widget, "normal"))
            return widget

        scan = frame(2)
        ttk.Label(scan, text="Source playlist URL").grid(row=0, column=0)
        entry(scan, self.source, 0)
        limit_side = ttk.Combobox(scan, textvariable=self.limit_side, values=("First N", "Last N"),
                                  width=8, state="readonly")
        limit_side.grid(row=0, column=2, padx=4)
        self.controls.append((limit_side, "readonly"))
        entry(scan, self.limit, 0, 3, width=7)
        button(scan, "Load Scan", self.load, 1, 0)
        ttk.Style(self.top).configure("Scan.TButton", padding=(20, 8), font="TkHeadingFont")
        self.scan_button = button(scan, "Scan", self.scan, 1, 1)
        self.scan_button.configure(style="Scan.TButton")
        button(scan, "Resume Scan", lambda: self.scan(resume=True), 1, 2)
        self.cancel_button = ttk.Button(scan, text="Cancel", command=self.cancel)
        self.cancel_button.grid(row=1, column=3)
        ttk.Label(scan, text="Minimum duration increase (seconds)").grid(row=2, column=0, sticky="w")
        entry(scan, self.min_duration_increase, 2, width=7).grid(sticky="w")
        button(scan, "Spotify Client ID…", self.edit_spotify_client_id, 2, 2).grid(columnspan=2)
        full = ttk.Checkbutton(scan, text="Force Full Rescan", variable=self.force_full_rescan)
        full.grid(row=3, column=0, sticky='w')
        extended = ttk.Checkbutton(scan, text="Prefer extended versions", variable=self.prefer_extended)
        extended.grid(row=3, column=2, columnspan=2, sticky='w')
        self.controls.extend(((full, "normal"), (extended, "normal")))
        self.scan_progress = ttk.Progressbar(scan, mode="indeterminate")
        self.scan_progress.grid(row=3, column=1, padx=4, pady=3, sticky="ew")
        self.scan_progress.grid_remove()
        ttk.Label(scan, textvariable=self.scan_status).grid(row=4, column=0, columnspan=4, sticky="w", padx=4)
        ttk.Label(scan, textvariable=self.sync_summary, wraplength=1000).grid(
            row=5, column=0, columnspan=4, sticky="w", padx=4)
        review = frame(3)
        review.rowconfigure(0, weight=1)
        columns = ("original_artist", "original", "duration", "proposed_artist", "proposal", "proposal_duration",
                   "rating", "spotify", "spotify_duration", "spotify_rating")
        self.table = ttk.Treeview(review, columns=columns, show="headings", selectmode="browse", height=20)
        self.table.grid(row=0, column=0, columnspan=5, sticky="nsew")
        self.controls.append((self.table, "normal"))
        for col, label in zip(columns, ("Original artist", "Original title", "Duration", "Proposed artist",
                                        "Proposed title", "Duration", "Confidence", "Spotify", "Duration", "Confidence")):
            self.table.heading(col, text=label)
            self.table.column(col, width=210 if col in {"original", "proposal", "spotify"} else 85, minwidth=45)
        self.table.configure(displaycolumns=columns[:7])
        scrollbar = ttk.Scrollbar(review, orient="vertical", command=self.table.yview)
        scrollbar.grid(row=0, column=5, sticky="ns")
        self.table.configure(yscrollcommand=scrollbar.set)
        horizontal = ttk.Scrollbar(review, orient="horizontal", command=self.table.xview)
        horizontal.grid(row=1, column=0, columnspan=5, sticky="ew")
        self.table.configure(xscrollcommand=horizontal.set)
        self.table.bind("<<TreeviewSelect>>", self.select_row)
        self.candidate_box = ttk.Combobox(review, textvariable=self.choice, state="readonly")
        self.candidate_box.grid(row=2, column=0, columnspan=5, sticky="ew", pady=5)
        self.controls.append((self.candidate_box, "readonly"))
        self.candidate_box.bind("<<ComboboxSelected>>", self.update_details)
        button(review, "Open Original", lambda: self.open_video(False), 3, 0)
        button(review, "Open Candidate", lambda: self.open_video(True), 3, 1)
        button(review, "Save Replacement Choice", self.approve, 3, 2)
        button(review, "Keep Original", self.keep, 3, 3)
        ttk.Label(review, textvariable=self.credit_details, wraplength=950).grid(
            row=4, column=0, columnspan=5, sticky="w")
        ttk.Checkbutton(review, text="Show Replacements Only", variable=self.replacements_only,
                        command=lambda: self.render() if self.plan else None).grid(row=3, column=4, sticky='w')
        self.confidence_status = ttk.Label(review, wraplength=950)
        self.confidence_status.grid(row=5, column=0, columnspan=5, sticky="w")
        self.style = ttk.Style(self.top)
        version = str(self.top.tk.call("package", "provide", "Tk")).split(".")[0]
        self.cell_colors = version.isdigit() and int(version) >= 9
        if self.cell_colors:
            self.configure_confidence_colors()
            self.table.bind("<<ThemeChanged>>", self.configure_confidence_colors, add="+")
        copy_controls = frame(4)
        ttk.Label(copy_controls, text="New playlist title").grid(row=0, column=0)
        entry(copy_controls, self.title, 0)
        skip = ttk.Label(copy_controls, text="Unavailable originals are skipped")
        skip.grid(row=0, column=2, sticky="w")
        self.controls.append((skip, "normal"))
        button(copy_controls, "Connect Google", self.connect, 1, 0)
        self.copy_button = button(copy_controls, "Create Private Copy", self.create_copy, 1, 1)
        self.open_copy_button = button(copy_controls, "Open Copy", self.open_copy, 1, 2)
        self.replace_button = button(copy_controls, "Replace Matches in Source", lambda: self.edit_playlist("replace"), 2, 0)
        settings = self.engine.config_load()
        self.saved_targets = {}
        for playlist in settings.get("playlists", []) if isinstance(settings, dict) else ():
            try:
                self.saved_targets[playlist["name"]] = youtube_playlist_id(playlist_url(playlist["url"]))
            except (KeyError, ValueError, PlanError):
                continue
        ttk.Label(copy_controls, text="Destination YouTube playlist").grid(row=3, column=0, sticky="e")
        self.append_target = ttk.Combobox(copy_controls, values=list(self.saved_targets))
        self.append_target.set("")
        self.append_target.grid(row=3, column=1, sticky="ew", padx=4)
        self.append_target.bind("<<ComboboxSelected>>", lambda event: self._enabled(not self.busy))
        self.append_target.bind("<KeyRelease>", lambda event: self._enabled(not self.busy))
        self.append_button = button(copy_controls, "Add to YouTube Playlist", lambda: self.edit_playlist("append"), 3, 2)
        footer = frame(5)
        ttk.Label(footer, textvariable=self.status, wraplength=1000).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(footer, textvariable=self.path_text, wraplength=1000).grid(row=1, column=0, columnspan=2, sticky="w")
        self.log = tk.Text(footer, height=2, state="disabled", wrap="word")
        self.log.grid(row=2, column=0, columnspan=2, sticky="ew")
        initial = initial_playlist.get("url", "") if isinstance(initial_playlist, dict) else initial_playlist
        if initial:
            try:
                self.source.set(source_playlist_url(initial))
            except ValueError:
                self.status.set("Enter a YouTube, Spotify, or public SoundCloud playlist URL to scan.")
        self.top.grab_set()
        self._enabled(True)
        self.top.after(100, self.poll)

    @property
    def busy(self):
        return self.runner.busy

    def _guard(self, command):
        if self.busy or self.closing:
            return
        try:
            command()
        except ValueError as error:
            self.messagebox.showerror("YouTube Replacement Finder", str(error), parent=self.top)
        except Exception as error:
            self._log(error_text(error))

    def _log(self, text):
        self.status.set(text)
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def destination_id(self, *, strict=False):
        value = self.append_target.get()
        if not isinstance(value, str) or not value.strip():
            return None
        if value in self.saved_targets:
            return self.saved_targets[value]
        try:
            return youtube_playlist_id(value)
        except (ValueError, PlanError):
            if strict:
                raise ValueError("Choose a saved YouTube playlist or enter its URL.") from None
            return None

    def _enabled(self, enabled):
        for widget, normal in self.controls:
            widget.state(("!disabled",) if enabled else ("disabled",))
            if normal == "readonly":
                widget.configure(state=normal if enabled else "disabled")
        self.cancel_button.configure(state="normal" if self.busy else "disabled")
        plan = self.plan or {}
        journal = plan.get('journal', {})
        mode = journal.get('mode')
        ready = enabled and self.copy_ready() and plan.get('phase') != 'complete'
        source = plan.get('source', {})
        target = self.destination_id()
        self.copy_button.configure(text="Resume Copy" if journal and not mode else "Create Private Copy",
                                   state="normal" if ready and not mode else "disabled")
        self.replace_button.configure(text="Resume Replacement" if mode == "replace" else "Replace Matches in Source",
                                      state="normal" if ready and source.get('provider') != 'spotify'
                                      and (not journal or mode == 'replace') else "disabled")
        self.append_button.configure(text="Resume Adding Tracks" if mode == "append" else "Add to YouTube Playlist",
                                     state="normal" if ready and (mode == 'append' or
                                     (not journal and target and target != source.get('id'))) else "disabled")
        self.append_target.configure(state="normal" if enabled and not journal else "disabled")
        self.open_copy_button.configure(text="Open Playlist" if mode else "Open Copy",
                                        state="normal" if enabled and journal.get('destination_id') else "disabled")

    def _start(self, name, operation):
        if self.closing or not self.active:
            return False
        started = self.runner.start(name, operation)
        if started:
            self._enabled(False)
            if name == "Scan":
                self.scanning = True
                self.scan_status.set("Scanning playlist…")
                self.scan_progress.grid()
                self.scan_progress.start(35)
            self._log(name + " started.")
        return started

    def _finish_scan(self, phase):
        self.scanning = False
        self.scan_progress.stop()
        self.scan_progress.grid_remove()
        self.scan_status.set({"review": "Scan completed", "paused": "Scan paused", "cancelled": "Scan paused",
                              "quota": "Scan paused", "budget": "Scan paused"}.get(phase, "Scan failed"))

    def edit_spotify_client_id(self):
        return edit_spotify_client_id(self.engine, self.top)

    def scan(self, resume=False):
        if self.busy or self.closing or not self.active:
            return
        url, limit = source_playlist_url(self.source.get()), first_n(self.limit.get())
        if resume and not self.plan:
            raise ValueError("Load a saved scan before resuming.")
        value = self.min_duration_increase.get().strip()
        if not re.fullmatch(r"[0-9]{1,3}", value) or not 1 <= int(value) <= MAX_DURATION_INCREASE:
            raise ValueError(f"Minimum duration increase must be a whole number from 1 to {MAX_DURATION_INCREASE}.")
        minimum = int(value)
        if resume and minimum != self.plan.get("min_duration_increase", DEFAULT_MIN_DURATION_INCREASE):
            raise ValueError("Start a new scan to change the minimum duration increase.")
        path = self.plan["path"] if resume else None
        self.pending_path = path
        spotify = spotify_playlist_id(url)
        options = {'min_duration_increase': minimum}
        if spotify and not resume:
            target = self.destination_id(strict=True)
            if target:
                options.update(destination_id=target, force_full_rescan=self.force_full_rescan.get(),
                               prefer_extended=self.prefer_extended.get())
        if limit and self.limit_side.get() == 'Last N':
            options['limit_from_end'] = True
        if spotify and not (resume and self.plan.get('snapshot_complete')):
            client_id = self.engine.config_load().get(SPOTIFY_CLIENT_ID) or self.edit_spotify_client_id()
            if not client_id:
                return
            options['spotify_client_id'] = client_id
        elif soundcloud_support.is_soundcloud_playlist(url):
            options['spotify_client_id'] = self.engine.config_load().get(SPOTIFY_CLIENT_ID, '')

        def operation(cancel, progress):
            tools = self.engine.config_load().get('tools', {})
            executable = self.runtime.find_executable('yt-dlp', explicit=tools.get('yt-dlp') or None)
            api = self.reader_module.YtDlpReader(executable=executable, limit=limit, cancel=cancel)
            return self.workflow.scan_playlist(api, url, self.data_dir, limit=limit, plan_path=path,
                                               cancel=cancel, progress=progress,
                                               identity_resolver=getattr(self.engine, "youtube_identity", None),
                                               **options)
        self._start("Scan", operation)

    def load(self):
        path = self.filedialog.askopenfilename(parent=self.top, title="Load YouTube scan plan", initialdir=str(self.data_dir), filetypes=[("JSON", "*.json")])
        if path:
            self._start("Load", lambda cancel, progress: self.workflow.load_plan(path))

    def connect(self):
        client = self.filedialog.askopenfilename(parent=self.top, title="Select Google Desktop OAuth client JSON",
                                                 filetypes=[("JSON", "*.json")])
        if not client:
            return

        def operation(cancel, progress):
            settings = self.api_module.load_settings(self.data_dir)
            self.api_module.authorize(self.data_dir, client, cancel=cancel)
            self.api_module.save_settings(self.data_dir, settings['api_key'], client)

        self._start("Connect", operation)

    def copy_ready(self):
        return (self.plan and self.plan.get('source', {}).get('provider') != 'soundcloud'
                and self.plan.get('snapshot_complete') and self.plan['rows']
                and all(row['state'] in {'MATCHES', 'NO_MATCH', 'ALREADY_EXTENDED', 'ALREADY_PRESENT', 'UNAVAILABLE'}
                        for row in self.plan['rows']))

    def create_copy(self):
        if not self.copy_ready() or self.plan.get('phase') == 'complete':
            raise ValueError("Finish the scan before creating a playlist copy.")
        path = self.plan['path']
        title, skip = self.title.get().strip(), self.skip.get()
        if not self.plan.get('journal') and not 1 <= len(title) <= 150:
            raise ValueError("Enter a playlist title with 1 to 150 characters.")
        retry = self.retry_insert
        if retry and not self.messagebox.askyesno(
                "Resume Copy", "YouTube has not confirmed the last insertion. Retry the missing item?",
                parent=self.top):
            return
        self.pending_path = path

        def operation(cancel, progress):
            plan = self.workflow.load_plan(path)
            plan['data_dir'] = str(self.data_dir.resolve())
            if not plan.get('journal'):
                plan.update(copy_title=title, skip_unavailable=skip)
            api = self.api_module.create_api(self.data_dir, cancel=cancel)
            if api.credentials is None:
                raise self.api_module.AuthorizationError('Google authorization is required to create the copy')
            result = self.workflow.create_copy(api, plan, cancel=cancel, progress=progress,
                                               retry_uncertain=retry, use_recommendations=True)
            return plan, result

        if self._start("Copy", operation):
            self.retry_insert = False

    def open_copy(self):
        destination = (self.plan or {}).get('journal', {}).get('destination_id')
        if not destination:
            raise ValueError("Create a playlist copy first.")
        webbrowser.open(playlist_url("https://www.youtube.com/playlist?" + urlencode({"list": destination})))

    def edit_playlist(self, mode):
        if not self.copy_ready() or self.plan.get('phase') == 'complete':
            raise ValueError("Finish the scan before editing a playlist.")
        journal = self.plan.get('journal', {})
        target = journal.get('destination_id') if journal else self.destination_id(strict=mode == 'append')
        if mode == "append" and (not target or target == self.plan['source']['id']):
            raise ValueError("Choose a different YouTube playlist to add tracks to.")
        retry = self.retry_insert
        if retry and not self.messagebox.askyesno(
                "Resume Playlist Edit", "YouTube has not confirmed the last insertion. Retry the missing item?",
                parent=self.top):
            return
        skip = self.skip.get()
        path = self.pending_path = self.plan['path']

        def operation(cancel, progress):
            plan = self.workflow.load_plan(path)
            plan['data_dir'] = str(self.data_dir.resolve())
            if not plan.get('journal'):
                plan['skip_unavailable'] = skip
            api = self.api_module.create_api(self.data_dir, cancel=cancel)
            if api.credentials is None:
                raise self.api_module.AuthorizationError('Google authorization is required to edit playlists')
            outcome = self.workflow.edit_playlist(api, plan, mode, target, cancel=cancel, progress=progress,
                                                  retry_uncertain=retry)
            return plan, outcome

        if self._start("Edit", operation):
            self.retry_insert = False

    def _set_plan(self, plan):
        # Imported plans use this installation's private cache/lock directory.
        if not self.plan or self.plan.get('path') != plan['path']:
            self.retry_insert = False
        plan['data_dir'] = str(self.data_dir.resolve())
        self.plan = plan
        self.path_text.set("Plan: " + str(plan["path"]))
        self.limit.set(str(plan["limit"]) if plan.get("limit") is not None else "")
        self.limit_side.set("Last N" if plan.get("limit_from_end") else "First N")
        self.min_duration_increase.set(str(plan.get("min_duration_increase", DEFAULT_MIN_DURATION_INCREASE)))
        source = plan["source"]
        url = (source['url'] if source.get('provider') == 'soundcloud' else
               f"https://open.spotify.com/playlist/{source['id']}" if source.get('provider') == 'spotify'
               else "https://www.youtube.com/playlist?" + urlencode({"list": source["id"]}))
        self.source.set(url)
        target_id = plan.get('journal', {}).get('destination_id') or plan.get('destination_id')
        if target_id and (plan.get('destination_id') or plan.get('journal', {}).get('mode') == 'append'):
            self.append_target.set(next((name for name, ident in self.saved_targets.items() if ident == target_id),
                                        target_id))
        default_title = (source.get('title') or 'YouTube playlist')[:139] + ' - Extended'
        self.title.set(plan.get('copy_title') or default_title)
        self.skip.set(plan.get('skip_unavailable', False))
        if hasattr(self, 'sync_summary'):
            self.force_full_rescan.set(plan.get('force_full_rescan', False))
            self.prefer_extended.set(plan.get('prefer_extended', False))
            self.sync_summary.set(sync_summary(plan))
        self.review_refresh_pending = self.busy
        self.render()

    def render(self):
        selection = self.table.selection()
        self.table.delete(*self.table.get_children())
        soundcloud = self.plan.get('source', {}).get('provider') == 'soundcloud'
        columns = ('original_artist', 'original', 'duration', 'proposal', 'proposal_duration', 'rating',
                   'spotify', 'spotify_duration', 'spotify_rating') if soundcloud else (
                       'original_artist', 'original', 'duration', 'proposed_artist', 'proposal', 'proposal_duration', 'rating')
        self.table.configure(displaycolumns=columns)
        self.table.heading('proposal', text='YouTube' if soundcloud else 'Proposed title')
        first_visible = None
        for offset, row in enumerate(self.plan["rows"]):
            only = hasattr(self, 'replacements_only') and self.replacements_only.get()
            if only and not soundcloud and not eligible(proposal(row)):
                continue
            if row["state"] == "ALREADY_EXTENDED" and not self.plan.get('destination_id'):
                continue
            iid = str(offset)
            if first_visible is None:
                first_visible = iid
            if soundcloud:
                values = [artist_name(row), row['title'], duration(row.get('seconds')) if row.get('seconds') else '?', '']
                ratings = []
                for platform in soundcloud_matches.PLATFORMS:
                    candidate = soundcloud_matches.best_match(row, platform)
                    state = row['searches'].get(platform, 'Unavailable' if row['state'] == 'UNAVAILABLE' else 'Pending')
                    label = (candidate['title'] + (' · ' + candidate['relation'] if candidate['relation'] != 'Equivalent' else '')
                             if candidate else _KEEP_ORIGINAL if row.get('keep_original') else state)
                    rating = confidence(candidate) or ('Rejected' if state == 'No Match' else '')
                    ratings.append(rating)
                    values.extend((label, duration(candidate['seconds']) if candidate.get('seconds') else '', rating))
                self.table.insert('', 'end', iid=iid, values=values)
                if self.cell_colors:
                    for column, rating in zip(('rating', 'spotify_rating'), ratings):
                        if rating in _CONFIDENCE_COLORS:
                            self.table.tk.call(self.table._w, 'tag', 'cell', 'add', rating, ((iid, column),))
                continue
            recommended = proposal(row)
            rating = confidence(recommended) or ('Rejected' if row['state'] == 'NO_MATCH'
                                                  and not row.get('keep_original') else '')
            replacing = eligible(recommended)
            proposed_artist = artist_name(recommended) if replacing else ""
            title = recommended.get("title", "") if replacing else (
                "" if row['state'] == 'PENDING' and not row.get('keep_original') else _KEEP_ORIGINAL)
            if row['state'] == 'ALREADY_PRESENT':
                title = 'Already in destination'
            elif row.get('possible_existing') and not replacing:
                title = 'Possible existing match'
            elif row['state'] == 'UNAVAILABLE':
                title = 'Unavailable'
            self.table.insert("", "end", iid=iid, values=(
                artist_name(row), row["title"], duration(row.get("seconds")),
                proposed_artist, title, duration(recommended.get("seconds")) if replacing else "", rating,
            ))
            if self.cell_colors and rating in _CONFIDENCE_COLORS:
                self.table.tk.call(self.table._w, "tag", "cell", "add", rating, ((iid, "rating"),))
        if selection and self.table.exists(selection[0]):
            self.table.selection_set(selection[0])
        elif first_visible is not None:
            self.table.selection_set(first_visible)
        self.select_row()

    def selected_row(self):
        selection = self.table.selection()
        if not self.plan or not selection:
            raise ValueError("Select a track first.")
        return self.plan["rows"][int(selection[0])]

    def select_row(self, event=None):
        from youtube_extended import candidate_rank
        if self.busy:
            return
        try:
            row = self.selected_row()
            if self.plan.get('source', {}).get('provider') == 'soundcloud':
                self.candidates = sorted((c for c in row['candidates'] if not is_youtube_music_video(c)),
                                         key=soundcloud_matches.rank)
                labels = [f"{c['platform'].title()} · {c['title']} · {duration(c['seconds'])} · {c['relation']} · {c['rating']}"
                          for c in self.candidates]
                labels.extend((_KEEP_ORIGINAL, _AUTOMATIC))
                self.candidate_box.configure(values=labels)
                preferred = row.get('download_preference')
                chosen = soundcloud_matches.best_match(row, preferred) if preferred else None
                index = self.candidates.index(chosen) if chosen in self.candidates else (
                    len(self.candidates) if row.get('keep_original') else 0)
                self.choice.set(labels[index])
                self.update_details()
                return
            self.candidates = [c for c in row.get("candidates", [])
                               if replacement_is_longer(row, c) and not is_youtube_music_video(c)
                               and (c.get('title_match') is not False or c.get('video_id') == row.get('decision'))]
            self.candidates.sort(key=candidate_rank)
            self.candidates.extend({**video, 'rating': 'Review', 'eligible': False, 'existing': True,
                                    'reason': 'Possible existing upload. Check its recording and version.'}
                                   for video in row.get('possible_existing', ()))
            proposed = proposal(row)
            decision = proposed.get('video_id') if eligible(proposed) else None
        except ValueError:
            row, decision = None, None
            self.candidates = []
        labels = [f"{i + 1}. {c.get('title', '')} [{('Existing · Review' if c.get('existing') else confidence(c))}] {duration(c.get('seconds'))}" for i, c in enumerate(self.candidates)]
        if row is not None:
            labels.extend((_KEEP_ORIGINAL, _AUTOMATIC))
        self.candidate_box.configure(values=labels)
        selected = next((i for i, candidate in enumerate(self.candidates) if candidate["video_id"] == decision),
                        len(self.candidates))
        self.choice.set(labels[selected] if labels else "No candidate")
        self.update_details()

    def update_details(self, event=None):
        details = []
        selected = {}
        source_failure = source_state = None
        for candidate in (False, True):
            try:
                item = self.selected_candidate() if candidate else self.selected_row()
                if candidate:
                    selected = item
                else:
                    source_failure = item.get('metadata_failure')
                    source_state = item.get('state')
                details.append(('Proposed: ' if candidate else 'Original: ') + describe_credits(item))
            except ValueError:
                continue

        self.credit_details.set("  ·  ".join(details))
        message = selected.get('reason', '')
        failure = selected.get('metadata_failure') or source_failure
        if failure in ('authentication', 'unavailable'):
            message = ('This video requires authentication. Choose a public upload.' if failure == 'authentication'
                       else 'YouTube reports this video is unavailable. Choose another upload.')
        elif failure == 'spotify_unmatched':
            message = 'No matching original or extended upload was found on YouTube.'
        elif failure == 'spotify_unsupported':
            message = 'Spotify did not provide the title, artist, and duration for a music track.'
        elif not message and source_state in ('NO_MATCH', 'MATCHES') and not any(map(eligible, self.candidates)):
            message = 'No suitable YouTube audio version was found.'
        self.confidence_status.configure(text=message)

    def configure_confidence_colors(self, event=None):
        background = self.style.lookup('Treeview', 'fieldbackground') or self.style.lookup('Treeview', 'background')
        dark = False
        if isinstance(background, str) and background:
            red, green, blue = self.top.winfo_rgb(background)
            dark = 0.2126 * red + 0.7152 * green + 0.0722 * blue < 32768
        for rating, colors in _CONFIDENCE_COLORS.items():
            self.table.tag_configure(rating, foreground=colors[dark])

    def selected_candidate(self):
        index = self.candidate_box.current()
        if not 0 <= index < len(self.candidates):
            raise ValueError("Select a candidate first.")
        return self.candidates[index]

    def approve(self):
        if self.busy:
            return
        row = self.selected_row()
        index = self.candidate_box.current()
        if self.plan.get('source', {}).get('provider') == 'soundcloud':
            if index == len(self.candidates):
                self.keep()
                return
            if index == len(self.candidates) + 1:
                soundcloud_matches.set_decision(self.plan, row['index'], automatic=True)
            else:
                soundcloud_matches.set_decision(self.plan, row['index'], self.selected_candidate())
            self.render()
            self._log('Match preference saved for local sync.')
            return
        if index == len(self.candidates):
            self.keep()
            return
        if index == len(self.candidates) + 1:
            self.workflow.set_decision(self.plan, row["index"], automatic=True)
            self.render()
            self._log("Automatic recommendation restored.")
            return
        candidate = self.selected_candidate()
        if not eligible(candidate) or not replacement_is_longer(row, candidate):
            raise ValueError("Only eligible Strong or Review candidates longer than the original can be approved.")
        self.workflow.set_decision(self.plan, row["index"], candidate["video_id"])
        self.render()
        self._log("Manual approval saved locally. No online writes.")

    def keep(self):
        if self.busy:
            return
        if self.plan.get('source', {}).get('provider') == 'soundcloud':
            soundcloud_matches.set_decision(self.plan, self.selected_row()['index'])
        else:
            self.workflow.set_decision(self.plan, self.selected_row()["index"], None)
        self.render()
        self._log("Keep original saved locally. No online writes.")

    def open_video(self, candidate):
        item = self.selected_candidate() if candidate else self.selected_row()
        url = soundcloud_matches.candidate_url(item) if candidate and item.get('platform') else (
            video_url(item['video_id']) if candidate else original_url(item))
        webbrowser.open(url)

    def cancel(self):
        self.runner.cancel.set()
        if self.active:
            if self.scanning:
                self.scan_status.set("Pausing scan…")
            self._log("Cancellation requested. Saving partial scan results; please wait.")

    def close(self):
        if not self.active:
            return
        self.closing = True
        if self.busy:
            self.cancel()
            self._enabled(False)
        else:
            self.top.grab_release()
            self.top.destroy()
            self.active = False

    def _destroyed(self, event):
        if event.widget is self.top:
            self.active = False
            self.runner.cancel.set()

    def shutdown(self, timeout=25):
        """Signal-path cleanup, without Tk calls; normal close uses responsive polling."""
        self.runner.cancel.set()
        thread = self.runner.thread
        if thread is not None:
            thread.join(timeout)
        return thread is None or not thread.is_alive()

    def poll(self):
        if not self.active:
            return
        events = self.runner.drain()
        for kind, payload in events:
            if kind == "progress":
                # Only display bounded structural metadata, never arbitrary API messages.
                if isinstance(payload, dict):
                    index = payload.get("index")
                    detail = f" · Track {index + 1}: {payload.get('status', '')}" if isinstance(index, int) else ""
                    self.status.set("Working: " + str(payload.get("phase", "request"))[:60] + detail)
                    if payload.get('destination_unavailable'):
                        self.sync_summary.set('Existing entries could not be checked. Searching the source tracks.')
                    if self.scanning and not self.runner.cancel.is_set():
                        index = payload.get("current", index)
                        total = payload.get("total")
                        if isinstance(index, int) and isinstance(total, int) and 0 <= index < total:
                            self.scan_status.set(f"Scanning {index + 1} of {total} tracks")
                        elif payload.get("phase") in {"snapshot", "metadata", "search"}:
                            self.scan_status.set("Searching for matches…" if payload["phase"] == "search"
                                                 else "Reading playlist metadata…")
                    if payload.get("path"):
                        self.pending_path = payload["path"]
                        self.path_text.set("Plan: " + str(payload["path"]))
            elif kind == "error":
                name, error = payload
                self._log(error_text(error, name))
                path = getattr(self, 'pending_path', None)
                recovered_phase = None
                if name in {"Scan", "Copy", "Edit"} and path:
                    try:
                        recovered = self.workflow.load_plan(path)
                        self._set_plan(recovered)
                        recovered_phase = recovered.get("phase")
                    except Exception:
                        pass
                if name in {"Copy", "Edit"}:
                    from youtube_extended import RecoveryRequired
                    self.retry_insert = isinstance(error, RecoveryRequired) and error.retry_insert
                if name == "Scan":
                    self._finish_scan(recovered_phase if recovered_phase in {"quota", "budget", "paused", "cancelled"}
                                      else None)
            else:
                name, result = payload
                if name == "Connect":
                    self._log("Google connected. You can update your YouTube playlists.")
                elif name == "Copy":
                    plan, outcome = result
                    self._set_plan(plan)
                    self._log("Private playlist copy created. Select Open Copy to view it."
                              if outcome['state'] == 'complete' else "Copy paused. Select Resume Copy to continue.")
                elif name == "Edit":
                    plan, outcome = result
                    self._set_plan(plan)
                    if outcome['state'] == 'complete':
                        verb = "Replaced" if plan['journal']['mode'] == 'replace' else "Added"
                        self._log(f"{verb} {outcome['count']} track(s). Select Open Playlist to view it.")
                    else:
                        self._log("Playlist edit paused. Use the resume button to continue.")
                elif name in {"Scan", "Load"}:
                    self._set_plan(result)
                    if name == "Scan":
                        self._finish_scan(result.get("phase"))
                    from youtube_extended import FinderRequestError
                    message = FinderRequestError.messages.get(result.get('failure'))
                    if result.get('messages'):
                        message = ' '.join(result['messages'])
                    if not message and result.get('notice') == 'optional_extractor':
                        message = ('yt-dlp could not extract some optional artist or version details. '
                                   'Review the available candidates or check yt-dlp before a new scan.')
                    self._log(message or ("Scan state: " + str(result.get("phase", "unknown"))
                                          + ". Saved locally for review or resume."))
        if not self.busy:
            if self.closing:
                self.close()
                return
            self._enabled(True)
            if getattr(self, 'review_refresh_pending', False):
                self.review_refresh_pending = False
                self.select_row()
        self.top.after(100, self.poll)


def open_window(parent, tk, ttk, dialogs, engine, runtime, initial_playlist=None):
    return Window(parent, tk, ttk, dialogs, engine, runtime, initial_playlist)
