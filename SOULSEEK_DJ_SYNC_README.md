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

Spotify downloads use the same Client ID and browser sign-in as the Finder. The Spotify importer supplies track metadata for Soulseek searches and verified YouTube fallback. SoundCloud and YouTube retain their existing source fallback and audio checks. Reports include the source playlist URL, track identity, and local path. Files published through the **Playlist URL** custom destination are excluded from **Overnight Quality Upgrade**, including when the folder is inside the library.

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

This mode revisits local MP3s with recorded YouTube fallback provenance. The quality audit and saved selections supply track identity and playlist membership. Use Soulseek shares you are authorized to download.

#### Start a session

1. Launch DJ Sync with `run_dj_sync.command` on macOS or `run_dj_sync.bat` on Windows. Open **Overnight Quality Upgrade** beside the download modes. Install Sockseek 3.0.6, FFmpeg and FFprobe or select their executables in **Tool Paths**. Configure your account in Sockseek as you would for regular downloads.
2. Select **All eligible tracks** or choose playlists. Double-click a track or press Space to include or exclude it.
3. Confirm the session settings. Leave **Review before replacing** selected to approve upgrades yourself. Click **Start** and keep the machine awake. DJ Sync starts Sockseek automatically or reuses a compatible daemon on `127.0.0.1:5030`. Closing the dashboard hides it while the session continues.

| Session setting | Default | Effect of a live edit |
| --- | --- | --- |
| Maximum candidate wait | 30 minutes | Recalculates the deadline from each attempt's request time. |
| Concurrent songs | 20 | Admits more or fewer songs as slots become available. Existing jobs keep running when the limit falls. |
| Session duration | 8 hours | Recalculates the deadline from the current session window's original start and updates the countdown. |
| Transfer inactivity timeout | 5 minutes | Recalculates the stall deadline from the most recent byte progress. |

Use **Apply Settings** to save the four settings and update a running or paused session. The next new session uses the saved values. The library safety choice is made at launch and defaults to review.

#### Follow progress and review upgrades

- DJ Sync searches with the regular artist, title, version and duration matcher. The default shorter-duration tolerance is three seconds. It tries validated candidates in order of match strength, advertised quality, free-slot availability and speed. Each song has one candidate outstanding, with up to two requests per peer. A request keeps waiting until the first bytes arrive, it fails, or its waiting time expires. A progressing download can finish after the session deadline. DJ Sync confirms cancellation before moving to another share and defers a song when it runs out of untried candidates.
- **Pause** stops new searches and requests while existing jobs are monitored against their deadlines. **Resume** continues admission. **Cancel Track** stops the selected track. **Stop** ends the session and checkpoints unfinished songs after canceling outstanding jobs. At the deadline DJ Sync releases transfers still waiting for bytes and displays **Finishing active downloads** while progressing transfers finish.
- Use **Load Session** and **Resume** to reconnect to saved jobs. Resuming a stopped or expired session starts a new time window for unfinished tracks. A daemon restart can require a new search. An intact completed file in private staging can be recovered and verified. The backend can lose its remote queues and partial transfers when it restarts.
- Use **Review Upgrades** to inspect quality and alignment, then **Open Staging Folder** to audition the MP3. **Apply Upgrade** replaces the file at its existing path. **Rollback** restores the original from its byte-for-byte backup. Check cues, loops and beatgrids in Mixxx or Rekordbox before manually approving audio with alignment differences.
- Automatic application requires a verified spectral improvement, near-identical decoded length, the same sample rate and channel count, high waveform agreement and a supported MP3 tag layout. Same-path publication preserves ID3v2, ID3v1 and APEv2 tags, artwork and supported custom frames. Upgrades that require listening or checking alignment stay staged. Decoded audio and the converted MP3 are screened for cutoffs, including fake lossless, and a candidate must improve measured spectral extent by at least 500 Hz and meet the configured high-frequency threshold.
- DJ Sync shuts down the daemon it launched when the session ends or the app closes. An externally managed daemon stays running. If it uses the same Soulseek account as regular DJ Sync downloads, stop it through its own controls before starting those downloads. External job capacity and peer or server failures can affect transfers independently of the app's timers.
- Session checkpoints, staging and backups live in `Overnight Quality Upgrade/` under the per-user data directory. **Reports Folder** opens the directory containing the session's CSV and JSON reports. Sockseek 3.0.6 reports a free-slot flag, advertised speed and actual transfer bytes. Queue lengths, queue positions and completion estimates are unavailable through its daemon API. [Sockseek daemon API schema](https://raw.githubusercontent.com/fiso64/sockseek/v3.0.6/docs/openapi.json)

### Mixxx → Rekordbox Sync

