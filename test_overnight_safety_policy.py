"""Offline approval, source-policy, version and layout regressions."""
import copy
from pathlib import Path
from queue import Queue
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import audio_quality
import overnight_audio as audio
import overnight_gui as gui
import overnight_library as library
import overnight_upgrade as overnight
import soulseek_dj_sync as sync


def candidate(filename, *, bitrate=None, seconds=240, codec=''):
    from test_overnight_upgrade import candidate as share
    return share(share=filename, bitrate=bitrate, seconds=seconds, codec=codec)


class SourcePolicyTests(unittest.TestCase):
    def test_aac_share_and_verified_source_below_minimum_are_rejected(self):
        share = candidate('Artist - Title.m4a', bitrate=126, codec='aac')
        self.assertIn('320 kbps', sync.advertised_quality(share))
        with patch.object(sync, 'measured_audio_bitrate', return_value=125.588):
            with self.assertRaisesRegex(ValueError, '125.588 kbps'):
                sync.verify_soulseek_source('untrusted.m4a', {'metadata': {'codec': 'aac', 'kbps': 320}})
        for codec in ('flac', 'alac'):
            with patch.object(sync, 'measured_audio_bitrate', side_effect=AssertionError('lossless')):
                sync.verify_soulseek_source('lossless', {'metadata': {'codec': codec, 'kbps': 200}})

    def test_measured_vbr_cannot_use_rounded_320_metadata(self):
        analysis = {'metadata': {'codec': 'mp3', 'container': 'mp3', 'kbps': 320}}
        with patch.object(sync, 'measured_audio_bitrate', return_value=266):
            with self.assertRaisesRegex(ValueError, '266 kbps'):
                sync.verify_soulseek_source('vbr.mp3', analysis)
        with patch.object(sync, 'measured_audio_bitrate', return_value=319.999):
            sync.verify_soulseek_source('cbr.mp3', analysis)

    def test_match_and_search_variants_keep_remix_and_clean_exclusions(self):
        song = {'artist': 'SNAP!', 'title': 'Rhythm Is A Dancer (12" Mix)', 'seconds': 413.616}
        proposed = candidate('Snap! - Rhythm Is A Dancer (7-inch Mix).flac', seconds=220)
        self.assertEqual(audio.assess(song, proposed, 3), '')
        self.assertIn('7-inch', audio.release_mismatch(song['title'], proposed.matched_title))
        for version in ('Wrong Name Remix', 'Clean', 'Music Video'):
            other = candidate(f'Snap! - Rhythm Is A Dancer ({version}).flac')
            self.assertTrue(audio.assess(song, other, 3))
        self.assertEqual(sync.release_form('Rhythm Is A Dancer (Original Mix)'), 'original mix')
        atb = {'artist': 'ATB', 'title': '9PM "Till I Come" (Original Mix)', 'seconds': 381.48}
        self.assertIn('atb till i come', sync.soulseek_search_plan(atb).core)
        self.assertEqual(audio.assess(atb, candidate('ATB/Till I Come.flac', seconds=381), 3), '')
        still = {'artist': 'Foreign Beggars', 'artists': ['Foreign Beggars'], 'featured_artists': ['Skrillex'],
                 'title': 'Still Getting It', 'seconds': 247.893}
        self.assertIn('skrillex still gettin it', sync.soulseek_search_plan(still).core)
        self.assertEqual(audio.assess(still, candidate('Foreign Beggars - Still Gettin\' It.mp3', bitrate=320,
                                                      seconds=248), 3), '')

    def test_credible_lossless_with_no_sharp_edge_is_likely_improvement(self):
        def evidence(codec, band):
            return {'metadata': {'codec': codec}, 'decoded_duration': 210.9, 'status': 'REVIEW',
                    'cutoff_hz': None, 'high_band_db': band}
        original, source, output = evidence('mp3', -14.9), evidence('flac', -16.6), evidence('mp3', -16.5)
        self.assertEqual(audio_quality.compare_quality(original, output, source=source)[0], 'Likely improvement')
        source['spectral_ceiling'] = {'edge_hz': 15560, 'matching': 7, 'sampled': 7}
        source['high_band_db'] = -82
        self.assertEqual(audio_quality.compare_quality(original, output, source=source)[0], 'Uncertain')
        self.assertIn('Suspected lower-bitrate', audio_quality.source_quality(source))


class ApprovalTests(unittest.TestCase):
    def test_old_automatic_and_interrupted_apply_actions_are_never_replayed(self):
        from test_overnight_upgrade import Daemon

        track = {'path': '/test/track.mp3', 'status': 'review', 'id': 'track', 'item': {}, 'attempts': []}
        with tempfile.TemporaryDirectory() as folder:
            for automatic in (True, False):
                with self.subTest(automatic=automatic):
                    t = {**track, 'action': {'kind': 'apply', 'automatic': automatic, 'after_hash': 'earlier'}}
                    state = {'version': 2, 'id': 'session', 'mode': 'paused', 'automatic': True, 'ends': 12345,
                             'tracks': [t], 'settings': vars(overnight.Settings())}
                    store = overnight.Store(Path(folder)/str(automatic))
                    scheduler = overnight.Scheduler(store, state, {}, backend=Daemon(), clock=lambda: 10000)
                    try:
                        with patch.object(library, 'apply') as apply, patch.object(scheduler, 'report'):
                            scheduler.resume()
                            scheduler.tick()
                            apply.assert_not_called()
                        self.assertFalse(state['automatic'])
                        if automatic:
                            self.assertNotIn('action', t)
                        else:
                            self.assertIn('interrupted', t['action']['error'])
                    finally:
                        scheduler.close()

    def test_explicit_approval_is_required(self):
        with self.assertRaisesRegex(ValueError, 'manual approval'):
            library.apply({'status': 'review'}, Mock())

    def test_saving_alternate_preserves_original_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            original, staged, target = (root/f'{name}.mp3' for name in ('original', 'staged', 'alternate'))
            original.write_bytes(b'original')
            staged.write_bytes(b'candidate')
            row = {'path': str(original), 'verified': {'alternate': True, 'staged': str(staged),
                                                       'staged_hash': library.digest(staged)}}
            with self.assertRaises(FileExistsError):
                library.save_alternate(row, original)
            library.save_alternate(row, target)
            self.assertEqual(original.read_bytes(), b'original')
            self.assertEqual(target.read_bytes(), b'candidate')


