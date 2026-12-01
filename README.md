# Soulseek DJ Sync - Desktop And CLI

A Python/Tkinter desktop interface and CLI for macOS, Windows, and Linux, supporting YouTube and SoundCloud tracks/playlists. The interface wraps the existing selection, quality, retry, and backup rules. Soulseek is preferred; YouTube uses an Opus fallback, while SoundCloud uses its **best available source audio**. Requires Python 3.9+, Tkinter for the window, a Soulseek account, [Sockseek](https://github.com/fiso64/sockseek) 3.x, FFmpeg/FFprobe, and yt-dlp. There is no browser server, Electron app, or additional Python framework.

## Quick start

1. Download and extract the release source, or clone this repository.
2. Install Python with Tkinter, FFmpeg and FFprobe, yt-dlp, and Sockseek. See [prerequisites](#prerequisites-and-updating) for platform details and Sockseek setup.
3. Open the launcher for your platform. Choose a destination folder and use **Single Song** or **Playlist URL** for a first run. **Manage** adds a playlist for repeat use.

The desktop app also includes an audio quality scanner, duplicate and artwork review, filename previews with undo, and overnight quality upgrades with staging and rollback. Use recordings you are authorized to obtain.

The default output folder is `~/Music/Updated Mixxx` and can be changed in the app. [Per-user data locations](#cross-platform-data-locations) lists where settings and scan history live. Existing saved playlists remain in place when upgrading.

## Desktop Interface

Launch the window using the file for your platform:

| Platform | Launch |
| --- | --- |
| macOS | Double-click `run_dj_sync.command` |
| Windows | Double-click `run_dj_sync.bat` |
| Linux | Run `./run_dj_sync.sh` from the program folder |
| Any desktop | Run `python3 soulseek_dj_gui.py` (`python` or `py -3` on Windows) |

Choose **Saved Playlist**, **Single Song**, or **Playlist URL**, set the destination, then click **Start**. **Manage** accepts YouTube playlist URLs, SoundCloud `/user/sets/name` URLs, and SoundCloud short links (their resolved type is checked before downloading). **Tool Paths** locates executables without changing credentials.

**YouTube Replacement Finder** reviews YouTube, Spotify, and public SoundCloud playlists. Enter the playlist URL, optionally choose **First N** or **Last N** and enter a count from 1 to 5000, then select **Scan**. Last N keeps the tracks in playlist order. While the scan runs, the Scan button is disabled and a moving bar shows the current stage and track position as soon as the total is known. **Cancel** pauses the scan and keeps completed results. **Resume Scan** continues from the saved plan. YouTube discovery uses yt-dlp from Tool Paths. Originals and suggestions appear with artist credits, durations, and confidence. Use **Open Original** or **Open Candidate** to open a track. Tk 9 colors the text in the Confidence column. Already extended tracks are carried over when a matching YouTube upload is available.

For Spotify, create a [Spotify developer app](https://developer.spotify.com/dashboard) with Web API access and register `http://127.0.0.1:8765/callback` as its redirect URI. Paste a Spotify playlist link into the Finder, enter the app's **Client ID** when prompted, and sign in as the playlist owner or a collaborator. Spotify's Development Mode requires the app owner to have Premium. The Finder reads playlist metadata and searches YouTube for the extended version and a duration-matched original. When neither version can be matched, the track is listed as unavailable. After the scan, use **Create Private Copy** to create the playlist on YouTube.

The Finder remembers your Spotify Client ID in app settings. Open **Spotify Client ID…** to change it or leave the field blank and select **OK** to clear it.

Set **Minimum duration increase (seconds)** before scanning. The default is 10 seconds. Every replacement must be longer than the original. Original Mix, Full Length, and unlabeled uploads must meet the configured minimum. Uploads labeled Extended Mix, Extended Edit, or Club Mix can qualify with a smaller positive increase when their identity is confirmed. The setting is saved with the scan.

Discovery checks extended/12-inch/full-length, original-mix, and club-mix queries, up to three queries and ten results per query, stopping early for a strong match. Searches and candidate metadata are cached for 14 days, including empty results. Requests are paced, retries and timeouts are bounded, and each scan session allows at most 180 yt-dlp invocations. Use **Resume Scan** to continue saved work or **Load Scan** to open an existing scan JSON.

After scanning, choose a candidate or **None (keep original)** and click **Save Replacement Choice**. Choose **Automatic recommendation** to clear a manual override. The launcher installs the optional OAuth package into the project's `.venv` automatically, so you do not need a system-wide pip install. To create a playlist, choose **Connect Google** and select a Desktop OAuth client JSON from a Google Cloud project with YouTube Data API v3 enabled. Enter a title and click **Create Private Copy**. The copy uses the recommended Strong or Review replacement for each track, honors saved choices, and retains originals for rejections. If an original is unavailable, you can choose **Skip unavailable originals** explicitly. Use **Resume Copy** after an interruption and **Open Copy** to view the destination. When starting the app directly with `python3 soulseek_dj_gui.py`, install OAuth into that same interpreter's environment, or create and use the project virtual environment as the launcher does.

With Google connected, **Replace Matches in Source** applies Strong or Review matches to the scanned YouTube playlist and honors saved choices. The connected channel must own the playlist, and its YouTube ordering must be set to **Manual**. The Finder inserts each replacement at the same position before removing the original playlist entry. **Add to YouTube Playlist** sends the scanned track list to another owned YouTube playlist from the saved download playlists. It uses replacements where selected and originals for the other tracks. Use the resume button if either edit is interrupted.


In Saved Playlist mode, **Source Playlist** selects what to import. **Save to Playlist** independently selects **Own playlist folder**, **Custom folder**, or an existing playlist folder. Choose source A and destination B to append A's tracks into B locally. The target's online source URL is not replaced, no online playlists are edited, and source files are not moved or deleted. Existing target tracks with the same provider/media identity are reused. Repeating an import into B does not redownload those tracked files, while imports into C remain independently tracked. Different versions/provider IDs are not deduplicated by fuzzy title alone.

For **Own playlist folder**, the path field is the library root; the source playlist subfolder is created beneath it. Named/custom targets use the exact destination shown. In Single Song mode, **Save to Playlist** similarly picks a local folder without syncing its source URL. Browse or edit a non-own destination to use **Custom folder**. Each mode remembers its own folder. Appending or downloading a single song does not change the global library root.

To download a playlist directly, select **Playlist URL** and paste a YouTube, SoundCloud, or Spotify playlist link. **Default music library** uses the configured library destination. Select **Custom folder** and use **Browse** to select or create a writable folder, or type an existing path. Click **Start** to download into that exact folder. The app remembers the last custom playlist folder in settings and opens the mode with **Default music library** selected. A URL import runs independently of the saved playlist collection and the Finder scan.

Spotify downloads use the same Client ID and browser sign-in as the Finder. The Spotify importer supplies track metadata for Soulseek searches and verified YouTube fallback. SoundCloud and YouTube retain their existing source fallback and audio checks. Reports include the source playlist URL, track identity, and local path. Custom destinations remain excluded from legacy YouTube fallback upgrades. A last-resort Soulseek download can qualify for an upgrade at its existing path.

The track table shows waiting/searching/downloading/validation/completed/review/failure states and the current source. **Details** exposes a bounded troubleshooting log; **Open Folder** opens the selected destination. Review is a retained file, not a failed download. The GUI shows structured track-stage progress; native Sockseek transfer bars remain available in the CLI.

## Library Cleanup & Artwork

Open **Library Cleanup & Artwork** from the desktop library controls and choose **Artwork Review** or **Standardize Filenames**.

### Artwork Review

The track browser shows the embedded cover on the left of each row and the proposed replacement beside it. The right panel shows several YouTube results for the selected track. You can adjust the search terms, open a result in the browser, or paste a video URL. **Settings** contains automatic search, YouTube preview consent, and the optional YouTube Data API key. Browser search and pasted public video previews are available without a key. API results are cached for up to seven days.

Select a video to look up the release using its available album, label, and identifiers. Artwork Review checks Cover Art Archive, other tracks and associated FLAC sources in your library, and official release sites when they explicitly license the matching image under CC0. **Try Another Candidate** advances to the next video. The YouTube gallery previews the video. The proposed cover box and the song list show the image selected for embedding and its source.

On macOS, choose **Paste Image** or press **Cmd+V** outside a text field to paste image data. Drop a JPEG or PNG file onto the cover panel, choose a local file, or supply a direct HTTPS image URL you have permission to use. Use **Copy Image** for the proposed cover or right-click a track to copy its current or proposed cover. Image clipboard actions use native PNG and TIFF data. Use artwork you have permission to embed.

**Use Selected Cover** applies the selected track's proposal. For a batch, review **Selected for update** and click **Update Selected Covers**. DJ Sync uses Mutagen to encode the front-cover frame, verifies the image before replacing the file, and backs up the original leading ID3 tag under **Artwork Review/Backups** in its app data. It preserves encoded audio, unrelated ID3 frames, trailing tags, and filenames. The shell launchers install Mutagen and TkDnD into the project environment. When launching Python directly, install **requirements-artwork.txt** into that interpreter's environment. [MusicBrainz rate limiting](https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting) · [Cover Art Archive API](https://musicbrainz.org/doc/Cover_Art_Archive/API) · [YouTube API authentication](https://developers.google.com/youtube/data/guides/authentication)

### Standardize Filenames

Choose the default library, another folder, or an individual file. The preview uses audio tags, download history, and filename or directory evidence to suggest **Artist - Title (Version)**. File extensions stay as they were. Check uncertain names, review optional YouTube credit evidence, and edit proposals before applying. Only included rows are renamed.

The preview checks available Mixxx databases read-only. **Locate Mixxx Database** lets you add a database outside the usual locations. Known Mixxx references start unchecked. Applying or undoing a rename asks you to review potential Mixxx and Rekordbox relinking. DJ software databases are left untouched.

Each batch checks for collisions before moving files and records a rollback manifest in **Filename Renames** in the app data directory. **Undo From Manifest** verifies that files still match the recorded state and restores the original paths without overwriting newer files.

## Audio Quality

Click **Audio Quality** and choose a downloaded playlist, **Custom folder**, or **Earlier staged downloads**. Click **Open**. Saved playlists use their recorded local members, with the configured playlist folder as a fallback for older downloads. Custom folder scans recurse through supported audio files. Select a row to see its evidence and use **Open spectrogram** for a visual check or **Open audio** to listen. **Stop** cancels the active scan. Start the same scan again to reuse completed measurements. Scans read audio and write only app data, reports, or spectrograms you request.

- **Pass** means the track passed the selected quality checks. Encoding history remains unverified.
- **Review** publishes the playable track and preserves its warning. **Last resort** marks substantial defects or native lower-bitrate MP3s and prioritizes matching Soulseek downloads for Overnight Quality Upgrade.
- **Fail** covers strict decoding errors, confirmed incompleteness, and unsupported formats. A corroborated fake-quality transcode has its own skipped outcome. Other spectral suspicions remain eligible.
- A matching earlier staged download is revalidated when the song is synced again. You can still inspect the earlier queue under **Earlier staged downloads**.

Select **Quality preset** in the Audio Quality window. It is saved for future downloads and scans. Integrity checks are the same for all three presets. Cached raw measurements are reused as you change sensitivity.

| Preset | Clipping pattern on any channel | Spectral warning |
| --- | --- | --- |
| Lenient (default) | At least 1% near full scale, 0.25% in qualifying plateaus, 12 events and 3 one-second sections | Cutoff below 12.5 kHz with high-band energy at or below −45 dB |
| Balanced | At least 0.4% near full scale, 0.10% in plateaus, 8 events and 2 sections | Cutoff below 16.5 kHz with high-band energy at or below −30 dB |
| Strict | At least 0.15% near full scale, 0.025% in plateaus, 4 events and 2 sections | Cutoff below 18 kHz, high-band energy at or below −28 dB, or inconclusive extent |

Samples qualify as near full scale at an absolute amplitude of 0.999 or higher. A plateau stays within 0.0003 of its starting sample for at least eight samples or 0.15 ms, whichever is longer. The event count and occupied seconds help distinguish recurring flat tops from isolated overshoots. These measurements do not establish audible clipping or the cause of a flat top. High-band energy is relative to the 11–15.5 kHz band.

The analyzer checks transfer bytes where available and counts per-channel PCM samples during full FFmpeg decoding. Native FLAC, MP3 Xing/Info, and standard WAV/AIFF declarations provide independent length references. Format-specific tolerances account for frames and encoder padding. Independent evidence can corroborate a lossy source when complete decoded PCM matches a previously scanned MP3 of 160 kbps or less. For a 320 kbps MP3, DJ Sync tests for an exact match to a reproducible 320 kbps encode of that reference. Changed audio, encoder settings, or encoder versions can prevent a match. Only corroborated matches are excluded from automatic selection.

Recoverable MP3 packet errors can qualify for Review and last-resort publication. After a strict error, FFmpeg decodes the full MP3 again with normal tolerance. Recovery requires a completed decode, no unrelated decoder errors, and at most two recognizable packet errors. The decoded sample count must agree with the Xing/Info frame count within 0.15 seconds. Where that header is absent, a separately expected track length can corroborate the result, with up to 0.65 seconds allowed for whole-second rounding. More extensive or unconfirmed damage stays out of the library. A recoverable packet error can still cause a local audible glitch. The integrity policy is the same for every preset.

High-bitrate MP3 scans also look for a sustained spectral ceiling in both channels across up to seven excerpts. A repeated strong drop is a Review warning even in Lenient, because filtering and a lossy source can produce similar evidence. Existing downloaded tracks with this evidence gain Overnight Upgrade priority after a scan. These tracks remain playable and eligible for selection.

**Mixxx → Rekordbox reporting.** Choose **Export CSV** after a scan, or run:

```sh
python3 soulseek_dj_sync.py scan "/path/to/playlist" --csv "/path/to/new-audio-quality.csv"
```

The UTF-8 CSV has one row per resolved audio path. Exporters can join Mixxx locations to `path` and check `file_identity` against the current device, inode, size, nanosecond mtime, and nanosecond ctime joined with colons. `analyzer_version`, `status`, `reason`, duration and spectral columns, and the JSON-valued `channel_peaks` field carry the evidence. Treat unmatched or stale entries as unverified. Keep the CSV beside the Rekordbox export and leave cue, grid, and track XML fields in their existing format.

Use **Check Library Duplicates** and select your library root to scan its subfolders. The scan compares titles from filenames and tags, including close spellings across formats and recognized mixes, edits, and remasters. It can match `08 - MOLLY TALK.flac` with `ISOxo - MOLLY TALK.mp3` even when the FLAC has no artist tag. The results show full paths, formats, bitrates, durations, sizes and recorded quality status. Match evidence distinguishes identical contents, probable duplicate recordings and possible alternate versions. Select one file and click **Open Selected Folder** to inspect it in your file manager.

On macOS, select the individual files you want to remove and click **Move Selected to Trash**. Review the exact paths before confirming. Mixxx or Rekordbox may reference those paths. Removing every file in a group requires an explicit override. The app refreshes the list and reports files that it could not move.

Use **Convert All FLAC to MP3** and select a folder to convert its FLACs and those in its subfolders. The app saves a 320 kbps MP3 beside each FLAC and copies text metadata. To remove originals, select **Permanently delete each FLAC after successful conversion** before clicking **Convert**. The app deletes a FLAC only after it verifies and saves the new MP3. It keeps FLACs whose conversion fails or whose MP3 already exists. The results window shows each outcome, and **Stop** preserves completed MP3s.

One worker job runs at a time, outside the UI thread. **Cancel** requests shutdown, terminates active tool children, and preserves completed tracks. Closing during a job asks to cancel and wait; force-stop is a last resort that can leave partial temporary files. Session peer exclusions carry between GUI jobs and reset when the app restarts. Human logs are separate from the trusted JSONL progress channel, and temporary worker-control files are removed when the job ends.

The download table and CSV reports include local start and completion times, elapsed time, provider, final output path and quality status for newly recorded downloads. Soulseek reports queue wait, observed transfer time and average speed when progress events establish them. YouTube and SoundCloud command duration includes yt-dlp extraction. Track processing and playlist elapsed time include search and verification where applicable. Historical timing fields remain blank when they were never recorded.

The original terminal menu and commands remain available:

Alternatively:

```bash
python3 "$HOME/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py" smart
```

YouTube playlists use an **extended-first decision for every entry**:

1. **Read metadata, not audio**, from the YouTube playlist and its videos. Normal Spotify/YouTube versions supply artist, title, named remix identity, and original duration. They do not need to be extended versions. Unknown artist/duration prevents automatic extended substitution rather than guessing from a generic channel name.
2. **Search before downloading.** Search Soulseek for extended versions and assess artist, title, remix identity and the longer duration. Compare credible lossless and native MP3 shares, then download the exact assessed user/share. A strong verified extended match can be downloaded first. Up to three assessed shares may be attempted if a peer fails or its actual audio does not validate.
3. **Search within the existing limits.** For each matching Soulseek search, try up to three shares using the configured start and inactivity timeouts. Publish the first passing file. Keep the best playable warning candidate while checking the remaining shares, and publish it if nothing better is found. Damaged and corroborated fake-quality shares with known sizes are skipped for 24 hours. If no playable share is selected, the existing YouTube or SoundCloud source fallback can run.
4. **Validate and remember the selected file.** Verified passing tracks rank first, followed by moderate warnings, substantial warnings, and confirmed lower native MP3 bitrates. Native MP3 stays in its original encoding. FLAC and PCM WAV/AIFF become 320 kbps MP3. A new warning candidate uses a different filename if a library track occupies the destination.

### Overnight Quality Upgrade

This mode revisits existing YouTube fallback tracks and gives substantial or last-resort Soulseek downloads priority. The quality audit and selections supply track identity and playlist membership. Use Soulseek shares you are authorized to download.

#### Start a session

1. Launch DJ Sync with `run_dj_sync.command` on macOS or `run_dj_sync.bat` on Windows. Open **Overnight Quality Upgrade** beside the download modes. Install Sockseek 3.0.6, FFmpeg and FFprobe or select their executables in **Tool Paths**. Configure your account in Sockseek as you would for regular downloads.
2. Select **All eligible tracks** or choose playlists. Double-click a track or press Space to include or exclude it.
3. Confirm the session settings. Leave **Review before replacing** selected to approve upgrades yourself. Click **Start** and keep the machine awake. DJ Sync starts Sockseek automatically or reuses a compatible daemon on `127.0.0.1:5030`. Closing the dashboard hides it while the session continues.

In **Manually Add Songs**, search by artist or song title, use **Browse Files** to pick one or more audio files, or use **Add Folder** to select a folder and its subfolders. You can also choose a saved playlist folder. The file picker starts in `~/Music/Updated Mixxx/` and can browse other locations such as Downloads.

Use **Add Selected to Queue** to request an upgrade at any quality status. A file already in the automatic queue shares a single row with its **Manual Upgrade Request**. **Remove Selected from Queue** removes the manual request and keeps the file. Automatic eligibility still applies. Choose **Automatic priority order**, **Manual requests first**, or **Manual requests only** before starting. Starting moves the selected requests from the draft queue into the saved session.

| Session setting | Default | Effect of a live edit |
| --- | --- | --- |
| Maximum candidate wait | 30 minutes | Recalculates the deadline from each attempt's request time. |
| Concurrent songs | 20 | Admits more or fewer songs as slots become available. Existing jobs keep running when the limit falls. |
| Session duration | 8 hours | Recalculates the deadline from the current session window's original start and updates the countdown. |
| Transfer inactivity timeout | 5 minutes | Recalculates the stall deadline from the most recent byte progress. |

Use **Apply Settings** to save the four settings and update a running or paused session. The next new session uses the saved values. The library safety choice is made at launch and defaults to review.

#### Follow progress and review upgrades

- DJ Sync uses the shared bounded lossless search and checks artist, title, version and duration. The default shorter-duration tolerance is three seconds. It ranks matches using source format, availability and speed. Each song has one candidate outstanding, with up to two requests per peer. A request keeps waiting until the first bytes arrive, it fails, or its waiting time expires. A progressing download can finish after the session deadline. DJ Sync confirms cancellation before moving to another share and defers a song when it runs out of untried candidates.
- **Pause** stops new searches and requests while existing jobs are monitored against their deadlines. **Resume** continues admission. **Cancel Track** stops the selected track. **Stop** ends the session and checkpoints unfinished songs after canceling outstanding jobs. At the deadline DJ Sync releases transfers still waiting for bytes and displays **Finishing active downloads** while progressing transfers finish.
- Use **Load Session** and **Resume** to reconnect to saved jobs. Resuming a stopped or expired session starts a new time window for unfinished tracks. A daemon restart can require a new search. An intact completed file in private staging can be recovered and verified. The backend can lose its remote queues and partial transfers when it restarts.
- Use **Review Upgrades** to inspect quality and alignment, then **Open Staging Folder** to audition the MP3. **Apply Upgrade** replaces the file at its existing path. **Rollback** restores the original from its byte-for-byte backup. The comparison must establish improvement and compatible audio alignment before a same-path upgrade can be applied.
- A replacement needs measurable bandwidth improvement or the removal of repeated severe flat-topping with comparable bandwidth. The existing length, sample rate, channel, and waveform-alignment checks still apply. If evidence is uncertain, Overnight tries other matches within its existing limits and leaves the library copy intact. Safe upgrades preserve the path, tags and artwork, with a backup and rollback.
- For manual requests, **Review Upgrades** also shows staged candidates when a compatible improvement could not be established. FLAC, WAV, and AIFF originals keep their format and path. You can audition their staged 320 kbps MP3 candidate in the review window.
- DJ Sync shuts down the daemon it launched when the session ends or the app closes. An externally managed daemon stays running. If it uses the same Soulseek account as regular DJ Sync downloads, stop it through its own controls before starting those downloads. External job capacity and peer or server failures can affect transfers independently of the app's timers.
- Session checkpoints, staging and backups live in `Overnight Quality Upgrade/` under the per-user data directory. **Reports Folder** opens the directory containing the session's CSV and JSON reports. Sockseek 3.0.6 reports a free-slot flag, advertised speed and actual transfer bytes. Queue lengths, queue positions and completion estimates are unavailable through its daemon API. [Sockseek daemon API schema](https://raw.githubusercontent.com/fiso64/sockseek/v3.0.6/docs/openapi.json)

### Mixxx → Rekordbox Sync (preview)

Open **Mixxx → Rekordbox Sync** from the main window. The exporter finds the Mixxx 2.5 library on macOS and reads a SQLite backup of schema 39. **Choose…** also accepts a disposable Mixxx database. The app writes its own export history and XML. Mixxx and Rekordbox continue to manage their databases.

1. Choose one or more playlists or crates and an **XML output folder**. Select **Initial Export → Preview** and review the tracks, playlist order and warnings. The preview offers **Complete Mixxx library** after a five-track initial import and a cue-only follow-up have been confirmed.
2. Use the **Export** column to choose which changes to include. A playlist needs every new track it references and stays out of the XML if any member is missing or requires audio reconciliation. Repeated playlist entries retain their positions in the XML. Crates appear under **Mixxx Crates**, in track ID order.
3. Click **Generate XML**. The new folder contains `rekordbox.xml` and `import-notes.txt`. **Open XML Folder** opens that location. The default keeps paths to your original files. **Copy audio to export folder** puts new tracks under `Audio/<track ID>/`, preserving names, file bytes and metadata. The exporter verifies the copy before publication. Keep these folders in place if Rekordbox refers to their audio. Subsequent updates point to the exact path in the confirmed export. Use Rekordbox to prepare DJ devices. Audio transcoding is a possible future addition.
4. In Rekordbox 7, enable **rekordbox xml** under **Preferences → View → Layout → Media Browser**. Set **Preferences → Advanced → Database → rekordbox xml → Imported Library** to the generated XML and refresh the XML browser. Under **All Tracks**, select the tracks listed for Collection import in `import-notes.txt` and choose **Import To Collection**. For existing tracks, accept the metadata update prompt if shown. Import playlists separately and check their order and membership. If a revised playlist does not replace the existing one as intended, update the local playlist manually. [Rekordbox 7 manual](https://cdn.rekordbox.com/files/20260409151936/rekordbox7.214_manual_EN.pdf)
5. Keep **BPM/Grid** analysis deselected to preserve imported and corrected grids. If waveforms are missing, run waveform analysis with other options and keep **KEY** deselected when preserving the key. Check the actual Collection entries and choose **Mark Import Completed** only after all selected changes are verified. A canceled or partial import stays pending. Use **Recover Export** after an interrupted publication. **Discard Pending** is for XML you have never imported.

**Sync Changes** compares the current Mixxx selection to the last confirmed import. New tracks get the initial export fields. Existing-track XML carries the same location and ID, with hot cue additions and moves and the last confirmed values of other numbered slots. These updates omit `TEMPO` and unverified track tag changes. The earlier XML pilot confirmed cue additions and moves while preserving a manually adjusted grid. The app generates a smaller XML payload. Verify its import behavior, including any cues created only in Rekordbox, before enabling complete-library export.

| Operation | Export behavior |
| --- | --- |
| Initial import | Title, artist, album, genre, BPM, key, fixed grid and hot cues are written. Initial BPM, key, hot cues and grid worked in the pilot. Ratings, colors, labels, main cue as a memory cue and saved loops use XML mappings that merit a Collection check. |
| Existing hot cue addition or move | The position and slot are included. Label and color changes are flagged for manual verification. |
| Cue deletion, changed memory cue or loop, renamed track, BPM, key and other track tag changes | Shown for review. Apply or verify these separately in Rekordbox. If a cue is deleted in Mixxx, check or remove it in Rekordbox after completing any cue update for the same track. |
| Changed grid | **Beatgrid Changed — Review Required**. Compare anchors and BPM in **Beatgrid Review**. **Approve Grid…** includes a fixed replacement only for the current export. Rekordbox may overwrite a correction, and replacement behavior still needs validation. |
| Moved, missing or replaced audio | Reconnect missing audio first. For a changed or moved path, use Rekordbox **Relocate** if needed and verify the single Collection entry, waveform, cues and grid. Then use **Reconcile Audio…** to record the path for future syncs. |
| Variable grid or unsupported markers | Review the warning. Variable-tempo grids are omitted because the pilot did not establish a faithful Rekordbox import. Mixxx intro, outro and jump markers are reported separately. |

**Beatgrid Review** also reports missing grids, atypical or inconsistent BPM, invalid timing and MP3 alignment uncertainty. Select a track to see its grid details, open its audio folder, or set **Unchecked**, **Needs Review** or **Manually Verified**. A subsequent grid, BPM or file change reopens review.

#### Verify with five test tracks

1. Create a five-track playlist in a test Mixxx library with audio you can copy. Use a backed-up Rekordbox test collection. In DJ Sync, choose that Mixxx database, select the playlist, and enable **Copy audio to export folder**.
2. Export and import the playlist and tracks using the steps above. In Rekordbox **Collection**, check that the copied files load and that order, BPM, key, hot cues, and fixed grids match the source. Mark the initial import complete after checking.
3. In Rekordbox, manually adjust the grid on one test track and record its anchor and BPM. In Mixxx, move a hot cue or add one to that track and leave a second cue unchanged.
4. Generate XML with **Sync Changes** and leave grid replacement unapproved. The updated track should use the same copied audio URI, include the expected numbered cues, and omit `TEMPO`.
5. Reimport the track from **All Tracks**. Check that **Collection** still has one row for that path, the cue has changed, and the control cue, BPM, and adjusted grid are intact. Mark the import complete when those checks pass.

### SoundCloud Workflow

Paste a public SoundCloud set URL into **YouTube Replacement Finder** and click **Scan**. Leave the track count blank to scan the entire set. The scan preserves playlist order, repeated occurrences, and unavailable entries. Public SoundCloud and YouTube discovery use yt-dlp. To include Spotify, enter your existing **Spotify Client ID** and sign in when prompted. A scan can run before Spotify is configured. Add the ID and choose **Resume Scan** to fill in Spotify results later.

The Finder shows the best confirmed equivalent on each platform, with its duration and confidence. Select an alternative in the list to see its duration and version, then use **Open Candidate** to inspect the platform link. A close duration is supporting evidence alongside artist, title, and version checks. Longer and shorter releases can appear as alternatives while the equivalent column shows **No Match**. **Search Paused** means that a provider request needs to be retried. **Resume Scan** keeps the existing results and uses the Finder’s cache and request limits. Spotify search availability depends on your app and account. [Spotify Web API migration guide](https://developer.spotify.com/documentation/web-api/tutorials/february-2026-migration-guide)

Use **Save Replacement Choice** to approve a match for local sync or **Keep Original** to retain the SoundCloud source. During an authorized download, DJ Sync can use a verified equivalent or explicitly approved longer version as the target of its normal Soulseek search. An approved YouTube upload can also serve as an audio fallback. Spotify supplies track metadata and catalog links. A short edit remains available for manual review and opening. DJ Sync preserves the SoundCloud track ID and URL, the platform match used, and the provider of the downloaded audio. A verified YouTube fallback with SoundCloud provenance can qualify for Overnight Quality Upgrade. Existing accepted files remain subject to the normal reuse and replacement rules. SoundCloud scans and choices are local operations.

The requested SoundCloud version remains the default target, even when appended into a YouTube-named folder. When no approved match supplies audio, DJ Sync searches Soulseek for the original version before falling back to the original SoundCloud URL with `-f "bestaudio/best" -x --audio-format mp3 --audio-quality 0 --keep-video`.

Original AAC, Opus, FLAC, WAV and other supported sources go through the shared analyzer, followed by the prepared MP3. Native MP3 is checked once. SoundCloud fallback provenance (`soundcloud_best_q0`) permits its actual bitrate. Spectral warnings stay visible in the audit. Source audio is limited to supported mono/stereo formats, at most 192 kHz and two hours.

Public/private share URLs are retained for fetching, while stable `soundcloud:<track ID>` identities and canonical track URIs are used for tracking. SoundCloud IDs cannot collide with 11-character YouTube IDs. The database adds nullable `media_id` audit metadata without discarding old history. Playlist imports with explicit destinations use separate source-plus-folder cache keys, so a prior download into A cannot make an import into B falsely appear complete. Temporary source/MP3 files are removed on rejection or completion. Playlist metadata failures are reported per entry and do not abort later tracks.

**Soulseek matching and transfer settings.** Smart Sync and single-track downloads allow up to 12 seconds per query to collect results before ranking them. Exact normalized title, artist credit and named version evidence are checked together. For requested versions, a difference within three seconds is a strong match. Moderately longer files can qualify, and substantially longer files require additional version evidence. Missing durations are verified from the staged audio. Automatic discovery of a longer extended mix uses its own duration and version rules. Peer ranking uses the advertised free slot, upload speed and queue length when available. Sockseek 3.0.6 search JSON provides the slot and speed. Queue length appears as unknown in reports for that release.

Set these keys in the app's `config.json` to override their defaults. All values are in seconds.

| Key | Default | Meaning |
| --- | ---: | --- |
| `soulseek_shorter_tolerance` | 3 | Maximum time a requested Soulseek version may be shorter than the reference |
| `soulseek_start_timeout` | 45 | Time allowed for the first audio bytes to arrive |
| `soulseek_inactivity_timeout` | 120 | Time allowed between measurable byte increases after transfer begins |

Each attempt owns a local Sockseek process and writes to a private staging folder. Timeouts stop the process before the next share is tried. Active downloads can continue while bytes arrive. Peers with attributed offline or timeout errors are excluded for the rest of the session. Search queries, result counts, matching and quality decisions, and transfer attempts appear in the quality CSV and Smart Sync reports. The standalone extended check includes its search and attempt details in the extended mix CSV.

**Important:** "unconfirmed" means the automated matching could not prove that the YouTube video corresponds to the local file. It does **not** definitively mean the download failed. This is deliberate—incorrect downloads are worse than a manual-review warning.

The terminal tracker shows each song as pending, reading metadata, searching, downloading, validating/analyzing, saving, completed, existing, fallback, review, or failed. Completed/kept, active, pending, failed and stopped counts update as tracks advance. Playlists of up to 25 entries show the full queue; larger playlists show a ten-track window with total counts. Sockseek's live transfer bars are enabled for downloads; structured searches remain quiet. A transfer is not marked complete until audio validation and final saving finish. Extended commands use `--length-tol=-1` as one argument, as required by Sockseek's option parser.

### Options for a smaller first run

```bash
# Select one saved playlist and download its first 3 entries
python3 soulseek_dj_sync.py smart --limit 3

# One named playlist only
python3 soulseek_dj_sync.py smart --playlist "My Playlist"

# Discover extended candidates, but download/keep normal versions instead
python3 soulseek_dj_sync.py smart --no-upgrade

# At most five NEW extended checks in the selected playlist
python3 soulseek_dj_sync.py smart --max-extended 5

# Revisit previously checked versions before the 14-day recheck window
python3 soulseek_dj_sync.py smart --force-extended
```

### Existing menu + manual songs

```bash
# Menu for managing playlists, one-song downloads, scans, and reports
python3 soulseek_dj_sync.py

# One song with Soulseek retries, then screened YouTube Opus fallback
python3 soulseek_dj_sync.py song "Basement Jaxx - Red Alert (Jaxx Radio Mix)"

# Choose the exact single-song destination without an interactive picker
python3 soulseek_dj_sync.py song "Artist - Song" --output-dir "$HOME/Music/Updated Mixxx"

# SoundCloud track: normal Soulseek search, then best SoundCloud fallback
python3 soulseek_dj_sync.py song "https://soundcloud.com/artist/track" -o "$HOME/Music/Updated Mixxx/bassline"

# Append a SoundCloud set into the local folder of a saved destination playlist
python3 soulseek_dj_sync.py playlist "https://soundcloud.com/artist/sets/source-set" --into-playlist "bassline"

# Any supported source playlist can also use an exact destination folder
python3 soulseek_dj_sync.py playlist "YOUTUBE_OR_SOUNDCLOUD_PLAYLIST_URL" --output-dir "$HOME/Music/Updated Mixxx/bassline"

# A manually downloaded file can be spectrogram-checked and converted:
python3 soulseek_dj_sync.py scan "$HOME/Music/Updated Mixxx"
```

Menu option **1** selects and syncs one saved playlist: YouTube is extended-first, SoundCloud is normal requested-version only. There is no sync-all option. Option **6** previews entries without downloads; options **8** and **9** run standalone extended preview/upgrades for non-SoundCloud sources. Single songs preserve their requested version and use alternate-share retries plus the appropriate source fallback. The CLI `playlist URL --preview` remains download-free; `--output-dir` and `--into-playlist` are mutually exclusive destination overrides.

Single-song downloads no longer use a fixed `Single Downloads` subfolder. Choose the macOS folder picker or manual path entry when prompted; `0` cancels before downloads start. Files go directly into the selected folder, even outside the main library. The CLI `song -o FOLDER` / `song --output-dir FOLDER` bypasses the picker and is required for noninteractive use. Repeat-download tracking is scoped separately to each selected folder; choosing one does not change the playlist library setting.

New playlist and single-song MP3s use `Artist - Title.mp3`, without a visible video/tracking ID. Internal IDs remain in SQLite for repeat-sync tracking. A name collision uses a readable suffix such as `(2)` instead of overwriting existing music; missing filenames still tracked to a different song remain reserved. Existing tracked filenames are not automatically renamed, preserving DJ-library paths and cue references.

## Artist credits and matching

- Full source credits remain in the audit history. Structured metadata identifies individual primary artists and featured performers; `feat.`, `ft.`, and `featuring` are treated consistently, including feature credits in titles/video prefixes. Roles are persisted in the new `credits_json` CSV/SQLite field and reused by standalone library searches.
- The search compares an artist/title query, a FLAC-keyword query and a title-only query. The title-only query can find numbered files in artist folders. Alternate credits or version queries can broaden the search when needed, within four normal or six extended queries. The exact-share transfer budget remains three attempts. Text-based YouTube fallback uses at most two artist queries and five unique metadata lookups total.
- A missing collaborator/featured name or reordered known credits is not an automatic rejection. At least one known primary artist must be established by the filename or an exact known artist-folder component. Featured-only identities, usernames, partial-name/tribute-band matches, and title-only matches do not establish a primary artist. Folder-only matches additionally require an exact normalized title and no ambiguous foreign artist prefix.
- Named remixer/version identity stays strict and must appear in the candidate track title, not merely a username or folder. Parenthetical and dash-style remix labels are compared after generic Extended/Radio/Original Mix wording is normalized. Explicit conflicting featured credits are rejected when the source identifies the performer; absent feature metadata is not automatically a conflict.
- Ambiguous unstructured names are not split on commas, ampersands, `and`, or `x`. Bands such as `Earth, Wind & Fire`, `Tyler, The Creator`, and `X & Ivy` stay whole. A metadata-only lookup may recover structured credits; if this optional enrichment fails, the provided full credit is kept rather than the song being skipped. Unicode/diacritic and punctuation normalization improves comparison without changing displayed credits.
- Terminal diagnostics and selection reports show the query that found a candidate and bounded rejection reasons. On the first upgrade from the old schema, unsuccessful-search cooldowns are cleared once so the new strategy can retry immediately. Accepted extended files, source IDs, fingerprints, backup rules, peer exclusions, and the 18 kHz review policy are preserved. No existing audio is renamed or retagged by this change.

## Audio/quality policies and caveats

- **MP3 output** favors a credible, available FLAC for the correct recording and version, then supported PCM lossless audio and native 320 kbps MP3. A ready MP3 can take priority over an unusually slow or heavily queued lossless share. FFmpeg converts verified lossless audio to 320 kbps MP3 and carries forward text tags and supported artwork. YouTube Opus and SoundCloud best-source conversions use yt-dlp's `--audio-quality 0`. Native MP3s retain their encoding. These source exceptions are persisted for repeat syncs.
- **Lossy fallback is explicit:** A playable lower-bitrate native MP3 can be used as a last resort. YouTube/SoundCloud fallback streams may themselves be lossy; converting them to MP3 does not restore original quality. No premium access, login bypass, or guarantee of original-format availability is added.
- **Spectral evidence:** The analyzer samples up to three two-second excerpts and measures stereo channels independently. It records sharp low-pass edges, sustained high-frequency support, and high-band energy relative to the upper midrange. Legitimate filtering can trigger Review, and lossy transcodes that retain high-band energy can pass. The cutoff estimate has approximately 188 Hz bin spacing and window uncertainty.
- **Matching isn't infallible:** YouTube channel names can be mistaken for artists; alternate remixes or edits can share titles. Extended-mix replacements require a strongly matched artist/title/remix identity and an explicitly longer candidate; unmatched versions go on the review list.
- **Mixxx/Serato/Rekordbox cue points and beatgrids:** Reanalyze tracks when they have been automatically replaced by an extended version. The app retains the original MP3 path and backs up its prior contents, but DJ software analysis can be stale.
- **Sync is on demand:** The launcher does not automatically run in the background. Use recordings you are authorized to obtain.

## Prerequisites and updating

Use the Sockseek build for your OS/CPU and configure its own login outside this app. Existing macOS credentials/configuration are unchanged. The window does not collect passwords. Each tool may be on PATH or selected explicitly in **Tool Paths**; FFmpeg and FFprobe are separate executables, commonly in the same downloaded `bin` folder.

Tkinter must match the Python interpreter used to launch the window. Verify it with `python3 -m tkinter` (or `py -3 -m tkinter` on Windows). If unavailable:

- **macOS:** use a Python installer with Tcl/Tk, or install the matching Homebrew package, for example `brew install python-tk@3.15` for Python 3.15.
- **Windows:** use a Python installation with the Tcl/Tk component enabled. No AppleScript, POSIX shell, or Homebrew is required.
- **Linux:** use a graphical desktop and install your distribution's Tk package, for example `sudo apt install python3-tk` on Debian/Ubuntu. The CLI still works without a display or Tk.

On macOS, other dependencies can be installed with:

```bash
brew install ffmpeg yt-dlp
```

Keep all Python modules and the launcher together in the program folder. Do not delete old music or the SQLite database; audit migrations preserve history. On POSIX systems, make the desired launcher executable:

```bash
chmod +x run_dj_sync.command run_dj_sync.sh
```

For a smaller download, set **Track count** and choose **First** or **Last**. Leave the count blank to download the full playlist. On the command line, `smart --limit 3` takes the first three tracks and `smart --limit 3 --last` takes the last three. Native macOS widgets and real owned-process cancellation are tested locally; Windows/Linux path, discovery and process-launch branches have offline tests but still need verification on those operating systems. Live peer transfers are not part of the automated tests.

### Cross-Platform Data Locations

| Platform | Settings and SQLite database |
| --- | --- |
| macOS | `~/Library/Application Support/Soulseek DJ Sync/` (unchanged) |
| Windows | `%LOCALAPPDATA%\Soulseek DJ Sync\` (or `%APPDATA%` fallback) |
| Linux | `$XDG_DATA_HOME/soulseek-dj-sync/`, default `~/.local/share/soulseek-dj-sync/` |

Existing writable `DJ Sync Reports` folders beside the scripts are preserved. Otherwise, reports use `Reports` inside the per-user data folder, so the program need not write into an installed/read-only application directory. Destination folders remain user-selected. Credentials stay in Sockseek's own configuration, not the app's settings JSON.

## Development

Run these commands from the project folder. The test suite uses temporary files and mocked service calls. FFmpeg and FFprobe enable the audio fixture tests.

```sh
python3 -m pip install -r requirements-artwork.txt -r requirements-youtube.txt
python3 -m unittest discover
```

`soulseek_dj_gui.py` is the desktop entry point. `soulseek_dj_sync.py` is the CLI entry point and coordinates searches, transfers, and audio verification. `dj_sync_runtime.py` handles paths, tools, and subprocesses across platforms.
