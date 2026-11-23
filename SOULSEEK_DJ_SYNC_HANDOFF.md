# Soulseek DJ Sync — v1.3 handoff

**Date:** November 13, 2026  
**Platform:** macOS / Python 3  
**Status:** Merged single-file implementation; local conversion, reports, Smart Sync coordination, extended-check caching, and upgrade dispatch tested. Full live Soulseek run on the user's Mac has **not** been verified.

## Goal

Use YouTube playlists as a song list, find authorized audio files through Sockseek/Soulseek, prefer FLAC or PCM WAV and convert to MP3 320 kbps for Mixxx/Serato/Rekordbox. Accept already-320 MP3s, reject substantially lower-quality MP3s, create FFmpeg spectrogram PNGs, flag uncertain spectra and failed matches, check for longer extended/12-inch mixes, and end Smart Sync with a practical manual-review report. Avoid silently substituting the wrong remix. The user deliberately abandoned the SoundCloud/Go+ workflow.

## Paths and required files

```text
/Users/valtate/Music/
├── Soulseek-DJ-Sync/
│   ├── soulseek_dj_sync.py            # ALL Python functionality, including Smart Sync and extended upgrades
│   ├── run_dj_sync.command            # Double-click full Smart Sync
│   ├── DJ Sync Reports/              # CSVs, checklists, Spectrograms/; created automatically
│   ├── SOULSEEK_DJ_SYNC_HANDOFF.md    # This handoff (optional)
│   └── SOULSEEK_DJ_SYNC_README.md     # Usage notes (optional)
└── Updated Mixxx/                    # Finished MP3 320 files, often playlist subfolders
    └── MN mix/
        ├── _index.csv                # Sockseek history — do not delete
        └── *.mp3
```

Persistent files outside the project:

- `~/Library/Application Support/Soulseek DJ Sync/config.json` — playlist settings and preferences.
- `~/Library/Application Support/Soulseek DJ Sync/quality.sqlite3` — quality log and extended-check cache.
- `~/.config/sockseek/sockseek.conf` — account information; do not copy into project or share.
- `~/Music/DJ Sync Review/` — rejected/unsuitable files.
- `~/Music/DJ Sync Backups/Extended Mixes/` — original MP3s saved before automatic extended upgrades.
- The existing Sockseek executable is `~/Downloads/sockseek_3.0.6_osx-arm64/sockseek`, or use an executable on PATH.

**Report relocation for v1.3:** `REPORT_DIR` is based on the script's location, `Path(__file__).resolve().parent / 'DJ Sync Reports'`. CSVs, playlist coverage checks and `Spectrograms/` all go there. Old reports in `~/Music/DJ Sync Reports/` are not automatically deleted or moved. If desired, merge/move them into the project reports folder manually in Finder, avoiding overwrites.

## Two required code files; old modules are removable

v1.2 used `soulseek_dj_sync.py`, `smart_sync.py`, `extended_mix_upgrader.py`, and `run_dj_sync.command`.

v1.3 consolidates all Python logic into **one** `soulseek_dj_sync.py`, retaining the command-line modes, internal callbacks, Smart Sync phases and extended-mix checks. The launcher still finds the Python script beside itself. **After checking v1.3 launches correctly**, the old `smart_sync.py` and `extended_mix_upgrader.py` are safe to delete. Do not delete the main Python script or launcher.

## Commands

Double-click `run_dj_sync.command`, or:

```bash
# Full Smart Sync — all saved playlists
python3 "$HOME/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py" smart

# First 3 tracks per playlist for a safe test
python3 "$HOME/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py" smart --limit 3

# Same sync, but do not replace tracks with extended versions
python3 "$HOME/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py" smart --no-upgrade

# One playlist
python3 "$HOME/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py" smart --playlist "MN mix"

# Menu for playlist management and individual song downloads
python3 "$HOME/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py"

# Specific song (YouTube used for metadata only)
python3 "$HOME/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py" song "Artist - Track Title"

# Check for extended versions without replacement
python3 "$HOME/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py" extended --limit 5

# Verify existing local audio and produce spectrograms
python3 "$HOME/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py" scan "$HOME/Music/Updated Mixxx"
```

