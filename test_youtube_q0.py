"""Offline YouTube native audio download tests; only synthetic, temporary audio/state.

The integration executes an actual yt-dlp download with the production flags,
substituting --load-info-json and a single local file URL for YouTube extraction.
It tests no live extractor, service availability, or authenticity of music.
"""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import soulseek_dj_sync as sync
from quality_test_support import fake_mp3_encoder, stub_media
from soulseek_dj_gui import JobModel


REAL_RUN = subprocess.run
REAL_PROBE = sync.probe
REAL_ENCODER = sync.encode_mp3
from spectrum_cutoff import measure_spectrum as REAL_SPECTRUM
REAL_SPECTROGRAM = sync.spectrogram


class YouTubeQ0Tests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(
            prefix="dj-youtube-q0-"))).resolve()
        self.output = self.root / "library"
        self.output.mkdir()
        self.playlist = {"name": "Offline", "url": "playlist:offline"}
        self.item = {"id": "abcdefghijk", "uri": "https://www.youtube.com/watch?v=abcdefghijk",
                     "artist": "Artist", "title": "Song", "seconds": 6,
                     "youtube_title": "Artist - Song (Official Audio)"}
        self.cfg = {"output_dir": str(self.output), "keep_lossless_sources": False,
                    "playlists": [self.playlist]}
        for name, value in {"HOME": self.root / "home", "DATA": self.root / "data",
                            "DATABASE": self.root / "data" / "quality.sqlite3",
                            "CONFIG_FILE": self.root / "data" / "config.json",
                            "DEST": self.output, "REVIEW_DIR": self.root / "review",
                            "REPORT_DIR": self.root / "reports"}.items():
            self.stack.enter_context(patch.object(sync, name, value))
        sync.HOME.mkdir()
        self.stack.enter_context(patch.dict(os.environ, {
            "HOME": str(sync.HOME), "XDG_CONFIG_HOME": str(sync.HOME / "config"),
            "XDG_CACHE_HOME": str(sync.HOME / "cache"), "TMPDIR": str(self.root)}))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.mock("config_load", return_value=self.cfg)
        self.mock("need_tools")
        self.mock("find_sockseek", return_value="offline-sockseek")
        self.probe = self.mock("probe", side_effect=self.metadata)
        self.cutoff, self.hf = stub_media(self.stack)
        self.png = self.mock("spectrogram", return_value=str(sync.REPORT_DIR / "offline.png"))
        self.stack.enter_context(patch('playlist_downloads.read_tags', return_value={'duration': 200}))
        self.external = self.stack.enter_context(patch.object(subprocess, "run",
            side_effect=AssertionError("Unexpected subprocess/second encoding")))
        for name in ("create_connection", "getaddrinfo"):
            self.stack.enter_context(patch.object(socket, name,
                side_effect=AssertionError("Network forbidden")))
        for name in ("connect", "connect_ex"):
            self.stack.enter_context(patch.object(socket.socket, name,
                side_effect=AssertionError("Network forbidden")))
        self.commands = []
        self.staged_bytes = b"encoded locally from native Opus"
        self.encoder = self.mock("encode_mp3", side_effect=fake_mp3_encoder(
            self.staged_bytes, source_kbps=240, output_kbps=224))
        sync.ensure_tables()

    def mock(self, name, **kwargs):
        return self.stack.enter_context(patch.object(sync, name, **kwargs))

    @staticmethod
    def metadata(path):
        opus = Path(path).suffix in sync.OPUS_EXTS
        return {"codec": "opus" if opus else "mp3", "kbps": 240,
                "sample_rate": 48000, "bit_depth": 0, "channels": 2, "duration": 6}

    def assert_command(self, cmd):
        stage = Path(cmd[cmd.index("-o") + 1]).parent
        self.assertEqual(stage.parent, sync.DATA)
        self.assertTrue(stage.name.startswith("playlist-track-"))
        self.assertEqual(cmd[1:4], ["--newline", "--progress", "--progress-template"])
        self.assertTrue(cmd[4].startswith("download:DJ_SYNC_TRANSFER"))
        self.assertEqual([cmd[0], *cmd[5:]], ["yt-dlp", "--ignore-config", "--no-playlist", "--no-warnings",
            "-f", "bestaudio[acodec=opus]/bestaudio", *sync.youtube_runtime_args(), "-o",
            str(stage / "%(title)s.%(ext)s"), self.item["uri"]])
        return stage

    def runner(self, cmd, **kwargs):
        self.commands.append(cmd)
        stage = self.assert_command(cmd)
        self.assertEqual(kwargs["timeout"], 900)
        self.assertEqual(kwargs["stderr"], subprocess.STDOUT)
        kwargs["stdout"].write(b"DJ_SYNC_TRANSFER\tfinished\t2.0\t1000000\n")
        (stage / "Offline.opus").write_bytes(b"retained Opus")
        return subprocess.CompletedProcess(cmd, 0)

    def download(self, destination=None, **kwargs):
        return sync.download_playlist_track(self.playlist, self.item, self.item["uri"],
            destination or self.output / "selected.mp3", provider="youtube",
            extended_candidate=False, runner=kwargs.pop("runner", self.runner), **kwargs)

    def assert_clean(self):
        self.assertEqual(list(sync.DATA.glob("playlist-track-*")), [])
        self.assertEqual(list(self.output.rglob(".dj-selected-*")), [])

    def test_age_restricted_url_metadata_retries_with_selected_browser(self):
        self.cfg[sync.YOUTUBE_AUTH_SETTING] = 'firefox'
        age_error = 'ERROR: Sign in to confirm your age. See https://example.com/cookies ' + 'x' * 270
        metadata = json.dumps({'title': 'Artist - Song', 'artist': 'Artist', 'track': 'Song', 'duration': 6})
        commands = []

        def runner(cmd, **_):
            commands.append(cmd)
            if len(commands) == 1:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=age_error)
            return subprocess.CompletedProcess(cmd, 0, stdout=metadata, stderr='')

        item = sync.playlist_track({'id': self.item['id']}, runner=runner)
        self.assertEqual((item['artist'], item['title']), ('Artist', 'Song'))
        self.assertEqual(commands[1], [*commands[0][:-1], '--cookies-from-browser', 'firefox',
                                       '--ignore-no-formats-error', commands[0][-1]])

    def test_age_restricted_url_explains_setup_when_sign_in_is_off(self):
        def runner(cmd, **_):
            self.assertNotIn('--cookies-from-browser', cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='ERROR: Sign in to confirm your age.')

        with self.assertRaisesRegex(RuntimeError, 'requires age verification.*Tool Paths'):
            sync.playlist_track({'id': self.item['id']}, runner=runner)

    def test_age_restricted_fallback_download_retries_with_same_browser(self):
        self.cfg[sync.YOUTUBE_AUTH_SETTING] = 'firefox'
        attempts = []

        def runner(cmd, **kwargs):
            attempts.append(cmd)
            if len(attempts) == 1:
                kwargs['stdout'].write(b'ERROR: Sign in to confirm your age.\n')
                return subprocess.CompletedProcess(cmd, 1)
            self.assertEqual(cmd[-3:-1], ['--cookies-from-browser', 'firefox'])
            return self.runner([*cmd[:-3], cmd[-1]], **kwargs)

        self.assertEqual(self.download(runner=runner)[1], 'PASS_BASIC_SCREEN')
        self.assertEqual(attempts[1], [*attempts[0][:-1], '--cookies-from-browser', 'firefox', attempts[0][-1]])
        self.encoder.assert_called_once()
        self.assert_clean()

    def test_native_download_one_local_encode_atomic_publish_and_provenance(self):
        destination = self.output / "correct folder" / "selected.mp3"
        real_publish = sync.publish_new_download
        published = []

        def publish(path, target):
            if not path.name.startswith('.dj-selected-'):
                return real_publish(path, target)
            self.assertEqual(Path(target), destination)
            self.assertEqual(path.parent, destination.parent)
            self.assertTrue(path.name.startswith(".dj-selected-"))
            self.assertFalse(destination.exists())
            self.assertEqual(path.read_bytes(), self.staged_bytes)
            self.assertEqual([Path(c.args[0]).suffix for c in self.cutoff.call_args_list],
                             [".opus", ".mp3"])
            published.append(path)
            return real_publish(path, target)

        with patch.object(sync, "publish_new_download", side_effect=publish):
            result = self.download(destination)
        self.assertEqual(result[:2], (destination, "PASS_BASIC_SCREEN"))
        self.assertEqual(len(self.commands), 1)
        self.assertEqual(len(published), 1)
        self.encoder.assert_called_once()
        self.assertEqual(destination.read_bytes(), self.staged_bytes)
        self.external.assert_not_called()
        self.assertTrue(any(Path(c.args[0]).name.startswith(".dj-selected-")
                            for c in self.probe.call_args_list))
        with sync.db() as cx:
            event = cx.execute("SELECT * FROM events WHERE output_file=?",
                               (str(destination),)).fetchone()
        self.assertEqual(event["audio_source"], "youtube_opus_q0")
        self.assertEqual(event["cutoff_hz"], 20000)
        self.assertEqual(event["avg_transfer_bytes_per_second"], 500000)
        self.assert_clean()

    def reviewed_download(self):
        destination = self.output / 'Reviewed song.mp3'
        destination.write_bytes(b'original review audio')
        sync.remember_selection(self.playlist, self.item, destination, 'extended', True)
        sync.record(source_ref=self.item['uri'], output_file=str(destination), status='REVIEW_SPECTRUM')
        sync.EVENT_FILE = self.root / 'events.jsonl'
        sync.EVENT_FILE.write_text('', encoding='utf-8')
        self.addCleanup(setattr, sync, 'EVENT_FILE', None)
        with patch.object(sync, 'existing_playlist_track', return_value={
            'path': destination, 'quality': 'REVIEW_SPECTRUM', 'selection': 'extended'
        }), patch.object(sync, 'EVENT_TRACKER', None):
            sync.extended_first_playlist(self.playlist, tracks=[self.item])
        events = [json.loads(line) for line in sync.EVENT_FILE.read_text().splitlines()]
        replacement = next(event['replacement'] for event in events if 'replacement' in event)
        return destination, replacement, events

    def test_review_replacement_updates_audio_provenance_and_finished_row(self):
        destination, replacement, events = self.reviewed_download()
        self.mock('run_command', side_effect=self.runner)
        self.mock('verify_same_path_gain')
        with patch.object(sync, 'EVENT_TRACKER', None), patch.object(sys, 'argv', [
            'engine', '--events-file', str(sync.EVENT_FILE), '_replace-review', '--track', json.dumps(replacement)
        ]):
            sync.main()
        self.assertEqual(destination.read_bytes(), self.staged_bytes)
        backups = list((sync.HOME / 'Music' / 'DJ Sync Backups' / 'YouTube Replacements').glob('*.mp3'))
        self.assertEqual(backups, [])
        self.assertFalse(list(destination.parent.glob('.dj-replacement-*')))
        with sync.db() as cx:
            audit = cx.execute('SELECT * FROM events WHERE output_file=? ORDER BY id DESC', (str(destination),)).fetchone()
            selection = cx.execute('SELECT * FROM playlist_selections').fetchone()
        self.assertEqual(audit['audio_source'], 'youtube_opus_q0')
        self.assertEqual(audit['source_ref'], self.item['uri'])
        self.assertEqual(selection['fingerprint'], sync.fingerprint(destination))
        self.assertEqual(selection['selection'], 'normal')
        model = JobModel()
        for line in (self.root / 'events.jsonl').read_text().splitlines():
            model.apply(json.loads(line))
        self.assertEqual(model.tracks[0]['state'], 'COMPLETED')
        self.assertEqual(model.tracks[0]['source'], 'YouTube')
        self.assertIsNone(model.tracks[0]['replacement'])
        self.assertEqual(model.counters()['review'], 0)
        self.assert_clean()

    def test_review_replacement_rejects_a_failed_screen_or_changed_destination(self):
        for change_destination in (False, True):
            with self.subTest(change_destination=change_destination):
                destination, replacement, _ = self.reviewed_download()

                def runner(cmd, **kwargs):
                    if change_destination:
                        destination.write_bytes(b'externally edited audio')
                    return self.runner(cmd, **kwargs)

                if not change_destination:
                    self.probe.side_effect = ValueError('Undecodable fallback')
                else:
                    self.probe.side_effect = self.metadata
                with patch.object(sync, 'run_command', side_effect=runner):
                    with self.assertRaisesRegex(RuntimeError, 'changed or moved' if change_destination else 'Undecodable'):
                        sync.replace_review_with_youtube(replacement)
                self.assertEqual(destination.read_bytes(), b'externally edited audio' if change_destination
                                 else b'original review audio')
                self.assertFalse((sync.HOME / 'Music' / 'DJ Sync Backups').exists())
                self.assert_clean()

    def test_uncertain_manual_replacement_preserves_original(self):
        destination, replacement, _ = self.reviewed_download()
        with patch.object(sync, 'run_command', side_effect=self.runner):
            with self.assertRaisesRegex(RuntimeError, 'did not demonstrate a quality gain'):
                sync.replace_review_with_youtube(replacement)
        self.assertEqual(destination.read_bytes(), b'original review audio')
        self.assertFalse((sync.HOME / 'Music' / 'DJ Sync Backups').exists())
        self.assert_clean()

    def test_existing_mp3_keeps_encoding_for_soulseek_and_youtube(self):
        for youtube in (False, True):
            with self.subTest(youtube=youtube):
                src = self.root / ("youtube.mp3" if youtube else "soulseek.mp3")
                src.write_bytes(self.staged_bytes)
                result, out = sync.handle_audio(src, youtube_mp3=youtube)
                self.assertEqual(result, "success")
                self.assertEqual(out.read_bytes(), self.staged_bytes)
        destination = self.output / "soulseek.mp3"
        self.probe.side_effect = lambda path: {**self.metadata(path), "kbps": 320}

        def transfer(cmd, **kwargs):
            stage = Path(cmd[cmd.index("--output-dir") + 1])
            (stage / "Song.mp3").write_bytes(self.staged_bytes)
            return subprocess.CompletedProcess(cmd, 0)

        sync.download_playlist_track(self.playlist, self.item, "slsk://offline/Song.mp3",
            destination, runner=transfer, extended_candidate=False)
        self.assertEqual(destination.read_bytes(), self.staged_bytes)
        self.encoder.assert_not_called()
        self.external.assert_not_called()
        self.assert_clean()

    def test_vbr_does_not_bypass_codec_rate_channels_duration_or_bitrate_checks(self):
        for field, value in (("codec", "aac"), ("sample_rate", 12345), ("channels", 3),
                             ("duration", 0), ("kbps", 0), ("kbps", 400)):
            with self.subTest(field=field, value=value):
                meta = {**self.metadata(Path("song.mp3")), field: value}
                self.assertIsNotNone(sync.validate_input(Path("song.mp3"), meta, allow_vbr=True))

    def test_repeat_cached_mp3_with_or_without_recorded_youtube_provenance(self):
        destination, _, _ = self.download()
        sync.remember_selection(self.playlist, self.item, destination, "normal", True)
        found = sync.existing_playlist_track(self.playlist, self.item)
        self.assertIsNotNone(found)
        self.assertEqual(found["quality"], "PASS_BASIC_SCREEN")
        self.assertEqual(found["path"], destination)
        with sync.db() as cx:
            cx.execute("UPDATE events SET audio_source=NULL")
        self.assertEqual(sync.existing_playlist_track(self.playlist, self.item)["path"], destination)
        self.assertEqual(destination.read_bytes(), self.staged_bytes)

    def test_prior_event_without_selection_also_adopts_qualified_vbr(self):
        destination, _, _ = self.download()
        found = sync.existing_playlist_track(self.playlist, self.item)
        self.assertIsNotNone(found)
        self.assertEqual(found["path"], destination)
        self.assertEqual(found["quality"], "PASS_BASIC_SCREEN")

    def test_opus_and_mp3_publish_with_review_for_low_or_unknown_spectra(self):
        for suffix in ('.opus', '.mp3'):
            for cutoff in (19499, None, float('nan'), float('inf')):
                with self.subTest(suffix=suffix, cutoff=cutoff):
                    self.cutoff.side_effect = lambda p, d: cutoff if Path(p).suffix == suffix else 20000
                    destination, status, _ = self.download()
                    self.assertEqual(status, 'REVIEW_SPECTRUM')
                    self.assertEqual(destination.read_bytes(), self.staged_bytes)
                    destination.unlink()
                    self.assert_clean()
        self.cutoff.side_effect = None
        self.cutoff.return_value = 19500
        self.assertEqual(self.download()[1], 'PASS_BASIC_SCREEN')

    def test_missing_or_ambiguous_native_opus_cannot_publish(self):
        for bad in ("missing_opus", "extra_opus"):
            with self.subTest(bad=bad):
                def transfer(cmd, **kwargs):
                    result = self.runner(cmd, **kwargs)
                    stage = Path(cmd[cmd.index("-o") + 1]).parent
                    if bad.startswith("missing"):
                        (stage / "Offline.opus").unlink()
                    else:
                        (stage / "extra.opus").write_bytes(b"extra")
                    return result
                with self.assertRaises(RuntimeError):
                    self.download(runner=transfer)
                self.assertEqual(list(self.output.iterdir()), [])
                self.assert_clean()

    def test_failed_pending_validation_preserves_existing_without_backup(self):
        destination = self.output / "selected.mp3"
        destination.write_bytes(b"protected existing audio")
        existing = {"path": destination, "fingerprint": sync.fingerprint(destination)}

        def metadata(path):
            meta = self.metadata(path)
            if Path(path).name.startswith(".dj-selected-"):
                meta["codec"] = "aac"
            return meta

        self.probe.side_effect = metadata
        with self.assertRaisesRegex(RuntimeError, "Final MP3 failed validation"):
            self.download(destination, existing=existing)
        self.assertEqual(destination.read_bytes(), b"protected existing audio")
        self.assertFalse((sync.HOME / "Music" / "DJ Sync Backups").exists())
        self.assert_clean()

    @unittest.skipUnless(all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "yt-dlp")),
                         "FFmpeg, FFprobe and yt-dlp required")
    def test_real_offline_ytdlp_download_capped_encoding_and_spectral_validation(self):
        executable = Path(shutil.which("yt-dlp")).resolve()
        # Homebrew/pip entry points identify the interpreter owning yt_dlp.
        shebang = executable.read_text(encoding="utf-8").splitlines()[0]
        interpreter = shebang[2:] if shebang.startswith("#!/") else ""
        if not Path(interpreter).is_file() or " " in interpreter:
            self.skipTest("yt-dlp Python entry point unavailable; real yt-dlp contract unverified")
        opus = self.root / "fixture.opus"
        graph = ("anoisesrc=r=48000:d=6:seed=412:amplitude=0.5[n];"
                 "sinc=r=48000:lp=20000:lptaps=2047[ir];"
                 "[n][ir]afir=gtype=none,pan=stereo|c0=c0|c1=-1*c0[a]")
        generated = REAL_RUN(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
            "-filter_complex_threads", "1", "-filter_complex", graph, "-map", "[a]", "-t", "6",
            "-c:a", "libopus", "-b:a", "256k", str(opus)], capture_output=True, text=True, timeout=30)
        self.assertEqual(generated.returncode, 0, generated.stderr)
        info = self.root / "fixture.info.json"
        info.write_text(json.dumps({"id": "offline", "title": "Offline Fixture", "duration": 6,
            "extractor": "generic", "extractor_key": "Generic", "webpage_url": opus.as_uri(),
            "formats": [{"format_id": "local-opus", "url": opus.as_uri(), "ext": "opus",
                         "acodec": "opus", "vcodec": "none", "abr": 256, "asr": 48000}]}),
            encoding="utf-8")
        # Block sockets in the yt-dlp child as well as this test process. The sole
        # format and webpage URL are local; ffmpeg receives only local filenames.
        wrapper = ("import socket,sys; from unittest.mock import patch; from yt_dlp import main; "
                   "deny=lambda *a,**k: (_ for _ in ()).throw(AssertionError('Network forbidden')); "
                   "socket.socket.connect=deny; socket.socket.connect_ex=deny; "
                   "socket.create_connection=deny; socket.getaddrinfo=deny; main(sys.argv[1:])")
        encoding_commands = []

        def runner(cmd, **kwargs):
            self.assert_command(cmd)
            self.commands.append(cmd)
            translated = [interpreter, "-c", wrapper, *cmd[1:-1],
                          "--load-info-json", str(info), "--enable-file-urls"]
            result = REAL_RUN(translated, capture_output=True, text=True, timeout=kwargs["timeout"])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            stage = Path(cmd[cmd.index("-o") + 1]).parent
            self.assertEqual(len(list(stage.glob("*.opus"))), 1)
            self.assertEqual(list(stage.glob("*.mp3")), [])
            return result

        def local_tool(cmd, **kwargs):
            self.assertIn(cmd[0], ("ffmpeg", "ffprobe"))
            self.assertFalse(any("://" in str(arg) for arg in cmd))
            if "libmp3lame" in cmd:
                encoding_commands.append(cmd)
            return REAL_RUN(cmd, **kwargs)

        self.encoder.side_effect = REAL_ENCODER
        self.external.side_effect = local_tool
        self.probe.side_effect = REAL_PROBE
        self.cutoff.side_effect = lambda *args: REAL_SPECTRUM(*args)[0]
        self.png.side_effect = REAL_SPECTROGRAM
        self.hf.side_effect = lambda *args: REAL_SPECTRUM(*args)[1]
        destination, status, png = self.download(runner=runner)
        self.assertIn(status, ("PASS_BASIC_SCREEN", "REVIEW_SPECTRUM"))
        self.assertEqual(len(encoding_commands), 1)
        self.assertLessEqual(sync.measured_audio_bitrate(destination), sync.measured_audio_bitrate(opus))
        self.assertEqual(png, '')
        self.assertEqual(list(sync.REPORT_DIR.rglob('*.png')), [])
        meta = sync.probe(destination)
        self.assertEqual(meta["codec"], "mp3")
        self.assertIsNone(sync.validate_input(destination, meta, allow_vbr=True))
        self.assertGreaterEqual(meta["duration"], 5.9)
        self.assertEqual([Path(c.args[0]).suffix for c in self.cutoff.call_args_list], [".opus", ".mp3"])
        with sync.db() as cx:
            event = cx.execute("SELECT * FROM events WHERE output_file=?", (str(destination),)).fetchone()
        self.assertIsNotNone(event["cutoff_hz"])
        self.assertEqual(event["audio_source"], "youtube_opus_q0")
        sync.remember_selection(self.playlist, self.item, destination, "normal", True)
        self.assertIsNotNone(sync.existing_playlist_track(self.playlist, self.item))
        self.assert_clean()


if __name__ == "__main__":
    unittest.main()
