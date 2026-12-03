"""Offline credit-aware search and provenance regressions; no user state or tools."""

import contextlib
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import soulseek_dj_sync as sync
from quality_test_support import stub_media


class CreditSearchTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(
            prefix="dj-credit-search-"))).resolve()
        self.output = self.root / "library"
        self.output.mkdir()
        self.item = {"id": "abcdefghijk", "uri": "text:offline", "artist": "Alpha & Bravo feat. Guest",
                     "artists": ["Alpha", "Bravo"], "featured_artists": ["Guest"],
                     "title": "Northern Lights (feat. Guest)", "seconds": 200}
        self.playlist = {"name": "Offline", "url": "playlist:offline"}
        self.cfg = {"output_dir": str(self.output), "keep_lossless_sources": False,
                    "playlists": [self.playlist]}
        self.metadata = {"codec": "mp3", "kbps": 320, "sample_rate": 44100,
                         "bit_depth": 0, "channels": 2, "duration": 200}
        for name, value in {"HOME": self.root / "home", "DATA": self.root / "data",
                            "DATABASE": self.root / "data" / "quality.sqlite3",
                            "CONFIG_FILE": self.root / "data" / "config.json",
                            "DEST": self.output, "REPORT_DIR": self.root / "reports",
                            "REVIEW_DIR": self.root / "review"}.items():
            self.stack.enter_context(patch.object(sync, name, value))
        sync.HOME.mkdir()
        self.stack.enter_context(patch.dict(os.environ, {
            "HOME": str(sync.HOME), "XDG_CONFIG_HOME": str(sync.HOME / "config"),
            "XDG_CACHE_HOME": str(sync.HOME / "cache"), "TMPDIR": str(self.root)}))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        for name, kwargs in {"config_load": {"return_value": self.cfg},
                             "need_tools": {}, "find_sockseek": {"return_value": "offline-sockseek"},
                             "pace_search": {}, "probe": {"return_value": self.metadata},
                             "tags": {"return_value": {}}}.items():
            self.stack.enter_context(patch.object(sync, name, **kwargs))
        self.stack.enter_context(patch.object(sync, "UNRESPONSIVE_USERS", set()))
        self.stack.enter_context(patch.object(subprocess, "run",
            side_effect=AssertionError("Real subprocess/GUI forbidden")))
        for name in ("create_connection", "getaddrinfo"):
            self.stack.enter_context(patch.object(socket, name,
                side_effect=AssertionError("Network forbidden")))
        for name in ("connect", "connect_ex"):
            self.stack.enter_context(patch.object(socket.socket, name,
                side_effect=AssertionError("Network forbidden")))
        stub_media(self.stack)
        sync.ensure_tables()

    def candidate(self, name, *, folder="Music", username="Peer", seconds=200, structured=True):
        share = folder + "/" + name
        kwargs = {"username": username, "share_path": share} if structured else {}
        return sync.Candidate(seconds, username + "/" + share, name, Path(name).suffix,
                              "offline query", **kwargs)

    def rows(self, names, seconds):
        return json.dumps([{"User": {"Username": "Peer"}, "File": {
            "Filename": "Music/" + name, "Length": seconds, "Bitrate": 320,
            "SampleRate": 44100}} for name in names])

    def search_runner(self, outputs):
        commands = []

        def runner(cmd, **kwargs):
            commands.append(cmd)
            names = outputs[len(commands) - 1] if len(commands) <= len(outputs) else []
            seconds = 300 if "extended" in cmd[1] or "12 inch" in cmd[1] or "full length" in cmd[1] else 200
            return subprocess.CompletedProcess(cmd, 0, self.rows(names, seconds), "")

        return runner, commands

    def video(self, ident="video000001", *, artist="Bravo", artists=None, title="Northern Lights"):
        return {"id": ident, "uri": "https://www.youtube.com/watch?v=" + ident,
                "artist": artist, "artists": artists or [artist],
                "featured_artists": [], "title": title, "seconds": 200}

    def test_normal_query_budget_uses_core_then_named_remix_and_title_only(self):
        item = {**self.item, "artist": "Alpha & Bravo & Charlie & Delta feat. Guest",
                "artists": ["Alpha", "Bravo", "Charlie", "Delta"],
                "title": "Northern Lights (feat. Guest) (Named Remix)"}
        queries = sync.artist_searches(item)
        self.assertEqual(queries, ["alpha northern lights", "alpha northern lights named remix",
                                   "bravo northern lights", "northern lights"])
        self.assertEqual(len(set(queries)), 4)

    def test_extended_query_budget_includes_alternate_version_and_title_only(self):
        item = {**self.item, "artist": "Alpha & Bravo & Charlie & Delta feat. Guest",
                "artists": ["Alpha", "Bravo", "Charlie", "Delta"],
                "title": "Northern Lights (feat. Guest) (Named Remix)"}
        expected = [f"{artist} northern lights extended" for artist in
                    ["alpha", "bravo", "charlie", sync.nrm(item["artist"])]]
        expected += ["alpha northern lights 12 inch", "northern lights"]
        self.assertEqual(sync.artist_searches(item, extended=True), expected)

    def test_extended_bravo_query_finds_bravo_only_file_after_bad_alpha_result(self):
        runner, commands = self.search_runner([["Alpha - Unrelated Song (Extended Mix).mp3"], [], [],
                                               ["Bravo - Northern Lights (Extended Mix).mp3"]])
        candidates, _ = sync.search_extended_candidates(self.item, runner=runner)
        self.assertEqual([c.filename for c in candidates], ["Bravo - Northern Lights (Extended Mix).mp3"])
        self.assertEqual([c[1] for c in commands], ["alpha northern lights extended", "alpha northern lights extended flac",
                                                  "northern lights",
                                                  "bravo northern lights extended"])

    def test_normal_short_queries_find_bravo_without_backend_duration_filter(self):
        runner, commands = self.search_runner([["Alpha - Unrelated Song.mp3"], [], [],
                                               ["Bravo - Northern Lights.mp3"]])
        candidates = sync.search_normal_candidates(self.item, runner=runner)
        self.assertEqual([c.filename for c in candidates], ["Bravo - Northern Lights.mp3"])
        self.assertEqual([c[1] for c in commands], ["alpha northern lights", "alpha northern lights flac",
                                                  "northern lights", "bravo northern lights"])
        self.assertTrue(all("--length-tol=-1" in cmd for cmd in commands))

    def test_search_exhaustion_obeys_normal_and_extended_budgets(self):
        item = {**self.item, "artists": ["Alpha", "Bravo", "Charlie", "Delta"],
                "artist": "Alpha & Bravo & Charlie & Delta feat. Guest"}
        for extended, budget in ((False, 4), (True, 6)):
            with self.subTest(extended=extended):
                runner, commands = self.search_runner([])
                if extended:
                    self.assertEqual(sync.search_extended_candidates(item, runner=runner)[0], [])
                else:
                    self.assertEqual(sync.search_normal_candidates(item, runner=runner), [])
                self.assertEqual(len(commands), budget)
                self.assertEqual(len({cmd[1] for cmd in commands}), budget)
                self.assertEqual(commands[2][1], "northern lights")

    def test_strong_lossless_with_unknown_queue_is_compared_and_ranked_first(self):
        for extended in (False, True):
            with self.subTest(extended=extended):
                suffix = " (Extended Mix)" if extended else ""
                runner, commands = self.search_runner([
                    ["Alpha - Northern Lights" + suffix + ".flac"],
                    ["Bravo - Northern Lights" + suffix + ".mp3"]])
                result = (sync.search_extended_candidates(self.item, runner=runner)[0] if extended
                          else sync.search_normal_candidates(self.item, runner=runner))
                self.assertEqual([c.extension for c in result], [".flac", ".mp3"])
                self.assertEqual(len(commands), 3)

    def test_reordered_primary_and_missing_feature_are_safe(self):
        for prefix in ("Bravo", "Bravo & Alpha", "Bravo, Alpha", "Alpha feat. Guest"):
            with self.subTest(prefix=prefix):
                issue, score = sync.assess(self.item, self.candidate(prefix + " - Northern Lights.mp3"),
                                           require_extended=False)
                self.assertEqual(issue, "")
                self.assertGreaterEqual(score, 0.83)

    def test_featured_only_and_explicit_feature_conflicts_are_rejected(self):
        for name, folder in (("Guest - Northern Lights.mp3", "Guest"),
                             ("Northern Lights.mp3", "Guest"),
                             ("Alpha feat. Stranger - Northern Lights.mp3", "Alpha"),
                             ("Alpha - Northern Lights (ft. Stranger).mp3", "Alpha")):
            with self.subTest(name=name):
                self.assertTrue(sync.assess(self.item, self.candidate(name, folder=folder),
                                            require_extended=False)[0])

    def test_folder_only_evidence_requires_exact_cleaned_normalized_title(self):
        for name, safe in (("Northern Lights.mp3", True), ("01 Northern Lights.mp3", True),
                           ("Wrong - Northern Lights.mp3", False),
                           ("Northern Lights Tonight.mp3", False)):
            with self.subTest(name=name):
                issue, _ = sync.assess(self.item, self.candidate(name, folder="Music/Bravo/Album"),
                                       require_extended=False)
                self.assertEqual(not bool(issue), safe)

    def test_username_never_proves_artist_in_structured_or_legacy_candidates(self):
        for structured in (False, True):
            for username in ("Alpha", "Alpha & Bravo feat. Guest"):
                with self.subTest(structured=structured, username=username):
                    candidate = self.candidate("Northern Lights.mp3", username=username,
                                               structured=structured)
                    self.assertTrue(sync.assess(self.item, candidate, require_extended=False)[0])

    def test_named_remixer_must_be_in_actual_candidate_title_not_path_or_user(self):
        item = {**self.item, "title": "Northern Lights (Named Remix)"}
        for folder, username in (("Music/Named Remix/Bravo", "Peer"), ("Music/Bravo", "Named")):
            with self.subTest(folder=folder, username=username):
                candidate = self.candidate("Bravo - Northern Lights (Remix).mp3",
                                           folder=folder, username=username)
                self.assertTrue(sync.assess(item, candidate, require_extended=False)[0])
        candidate = self.candidate("Bravo - Northern Lights (Named Remix).mp3")
        self.assertEqual(sync.assess(item, candidate, require_extended=False)[0], "")

    def test_playlist_metadata_preserves_primary_list_full_credit_and_feature_title(self):
        entry = {"id": "abcdefghijk", "artist": self.item["artist"],
                 "artists": ["Alpha", "Bravo", "Guest"], "featured_artists": ["Guest"],
                 "track": self.item["title"], "duration": 200}
        item = sync.playlist_track(entry)
        self.assertEqual(item["artist"], self.item["artist"])
        self.assertEqual(item["artists"], ["Alpha", "Bravo"])
        self.assertEqual(item["featured_artists"], ["Guest"])
        self.assertEqual(item["title"], self.item["title"])

    def test_fetched_metadata_preserves_structured_collaboration_and_named_mix(self):
        data = {"artists": ["Alpha", "Bravo"], "artist": "Alpha & Bravo feat. Guest",
                "featured_artists": ["Guest"], "track": "Northern Lights (feat. Guest)",
                "title": "Alpha & Bravo feat. Guest - Northern Lights (feat. Guest) (Named Remix)",
                "duration": 200}
        commands = []

        def runner(cmd, **kwargs):
            commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(data), "")

        item = sync.playlist_track({"id": "abcdefghijk"}, runner=runner)
        self.assertEqual(item["artists"], ["Alpha", "Bravo"])
        self.assertEqual(item["artist"], data["artist"])
        self.assertEqual(item["featured_artists"], ["Guest"])
        self.assertEqual(item["title"], "Northern Lights (feat. Guest) (Named Remix)")
        self.assertEqual(len(commands), 1)
        self.assertIn("--skip-download", commands[0])

    def test_text_artist_punctuation_is_not_blindly_split(self):
        for artist in ("Earth, Wind & Fire", "Tyler, The Creator", "X & Ivy"):
            with self.subTest(artist=artist):
                item = {**self.item, "artist": artist + " feat. Guest"}
                item.pop("artists")
                queries = sync.artist_searches(item)
                self.assertEqual(queries, [sync.nrm(artist) + " northern lights", "northern lights"])
                with patch.object(sync, "extended_first_playlist", return_value=(0, [])) as pipeline, \
                        patch.object(sync, "export_report"), patch.object(sync, "print_summary"):
                    sync.single_run(artist + " feat. Guest - Northern Lights", output_dir=self.output)
                parsed = pipeline.call_args.kwargs["tracks"][0]
                self.assertEqual(parsed["artist"], artist + " feat. Guest")
                self.assertEqual(parsed["artists"], [artist])
                self.assertEqual(parsed["featured_artists"], ["Guest"])

    def test_youtube_structured_video_primary_intersection_accepts_full_collaboration(self):
        video = self.video(artist="Bravo & Charlie", artists=["Bravo", "Charlie"])

        def runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"entries": [{"id": video["id"]}]}), "")

        with patch.object(sync, "playlist_track", return_value=video):
            found = sync.youtube_source_for(self.item, runner=runner)
        self.assertEqual(found["uri"], video["uri"])
        self.assertEqual(found["artists"], self.item["artists"])

    def test_youtube_wrong_artist_featured_only_wrong_title_or_remix_rejected(self):
        videos = [self.video(artist="Stranger"), self.video(artist="Guest"),
                  self.video(artist="Bravo", title="Unrelated Song"),
                  self.video(artist="Bravo", title="Northern Lights (Other Remix)")]
        for video in videos:
            with self.subTest(video=video):
                def runner(cmd, **kwargs):
                    return subprocess.CompletedProcess(cmd, 0,
                        json.dumps({"entries": [{"id": video["id"]}]}), "")

                with patch.object(sync, "playlist_track", return_value=video), self.assertRaises(RuntimeError):
                    sync.youtube_source_for(self.item, runner=runner)

    def test_youtube_second_short_query_and_five_unique_resolution_budget(self):
        commands, resolved = [], []
        first = ["video000001", "video000002", "video000003", "video000004"]
        second = ["video000001", "video000004", "video000005", "video000006"]

        def runner(cmd, **kwargs):
            commands.append(cmd)
            ids = first if len(commands) == 1 else second
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"entries": [{"id": i} for i in ids]}), "")

        def metadata(entry, **kwargs):
            resolved.append(entry["id"])
            return self.video(entry["id"], artist="Stranger")

        with patch.object(sync, "playlist_track", side_effect=metadata), self.assertRaises(RuntimeError):
            sync.youtube_source_for(self.item, runner=runner)
        self.assertEqual(len(commands), 2)
        self.assertEqual([c[-1].partition(":")[2] for c in commands],
                         ["Alpha - Northern Lights", "Bravo - Northern Lights"])
        self.assertEqual(resolved, first[:3] + second[1:3])
        self.assertEqual(len(resolved), len(set(resolved)))

    def test_youtube_second_artist_query_can_resolve_safe_video(self):
        commands = []
        video = self.video()

        def runner(cmd, **kwargs):
            commands.append(cmd)
            entries = [] if len(commands) == 1 else [{"id": video["id"]}]
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"entries": entries}), "")

        with patch.object(sync, "playlist_track", return_value=video):
            self.assertEqual(sync.youtube_source_for(self.item, runner=runner)["uri"], video["uri"])
        self.assertEqual(len(commands), 2)

    def test_original_youtube_url_bypasses_fallback_lookup(self):
        item = {**self.item, "uri": "https://www.youtube.com/watch?v=abcdefghijk",
                "youtube_title": "Alpha - Northern Lights (Official Audio)"}
        self.assertEqual(sync.youtube_source_for(item), item)

    def test_credits_json_record_selection_and_library_preserve_roles(self):
        payload = sync.credits_payload(self.item)
        decoded = json.loads(payload)
        self.assertEqual(decoded["artists"], self.item["artists"])
        self.assertEqual(decoded["featured_artists"], self.item["featured_artists"])
        self.assertEqual(decoded["artist"], self.item["artist"])
        self.assertEqual(sync.credit_info(decoded).full, self.item['artist'])
        path = self.output / "Alpha - Northern Lights.mp3"
        path.write_bytes(b"offline audio")
        sync.record(source_artist=self.item["artist"], source_title=self.item["title"],
                    output_file=str(path), status="PASS_BASIC_SCREEN", credits_json=payload)
        sync.remember_selection(self.playlist, self.item, path, "normal", True)
        with sync.db() as cx:
            event = cx.execute("SELECT credits_json FROM events").fetchone()
            selection = cx.execute("SELECT e.credits_json FROM playlist_selections s "
                                   "JOIN events e ON e.output_file=s.output_file "
                                   "WHERE e.credits_json IS NOT NULL ORDER BY e.id DESC LIMIT 1").fetchone()
        self.assertEqual(json.loads(event["credits_json"]), decoded)
        self.assertEqual(json.loads(selection["credits_json"]), decoded)
        found = sync.library_entries(self.output)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["artists"], self.item["artists"])
        self.assertEqual(found[0]["featured_artists"], self.item["featured_artists"])

        def runner(cmd, **kwargs):
            stage = Path(cmd[cmd.index("--output-dir") + 1])
            (stage / "Bravo - Northern Lights.mp3").write_bytes(b"new offline audio")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        destination = self.output / "published.mp3"
        with patch.object(sync, "handle_audio", wraps=sync.handle_audio) as handle:
            sync.download_playlist_track(self.playlist, self.item, "slsk://Peer/Music/song.mp3",
                destination, runner=runner, extended_candidate=False)
        self.assertEqual(json.loads(handle.call_args.kwargs["credits_json"]), decoded)
        with sync.db() as cx:
            audits = cx.execute("SELECT credits_json FROM events WHERE status='PASS_BASIC_SCREEN'").fetchall()
            published = cx.execute("SELECT credits_json FROM events WHERE output_file=?",
                                   (str(destination),)).fetchone()
        self.assertTrue(all(json.loads(row["credits_json"]) == decoded for row in audits))
        self.assertEqual(json.loads(published["credits_json"]), decoded)

    def test_video_prefix_features_are_roles_not_extra_primary_artists(self):
        entry = {'id': 'abcdefghijk', 'artist': 'Alpha & Bravo & Guest',
                 'artists': ['Alpha', 'Bravo', 'Guest'], 'track': 'Northern Lights',
                 'title': 'Alpha & Bravo feat. Guest - Northern Lights', 'duration': 200}
        item = sync.playlist_track(entry)
        self.assertEqual(item['artist'], entry['artist'])
        self.assertEqual(item['artists'], ['Alpha', 'Bravo'])
        self.assertEqual(item['featured_artists'], ['Guest'])

    def test_list_typed_artist_metadata_keeps_all_credits(self):
        item = sync.playlist_track({'id': 'abcdefghijk', 'artist': ['Alpha', 'Bravo'],
                                    'track': 'Northern Lights', 'duration': 200})
        self.assertEqual(item['artists'], ['Alpha', 'Bravo'])
        self.assertEqual(item['artist'], 'Alpha & Bravo')

    def test_optional_credit_lookup_failure_does_not_skip_an_ambiguous_band(self):
        entry = {'id': 'abcdefghijk', 'artist': 'Earth, Wind & Fire', 'track': 'September', 'duration': 200}
        runner = unittest.mock.Mock(return_value=subprocess.CompletedProcess([], 1, '', 'Unavailable'))
        item = sync.playlist_track(entry, runner=runner)
        self.assertEqual(item['artist'], 'Earth, Wind & Fire')
        self.assertEqual(item['artists'], ['Earth, Wind & Fire'])
        self.assertEqual(sync.artist_variants(item), ['Earth, Wind & Fire'])
        runner.assert_called_once()

    def test_unknown_explicit_artist_prefix_cannot_hide_in_a_long_song_title(self):
        item = {**self.item, 'title': 'Wrong Northern Lights', 'featured_artists': []}
        candidate = self.candidate('Wrong - Northern Lights.mp3', folder='Music/Alpha')
        self.assertTrue(sync.assess(item, candidate, require_extended=False)[0])

    def test_named_remix_dash_and_parenthetical_labels_match_but_folder_names_do_not(self):
        item = {**self.item, 'title': 'Northern Lights (Named Remix)'}
        candidate = self.candidate('Northern Lights - Named Extended Remix.mp3', folder='Music/Alpha', seconds=300)
        self.assertEqual(sync.assess(item, candidate)[0], '')
        candidate = self.candidate('Northern Lights - Other Extended Remix.mp3', folder='Music/Alpha/Named', seconds=300)
        self.assertTrue(sync.assess(item, candidate)[0])

    def test_credit_migration_retries_old_no_match_cache_only_once(self):
        legacy = self.root / 'legacy.sqlite3'
        cx = sqlite3.connect(legacy)
        try:
            cx.execute('''CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
                source_ref TEXT, item_name TEXT, source_artist TEXT, source_title TEXT,
                source_file TEXT, output_file TEXT, input_codec TEXT, input_bitrate INTEGER,
                sample_rate INTEGER, input_bitdepth INTEGER, spectrum_db REAL, spectrum_png TEXT,
                status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', cutoff_hz REAL, audio_source TEXT)''')
            cx.execute("INSERT INTO events(created_at,status,source_ref) VALUES ('before','PASS_BASIC_SCREEN','history')")
            cx.execute('''CREATE TABLE playlist_selections (
                playlist_url TEXT,source_ref TEXT,output_file TEXT,fingerprint TEXT,selection TEXT,checked_at TEXT)''')
            cx.executemany('INSERT INTO playlist_selections VALUES (?,?,?,?,?,?)',
                           [('playlist', 'normal', 'normal.mp3', 'keep', 'normal', 'old'),
                            ('playlist', 'extended', 'extended.mp3', 'keep', 'extended', 'old')])
            cx.execute('CREATE TABLE extended_smart_checks (path TEXT,status TEXT,checked_at TEXT)')
            cx.executemany('INSERT INTO extended_smart_checks VALUES (?,?,?)',
                           [('normal', 'NO_SAFE_EXTENDED_MATCH', 'old'), ('extended', 'UPGRADED', 'old')])
            cx.commit()
        finally:
            cx.close()
        with patch.object(sync, 'DATABASE', legacy):
            with sync.db() as db:
                self.assertEqual(db.execute("SELECT source_ref FROM events").fetchone()[0], 'history')
                records = db.execute('SELECT selection,checked_at FROM playlist_selections').fetchall()
                self.assertEqual({r[0]: r[1] for r in records}, {'normal': '', 'extended': 'old'})
                standalone = db.execute('SELECT status,checked_at FROM extended_smart_checks').fetchall()
                self.assertEqual({r[0]: r[1] for r in standalone}, {'NO_SAFE_EXTENDED_MATCH': '', 'UPGRADED': 'old'})
                db.execute("UPDATE playlist_selections SET checked_at='new' WHERE selection='normal'")
            with sync.db() as db:
                self.assertEqual(db.execute("SELECT checked_at FROM playlist_selections WHERE selection='normal'").fetchone()[0], 'new')

    def test_library_credit_recovery_supports_only_provenance_verified_youtube_vbr(self):
        path = self.output / 'vbr.mp3'
        path.write_bytes(b'previously accepted YouTube audio')
        self.stack.enter_context(patch.object(sync, 'probe', return_value={**self.metadata, 'kbps': 240}))
        sync.record(output_file=str(path), source_artist=self.item['artist'], source_title=self.item['title'],
                    status='PASS_BASIC_SCREEN', audio_source='youtube_opus_q0', credits_json=sync.credits_payload(self.item))
        sync.record(output_file=str(path), source_artist=self.item['artist'], source_title=self.item['title'],
                    status='NORMAL_FALLBACK', credits_json=sync.credits_payload(self.item))
        entries = sync.library_entries(self.output)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['artists'], self.item['artists'])
        self.assertEqual(entries[0]['featured_artists'], self.item['featured_artists'])
        # A later quality record without provenance must not inherit an old exception.
        sync.record(output_file=str(path), status='PASS_BASIC_SCREEN')
        self.assertEqual(sync.library_entries(self.output), [])


if __name__ == "__main__":
    unittest.main()
