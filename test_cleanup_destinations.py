"""Offline cleanup and exact single-song destination contracts.

Every writable path is temporary. Subprocesses, network access and interactive
folder selection fail closed unless a test explicitly supplies a fake.
"""

import contextlib
import copy
import csv
import io
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import soulseek_dj_sync as sync


class CleanupDestinationTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(
            prefix="dj-cleanup-destination-"))).resolve()
        self.library = self.root / "configured library"
        self.library.mkdir()
        self.custom = self.root / "Outside library's \"DJ\" folder"
        self.custom.mkdir()
        self.cfg = {"output_dir": str(self.library), "keep_lossless_sources": False,
                    "playlists": [], "spectrum_cutoff_db": -28}
        self.original_cfg = copy.deepcopy(self.cfg)
        self.item = {"id": "abcdefghijk", "uri": "https://www.youtube.com/watch?v=abcdefghijk",
                     "artist": "Artist", "title": "Song", "seconds": 200}
        for name, value in {"HOME": self.root / "home", "DATA": self.root / "data",
                            "DATABASE": self.root / "data" / "quality.sqlite3",
                            "CONFIG_FILE": self.root / "data" / "config.json",
                            "DEST": self.library, "REVIEW_DIR": self.root / "review",
                            "REPORT_DIR": self.root / "reports"}.items():
            self.stack.enter_context(patch.object(sync, name, value))
        sync.HOME.mkdir()
        self.stack.enter_context(patch.dict("os.environ", {"HOME": str(sync.HOME)}))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.mock("config_load", return_value=self.cfg)
        self.save = self.mock("config_save")
        self.mock("need_tools")
        self.mock("find_sockseek", return_value="offline-sockseek")
        self.probe = self.mock("probe", side_effect=self.metadata)
        self.mock("estimate_cutoff", return_value=20000)
        self.mock("spectrum_estimate", return_value=-10)
        self.external = self.stack.enter_context(patch.object(subprocess, "run",
            side_effect=AssertionError("Unexpected real subprocess or picker")))
        for name in ("create_connection", "getaddrinfo"):
            self.stack.enter_context(patch.object(socket, name,
                side_effect=AssertionError("Network forbidden")))
        for name in ("connect", "connect_ex"):
            self.stack.enter_context(patch.object(socket.socket, name,
                side_effect=AssertionError("Network forbidden")))
        self.stack.enter_context(patch("builtins.input",
            side_effect=AssertionError("Unexpected interactive input")))
        self.images = []

    def mock(self, name, **kwargs):
        return self.stack.enter_context(patch.object(sync, name, **kwargs))

    @staticmethod
    def metadata(path):
        codec = {".opus": "opus", ".flac": "flac"}.get(Path(path).suffix, "mp3")
        return {"codec": codec, "kbps": 320, "sample_rate": 48000,
                "bit_depth": 16, "channels": 2, "duration": 200}

    def image_writer(self, path, label, *, output_dir=None):
        self.assertIsInstance(output_dir, Path)
        self.assertNotEqual(output_dir, sync.REPORT_DIR)
        output_dir.mkdir(parents=True, exist_ok=True)
        image = output_dir / "spectrum.png"
        image.write_bytes(b"synthetic PNG")
        (output_dir / "partial.png").write_bytes(b"partial")
        self.images.append((Path(path), image))
        return str(image)

    def assert_images_clean(self):
        self.assertTrue(self.images, "Spectrum rendering was never exercised")
        for _, image in self.images:
            self.assertFalse(image.exists(), str(image))
            self.assertFalse(image.parent.exists(), str(image.parent))
        self.assertEqual(list(sync.REPORT_DIR.rglob("*.png")), [])

    def assert_no_image_references(self):
        with sync.db() as cx:
            rows = cx.execute("SELECT spectrum_png FROM events").fetchall()
        self.assertTrue(rows)
        self.assertTrue(all(row[0] in (None, "") for row in rows), [row[0] for row in rows])
        report = sync.export_report()
        with Path(report).open(newline="", encoding="utf-8-sig") as stream:
            rows = list(csv.DictReader(stream))
        self.assertTrue(rows)
        self.assertTrue(all(not row["spectrum_png"] for row in rows))

    def test_check_spectrogram_cleans_success_failure_and_exception_partials(self):
        source = self.root / "source.mp3"
        source.write_bytes(b"audio")
        for outcome in ("success", "failure", "exception"):
            with self.subTest(outcome=outcome):
                def render(path, label, *, output_dir=None):
                    image = self.image_writer(path, label, output_dir=output_dir)
                    if outcome == "exception":
                        raise RuntimeError("renderer exploded after writing")
                    return image if outcome == "success" else None
                try:
                    with patch.object(sync, "spectrogram", side_effect=render):
                        self.assertIs(sync.check_spectrogram(source, "Label"), outcome == "success")
                finally:
                    self.assert_images_clean()

    def test_low_level_spectrogram_keeps_explicit_output_path_for_direct_callers(self):
        folder = self.root / "direct images"
        source = self.root / "source.mp3"
        source.write_bytes(b"audio")
        self.probe.side_effect = lambda path: {**self.metadata(path), "duration": 5}

        def render(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"synthetic PNG")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        self.external.side_effect = render
        png = sync.spectrogram(source, "Direct", output_dir=folder)
        self.assertTrue(Path(png).is_file())
        self.assertTrue(Path(png).resolve().is_relative_to(folder.resolve()))
        self.assertFalse(sync.REPORT_DIR.exists())

    def test_runtime_input_and_post_conversion_images_are_removed_and_not_reported(self):
        sync.ensure_tables()
        self.mock("spectrogram", side_effect=self.image_writer)

        def encode(cmd, **kwargs):
            self.assertEqual(cmd[0], "ffmpeg")
            self.assertIn("libmp3lame", cmd)
            Path(cmd[-1]).write_bytes(b"encoded audio")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        self.external.side_effect = encode
        for suffix in (".mp3", ".flac"):
            with self.subTest(suffix=suffix):
                source = self.root / ("source" + suffix)
                source.write_bytes(b"audio")
                status, output = sync.handle_audio(source, strict_cutoff=True)
                self.assertEqual(status, "success")
                self.assertTrue(output.is_file())
                self.assert_images_clean()
                output.unlink()
        self.assertEqual(len(self.images), 3)
        self.assert_no_image_references()

    def test_rejected_input_still_cleans_its_image(self):
        sync.ensure_tables()
        self.mock("spectrogram", side_effect=self.image_writer)
        self.probe.side_effect = lambda path: {**self.metadata(path), "kbps": 128}
        source = self.root / "bad.mp3"
        source.write_bytes(b"bad quality audio")
        self.assertEqual(sync.handle_audio(source)[0], "failed")
        self.assert_images_clean()
        self.assert_no_image_references()

    def test_failed_post_conversion_image_is_cleaned_and_never_published(self):
        sync.ensure_tables()

        def render(path, label, *, output_dir=None):
            image = self.image_writer(path, label, output_dir=output_dir)
            return None if Path(path).suffix == ".mp3" else image

        self.mock("spectrogram", side_effect=render)

        def encode(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"encoded audio")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        self.external.side_effect = encode
        source = self.root / "source.flac"
        source.write_bytes(b"audio")
        self.assertEqual(sync.handle_audio(source, strict_cutoff=True), ("failed", None))
        self.assertFalse(source.with_suffix(".mp3").exists())
        self.assertEqual(list(self.root.glob(".dj-temp-*")), [])
        self.assert_images_clean()
        self.assert_no_image_references()

    def test_youtube_opus_and_mp3_images_clean_on_success_and_failure(self):
        sync.ensure_tables()
        for failed_suffix in (None, ".opus", ".mp3"):
            with self.subTest(failed_suffix=failed_suffix):
                self.images.clear()

                def render(path, label, *, output_dir=None):
                    image = self.image_writer(path, label, output_dir=output_dir)
                    return None if Path(path).suffix == failed_suffix else image

                def transfer(cmd, **kwargs):
                    stage = Path(cmd[cmd.index("-o") + 1]).parent
                    (stage / "audio.opus").write_bytes(b"retained opus")
                    (stage / "audio.mp3").write_bytes(b"q0 mp3")
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                destination = self.custom / "selected.mp3"
                with patch.object(sync, "spectrogram", side_effect=render):
                    args = ({"name": "Single", "url": "single:test", "output_dir": str(self.custom)},
                            self.item, self.item["uri"], destination)
                    if failed_suffix:
                        with self.assertRaises(RuntimeError):
                            sync.download_playlist_track(*args, provider="youtube", runner=transfer,
                                                         extended_candidate=False)
                        self.assertFalse(destination.exists())
                    else:
                        result = sync.download_playlist_track(*args, provider="youtube", runner=transfer,
                                                              extended_candidate=False)
                        self.assertEqual(result[:2], (destination, "PASS_BASIC_SCREEN"))
                        self.assertIn(result[2], (None, ""))
                        self.assertEqual([path.suffix for path, _ in self.images], [".opus", ".mp3"])
                        destination.unlink()
                self.assert_images_clean()
                self.assertEqual(list(sync.DATA.glob("playlist-track-*")), [])
        self.assert_no_image_references()

    def setup_single(self):
        self.mock("playlist_track", return_value=self.item)
        self.mock("export_report")
        self.mock("print_summary")
        self.mock("search_extended_candidates", side_effect=AssertionError("No extended search for singles"))

        def download(playlist, item, destination, **kwargs):
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b"accepted audio")
            sync.record(source_ref=item["uri"], output_file=str(destination),
                        status="PASS_BASIC_SCREEN", cutoff_hz=20000)
            return destination, "PASS_BASIC_SCREEN", "", "offline source"

        return self.mock("download_with_fallback", side_effect=download)

    def test_single_uses_exact_external_folder_without_mutating_configuration(self):
        transfer = self.setup_single()
        with patch.object(sync, "select_download_folder", return_value=self.custom) as picker:
            self.assertEqual(sync.single_run(self.item["uri"]), 0)
        picker.assert_called_once()
        playlist = transfer.call_args.args[0]
        self.assertEqual(playlist["output_dir"], str(self.custom))
        destination = transfer.call_args.args[2]
        self.assertEqual(destination.parent, self.custom)
        self.assertFalse((self.custom / "Single Downloads").exists())
        self.assertEqual(list(self.library.iterdir()), [])
        self.assertEqual(self.cfg, self.original_cfg)
        self.save.assert_not_called()

    def test_explicit_folder_bypasses_picker_and_same_folder_repeat_skips_download(self):
        transfer = self.setup_single()
        with patch.object(sync, "select_download_folder", side_effect=AssertionError("Picker bypass required")):
            for _ in range(2):
                self.assertEqual(sync.single_run(self.item["uri"], output_dir=self.custom), 0)
        transfer.assert_called_once()
        self.assertEqual(len(list(self.custom.glob("*.mp3"))), 1)

    def test_single_selection_index_is_scoped_per_folder(self):
        transfer = self.setup_single()
        second = self.root / "another destination"
        second.mkdir()
        for folder in (self.custom, second, self.custom, second):
            self.assertEqual(sync.single_run(self.item["uri"], output_dir=folder), 0)
        self.assertEqual(transfer.call_count, 2)
        with sync.db() as cx:
            selections = cx.execute("SELECT playlist_url,output_file FROM playlist_selections").fetchall()
        self.assertEqual(len(selections), 2)
        self.assertEqual(len({row["playlist_url"] for row in selections}), 2)
        self.assertEqual({Path(row["output_file"]).parent for row in selections}, {self.custom, second})

    def test_wrong_folder_history_does_not_mask_right_folder_or_adopt_nested_files(self):
        sync.ensure_tables()
        playlist = {"name": "Single Downloads", "url": "single:test", "output_dir": str(self.custom)}
        right = self.custom / "right.mp3"
        nested = self.custom / "Single Downloads" / "nested.mp3"
        wrong = self.library / "wrong.mp3"
        nested.parent.mkdir()
        for path in (right, wrong, nested):
            path.write_bytes(b"accepted audio")
            sync.record(source_ref=self.item["uri"], output_file=str(path),
                        status="PASS_BASIC_SCREEN", cutoff_hz=20000)
        found = sync.existing_playlist_track(playlist, self.item)
        self.assertIsNotNone(found)
        self.assertEqual(found["path"], right)
        right.unlink()
        self.assertIsNone(sync.existing_playlist_track(playlist, self.item))

    def test_scoped_external_vbr_cache_requires_youtube_provenance(self):
        sync.ensure_tables()
        playlist = {"name": "Single Downloads", "url": "single:test", "output_dir": str(self.custom)}
        path = self.custom / "q0.mp3"
        path.write_bytes(b"vbr q0 audio")
        self.probe.side_effect = lambda path: {**self.metadata(path), "kbps": 240}
        sync.record(source_ref=self.item["uri"], output_file=str(path), status="PASS_BASIC_SCREEN",
                    cutoff_hz=20000, audio_source="youtube_opus_q0")
        sync.remember_selection(playlist, self.item, path, "normal", True)
        self.assertEqual(sync.existing_playlist_track(playlist, self.item)["path"], path)
        with sync.db() as cx:
            cx.execute("UPDATE events SET audio_source=NULL")
        self.assertIsNone(sync.existing_playlist_track(playlist, self.item))

    def test_cancel_has_no_metadata_database_or_download_side_effects(self):
        with patch.object(sync, "select_download_folder", return_value=None), patch.object(
                sync, "playlist_track") as metadata, patch.object(sync, "ensure_tables") as tables, patch.object(
                sync, "extended_first_playlist") as pipeline:
            sync.single_run(self.item["uri"])
        metadata.assert_not_called()
        tables.assert_not_called()
        pipeline.assert_not_called()
        self.external.assert_not_called()
        self.assertFalse(sync.DATABASE.exists())
        self.save.assert_not_called()

    def test_cli_output_flags_pass_original_url_and_folder(self):
        source = self.item["uri"] + "&feature=shared"
        for flag in ("-o", "--output-dir"):
            with self.subTest(flag=flag), patch.object(sync, "single_run", return_value=0) as single, patch.object(
                    sync.sys, "argv", ["soulseek_dj_sync.py", "song", source, flag, str(self.custom)]):
                with self.assertRaises(SystemExit) as caught:
                    sync.main()
                self.assertEqual(caught.exception.code, 0)
                single.assert_called_once_with(source, output_dir=str(self.custom))

    def test_menu_passes_original_url_to_single_folder_flow(self):
        source = self.item["uri"] + "&feature=shared"
        with patch.object(sync, "single_run", return_value=0) as single, patch(
                "builtins.input", side_effect=["3", source, "0"]):
            sync.menu()
        single.assert_called_once_with(source)

    def test_native_and_manual_folder_selection_is_safe_and_cancellable(self):
        tk = unittest.mock.Mock()
        tk.TclError = RuntimeError
        dialog = tk.filedialog
        with patch.object(sync.sys.stdin, "isatty", return_value=True), patch.dict(
                sync.sys.modules, {'tkinter': tk, 'tkinter.filedialog': dialog}):
            with self.subTest(mode="native"):
                dialog.askdirectory.return_value = str(self.custom)
                with patch("builtins.input", return_value="1"):
                    self.assertEqual(sync.select_download_folder(self.custom), self.custom)
                dialog.askdirectory.assert_called_once_with(parent=tk.Tk.return_value,
                    initialdir=str(self.custom), title='Choose single-song download folder')
                tk.Tk.return_value.destroy.assert_called_once()
            with self.subTest(mode="native cancel"):
                dialog.askdirectory.return_value = ''
                with patch("builtins.input", return_value="1"):
                    self.assertIsNone(sync.select_download_folder(self.custom))
            self.external.reset_mock()
            with self.subTest(mode="manual quoted path"), patch(
                    "builtins.input", side_effect=["2", '"' + str(self.custom) + '"']):
                self.assertEqual(sync.select_download_folder(self.library), self.custom)
            with self.subTest(mode="manual tilde"), patch(
                    "builtins.input", side_effect=["2", "~/new music"]):
                self.assertEqual(sync.select_download_folder(self.library), sync.HOME / "new music")
            for inputs in (["0"], ["2", ""]):
                with self.subTest(mode="cancel", inputs=inputs), patch("builtins.input", side_effect=inputs):
                    self.assertIsNone(sync.select_download_folder(self.library))
            self.external.assert_not_called()
        with patch.object(sync.sys.stdin, "isatty", return_value=False):
            with self.assertRaisesRegex(ValueError, "output-dir"):
                sync.select_download_folder(self.library)


if __name__ == "__main__":
    unittest.main()
