# Soulseek DJ Sync - Desktop And CLI

A Python/Tkinter desktop interface and CLI for macOS, Windows, and Linux, supporting YouTube and SoundCloud tracks/playlists. The interface wraps the existing selection, quality, retry, and backup rules. Soulseek is preferred; YouTube uses an Opus fallback, while SoundCloud uses its **best available source audio**. Requires Python 3.9+, Tkinter for the window, a Soulseek account, [Sockseek](https://github.com/fiso64/sockseek) 3.x, FFmpeg/FFprobe, and yt-dlp. There is no browser server, Electron app, or additional Python framework.

## Your paths

- **Program folder:** `/Users/valtate/Music/Soulseek-DJ-Sync`
- **Finished MP3 library:** `/Users/valtate/Music/Updated Mixxx`
- **Quality reports:** `~/Music/Soulseek-DJ-Sync/DJ Sync Reports/`
- **Spectrograms:** temporary check files, automatically deleted after use, including failed checks and partial renders. Numeric cutoff results and reasons remain in CSV/SQLite; new reports do not retain image links. Historical images are not bulk-purged.
- **Rejected new downloads:** deleted from staging; rejection reasons remain in reports. Existing-library scans may still use `~/Music/DJ Sync Review/`.
- **Extended-mix original backups:** `~/Music/DJ Sync Backups/Extended Mixes/`
- **Settings + SQLite database:** `~/Library/Application Support/Soulseek DJ Sync/`

The saved `MN mix` YouTube playlist is included by default. Existing playlists and preferences in the settings folder are preserved when you update the scripts.

## Desktop Interface

Launch the window using the file for your platform:

| Platform | Launch |
| --- | --- |
| macOS | Double-click `run_dj_sync.command` |
| Windows | Double-click `run_dj_sync.bat` |
| Linux | Run `./run_dj_sync.sh` from the program folder |
| Any desktop | Run `python3 soulseek_dj_gui.py` (`python` or `py -3` on Windows) |

Use the **Saved Playlist** and **Single Song** selection buttons, choose a destination, then click **Start**. Nothing downloads merely by opening the window. The song/YouTube/SoundCloud URL field is visible only in Single Song mode. **Manage** accepts YouTube playlist URLs, SoundCloud `/user/sets/name` URLs, and SoundCloud short links (their resolved type is checked before downloading). **Tool Paths** locates executables without changing credentials.

**YouTube Replacement Finder** reviews YouTube and Spotify playlists. Enter the playlist URL, optionally choose **First N** or **Last N** and enter a count from 1 to 5000, then select **Scan**. Last N keeps the tracks in playlist order. YouTube discovery uses yt-dlp from Tool Paths. Originals and suggestions appear with artist credits, durations, and confidence. Use **Open Original** or **Open Candidate** to open a track. Tk 9 colors the text in the Confidence column. Already extended tracks are carried over when a matching YouTube upload is available.

For Spotify, create a [Spotify developer app](https://developer.spotify.com/dashboard) with Web API access and register `http://127.0.0.1:8765/callback` as its redirect URI. Paste a Spotify playlist link into the Finder, enter the app's **Client ID** when prompted, and sign in as the playlist owner or a collaborator. Spotify's Development Mode requires the app owner to have Premium. The Finder reads playlist metadata and searches YouTube for the extended version and a duration-matched original. When neither version can be matched, the track is listed as unavailable. After the scan, use **Create Private Copy** to create the playlist on YouTube.

The Finder remembers your Spotify Client ID in app settings. Open **Spotify Client ID…** to change it or leave the field blank and select **OK** to clear it.

Set **Minimum duration increase (seconds)** before scanning. The default is 10 seconds. Every replacement must be longer than the original. Original Mix, Full Length, and unlabeled uploads must meet the configured minimum. Uploads labeled Extended Mix, Extended Edit, or Club Mix can qualify with a smaller positive increase when their identity is confirmed. The setting is saved with the scan.

Discovery checks extended/12-inch/full-length, original-mix, and club-mix queries, up to three queries and ten results per query, stopping early for a strong match. Searches and candidate metadata are cached for 14 days, including empty results. Requests are paced, retries and timeouts are bounded, and each scan session allows at most 180 yt-dlp invocations. Use **Resume Scan** to continue saved work or **Load Scan** to open an existing scan JSON.

After scanning, choose a candidate or **None (keep original)** and click **Save Replacement Choice**. Choose **Automatic recommendation** to clear a manual override. The launcher installs the optional OAuth package into the project's `.venv` automatically, so you do not need a system-wide pip install. To create a playlist, choose **Connect Google** and select a Desktop OAuth client JSON from a Google Cloud project with YouTube Data API v3 enabled. Enter a title and click **Create Private Copy**. The copy uses the recommended Strong or Review replacement for each track, honors saved choices, and retains originals for rejections. If an original is unavailable, you can choose **Skip unavailable originals** explicitly. Use **Resume Copy** after an interruption and **Open Copy** to view the destination. When starting the app directly with `python3 soulseek_dj_gui.py`, install OAuth into that same interpreter's environment, or create and use the project virtual environment as the launcher does.

With Google connected, **Replace Matches in Source** applies Strong or Review matches to the scanned YouTube playlist and honors saved choices. The connected channel must own the playlist, and its YouTube ordering must be set to **Manual**. The Finder inserts each replacement at the same position before removing the original playlist entry. **Add to YouTube Playlist** sends the scanned track list to another owned YouTube playlist from the saved download playlists. It uses replacements where selected and originals for the other tracks. Use the resume button if either edit is interrupted.


In Saved Playlist mode, **Source Playlist** selects what to import. **Save to Playlist** independently selects **Own playlist folder**, **Custom folder**, or an existing playlist folder. Choose source A and destination B to append A's tracks into B locally. The target's online source URL is not replaced, no online playlists are edited, and source files are not moved or deleted. Existing target tracks with the same provider/media identity are reused. Repeating an import into B does not redownload those tracked files, while imports into C remain independently tracked. Different versions/provider IDs are not deduplicated by fuzzy title alone.

For **Own playlist folder**, the path field is the library root; the source playlist subfolder is created beneath it. Named/custom targets use the exact destination shown. In Single Song mode, **Save to Playlist** similarly picks a local folder without syncing its source URL. Browse or edit a non-own destination to use **Custom folder**. Each mode remembers its own folder. Appending or downloading a single song does not change the global library root.

The track table shows waiting/searching/downloading/validation/completed/review/failure states and the current source. **Details** exposes a bounded troubleshooting log; **Open Folder** opens the selected destination. Review is a retained file, not a failed download. The GUI shows structured track-stage progress; native Sockseek transfer bars remain available in the CLI.

One worker job runs at a time, outside the UI thread. **Cancel** requests shutdown, terminates active tool children, and preserves completed tracks. Closing during a job asks to cancel and wait; force-stop is a last resort that can leave partial temporary files. Session peer exclusions carry between GUI jobs and reset when the app restarts. Human logs are separate from the trusted JSONL progress channel, and temporary worker-control files are removed when the job ends.

The original terminal menu and commands remain available:

Alternatively:

```bash
python3 "$HOME/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py" smart
```

YouTube playlists use an **extended-first decision for every entry**:

1. **Read metadata, not audio**, from the YouTube playlist and its videos. Normal Spotify/YouTube versions supply artist, title, named remix identity, and original duration. They do not need to be extended versions. Unknown artist/duration prevents automatic extended substitution rather than guessing from a generic channel name.
2. **Search before downloading.** Search Soulseek for Extended, 12 Inch, and Full Length versions without the normal version's duration constraint. Assess multiple results for artist/title/remix identity and an explicitly longer duration, prioritize 320 kbps MP3, and download the exact assessed user/share directly. A strong verified extended match is downloaded without downloading the normal version first. Up to three assessed shares may be attempted if a peer fails or its actual audio does not validate.
3. **Use a normal version only as a labeled fallback** when no safe extended version can be obtained. Search normalized artist and core title, with a title-only fallback. Try up to three ranked Soulseek shares, deleting new staged candidates only when there is clear, consistent evidence of a sharp cutoff below **18 kHz**. Inconclusive spectra are kept with `REVIEW_SPECTRUM`, not treated as proof of bad audio. If no source can be obtained, use `yt-dlp --ignore-config -f "bestaudio[acodec=opus]" -x --audio-format mp3 --audio-quality 0`, with a temporary `%(title)s.%(ext)s` path. This produces quality-0 VBR MP3, not fixed 320 kbps. The Opus source is retained only in staging so input and converted MP3 can be screened; the MP3 is not re-encoded again. Text-only requests verify a matching video from up to five metadata results. There is one YouTube fallback attempt, not an unlimited loop.
4. **Validate and remember the selected file.** Both input and converted MP3 are screened. Clear cutoffs below 18 kHz are rejected; weak/uncertain spectral evidence is retained for review. Codec, duration, bitrate, file-integrity and rendering failures remain operational checks rather than quality certificates. Accepted native MP3s are not re-encoded. FLAC and PCM WAV/AIFF become 320 kbps MP3; YouTube fallbacks use quality-0 VBR. Files are published only after processing completes, with existing naming and backup rules. SQLite preserves YouTube provenance (`youtube_opus_q0`) without weakening Soulseek's 320 kbps requirement. Cached unknown spectra no longer trigger replacement solely because detection is inconclusive. Existing library files/backups are not bulk-deleted. Completed no-match checks have a 14-day interval; confirmed quality failures bypass that cache. Transfers/searches remain sequential and fatal Sockseek aborts stop the run. Existing `_index.csv` files remain untouched.

### Overnight Quality Upgrade

This mode revisits local MP3s with recorded YouTube fallback provenance. It uses the normal Soulseek artist, title and remix matcher and the existing audio verification pipeline. History and saved selections supply playlist membership. An intact staged upgrade awaiting approval or a previously applied upgrade is excluded from new sessions.

#### Start a session

1. Start Sockseek 3.0.6 in daemon mode using its existing account configuration. Leave its terminal open. Use the executable path shown in **Tool Paths** if Sockseek is outside PATH.

   ```bash
   sockseek daemon --server-ip 127.0.0.1 --server-port 5030 --concurrent-jobs 26 --concurrent-searches 1
   ```

   For a Docker-hosted daemon, publish the API to the desktop's loopback interface and mount the overnight app-data folder at the same absolute path in both environments. Persist that folder across restarts. The command allows 20 waiting songs, five active transfers and one search. Raise the daemon job allowance if you raise those app limits.

2. Launch DJ Sync and open **Overnight Quality Upgrade** beside the download modes. Choose **All eligible tracks** or clear it and select one or more playlists. Double-click any song to include or exclude it. The table shows the available and selected totals before you start.
3. Leave **Review before replacing** selected for the first run. The default window is eight hours, with 20 waiting songs, five active downloads, two outstanding requests per peer, and one transfer per song. Click **Start** and keep the desktop awake. Use authorized shares. Closing the dashboard hides it while DJ Sync continues to run.
4. Select a track and click **Candidates** to see alternatives and the ranking explanation. **Use Selected Candidate** changes a waiting transfer. **Cancel Track** cancels a single track. **Pause** stops new requests and keeps observing existing ones. **Stop** cancels searches and transfers and checkpoints unfinished work. At the session deadline the app stops new work and releases waiting queues. **Finish active downloads at session end** lets transfers that have already delivered bytes finish.
5. Use **Load Session** and **Resume** to continue saved work. Resuming an expired or stopped session starts a fresh time window. Open **Review Upgrades**, audition files from **Open Staging Folder**, and choose **Apply Upgrade** when satisfied. **Rollback** restores the original. Check cues, loops and beatgrids in your DJ software after manually applying an upgrade with alignment differences.
6. Click **Save Report** during the session or **Reports Folder** when it ends. DJ Sync writes CSV and detailed JSON reports under `overnight_<session>`. Stop the dedicated daemon from its terminal before returning to normal Soulseek downloads with the same account.

#### Scheduling and library protection

- The scheduler estimates queue wait plus remaining bytes divided by effective speed. Fresh advertised speed receives a 20% discount. Observed throughput gains weight as samples accumulate. Unknown speed uses a 64 KiB/s ranking prior. With a reported queue length, the starting service estimate comes from a 30 MB reference file at 100 KB/s and adapts to observed advancement. With missing queue data, the scheduler uses observed peer waiting times or a conservative 20-minute prior. The dashboard shows **Unknown** when it lacks support for an ETA. Transfer success, quality history and identity confidence adjust ranking. Peer observations carry timestamps and sample counts with a 14-day weight half-life.
- The app checks waiting transfers every two minutes and reevaluates them every 15 minutes by default. A voluntary switch requires reliable evidence of at least 30% and 15 minutes saved, both configurable. New bytes reset the five-minute inactivity timer even on slow transfers. Failed and abandoned shares have retry cooldowns. Searches for sources run on a paced schedule with a 30-minute default after the track's query sequence.
- Sockseek 3.0.6's daemon reports a free-slot flag, advertised throughput, transfer state and byte progress. Its HTTP API omits the search queue length exposed by the standalone CLI, as well as live queue positions and upload-slot counts. With positions available, the scheduler smooths advancement and uses the remaining places. On 3.0.6 it learns primarily from time to first bytes and actual transfer speed. Admission accounts for active transfers and likely immediate starts. Several peers can independently release queues together and exceed the active target. [Sockseek 3.0.6 API schema](https://github.com/fiso64/sockseek/blob/v3.0.6/docs/openapi.json)
- Candidates must match the song and intended version. The existing audio provides the duration reference, with a three-second shorter tolerance by default. Decoded audio is checked for duration, codec and integrity. Both input and final MP3 are screened. A candidate must show at least 500 Hz of additional measured spectral extent and meet the configured high-frequency threshold. Inconclusive measurements leave the original in place.
- **Automatically apply safe upgrades** requires MP3 publication at the original path, nearly identical decoded lengths, unchanged channel count and sample rate, and high waveform agreement throughout the track. Same-path publication preserves raw ID3v2, ID3v1 and APEv2 tags, including artwork and custom frames stored there. The original has a byte-for-byte rollback copy. Different alignment goes to review. Unsupported tagging layouts prevent publication. Mixxx and Rekordbox cue and beatgrid data remain under the DJ's control.
- Session checkpoints, peer history, staging and backups live in `Overnight Quality Upgrade/` under the per-user data directory. The app reconciles job identifiers with the daemon after a restart. If the daemon restarts, the app can recover a published staged file of the exact advertised size and search again for unfinished tracks. Sockseek 3.0.6 has no API to recover the previous process's queue positions or resume its partial transfers. If the daemon is unreachable at app closure, saved job identifiers remain available for reconciliation.

### SoundCloud Workflow

SoundCloud sources bypass extended discovery entirely, even when appended into a YouTube-named playlist folder. The provided track/version is searched normally on Soulseek, using the same artist-credit checks, duration matching, peer exclusions, MP3 preference, and bounded retries. If Soulseek cannot supply it, yt-dlp downloads from the original SoundCloud URL using `-f "bestaudio/best" -x --audio-format mp3 --audio-quality 0 --keep-video`. No Opus-only restriction or extra format-sort override is used: yt-dlp ranks accessible original downloads above premium/ordinary streams when those formats are exposed.

Original AAC, Opus, FLAC, WAV and other supported audio sources are screened before the final MP3 is screened. A native MP3 that yt-dlp leaves unchanged is checked once and is not inflated or re-encoded unnecessarily. Best available does not mean guaranteed 320 kbps or lossless; restricted originals remain restricted. SoundCloud fallback provenance (`soundcloud_best_q0`) permits its actual MP3 bitrate without weakening the 320 kbps rule for Soulseek files. The 18 kHz clear-cutoff rejection, inconclusive-review retention, temporary spectrogram cleanup and backup rules remain unchanged. Source audio is limited to supported mono/stereo formats, at most 192 kHz and two hours.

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
python3 ~/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py smart --playlist "MN mix"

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
- Searches try up to three individual primary names, then the full credit if different. Normal searches have at most four queries; extended discovery has at most six, including lead-artist 12 Inch/Full Length variants. Searches stop when safe MP3 candidates are available; earlier lossless-only results allow continued MP3 discovery. Text-based YouTube fallback uses at most two artist queries and five unique metadata lookups total.
- A missing collaborator/featured name or reordered known credits is not an automatic rejection. At least one known primary artist must be established by the filename or an exact known artist-folder component. Featured-only identities, usernames, partial-name/tribute-band matches, and title-only matches do not establish a primary artist. Folder-only matches additionally require an exact normalized title and no ambiguous foreign artist prefix.
- Named remixer/version identity stays strict and must appear in the candidate track title, not merely a username or folder. Parenthetical and dash-style remix labels are compared after generic Extended/Radio/Original Mix wording is normalized. Explicit conflicting featured credits are rejected when the source identifies the performer; absent feature metadata is not automatically a conflict.
- Ambiguous unstructured names are not split on commas, ampersands, `and`, or `x`. Bands such as `Earth, Wind & Fire`, `Tyler, The Creator`, and `X & Ivy` stay whole. A metadata-only lookup may recover structured credits; if this optional enrichment fails, the provided full credit is kept rather than the song being skipped. Unicode/diacritic and punctuation normalization improves comparison without changing displayed credits.
- Terminal diagnostics and selection reports show the query that found a candidate and bounded rejection reasons. On the first upgrade from the old schema, unsuccessful-search cooldowns are cleared once so the new strategy can retry immediately. Accepted extended files, source IDs, fingerprints, backup rules, peer exclusions, and the 18 kHz review policy are preserved. No existing audio is renamed or retagged by this change.

## Audio/quality policies and caveats

- **MP3 output:** Soulseek MP3s still require approximately 320 kbps; FLAC and PCM WAV/AIFF conversions remain 320 kbps. YouTube Opus and SoundCloud best-source conversions use yt-dlp's `--audio-quality 0`; already-native SoundCloud MP3s may be preserved unchanged. These explicit source exceptions are persisted for repeat syncs. Codec/bitrate metadata alone cannot prove original quality.
- **Lossy fallback is explicit:** Low-bitrate Soulseek MP3s are still rejected. YouTube/SoundCloud fallback streams may themselves be lossy; converting them to MP3 does not restore original quality. No premium access, login bypass, or guarantee of original-format availability is added.
- **Conservative 18 kHz screening, not authenticity certification:** The detector samples up to three two-second excerpts and analyzes stereo independently. High-band support requires at least 1,125 Hz of continuous activity, including quiet content down to -40 dB relative to the 8-14 kHz reference. Rejection requires a rapid approximately 45 dB drop into a sustained stopband, consistently across all sampled positions. A mild shelf or gradual rolloff is not automatically a cutoff. Mixed, quiet or otherwise inconclusive evidence is kept with a review flag, not skipped as bad audio. True codec/decode/render failures still stop publication. Resolution is 187.5 Hz with boundary/window uncertainty; genuine masters can be band-limited and a lossy source can contain broad HF content. Reported 320 kbps and low clipping alone do not prove original source quality. Spectrograms remain temporary; CSVs retain measurements and review/rejection reasons, not new image links.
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
