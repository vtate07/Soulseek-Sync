# Soulseek DJ Sync — v1.3 handoff

**Date:** November 13, 2026  
**Platform:** macOS / Python 3  
**Status:** Merged single-file implementation; local conversion, reports, Smart Sync coordination, extended-check caching, and upgrade dispatch tested. Full live Soulseek run on the user's Mac has **not** been verified.

## Goal

Use playlist metadata or a single-song request to find the correct recording through Sockseek/Soulseek. Prefer credible lossless sources for 320 kbps MP3 output, preserve compatible DJ library paths, and report quality warnings, failed matches and alternate versions. YouTube and SoundCloud remain supported audio fallbacks.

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

1. **Download:** `lossless_searches` and `candidate_rank` are shared by the CLI download pipeline and Overnight scheduler. The plain artist/title query, its FLAC-keyword counterpart and the title-only query run within the existing search budget. The exact-share downloader uses verified paths and the existing timeouts; a ready native MP3 can outrank a heavily queued or very slow FLAC. Native lower-bitrate MP3 can qualify as a playable last resort under the existing quality policy.
2. **Processing:** The staged source and any generated MP3 use the shared read-only native analyzer. Confirmed failures stay outside the library, playable flagged Soulseek files publish with their warnings, and existing-library scans leave audio and tags in place.
3. **Extended versions:** Smart Sync checks eligible YouTube and Spotify tracks for explicitly labeled extended versions before falling back to the requested version. It checks artist, version identity, duration, codec and spectrum before publication or replacement. Existing originals are backed up. Check state lives in the persistent SQLite database.
4. **Review:** Print and save failed downloads, audio flags, uncertain extended matches and unconfirmed YouTube playlist entries. Latest CSV is `DJ Sync Reports/smart_sync_latest.csv`; PNGs live in `DJ Sync Reports/Spectrograms/`.

**Limitations:** Spectral measurements can flag filtering consistent with lossy ancestry, and can miss transcodes with retained broadband energy. Coverage results may need manual confirmation. Automatic extended upgrades are version changes and require care with existing DJ grids and cues. Use downloads you are authorized to obtain.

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

## Native audio quality

`analyze_audio` in `soulseek_dj_sync.py` is the shared entry point. `audio_quality.py` performs strict full-stream float PCM decoding, length checks and per-channel peak/clipping measurement. `spectrum_cutoff.py` computes both cutoff evidence and a high-band ratio from the same sampled FFTs. Rendering is an on-demand diagnostic. It is no longer a dependency for admitting an audio file.

Strict MP3 decode errors get a separate normal-tolerance pass. Raw cache and CSV results preserve the strict diagnostics, the recovered sample count, and the ungrouped error diagnostics summarized as packet events. Only bounded, recognized errors with independent length confirmation yield Review. These candidates rank as last resort and enter the existing upgrade queue. A proposed upgrade must itself decode strictly and pass the existing quality and timing comparison.

The `audio_measurements` table is keyed by device, inode, size, mtime, ctime and analyzer version. Bump the version when raw measurements or their interpretation changes incompatibly. Transfer-specific expectations and the high-band policy are evaluated after cache lookup. Confirmed native-header truncation is distinct from an uncertain estimate or expected-track mismatch. Unreadable tools or interrupted analysis should not be cached as clean results.

The `audio_review_queue` is a legacy recovery path. Matching ready entries are revalidated and can publish on rerun. New REVIEW files publish through bounded candidate ranking. `published_audio_quality` stores the source and prepared measurements and the last-resort flag by path and file identity. The same 19.5 kHz policy evaluates cached measurements and new downloads.

`pcm_quality_references` stores decoded PCM hashes for scanned low-bitrate MP3s. A corroborating lossless match requires matching sample rate, channels, frame count, and full normalized PCM. Cutoff evidence alone remains advisory.

Overnight puts last-resort and substantial-warning Soulseek files ahead of legacy YouTube fallback upgrades. Candidate and existing-file measurements must demonstrate improvement, and compatible waveform alignment is required for a same-path upgrade. An uncertain comparison stays available for review when bounded search ends. The events table retains historical labels for compatibility.

Duplicate review reads matching titles, file metadata and past quality events. It hashes equal-sized candidates to identify byte-identical contents. Confirmed selections use the macOS Trash API and are rechecked against their scanned file identities. Moving every file in a group requires explicit approval in the confirmation dialog.

Transfer history is stored as nullable columns in SQLite `events`. Soulseek timing comes from local command and progress events. The yt-dlp command duration includes extraction, with separate transfer time and speed when the downloader reports them. Smart Sync and Overnight export timing in CSV. Historical rows keep their unrecorded fields blank.

The read-only comparison on November 24, 2026 returned 18 eligible shares, including 15 FLACs, for ISOxo’s “MOLLY TALK” under both the previous and updated searches. The updated artist/title query found 15 shares and the FLAC-keyword query brought its total to 18. Riordan’s “WGTF? (Extended Mix)” returned 34 eligible shares, including one FLAC, under both searches. Some attempts timed out before retrying. These two tracks established comparable final coverage. The offline regression fixture verifies the separate case where the old MP3-first stop missed an available FLAC.

See the README for the GUI and the companion CSV contract. The Mixxx exporter can consume the report without accessing the quality database or adding quality fields to cue and beatgrid XML. Run `python3 -m unittest test_audio_quality test_spectrum_cutoff` for synthetic fixtures and `python3 -m unittest discover` for the full suite.