## Smart Sync phases and policies

1. **Download:** Sockseek reads YouTube playlist metadata and searches Soulseek. Existing indexes prevent repeat downloads. Sources restricted to FLAC, PCM WAV and MP3; 44.1/48 kHz, at most 24 bit for lossless; low-bitrate MP3s are rejected. 320 kbps MP3 is the output target. Actual source quality cannot be established from the file extension.
2. **Processing:** A Sockseek on-complete callback verifies codec/rate/duration, builds an FFmpeg full-track spectrogram, computes a heuristic high-frequency activity ratio, then converts FLAC/WAV to LAME MP3 320 kbps or preserves already-320 MP3s. Lossless originals are removed after verified conversion unless the user selected *keep lossless*. Poor encodes are relocated to `DJ Sync Review/`.
3. **Extended versions:** After playlist downloads complete, the script searches longer tracks labeled extended/12-inch/full-length without applying the original YouTube duration filter. It checks artist, version identity, duration, codec and spectrum; only strong matches may replace the original MP3. Existing originals are backed up. A 14-day check cache minimizes repeat network searches; it lives in the persistent SQLite database.
4. **Review:** Print and save failed downloads, audio flags, uncertain extended matches and unconfirmed YouTube playlist entries. Latest CSV is `DJ Sync Reports/smart_sync_latest.csv`; PNGs live in `DJ Sync Reports/Spectrograms/`.

**Limitations:** The automated spectrum check is a heuristic, not Spek itself and not proof of an authentic lossless master. A 320 kbps MP3 can be transcoded from poorer material. The playlist coverage report is intentionally conservative; `UNCONFIRMED` is not proof that a file is missing. Artist names extracted from YouTube may be wrong. Extended upgrades may invalidate previously analyzed BPM grids and hot cues in DJ software. Check the music before live DJ sets. Use downloads you are authorized to obtain.

## Requirements and tests

Requires `python3`, `ffmpeg`, `ffprobe`, `yt-dlp` (for YouTube metadata only), Sockseek 3.x and a Soulseek account. Credentials stay in the separate Sockseek configuration.

**Offline verification performed for v1.3:** Python compilation, CLI `--help`, FLAC-to-MP3 320 conversion and validation, spectrogram PNG saved under the project reports folder, SQLite events, mocked Smart Sync run, terminal/CSV report, extended-search cache preventing redundant checks, and mocked extended-upgrade dispatch. Live Soulseek searching and transfer remain to be verified on the Mac.

### Install/upgrade

Extract `Soulseek-DJ-Sync-v1.3-Single-File.zip` to `~/Music/` to update `~/Music/Soulseek-DJ-Sync/` in place. This should not touch existing library files, Sockseek indexes, account config or SQLite database. Then test:

```bash
python3 "$HOME/Music/Soulseek-DJ-Sync/soulseek_dj_sync.py" --help
```

Only after confirming it works, optionally delete the two old helper scripts (`smart_sync.py`, `extended_mix_upgrader.py`). New report output is automatically rooted inside the project folder.

## SoundCloud cross-platform matching

`soundcloud_support.py` validates public sources and returns ordered playlist occurrences. `soundcloud_matches.py` adds the SoundCloud scan to the existing Finder plan and cache. It uses the shared artist, title, and named-version checks in `youtube_extended.py`, its yt-dlp request budget, and the Spotify PKCE flow and catalog search in `spotify_source.py`. Scan JSON stores metadata and local choices. OAuth credentials stay in the Spotify session and are never saved in the scan.

Each platform records search completion separately. Interrupted or rate-limited searches retain the other provider’s results. Local sync rechecks approved equivalents and longer versions against the current SoundCloud identity before using them. The audit keeps the original SoundCloud URL and track ID, stores the match URL in the credits payload, and records audio provenance separately. The normal quality verification and Overnight eligibility rules then apply to the resulting file.