class ReviewLayoutTests(unittest.TestCase):
    def test_toolbar_and_scrollbars_at_laptop_window_sizes(self):
        # Some macOS Tk builds abort before TclError if WindowServer is unavailable.
        result = subprocess.run([sys.executable, '-c', 'from test_overnight_safety_policy import *; '
                                 'ReviewLayoutTests()._native_layout()'],
                                capture_output=True, text=True, timeout=15)
        if result.returncode < 0 or 'Tk display unavailable' in result.stderr:
            self.skipTest('Native Tk window server is unavailable')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_dashboard_keeps_table_and_review_controls_visible(self):
        result = subprocess.run([sys.executable, '-c', 'from test_overnight_safety_policy import *; '
                                 'ReviewLayoutTests()._native_dashboard()'],
                                capture_output=True, text=True, timeout=15)
        if result.returncode < 0 or 'Tk display unavailable' in result.stderr:
            self.skipTest('Native Tk window server is unavailable')
        self.assertEqual(result.returncode, 0, result.stderr)

    def _native_dashboard(self):
        import tkinter as tk
        from tkinter import messagebox, ttk
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk display unavailable: {exc}')
        root.withdraw()
        try:
            with patch.object(gui, 'Controller', return_value=SimpleNamespace(events=Queue())):
                view = gui.OvernightWindow(root, tk, ttk, messagebox, sync.default_config())
            view.window.geometry('760x450')
            rows = [{'path': f'/fixture/Track {i}.mp3', 'item': {'artist': 'DJ', 'title': f'Track {i}'},
                     'playlists': [], 'priority': 3, 'current_kbps': 320, 'estimated_source_kbps': 128,
                     'current_duration': 133} for i in range(3)]
            view.set_catalog(rows, [])
            view.tree.selection_set(rows[1]['path'])
            view.move_priority(-1)
            root.update()
            self.assertEqual(view.scope_tracks()[0]['path'], rows[1]['path'])
            self.assertIn('MP3 320 → ~128', view.tree.item(rows[1]['path'], 'values'))
            self.assertIn('2:13', view.tree.item(rows[1]['path'], 'values'))
            self.assertGreater(view.tree.winfo_height(), 100)
            bottom = view.window.winfo_rooty() + view.window.winfo_height()
            for button in (view.choose, view.buttons['Start'], view.buttons['Review Upgrades']):
                self.assertTrue(button.winfo_ismapped())
                self.assertLessEqual(button.winfo_rooty() + button.winfo_height(), bottom)
        finally:
            root.destroy()

    def _native_layout(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk display unavailable: {exc}')
        root.withdraw()
        with tempfile.TemporaryDirectory() as folder:
            staged = Path(folder)/'stage.mp3'
            staged.touch()
            base = {'status': 'review', 'path': str(staged), 'item': {'artist': 'DJ', 'title': 'Track'},
                    'verified': {'staged': str(staged), 'aligned': True, 'applicable': True,
                                 'timing_alignment': {'reason': 'Waveform evidence. ' * 130}}}
            rows = [{**copy.deepcopy(base), 'id': str(n)} for n in range(30)]
            rows[1]['verified'].update(applicable=False, approval_blocker='Waveforms differ')
            fake = SimpleNamespace(window=root, tk=tk, ttk=ttk, can_run=lambda: True,
                                   state={'tracks': rows}, selected_track=lambda: rows[0])
            window = gui.OvernightWindow.review(fake)

            def descendants(widget):
                for child in widget.winfo_children():
                    yield child
                    yield from descendants(child)

            for width, height in ((560, 330), (740, 480), (920, 580)):
                window.geometry(f'{width}x{height}')
                root.update()
                widgets = tuple(descendants(window))
                buttons = [w for w in widgets if isinstance(w, ttk.Button)]
                self.assertEqual(len(buttons), 7)
                for button in buttons:
                    self.assertTrue(button.winfo_ismapped())
                    self.assertLessEqual(button.winfo_rooty()+button.winfo_height(),
                                         window.winfo_rooty()+window.winfo_height())
                    self.assertLessEqual(button.winfo_rootx()+button.winfo_width(),
                                         window.winfo_rootx()+window.winfo_width())
                apply = next(w for w in buttons if w['text'] == 'Apply Upgrade')
                self.assertFalse(apply.instate(('disabled',)))
                self.assertEqual(sum(isinstance(w, ttk.Scrollbar) for w in widgets), 2)
                self.assertLess(next(w for w in widgets if isinstance(w, tk.Text)).yview()[1], 1)
            listing = next(w for w in widgets if isinstance(w, tk.Listbox))
            listing.selection_clear(0, 'end')
            listing.selection_set(1)
            listing.event_generate('<<ListboxSelect>>')
            root.update()
            self.assertTrue(apply.instate(('disabled',)))
        root.destroy()