Open **Mixxx → Rekordbox Sync** from the main window. The exporter finds the Mixxx 2.5 library on macOS and reads a SQLite backup of schema 39. **Choose…** also accepts a disposable Mixxx database. The app writes its own export history and XML. Mixxx and Rekordbox continue to manage their databases.

1. Choose one or more playlists or crates and an **XML output folder**. Select **Initial Export → Preview** and review the tracks, playlist order and warnings. The preview offers **Complete Mixxx library** after a five-track initial import and a cue-only follow-up have been confirmed.
2. Use the **Export** column to choose which changes to include. A playlist needs every new track it references and stays out of the XML if any member is missing or requires audio reconciliation. Repeated playlist entries retain their positions in the XML. Crates appear under **Mixxx Crates**, in track ID order.
3. Click **Generate XML**. The new folder contains `rekordbox.xml` and `import-notes.txt`. **Open XML Folder** opens that location. The default keeps paths to your original files. **Copy audio to export folder** puts new tracks under `Audio/<track ID>/`, preserving names, file bytes and metadata. The exporter verifies the copy before publication. Keep these folders in place if Rekordbox refers to their audio. Subsequent updates point to the exact path in the confirmed export. Use Rekordbox to prepare DJ devices. Audio transcoding is a possible future addition.
4. In Rekordbox 7, enable **rekordbox xml** under **Preferences → View → Layout → Media Browser**. Set **Preferences → Advanced → Database → rekordbox xml → Imported Library** to the generated XML and refresh the XML browser. Under **All Tracks**, select the tracks listed for Collection import in `import-notes.txt` and choose **Import To Collection**. For existing tracks, accept the metadata update prompt if shown. Import playlists separately and check their order and membership. If a revised playlist does not replace the existing one as intended, update the local playlist manually. [Rekordbox 7 manual](https://cdn.rekordbox.com/files/20260409151936/rekordbox7.214_manual_EN.pdf)
5. Keep **BPM/Grid** analysis deselected to preserve imported and corrected grids. If waveforms are missing, run waveform analysis with other options and keep **KEY** deselected when preserving the key. Check the actual Collection entries and choose **Mark Import Completed** only after all selected changes are verified. A canceled or partial import stays pending. Use **Recover Export** after an interrupted publication. **Discard Pending** is for XML you have never imported.

**Sync Changes** compares the current Mixxx selection to the last confirmed import. New tracks get the initial export fields. Existing-track XML carries the same location and ID, with hot cue additions and moves and the last confirmed values of other numbered slots. These updates omit `TEMPO` and unverified track tag changes. The pilot confirmed same-path cue additions and moves, including preservation of a manual grid with no `TEMPO`. The first run with this exporter should also check any cues that were created only in Rekordbox.

| Operation | Export behavior |
| --- | --- |
| Initial import | Title, artist, album, genre, BPM, key, fixed grid and hot cues are written. Initial BPM, key, hot cues and grid worked in the pilot. Ratings, colors, labels, main cue as a memory cue and saved loops use XML mappings that merit a Collection check. |
| Existing hot cue addition or move | The position and slot are included. Label and color changes are flagged for manual verification. |
| Cue deletion, changed memory cue or loop, renamed track, BPM, key and other track tag changes | Shown for review. Apply or verify these separately in Rekordbox. If a cue is deleted in Mixxx, check or remove it in Rekordbox after completing any cue update for the same track. |
| Changed grid | **Beatgrid Changed — Review Required**. Compare anchors and BPM in **Beatgrid Review**. **Approve Grid…** includes a fixed replacement only for the current export. Rekordbox may overwrite a correction, and replacement behavior still needs validation. |
| Moved, missing or replaced audio | Reconnect missing audio first. For a changed or moved path, use Rekordbox **Relocate** if needed and verify the single Collection entry, waveform, cues and grid. Then use **Reconcile Audio…** to record the path for future syncs. |
| Variable grid or unsupported markers | Review the warning. Variable-tempo grids are omitted because the pilot did not establish a faithful Rekordbox import. Mixxx intro, outro and jump markers are reported separately. |

**Beatgrid Review** also reports missing grids, atypical or inconsistent BPM, invalid timing and MP3 alignment uncertainty. Select a track to see its grid details, open its audio folder, or set **Unchecked**, **Needs Review** or **Manually Verified**. A subsequent grid, BPM or file change reopens review.

#### Verify with the five Bassline tracks

1. In Terminal, make a writable copy of the five-track fixture and an output folder. Keep this Terminal window open for step 5.

   ```bash
   pilot_dir="$(mktemp -d "$HOME/Music/Mixxx-RB-Verification.XXXXXX")"
   cp "$HOME/Music/Mixxx-RB-Pilot/mixxx-five.sqlite" "$pilot_dir/bassline.sqlite"
   chmod u+w "$pilot_dir/bassline.sqlite"
   mkdir "$pilot_dir/Exports"
   printf '%s\n' "$pilot_dir"
   ```

2. Open the feature branch's desktop app. In the sync window, choose that `bassline.sqlite` and its `Exports` folder. Select only **Bassline Pilot - Five Tracks**. Turn on **Copy audio to export folder** to keep this test separate from Collection entries that already refer to the original files. Choose **Initial Export → Preview**. Expect five new tracks and one new playlist. Generate the XML.
3. Back up the Rekordbox library. Disable Auto Analysis, BPM/Grid and automatic CUE Analysis. Follow the XML import steps above for only the five copied tracks and their playlist. Check the copied paths, order, BPM, keys and cue positions in **Collection**. On **Watch The Skank**, record Hot Cue A at about **13.930 s** and B at **96.216 s**. Generate any missing waveforms with BPM/Grid and KEY deselected. When satisfied, click **Mark Import Completed**.
4. On the copied **Watch The Skank** entry in Rekordbox, adjust the grid by a visible amount and record the new anchor and BPM. Keep Hot Cue B as a control.
5. Move A to **7 s** and add C at **10 s** on the disposable Mixxx copy in Terminal. The existing B stays at its original position.

   ```bash
   : "${pilot_dir:?Use the same Terminal window from step 1}"
   sqlite3 -bail "$pilot_dir/bassline.sqlite" <<'SQL'
   BEGIN;
   UPDATE cues SET position = 7 * 88200 WHERE track_id = 949 AND type = 1 AND hotcue = 0;
   INSERT INTO cues (track_id, type, position, length, hotcue, label, color)
   SELECT 949, 1, 10 * 88200, 0, 2, '', 16744448
   WHERE NOT EXISTS (SELECT 1 FROM cues WHERE track_id = 949 AND hotcue = 2);
   COMMIT;
   SQL
   ```

6. With the same playlist selected, choose **Sync Changes → Preview**. Expect **Watch The Skank** to show A moved and C added. Leave grid replacement unapproved and generate XML. Open it to verify that it contains one track with the same copied file URI, A at 7 s, B unchanged, C at 10 s and no `TEMPO`.
7. Load that XML, refresh the XML browser and reimport only **Watch The Skank** from **All Tracks**. Confirm the update if prompted. In Collection, check that the copied path still has one entry, A and C have the expected times, B is unchanged, and the manual grid and BPM are intact. Check any memory cues you want to retain. Mark the import complete only if these checks pass. If a check fails, keep the export pending and record the result. Stop here for the pilot.

### SoundCloud Workflow

Paste a public SoundCloud set URL into **YouTube Replacement Finder** and click **Scan**. Leave the track count blank to scan the entire set. The scan preserves playlist order, repeated occurrences, and unavailable entries. Public SoundCloud and YouTube discovery use yt-dlp. To include Spotify, enter your existing **Spotify Client ID** and sign in when prompted. A scan can run before Spotify is configured. Add the ID and choose **Resume Scan** to fill in Spotify results later.

The Finder shows the best confirmed equivalent on each platform, with its duration and confidence. Select an alternative in the list to see its duration and version, then use **Open Candidate** to inspect the platform link. A close duration is supporting evidence alongside artist, title, and version checks. Longer and shorter releases can appear as alternatives while the equivalent column shows **No Match**. **Search Paused** means that a provider request needs to be retried. **Resume Scan** keeps the existing results and uses the Finder’s cache and request limits. Spotify search availability depends on your app and account. [Spotify Web API migration guide](https://developer.spotify.com/documentation/web-api/tutorials/february-2026-migration-guide)

Use **Save Replacement Choice** to approve a match for local sync or **Keep Original** to retain the SoundCloud source. During an authorized download, DJ Sync can use a verified equivalent or explicitly approved longer version as the target of its normal Soulseek search. An approved YouTube upload can also serve as an audio fallback. Spotify supplies track metadata and catalog links. A short edit remains available for manual review and opening. DJ Sync preserves the SoundCloud track ID and URL, the platform match used, and the provider of the downloaded audio. A verified YouTube fallback with SoundCloud provenance can qualify for Overnight Quality Upgrade. Existing accepted files remain subject to the normal reuse and replacement rules. SoundCloud scans and choices are local operations.

The requested SoundCloud version remains the default target, even when appended into a YouTube-named folder. When no approved match supplies audio, DJ Sync searches Soulseek for the original version before falling back to the original SoundCloud URL with `-f "bestaudio/best" -x --audio-format mp3 --audio-quality 0 --keep-video`.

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