## Scan progress and playlist destinations

The Finder uses its existing worker queue. YouTube, Spotify, and SoundCloud scans report the track position and total once the metadata snapshot is available. Tk animates the progress bar independently of requests. Completed rows are checkpointed in the plan. Cancellation and provider pauses leave the plan available for **Resume Scan**.

**Playlist URL** passes an unsaved source to the existing `playlist` worker command. The default uses the library settings. The custom option passes `--output-dir` and `--custom-destination`, validates the exact directory in the GUI and worker, and remembers the path in `last_custom_playlist_folder`. Spotify uses its existing read-only PKCE importer and feeds identity and duration into the shared download and quality pipeline.

Destination-specific selection keys still record verified files per source and folder. The audit records `source_playlist_url` and marks files published to a direct custom destination. Overnight reads that flag from live history or the exported quality audit. The Spotify track ID remains associated with a verified YouTube fallback. Track-level publication uses staging in the destination filesystem and preserves files claimed by another download.

## Overnight Quality Upgrade

Open the desktop window from the main GUI. The README covers automatic daemon startup, runtime settings and the review workflow. [Start a session](SOULSEEK_DJ_SYNC_README.md#start-a-session)

- `overnight_audio.py` reads YouTube fallback provenance from the quality audit and playlist selections. It uses the shared Soulseek matcher and existing audio screening, verifies transfer integrity and requires a measurable spectral improvement.
- `overnight_backend.py` submits search and exact-share download jobs to Sockseek 3.0.6 on loopback. It discovers the executable through the shared runtime, uses Sockseek's existing account configuration and cleans up its own child process. Sockseek initializes the account on the first search. DJ Sync checks the API before issuing any request and captures sanitized startup and authentication diagnostics. Per-job options raise Sockseek's stale-transfer limit so the app's first-byte and inactivity timers govern normal waiting and progress. [Sockseek daemon API schema](https://raw.githubusercontent.com/fiso64/sockseek/v3.0.6/docs/openapi.json)
- `overnight_upgrade.py` admits independent songs and checkpoints submission intent, known job identifiers, attempted and rejected shares, and staged or applied upgrades in SQLite. It reconciles lost replies against the source search workflow and uses daemon identity to detect stale job IDs after a restart. Version 1 checkpoints are read on demand. Legacy database tables and saved reports stay on disk.
- `overnight_library.py` handles waveform alignment, same-path MP3 publication, raw tag and artwork preservation, and rollback. File hashes and the publication journal protect recovery if a file replacement completed before the audit was written.
- `overnight_gui.py` queues commands on a background controller and updates Tk from snapshots on the GUI thread. The four runtime settings use the main app's settings file. Each active session also persists its current configuration, safety selection and deadline. An advisory lock limits the app-data directory to one overnight controller.
- The report directory contains CSV track summaries and JSON with candidate attempts, verification outcomes and remaining work. Keep the SQLite checkpoints, staging and backups together when moving app data.

Run `python3 -m unittest test_overnight_upgrade test_overnight_backend test_overnight_library` for focused checks or `python3 -m unittest discover` for the full regression suite. The real-daemon check uses Sockseek's offline mock-files mode with temporary WAVs and a loopback port. The other tests use simulated clocks, job snapshots and synthetic FFmpeg audio.

## Mixxx → Rekordbox Sync

The desktop entry point is in `soulseek_dj_gui.py`. `mixxx_gui.py` uses the existing Tk controls, config file and platform folder opener. The window runs snapshot, preview, export and import bookkeeping on a worker thread. The pilot is Mixxx 2.5.6 with schema 39 and Rekordbox 7 on macOS. The manual gate is documented in the README. [Five-track verification](SOULSEEK_DJ_SYNC_README.md#verify-with-the-five-bassline-tracks)

- `mixxx_library.py` discovers the Mac App Store container or installed Mixxx settings directory, then snapshots via SQLite's backup API from a read-only URI. It joins `library.location` to `track_locations.id`, keeps missing paths for reporting, and preserves visible playlist membership and order. Mixxx playlist rows can repeat tracks. Crates have no stored sequence.
- `mixxx_metadata.py` normalizes XML values and retains the Mixxx time origin. Schema 39 positions and lengths are interleaved engine samples, so cues use `position / (2 × sample rate)` and loops end at `(position + length) / (2 × sample rate)`. Fixed grid anchors are sample frames divided by sample rate, including negative anchors. The fixed grid carries BPM and one anchor. XML assumes beat 1 in 4/4 since the source does not encode meter or downbeat index. The old CoreAudio heuristic added roughly 11 ms to the Bassline MP3 cues but left grid times alone. The other exporter mixed milliseconds and seconds for some files. The app uses zero compensation for both positions while the Rekordbox decoder difference is uncalibrated. MP3 timing and musical downbeats remain listening checks. [Mixxx cue storage](https://raw.githubusercontent.com/mixxxdj/mixxx/2.5.6/src/library/dao/cuedao.cpp), [Mixxx grid storage](https://raw.githubusercontent.com/mixxxdj/mixxx/2.5.6/src/track/beats.cpp)
- `mixxx_changes.py` compares normalized source fields separately from the last confirmed target URI and ordered playlist memberships. Identity uses the Mixxx row and date, exact or resolved path, filesystem identity and sampled content corroboration for possible moves. Matching timestamps alone is insufficient. The file signature uses identity, size, nanosecond change/modify times and bounded reads at the beginning, middle and end. A changed stat signature at the same path is conservatively held even when the sampled bytes match. Ambiguous paths, replacements and relocations need review. Full audio digests are limited to copy verification.
- `rekordbox_xml.py` writes and validates the Rekordbox XML structure, IDs, playlist keys and local audio paths. `mixxx_sync.py` builds the export plan, optionally copies new audio with macOS metadata preservation, verifies paths and bytes, and publishes the staged export by directory rename. The XML format and the pilot evidence guided an independent implementation. It incorporates no third-party exporter code. [Rekordbox XML specification](https://cdn.rekordbox.com/files/20200410160904/xml_format_list.pdf)
- `mixxx_manifest.py` stores versioned history at `~/Library/Application Support/Soulseek DJ Sync/Mixxx Rekordbox Sync/manifest.sqlite3` on macOS. Each Mixxx database path has its own profile. The receipt records prepared, pending, confirmed and discarded exports. Only user confirmation advances the selected import changes. A staged receipt recovers a completed directory rename or publishes the validated staged directory when it still exists. A hidden staging folder left by an interruption before receipt creation has no published XML and can be removed once the process has stopped. Preserve the manifest and audio-copy folders for continued sync.
- A cue-only update for an existing track retains its last confirmed path and hot cue slots and omits `TEMPO`. It also omits track tags that have no verified independent update behavior. The manual pilot tested an XML with unchanged tags present and no `TEMPO`. The app emits a smaller payload, so check that shape on the five tracks before using it more broadly. Cue removal, metadata replacement, existing-loop changes, local playlist replacement, and explicit grid replacement are manual checks. A track imported by another tool is outside this manifest until the user establishes an import baseline.
- Beatgrid review persists user decisions against the grid, BPM and file signature. An optional future offline checker could compare decoded transient onsets with the proposed grid at several windows and abstain on weak or ambiguous tracks. Validate offsets and drift against annotated PCM and MP3 controls before scoring. An onset checker would not establish a musical downbeat or the Rekordbox decoder's time origin on its own.

Run `python3 -m unittest test_mixxx_rekordbox` for targeted tests or `python3 -m unittest discover` for all application regressions. The suite uses temporary databases and audio fixtures. The Bassline comparison uses the five-track pilot in `~/Music/Mixxx-RB-Pilot` or the directory set by `MIXXX_RB_PILOT`. It checks a disposable database against the validated initial and no-`TEMPO` reference XML.
