# Soulseek DJ Sync - Desktop And CLI

A Python/Tkinter desktop interface and CLI for macOS, Windows, and Linux, supporting YouTube and SoundCloud tracks/playlists. The interface wraps the existing selection, quality, retry, and backup rules. Soulseek is preferred; YouTube uses an Opus fallback, while SoundCloud uses its **best available source audio**. Requires Python 3.9+, Tkinter for the window, a Soulseek account, [Sockseek](https://github.com/fiso64/sockseek) 3.x, FFmpeg/FFprobe, and yt-dlp. There is no browser server, Electron app, or additional Python framework.

## Your paths

- **Program folder:** the folder containing the launcher and scripts
- **Default music library:** `~/Music/Updated Mixxx`
- **Quality reports:** `~/Music/Soulseek-DJ-Sync/DJ Sync Reports/`
- **Spectrograms:** generated on demand from Audio Quality and saved in the reports folder.
- **New downloads:** playable tracks publish with their quality flags. Confirmed failures and corroborated fake-quality copies stay out of the library.
- **Extended-mix original backups:** `~/Music/DJ Sync Backups/Extended Mixes/`
- **Settings + SQLite database:** `~/Library/Application Support/Soulseek DJ Sync/`

Use **Manage** to add a saved playlist. An update carries over the playlists and preferences in your existing settings.

## Desktop Interface

Launch the window using the file for your platform:

| Platform | Launch |
| --- | --- |
| macOS | Double-click `run_dj_sync.command` |
| Windows | Double-click `run_dj_sync.bat` |
| Linux | Run `./run_dj_sync.sh` from the program folder |
| Any desktop | Run `python3 soulseek_dj_gui.py` (`python` or `py -3` on Windows) |

Choose **Saved Playlist**, **Single Song**, or **Playlist URL**, set the destination, then click **Start**. **Manage** accepts YouTube playlist URLs, SoundCloud `/user/sets/name` URLs, and SoundCloud short links (their resolved type is checked before downloading). **Tool Paths** locates executables without changing credentials.

**YouTube Replacement Finder** reviews YouTube, Spotify, and public SoundCloud playlists. Enter the playlist URL, optionally choose **First N** or **Last N** and enter a count from 1 to 5000, then select **Scan**. Last N keeps the tracks in playlist order. While the scan runs, the Scan button is disabled and a moving bar shows the current stage and track position as soon as the total is known. **Cancel** pauses the scan and keeps completed results. **Resume Scan** continues from the saved plan. YouTube discovery uses yt-dlp from Tool Paths. Originals and suggestions appear with artist credits, durations, and confidence. Searches and fallbacks skip explicitly labeled music-video uploads and favor released audio uploads, including Topic and Art Tracks. Matching lyric videos and visualizers remain eligible. Use **Open Original** or **Open Candidate** to open a track. Tk 9 colors the text in the Confidence column. Already extended tracks are carried over when a matching YouTube upload is available.

For Spotify, create a [Spotify developer app](https://developer.spotify.com/dashboard) with Web API access and register `http://127.0.0.1:8765/callback` as its redirect URI. Paste a Spotify playlist link into the Finder, enter the app's **Client ID** when prompted, and sign in as the playlist owner or a collaborator. Spotify's Development Mode requires the app owner to have Premium. The Finder can search YouTube for both a duration-matched original and an extended version. When neither is available, the track is listed as unavailable.

#### Incremental Spotify-to-YouTube syncing

Choose a saved **Destination YouTube playlist** or enter its URL before clicking **Scan**. The Finder reads the accessible destination with yt-dlp and searches just the source tracks that still need a match. It checks artist credits, core title, named remixer and version, duration, and any saved Spotify-to-YouTube mapping. A possible match appears in the candidate menu with **Existing · Review** and can be opened in your browser. The Finder continues searching that track. The scan totals show source tracks, already present, missing, possible existing matches, extended replacements, newly found, and unavailable. Review and unavailable counts can overlap the missing count.

Use **Prefer extended versions** to search for longer replacements when the destination has the shorter release. A Spotify track explicitly labeled extended always requires compatible extended evidence. **Force Full Rescan** sends all source tracks through discovery. Cached search results and saved scan progress still apply. **Show Replacements Only** filters the review table. If yt-dlp cannot read the destination, the Finder states that existing entries could not be checked and continues with source discovery. Reading an accessible destination and reviewing results require no Google API key or OAuth.

Private, deleted, or missing destination entries can leave the check incomplete. The Finder still compares the entries it can read and flags that it could not check the rest. Resuming an interrupted comparison checks the destination again before marking tracks as already present.

The Finder remembers your Spotify Client ID in app settings. Open **Spotify Client ID…** to change it or leave the field blank and select **OK** to clear it.

Set **Minimum duration increase (seconds)** before scanning. The default is 10 seconds. Every replacement must be longer than the original. Original Mix, Full Length, and unlabeled uploads must meet the configured minimum. Uploads labeled Extended Mix, Extended Edit, or Club Mix can qualify with a smaller positive increase when their identity is confirmed. The setting is saved with the scan.

Discovery checks extended/12-inch/full-length, original-mix, and club-mix queries, up to three queries and ten results per query, stopping early for a strong match. Searches and candidate metadata are cached for 14 days, including empty results. Requests are paced, retries and timeouts are bounded, and each scan session allows at most 180 yt-dlp invocations. Use **Resume Scan** to continue saved work or **Load Scan** to open an existing scan JSON.

After scanning, choose a candidate or **None (keep original)** and click **Save Replacement Choice**. Choose **Automatic recommendation** to clear a manual override. The launcher installs the optional OAuth package into the project's `.venv` automatically, so you do not need a system-wide pip install. To create a playlist, choose **Connect Google** and select a Desktop OAuth client JSON from a Google Cloud project with YouTube Data API v3 enabled. Enter a title and click **Create Private Copy**. The copy uses the recommended Strong or Review replacement for each track, honors saved choices, and retains originals for rejections. If an original is unavailable, you can choose **Skip unavailable originals** explicitly. Use **Resume Copy** after an interruption and **Open Copy** to view the destination. When starting the app directly with `python3 soulseek_dj_gui.py`, install OAuth into that same interpreter's environment, or create and use the project virtual environment as the launcher does.

With Google connected, **Replace Matches in Source** applies Strong or Review matches to the scanned YouTube playlist and honors saved choices. The connected channel must own the playlist, and its YouTube ordering must be set to **Manual**. The Finder inserts each replacement at the same position before removing the original playlist entry. **Add to YouTube Playlist** appends eligible results to another owned YouTube playlist. It reads the destination again before adding, skips existing video IDs and confidently equivalent uploads, and keeps all existing entries. **Create Private Copy** remains available when you want a separate playlist. Use the resume button if either edit is interrupted.


In Saved Playlist mode, **Source Playlist** selects what to import. **Save to Playlist** independently selects **Own playlist folder**, **Custom folder**, or an existing playlist folder. Choose source A and destination B to append A's tracks into B locally. The target's online source URL is not replaced, no online playlists are edited, and source files are not moved or deleted. If the same recording already exists anywhere in the music library, the downloader shows its path and keeps that file in place.

For **Own playlist folder**, the path field is the library root; the source playlist subfolder is created beneath it. Named/custom targets use the exact destination shown. In Single Song mode, **Save to Playlist** similarly picks a local folder without syncing its source URL. Browse or edit a non-own destination to use **Custom folder**. Each mode remembers its own folder. Appending or downloading a single song does not change the global library root.

To download a playlist directly, select **Playlist URL** and paste a YouTube, SoundCloud, or Spotify playlist link. **Default music library** uses the configured library destination. Select **Custom folder** and use **Browse** to select or create a writable folder, or type an existing path. Click **Start** to download into that exact folder. The app remembers the last custom playlist folder in settings and opens the mode with **Default music library** selected. A URL import runs independently of the saved playlist collection and the Finder scan.

Spotify downloads use the same Client ID and browser sign-in as the Finder. The Spotify importer supplies track metadata for Soulseek searches and verified YouTube fallback. SoundCloud and YouTube retain their existing source fallback and audio checks. Reports include the source playlist URL, track identity, and local path. Custom destinations remain excluded from legacy YouTube fallback upgrades. A last-resort Soulseek download can qualify for an upgrade at its existing path.

#### Local-library duplicate prevention

Saved Playlist, Playlist URL, and Single Song all check the music library recursively, including supported lossy and lossless formats and genre subfolders. The scan reuses cached metadata and considers audio tags, normalized filenames, remix and version labels, duration, verified source mappings, and available exact fingerprints for referenced local audio. A confident match shows **Already in library** and its full path. A possible match appears in progress and stays in the track details while the download pipeline continues. A different remixer or an incompatible version can still be downloaded. Existing files can satisfy a normal request at their current bitrate. Use **Overnight Quality Upgrade** for intentional improvements.

The default library is `~/Music/Updated Mixxx`. A separate download destination is also checked, so choosing a custom folder still catches tracks elsewhere in the library. When a current file’s tags contradict its filename, or an old history entry has no matching evidence in the current file, the downloader keeps the match for review.

The index refreshes between jobs and when it detects folder changes. Successful downloads enter the index immediately. Concurrent standard jobs wait for the running job to finish its library checks and transfers. The summary counts downloads avoided. Finished tracks show **Downloaded**, **Downloaded using fallback**, **Already in library**, or a quality-review result. Missing or inaccessible source tracks show **Unavailable**. Transfer and validation errors show **Failed**. **Details** opens the troubleshooting log.

## Library Cleanup & Artwork

Open **Library Cleanup & Artwork** from the desktop library controls and choose **Artwork Review** or **Standardize Filenames**.

### Artwork Review

The track browser shows the embedded cover on the left of each row and the proposed replacement beside it. The right panel shows several YouTube results for the selected track. You can adjust the search terms, open a result in the browser, or paste a video URL. **Settings** contains automatic search, YouTube preview consent, and the optional YouTube Data API key. Browser search and pasted public video previews are available without a key. API results are cached for up to seven days.

Select a video to look up the release using its available album, label, and identifiers. Artwork Review checks Cover Art Archive, other tracks and associated FLAC sources in your library, and official release sites when they explicitly license the matching image under CC0. **Try Another Candidate** advances to the next video. The YouTube gallery previews the video. The proposed cover box and track list show the image selected for embedding and its source. The YouTube list shows a compact, fixed-size thumbnail beside each title, channel and runtime. The scrollbar, mouse wheel and trackpad work over the results. Selection highlights a row and preserves its size and scroll position. **Open Selected Video** opens the highlighted upload in your browser.

On macOS, choose **Paste Image** or press **Cmd+V** outside a text field to paste image data. Drop a JPEG or PNG file onto the cover panel, choose a local file, or supply a direct HTTPS image URL you have permission to use. Use **Copy Image** for the proposed cover or right-click a track to copy its current or proposed cover. Image clipboard actions use native PNG and TIFF data. Use artwork you have permission to embed.

**Search Google Images** opens an external image search for the selected artist, title and remix or version, even if there are no YouTube results. Search terms omit filename clutter such as track numbers, tempo and download tags. **Use Video Thumbnail** explicitly embeds the selected video's image. **Use Proposed Cover** applies the displayed artwork proposal. For a batch, review **Selected for update** and click **Update Selected Covers**. DJ Sync uses Mutagen to encode the front-cover frame, verifies the image before replacing the file, and backs up the original leading ID3 tag under **Artwork Review/Backups** in its app data. It preserves encoded audio, unrelated ID3 frames, trailing tags, and filenames. The shell launchers install Mutagen and TkDnD into the project environment. When launching Python directly, install **requirements-artwork.txt** into that interpreter's environment. [MusicBrainz rate limiting](https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting) · [Cover Art Archive API](https://musicbrainz.org/doc/Cover_Art_Archive/API) · [YouTube API authentication](https://developers.google.com/youtube/data/guides/authentication)

### Standardize Filenames

Choose the default library, another folder, or an individual file. The preview uses audio tags, download history, and filename or directory evidence to suggest **Artist - Title (Version)**. File extensions stay as they were. Check uncertain names, review optional YouTube credit evidence, and edit proposals before applying. Only included rows are renamed.

The preview checks available Mixxx databases read-only. **Locate Mixxx Database** lets you add a database outside the usual locations. Known Mixxx references start unchecked. Applying or undoing a rename asks you to review potential Mixxx and Rekordbox relinking. DJ software databases are left untouched.

Each batch checks for collisions before moving files and records a rollback manifest in **Filename Renames** in the app data directory. **Undo From Manifest** verifies that files still match the recorded state and restores the original paths without overwriting newer files.

## Audio Quality

Click **Audio Quality** and choose a downloaded playlist, **Custom folder**, or **Earlier staged downloads**. Click **Open**. Saved playlists use their recorded local members, with the configured playlist folder as a fallback for older downloads. Custom folder scans recurse through supported audio files. Select a row to see its evidence and use **Open spectrogram** for a visual check or **Open audio** to listen. **Stop** cancels the active scan. Start the same scan again to reuse completed measurements. Scans read audio and write only app data, reports, or spectrograms you request.

- **Pass** means the track passed the quality checks. Encoding history remains unverified.
- **Review** publishes the playable track and preserves its warning. **Last resort** marks substantial defects or native lower-bitrate MP3s and prioritizes matching Soulseek downloads for Overnight Quality Upgrade.
- **Fail** covers strict decoding errors, confirmed incompleteness, and unsupported formats. A corroborated fake-quality transcode has its own skipped outcome. Other spectral suspicions remain eligible.
- A matching earlier staged download is revalidated when the song is synced again. You can still inspect the earlier queue under **Earlier staged downloads**.

Downloads, scans, and Overnight Quality Upgrade use one audio quality policy. Raw measurements can be reused when an unchanged file is checked again.

| Check | What triggers Review | Why it matters |
| --- | --- | --- |
| Frequency spectrum | Sharp cutoff below 19.5 kHz, high-band energy at or below −28 dB, or inconclusive extent | The track may be bandwidth-limited. The screen also catches legitimately filtered or dark mixes. |
| Repeated flat-topping | On either channel, at least 0.15% of samples near full scale, 0.025% in plateaus, four events and two one-second sections | Repeated flat peaks can indicate clipping. A single peak can be an overshoot. |

Substantial clipping requires at least 1% near full scale, 0.25% in plateaus, 12 events and three one-second sections. It qualifies for last-resort ranking.

Samples qualify as near full scale at an absolute amplitude of 0.999 or higher. A plateau stays within 0.0003 of its starting sample for at least eight samples or 0.15 ms, whichever is longer. The event count and occupied seconds help distinguish recurring flat tops from isolated overshoots. These measurements do not establish audible clipping or the cause of a flat top. High-band energy is relative to the 11–15.5 kHz band.

The analyzer checks transfer bytes where available and counts per-channel PCM samples during full FFmpeg decoding. Native FLAC, MP3 Xing/Info, and standard WAV/AIFF declarations provide independent length references. Format-specific tolerances account for frames and encoder padding. Independent evidence can corroborate a lossy source when complete decoded PCM matches a previously scanned MP3 of 160 kbps or less. DJ Sync checks existing reference hashes and reports sustained spectral ceilings as possible filtering or transcoding. Only corroborated matches are excluded from automatic selection.

Recoverable MP3 packet errors can qualify for Review and last-resort publication. After a strict error, FFmpeg decodes the full MP3 again with normal tolerance. Recovery requires a completed decode, no unrelated decoder errors, and at most two recognizable packet errors. The decoded sample count must agree with the Xing/Info frame count within 0.15 seconds. Where that header is absent, a separately expected track length can corroborate the result, with up to 0.65 seconds allowed for whole-second rounding. More extensive or unconfirmed damage stays out of the library. A recoverable packet error can still cause a local audible glitch.

High-bitrate MP3 scans also look for a sustained spectral ceiling in both channels across up to seven excerpts. A repeated strong drop is a Review warning, because filtering and a lossy source can produce similar evidence. Existing downloaded tracks with this evidence gain Overnight Upgrade priority after a scan. These tracks remain playable and eligible for selection.

**Mixxx → Rekordbox reporting.** Choose **Export CSV** after a scan, or run:

```sh
python3 soulseek_dj_sync.py scan "/path/to/playlist" --csv "/path/to/new-audio-quality.csv"
```

The UTF-8 CSV has one row per resolved audio path. Exporters can join Mixxx locations to `path` and check `file_identity` against the current device, inode, size, nanosecond mtime, and nanosecond ctime joined with colons. `analyzer_version`, `status`, `reason`, duration and spectral columns, and the JSON-valued `channel_peaks` field carry the evidence. Treat unmatched or stale entries as unverified. Keep the CSV beside the Rekordbox export and leave cue, grid, and track XML fields in their existing format.

Use **Library → Check Library Duplicates** and choose a library root. The checker recursively discovers regular audio files across formats and compares every distinct pair with filename and available tag evidence. The default **High recall** mode also searches local acoustic indexes for shared music across unrelated names. Exact file contents, identical decoded samples, matching names or tags, and sustained acoustic matches can each identify a pair. Duration and version labels contribute evidence without excluding pairs.

**Exhaustive** checks every usable fingerprint pair and searches all fixed offsets when indexed alignment fails. Small time-scale changes of up to about 3% are tested at seeded offsets using a secondary fingerprint derived from local spectral and timing changes. High recall has no limit on returned pairs. Its acoustic index can miss very degraded recordings or short shared sections. Both modes require roughly 12–14 seconds of distinctive shared audio for an acoustic candidate. Exhaustive scans of large libraries can take hours. **Include duration-only pairs** adds low-confidence matches for durations within two seconds.

All five confidence tiers appear in the default review. Use the confidence filter, group sort, or path search to narrow the table. The **Unmatched** view lets you inspect other pairs. Group membership connects related pairs and each row retains its own evidence. Select a row to see paths, codec and file properties, analyzer results, local playback, and spectrograms. The review loads cached quality results at scan time and measures remaining files in the background when a pair is opened. Quality recommendations use decoding, clipping, and spectral measurements from the existing analyzer. Listen before choosing between edits.

On macOS, choose **Move to Trash** on one copy and confirm the exact path. The other copy must still exist and match the scan. A file selected as a keeper is protected across overlapping pairs in the current scan. **Keep both** protects both paths until that decision is restored. Review warnings from readable Mixxx libraries, Rekordbox XML exports, and M3U playlists. Other DJ libraries and changes still in an open database's journal may require checking in the DJ application. **Dismiss as not a duplicate** and **Keep both** persist until restored or the file contents change. **Skip** lasts through the current review.

The duplicate cache lives in the app data directory. The checker reuses unchanged measurements and writes scan diagnostics and pair evidence to JSON in **DJ Sync Reports**. Library audio and DJ databases are read-only during scanning.

#### Duplicate checker setup

Install FFmpeg and Chromaprint so the app can locate `ffmpeg`, `ffprobe`, and `fpcalc`. On macOS use `brew install ffmpeg chromaprint`. On Debian or Ubuntu install `ffmpeg` and `libchromaprint-tools`. On Windows, put the FFmpeg and Chromaprint executables on PATH or select them in **Tool Paths**. A platform build of `fpcalc` can also go in the application folder's `bin` directory.

With the Python interpreter used to launch DJ Sync (Python 3.10 or newer for the acoustic dependencies), run:

```bash
python -m pip install -r requirements-duplicates.txt
```

If using the macOS launcher with an existing virtual environment, run `.venv/bin/python -m pip install -r requirements-duplicates.txt` from the program folder. Restart DJ Sync after setup. The acoustic checks run locally without accounts, keys, or internet access. The review reports which methods were available if a dependency is missing.

Open **TO MP3** and select a library folder to convert supported audio in it and its subfolders. It keeps the original files and saves new MP3s beside them. It uses the shared encoding policy and verifies decoded audio, tags, and embedded artwork. It checks existing counterparts in place. Select an **Error** row for details. Waveform verification uses NumPy from `requirements-duplicates.txt`.

One worker job runs at a time, outside the UI thread. **Cancel** requests shutdown, terminates active tool children, and preserves completed tracks. Closing during a job asks to cancel and wait; force-stop is a last resort that can leave partial temporary files. Session peer exclusions carry between GUI jobs and reset when the app restarts. Human logs are separate from the trusted JSONL progress channel, and temporary worker-control files are removed when the job ends.

The download table and CSV reports include local start and completion times, elapsed time, provider, final output path and quality status for newly recorded downloads. Soulseek reports queue wait, observed transfer time and average speed when progress events establish them. YouTube and SoundCloud command duration includes yt-dlp extraction. Track processing and playlist elapsed time include search and verification where applicable. Historical timing fields remain blank when they were never recorded.

The original terminal menu and commands remain available:

Alternatively:

```bash
python3 "$HOME/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py" smart
```

YouTube playlists use an **extended-first decision for every entry**:

1. **Read metadata, not audio**, from the YouTube playlist and its videos. Normal Spotify/YouTube versions supply artist, title, named remix identity, and original duration. They do not need to be extended versions. Unknown artist/duration prevents automatic extended substitution rather than guessing from a generic channel name.
2. **Search before downloading.** Search Soulseek for extended versions and assess artist, title, remix identity and the longer duration. Compare credible lossless, native MP3 and AAC shares, then download the exact assessed user/share. A strong verified extended match can be downloaded first. Up to three assessed shares may be attempted if a peer fails or its actual audio does not validate.
3. **Search within the existing limits.** For each matching Soulseek search, try up to three shares using the configured start and inactivity timeouts. Publish the first passing file. Keep the best playable warning candidate while checking the remaining shares, and publish it if nothing better is found. Damaged and corroborated fake-quality shares with known sizes are skipped for 24 hours. If no playable share is selected, the existing YouTube or SoundCloud source fallback can run.
4. **Validate and remember the selected file.** Verified passing tracks rank first, followed by moderate warnings, substantial warnings, and confirmed lower native MP3 bitrates. Native MP3 stays in its original encoding. Lossless FLAC, ALAC and PCM WAV/AIFF become 320 kbps MP3. AAC encodes at the highest supported MP3 bitrate within its measured source bitrate. A new warning candidate uses a different filename if a library track occupies the destination.

### Overnight Quality Upgrade

Overnight scans current library audio. The **Effective quality target** defaults to 224 kbps inclusive. Clear bandwidth limits and verified serious decoding damage can also qualify a file. NumPy is required for spectral analysis and is included in `requirements-duplicates.txt`. Use Soulseek shares you are authorized to download.

#### Start a session

1. Launch DJ Sync with `run_dj_sync.command` on macOS or `run_dj_sync.bat` on Windows. Open **Overnight Quality Upgrade** beside the download modes. Install Sockseek 3.0.6, FFmpeg and FFprobe or select their executables in **Tool Paths**. Configure your account in Sockseek as you would for regular downloads.
2. Select **All eligible tracks** or choose playlists. Double-click a track or press Space to include or exclude it.
3. Confirm the session settings. Every replacement requires approval in Review Upgrades. Click **Start** and keep the machine awake. DJ Sync starts Sockseek automatically or reuses a compatible daemon on `127.0.0.1:5030`. Closing the dashboard hides it while the session continues.

In **Manually Add Songs**, search by artist or song title, use **Browse Files** to pick one or more audio files, or use **Add Folder** to select a folder and its subfolders. You can also choose a saved playlist folder. The file picker starts in `~/Music/Updated Mixxx/` and can browse other locations such as Downloads.

Open **Quality Review** under **Manually Add Songs** to see uncertain or incomplete measurements. Use **Add Selected to Queue** to request an upgrade at any quality status. A file already in the automatic queue shares a single row with its **Manual Upgrade Request**. **Remove Selected from Queue** removes the manual request and keeps the file. Automatic eligibility still applies. Choose **Automatic priority order**, **Manual requests first**, or **Manual requests only** before starting. Starting moves the selected requests from the draft queue into the saved session.

| Session setting | Default | Effect of a live edit |
| --- | --- | --- |
| Maximum candidate wait | 30 minutes | Recalculates the deadline from each attempt's request time. |
| Concurrent songs | 20 | Admits more or fewer songs as slots become available. Existing jobs keep running when the limit falls. |
| Session duration | 8 hours | Recalculates the deadline from the current session window's original start and updates the countdown. |
| Transfer inactivity timeout | 5 minutes | Recalculates the stall deadline from the most recent byte progress. |
| Effective quality target | 224 kbps | Refreshes the automatic eligibility list for a draft. A running session keeps its approved track list. |

Use **Apply Settings** to save the settings. The next new session uses the saved values. Applying a replacement always requires **Apply Upgrade** in Review.

#### Follow progress and review upgrades

- DJ Sync uses the shared bounded lossless search and checks artist, title, version and duration. Release labels and duration distinguish 7-inch, 12-inch, original, radio, extended, and named mixes. Alternate arrangements can be reviewed separately. It ranks matches using source format, availability and speed. Each song has one candidate outstanding, with up to two requests per peer. A request keeps waiting until the first bytes arrive, it fails, or its waiting time expires. A progressing download can finish after the session deadline. DJ Sync confirms cancellation before moving to another share and defers a song when it runs out of untried candidates.
- **Pause** stops new searches and requests while existing jobs are monitored against their deadlines. **Resume** continues admission. **Cancel Track** stops the selected track. **Stop** ends the session and checkpoints unfinished songs after canceling outstanding jobs. At the deadline DJ Sync releases transfers still waiting for bytes and displays **Finishing active downloads** while progressing transfers finish.
- Use **Load Session** and **Resume** to reconnect to saved jobs. Resuming a stopped or expired session starts a new time window for unfinished tracks. A daemon restart can require a new search. An intact completed file in private staging can be recovered and verified. The backend can lose its remote queues and partial transfers when it restarts.
- Use **Review Upgrades** to inspect quality and alignment, then **Preview Candidate** to audition the MP3. Track and details panes scroll independently. Use **Save Alternate** to keep an eligible separate version or **Search Again** to look for more shares. **Apply Upgrade** replaces the file at its existing path. **Rollback** restores the original from its byte-for-byte backup. The comparison must establish improvement and compatible audio alignment before a same-path upgrade can be applied.
- A measurable bandwidth or integrity improvement, or credible lossless evidence with comparable high-band support, can qualify for manual approval. The existing length, sample rate, channel, and waveform-alignment checks still apply. If evidence is uncertain, Overnight tries other matches within its existing limits and leaves the library copy intact. Safe upgrades preserve the path, tags and artwork, with a backup and rollback.
- For manual requests, **Review Upgrades** also shows staged candidates when a compatible improvement could not be established. M4A, FLAC, WAV, and AIFF originals keep their format and path. You can audition the staged MP3 candidate in the review window.
- DJ Sync shuts down the daemon it launched when the session ends or the app closes. An externally managed daemon stays running. If it uses the same Soulseek account as regular DJ Sync downloads, stop it through its own controls before starting those downloads. External job capacity and peer or server failures can affect transfers independently of the app's timers.
- Session checkpoints, staging and backups live in `Overnight Quality Upgrade/` under the per-user data directory. **Reports Folder** opens the directory containing the session's CSV and JSON reports. Sockseek 3.0.6 reports a free-slot flag, advertised speed and actual transfer bytes. Queue lengths, queue positions and completion estimates are unavailable through its daemon API. [Sockseek daemon API schema](https://raw.githubusercontent.com/fiso64/sockseek/v3.0.6/docs/openapi.json)

### SoundCloud Workflow

Paste a public SoundCloud set URL into **YouTube Replacement Finder** and click **Scan**. Leave the track count blank to scan the entire set. The scan preserves playlist order, repeated occurrences, and unavailable entries. Public SoundCloud and YouTube discovery use yt-dlp. To include Spotify, enter your existing **Spotify Client ID** and sign in when prompted. A scan can run before Spotify is configured. Add the ID and choose **Resume Scan** to fill in Spotify results later.

The Finder shows the best confirmed equivalent on each platform, with its duration and confidence. Select an alternative in the list to see its duration and version, then use **Open Candidate** to inspect the platform link. A close duration is supporting evidence alongside artist, title, and version checks. Longer and shorter releases can appear as alternatives while the equivalent column shows **No Match**. **Search Paused** means that a provider request needs to be retried. **Resume Scan** keeps the existing results and uses the Finder’s cache and request limits. Spotify search availability depends on your app and account. [Spotify Web API migration guide](https://developer.spotify.com/documentation/web-api/tutorials/february-2026-migration-guide)

Use **Save Replacement Choice** to approve a match for local sync or **Keep Original** to retain the SoundCloud source. During an authorized download, DJ Sync can use a verified equivalent or explicitly approved longer version as the target of its normal Soulseek search. An approved YouTube upload can also serve as an audio fallback. Spotify supplies track metadata and catalog links. A short edit remains available for manual review and opening. DJ Sync preserves the SoundCloud track ID and URL, the platform match used, and the provider of the downloaded audio. A verified YouTube fallback with SoundCloud provenance can qualify for Overnight Quality Upgrade. Existing accepted files remain subject to the normal reuse and replacement rules. SoundCloud scans and choices are local operations.

The requested SoundCloud version remains the default target, even when appended into a YouTube-named folder. When no approved match supplies audio, DJ Sync searches Soulseek for the original version before falling back to the original SoundCloud URL to retrieve the native source. The fallback prefers FLAC or ALAC if the provider identifies one.

Original AAC, Opus, FLAC, WAV and other supported sources go through the shared analyzer, followed by the prepared MP3. Native MP3 is checked once. The quality report tracks the source codec, measured lossy bitrate, and any MP3 conversion. Spectral warnings stay visible in the audit. Source audio is limited to supported mono/stereo formats, at most 192 kHz and two hours.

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
python3 ~/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py smart --limit 3

# One named playlist only
python3 ~/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py smart --playlist "My playlist"

# Discover extended candidates, but download/keep normal versions instead
python3 ~/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py smart --no-upgrade

# At most five NEW extended checks in the selected playlist
python3 ~/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py smart --max-extended 5

# Revisit previously checked versions before the 14-day recheck window
python3 ~/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py smart --force-extended
```

### Existing menu + manual songs

```bash
# Menu for managing playlists, one-song downloads, scans, and reports
python3 ~/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py

# One song with Soulseek retries, then screened YouTube Opus fallback
python3 ~/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py song "Basement Jaxx - Red Alert (Jaxx Radio Mix)"

# Choose the exact single-song destination without an interactive picker
python3 ~/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py song "Artist - Song" --output-dir "$HOME/Music/Updated Mixxx"

# SoundCloud track: normal Soulseek search, then best SoundCloud fallback
python3 ~/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py song "https://soundcloud.com/artist/track" -o "$HOME/Music/Updated Mixxx/bassline"

# Append a SoundCloud set into the local folder of a saved destination playlist
python3 ~/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py playlist "https://soundcloud.com/artist/sets/source-set" --into-playlist "bassline"

# Any supported source playlist can also use an exact destination folder
python3 ~/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py playlist "YOUTUBE_OR_SOUNDCLOUD_PLAYLIST_URL" --output-dir "$HOME/Music/Updated Mixxx/bassline"

# A manually downloaded file can be spectrogram-checked and converted:
python3 ~/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py scan "/Users/valtate/Music/Updated Mixxx"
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
- Terminal diagnostics and selection reports show the query that found a candidate and bounded rejection reasons. On the first upgrade from the old schema, unsuccessful-search cooldowns are cleared once so the new strategy can retry immediately. Accepted extended files, source IDs, fingerprints, backup rules, peer exclusions, and the spectral review policy are preserved. No existing audio is renamed or retagged by this change.

## Audio/quality policies and caveats

- **Library downloads** publish verified MP3s. Native MP3 keeps its encoding. Lossless FLAC and ALAC can encode at 320 kbps. Lossy sources, including AAC, YouTube Opus, and SoundCloud fallbacks, use the highest supported MP3 bitrate at or below the measured source audio-packet bitrate.
- **Lossy fallback is explicit:** New Soulseek acquisitions require 320-class MP3 or other qualifying lossy audio, or verified supported lossless audio. Lower-bitrate fallback audio can be published for missing tracks at its measured source bitrate or below. YouTube/SoundCloud fallback streams may themselves be lossy; converting them to MP3 does not restore original quality. No premium access, login bypass, or guarantee of original-format availability is added.
- **Spectral evidence:** The analyzer samples up to three two-second excerpts and measures stereo channels independently. It uses a 19.5 kHz target and weighs sharp edges with sustained suppression and high-band energy. Legitimate filtering can trigger Review, and lossy transcodes that retain high-band energy can pass. The cutoff estimate has approximately 188 Hz bin spacing and window uncertainty.
- **Matching isn't infallible:** YouTube channel names can be mistaken for artists; alternate remixes or edits can share titles. Extended-mix replacements require a strongly matched artist/title/remix identity and an explicitly longer candidate; unmatched versions go on the review list.
- **Mixxx/Serato/Rekordbox cue points and beatgrids:** Manually approved same-path upgrades keep the original MP3 path and a byte-for-byte backup. Compare the timing evidence before applying.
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

## Program layout (November 2026)

Smart Sync, extended matching, retries, conversion and CLI commands are in
`soulseek_dj_sync.py`. The bounded-memory spectral detector is in
`spectrum_cutoff.py`; credit parsing and matching helpers are in `artist_credits.py`. Shared title and version normalization is in `song_titles.py`.
SoundCloud URL/type validation and metadata extraction are in `soundcloud_support.py`.
`soulseek_dj_gui.py` provides the Tk window; `dj_sync_runtime.py` handles platform
paths, tool lookup and cancellable subprocesses. Launchers stay beside these files.

```text
~/Music/Soulseek-DJ-Sync/
├── soulseek_dj_sync.py         # Sync, selection, retries, conversion and CLI
├── soulseek_dj_gui.py          # Native Tkinter/ttk desktop interface
├── dj_sync_runtime.py          # Platform paths, tools and cancellation
├── spectrum_cutoff.py          # Required sampled spectral cutoff detector
├── artist_credits.py           # Required structured artist/feature matching
├── song_titles.py              # Required shared title and version normalization
├── soundcloud_support.py       # SoundCloud tracks, sets and metadata identities
├── run_dj_sync.command        # Double-click Smart Sync
├── run_dj_sync.bat            # Windows desktop launcher
├── run_dj_sync.sh             # POSIX desktop launcher
├── DJ Sync Reports/           # CSVs (new check images are temporary)
└── SOULSEEK_DJ_SYNC_README.md # This guide (optional)
```

**After verifying v1.3 runs**, you may delete obsolete `smart_sync.py` and
`extended_mix_upgrader.py` from this folder. They are no longer imported.
Keep all six Python modules and the appropriate launcher for your platform.

To move existing reports, drag the OLD `~/Music/DJ Sync Reports` folder
into `~/Music/Soulseek-DJ-Sync/` using Finder. Do not overwrite or delete old
reports without reviewing any name conflicts. New reports always use the project folder.

Settings, `quality.sqlite3`, and the 14-day extended-search cache remain
in `~/Library/Application Support/Soulseek DJ Sync/`; your existing playlist
entries and completed downloads are preserved.
