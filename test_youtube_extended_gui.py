"""Display-free GUI contracts. All online, browser, and dialog boundaries are fake."""
import copy
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import youtube_extended_gui as gui


class Var:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


def plan():
    return {"schema": 1, "path": "/tmp/fake-plan.json", "phase": "review", "limit": None, "snapshot_complete": True,
            "source": {"id": "PLabcdefghijk", "title": "Source", "channel_id": "owner"},
            "rows": [{"index": 0, "video_id": "original_01", "title": "Original", "seconds": 180,
                      "state": "MATCHES", "available": True, "playlist_item_id": "item-0",
                      "decision": None, "candidates": [
                          {"video_id": "candidate01", "title": "Extended", "seconds": 300,
                           "rating": "Strong", "eligible": True}]}],
            "skip_unavailable": False, "journal": {}}


def window():
    item = gui.Window.__new__(gui.Window)
    item.runner = gui.JobRunner()
    item.workflow = Mock()
    item.api_module = Mock()
    item.reader_module = Mock()
    item.engine = Mock()
    item.engine.config_load.return_value = {"tools": {}}
    item.runtime = Mock()
    item.data_dir = Path("/tmp/fake-updater")
    item.top = Mock()
    item.messagebox = Mock()
    item.messagebox.askyesno.return_value = False
    item.filedialog = Mock()
    item.plan = plan()
    item.active, item.closing, item.retry_insert = True, False, False
    item.scanning = False
    item.scan_progress = Mock()
    item.scan_status = Var()
    item.controls = []
    item.cancel_button = Mock()
    item.copy_button, item.open_copy_button = Mock(), Mock()
    item.replace_button, item.append_button, item.append_target = Mock(), Mock(), Mock()
    item.saved_targets = {}
    item.cell_colors = True
    item.table = Mock()
    item.table.selection.return_value = ("0",)
    item.table.get_children.return_value = []
    item.candidate_box = Mock()
    item.candidate_box.current.return_value = 0
    item.confidence_status = Mock()
    item.style = Mock()
    item.limit_side = Var("First N")
    item.min_duration_increase = Var("10")
    item.candidates = item.plan["rows"][0]["candidates"]
    for name, value in {"key": "secret-key", "client": "/tmp/client.json", "source": "https://www.youtube.com/playlist?list=PLabcdefghijk", "limit": "", "title": "Source - Extended", "skip": False, "status": "", "connection": "", "path_text": "", "copy_text": "", "choice": ""}.items():
        setattr(item, name, Var(value))
    item.credit_details = Var()
    item.log = Mock()
    return item


class HelpersTests(unittest.TestCase):
    def test_video_links_are_canonical(self):
        self.assertEqual(gui.video_url("candidate01"), "https://www.youtube.com/watch?v=candidate01")

    def test_video_links_reject_arbitrary_scheme_and_bad_ids(self):
        for value in ("javascript:alert(1)", "https://evil.test/x", "abc", "candidate01&x=y", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                gui.video_url(value)

    def test_playlist_links_strip_untrusted_extras(self):
        self.assertEqual(gui.playlist_url("https://music.youtube.com/playlist?list=PLabcdefghijk&next=evil"), "https://www.youtube.com/playlist?list=PLabcdefghijk")

    def test_playlist_rejects_other_hosts_and_schemes(self):
        for value in ("https://soundcloud.com/a/sets/b", "https://youtube.com.evil/playlist?list=PLabcdefghijk", "javascript:foo", "https://youtube.com@evil/playlist?list=PLabcdefghijk", "https://youtube.com/playlist?list=PLabcdefghijk&list=PLdifferent01"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                gui.playlist_url(value)

    def test_first_n(self):
        self.assertIsNone(gui.first_n(" "))
        self.assertEqual(gui.first_n(" 3 "), 3)
        for value in ("0", "-1", "1.5", "bad", "5001"):
            with self.assertRaises(ValueError):
                gui.first_n(value)

    def test_duration(self):
        self.assertEqual(gui.duration(301), "5:01")
        self.assertEqual(gui.duration(None), "?")

    def test_only_eligible_review_or_strong(self):
        self.assertTrue(gui.eligible({"rating": "Review", "eligible": True}))
        self.assertFalse(gui.eligible({"rating": "Strong", "eligible": False}))
        self.assertFalse(gui.eligible({"rating": "Rejected", "eligible": True}))

    def test_error_does_not_disclose_credentials(self):
        self.assertNotIn("TOPSECRET", gui.error_text(RuntimeError("TOPSECRET token=abc")))
        error = type("AuthorizationError", (Exception,), {})("TOPSECRET")
        self.assertNotIn("Connect Google", gui.error_text(error))
        self.assertIn("yt-dlp", gui.error_text(ImportError("secret path")))


class RunnerTests(unittest.TestCase):
    def test_one_worker_and_queue_only(self):
        runner = gui.JobRunner()
        entered, release = threading.Event(), threading.Event()
        identities = []

        def operation(cancel, progress):
            identities.append(threading.get_ident())
            entered.set()
            self.assertTrue(release.wait(2))
            progress({"phase": "review"})
            return {"state": "complete"}

        self.assertTrue(runner.start("job", operation))
        self.assertTrue(entered.wait(2))
        self.assertFalse(runner.thread.daemon)
        self.assertFalse(runner.start("other", Mock()))
        release.set()
        runner.thread.join(2)
        events = runner.drain()
        self.assertFalse(runner.busy)
        self.assertNotEqual(identities[0], threading.get_ident())
        self.assertEqual([event[0] for event in events], ["progress", "result"])

    def test_cancel_waits_for_journal_result(self):
        runner = gui.JobRunner()
        entered, committed = threading.Event(), threading.Event()

        def operation(cancel, progress):
            entered.set()
            self.assertTrue(cancel.wait(2))
            committed.set()
            return {"state": "cancelled", "journaled": True}

        runner.start("copy", operation)
        self.assertTrue(entered.wait(2))
        runner.cancel.set()
        runner.thread.join(2)
        events = runner.drain()
        self.assertTrue(committed.is_set())
        self.assertEqual(events[-1][1][1]["state"], "cancelled")

    def test_worker_errors_are_queued(self):
        runner = gui.JobRunner()
        runner.start("scan", lambda cancel, progress: 1 / 0)
        runner.thread.join(2)
        event = runner.drain()[0]
        self.assertEqual(event[0], "error")
        self.assertIsInstance(event[1][1], ZeroDivisionError)


class WindowTests(unittest.TestCase):
    def setUp(self):
        self.w = window()
        self.browser = patch.object(gui.webbrowser, "open", side_effect=AssertionError("Unexpected browser"))
        self.browser.start()
        self.addCleanup(self.browser.stop)

    def test_approve_is_local_and_source_unchanged(self):
        original = copy.deepcopy(self.w.plan["source"])
        self.w.approve()
        self.w.workflow.set_decision.assert_called_once_with(self.w.plan, 0, "candidate01")
        self.w.api_module.assert_not_called()
        self.w.api_module.create_api.assert_not_called()
        self.w.workflow.create_copy.assert_not_called()
        self.assertEqual(self.w.plan["source"], original)

    def test_rejected_candidate_cannot_be_approved(self):
        self.w.candidates[0]["eligible"] = False
        with self.assertRaises(ValueError):
            self.w.approve()
        self.w.workflow.set_decision.assert_not_called()

    def test_keep_is_local(self):
        self.w.keep()
        self.w.workflow.set_decision.assert_called_once_with(self.w.plan, 0, None)
        self.w.api_module.create_api.assert_not_called()


    def test_scan_has_no_copy_or_approval(self):
        self.w._start = Mock()
        self.w.min_duration_increase.set("18")
        self.w.scan()
        operation = self.w._start.call_args.args[1]
        operation(threading.Event(), Mock())
        self.w.workflow.scan_playlist.assert_called_once()
        self.assertEqual(self.w.workflow.scan_playlist.call_args.kwargs['min_duration_increase'], 18)
        self.w.workflow.create_copy.assert_not_called()
        self.w.workflow.set_decision.assert_not_called()
        self.w.api_module.authorize.assert_not_called()
        self.w.api_module.create_api.assert_not_called()
        self.w.reader_module.YtDlpReader.assert_called_once()
        self.assertIs(self.w.workflow.scan_playlist.call_args.args[0], self.w.reader_module.YtDlpReader.return_value)

    def test_resume_passes_saved_path_to_credential_free_reader(self):
        self.w._start = Mock()
        self.w.scan(resume=True)
        cancel, progress = threading.Event(), Mock()
        self.w._start.call_args.args[1](cancel, progress)
        self.assertEqual(self.w.workflow.scan_playlist.call_args.kwargs['plan_path'], self.w.plan['path'])
        self.w.api_module.create_api.assert_not_called()

    def test_scan_animates_with_unknown_then_known_progress_and_blocks_duplicate(self):
        entered, next_track, completed = (threading.Event() for _ in range(3))

        def scan(*args, cancel, progress, **kwargs):
            progress({'phase': 'snapshot'})
            entered.set()
            if next_track.wait(3):
                progress({'phase': 'search', 'current': 11, 'total': 80})
            completed.wait(3)
            return {**plan(), 'phase': 'review'}

        self.w.workflow.scan_playlist.side_effect = scan
        scan_button = Mock()
        self.w.controls.append((scan_button, 'normal'))
        self.w.scan()
        thread = self.w.runner.thread
        try:
            self.assertTrue(entered.wait(2))
            scan_button.state.assert_called_with(('disabled',))
            self.w.scan_progress.start.assert_called_once()
            self.w.scan()
            self.w.scan(resume=True)
            self.w.workflow.scan_playlist.assert_called_once()
            self.w.poll()
            self.assertEqual(self.w.scan_status.get(), 'Reading playlist metadata…')
            self.assertFalse(self.w.scan_progress.stop.called)
            next_track.set()
            kind, payload = self.w.runner.events.get(timeout=2)
            self.w.runner.events.put((kind, payload))
            self.w.poll()
            self.assertEqual(self.w.scan_status.get(), 'Scanning 12 of 80 tracks')
        finally:
            next_track.set()
            completed.set()
            thread.join(3)
        self.w.poll()
        self.w.scan_progress.stop.assert_called_once()
        self.w.scan_progress.grid_remove.assert_called_once()
        self.assertEqual(self.w.scan_status.get(), 'Scan completed')
        scan_button.state.assert_called_with(('!disabled',))

    def test_cancel_stops_animation_and_resume_reuses_the_partial_scan(self):
        entered = threading.Event()

        def scan(*args, cancel, progress, **kwargs):
            entered.set()
            cancel.wait(3)
            return {**plan(), 'phase': 'cancelled'}

        self.w.workflow.scan_playlist.side_effect = scan
        self.w.scan()
        self.assertTrue(entered.wait(2))
        self.w.cancel()
        self.assertEqual(self.w.scan_status.get(), 'Pausing scan…')
        self.w.runner.thread.join(3)
        self.w.poll()
        self.w.scan_progress.stop.assert_called_once()
        self.assertEqual(self.w.scan_status.get(), 'Scan paused')
        self.w.workflow.scan_playlist.side_effect = None
        self.w.workflow.scan_playlist.return_value = {**plan(), 'phase': 'review'}
        self.w.scan(resume=True)
        self.w.runner.thread.join(3)
        self.w.poll()
        self.assertEqual(self.w.scan_status.get(), 'Scan completed')
        self.assertEqual(self.w.workflow.scan_playlist.call_args.kwargs['plan_path'], plan()['path'])

    def test_append_passes_selected_saved_playlist_to_workflow(self):
        self.w.saved_targets = {'Download Set': 'PLdestination123'}
        self.w.append_target.get.return_value = 'Download Set'
        self.w.workflow.load_plan.return_value = plan()
        self.w._start = Mock()
        self.w.edit_playlist('append')
        cancel, progress = threading.Event(), Mock()
        self.w._start.call_args.args[1](cancel, progress)
        self.w.workflow.edit_playlist.assert_called_once_with(
            self.w.api_module.create_api.return_value, self.w.workflow.load_plan.return_value,
            'append', 'PLdestination123', cancel=cancel, progress=progress, retry_uncertain=False)

    def test_spotify_client_id_is_saved_prefilled_reused_and_cleared(self):
        old_id, new_id = 'a' * 32, 'b' * 32
        settings = {'tools': {'yt-dlp': '/example'}, 'spotify_client_id': old_id}
        self.w.engine.config_load.side_effect = lambda: dict(settings)
        def save(updated):
            settings.clear()
            settings.update(updated)
        self.w.engine.config_save.side_effect = save
        with patch('tkinter.simpledialog.askstring', side_effect=[new_id, '']) as prompt:
            self.w.edit_spotify_client_id()
            self.assertEqual(prompt.call_args.kwargs['initialvalue'], old_id)
            reopened = window()
            reopened.engine = self.w.engine
            reopened._start = Mock()
            reopened.source.set('https://open.spotify.com/playlist/' + 'S' * 22)
            reopened.scan()
            reopened._start.call_args.args[1](threading.Event(), Mock())
            self.assertEqual(prompt.call_count, 1)
            self.assertEqual(reopened.workflow.scan_playlist.call_args.kwargs['spotify_client_id'], new_id)
            reopened.edit_spotify_client_id()
            self.assertEqual(prompt.call_args.kwargs['initialvalue'], new_id)
        self.assertEqual(settings, {'tools': {'yt-dlp': '/example'}})

    def test_partial_scan_error_loads_recoverable_plan_in_window(self):
        self.w.runner.events.put(("progress", {"phase": "search", "path": "/tmp/partial.json"}))
        self.w.runner.events.put(("error", ("Scan", OSError("offline"))))
        self.w.workflow.load_plan.return_value = plan()
        self.w._set_plan = Mock()
        self.w.poll()
        self.w.workflow.load_plan.assert_called_once_with("/tmp/partial.json")
        self.w._set_plan.assert_called_once_with(self.w.workflow.load_plan.return_value)
        self.w.messagebox.askyesno.assert_not_called()
        self.w.scan_progress.stop.assert_called_once()
        self.assertEqual(self.w.scan_status.get(), 'Scan failed')

    def test_saved_failure_shows_category_and_resume_action(self):
        value = plan()
        for category, message in [('budget', 'local budget'), ('http_429', 'HTTP 429'),
                                  ('http_403', 'HTTP 403'), ('timeout', 'timed out'),
                                  ('extractor', 'extract usable YouTube metadata')]:
            with self.subTest(category=category):
                self.w.runner.events.put(('result', ('Load', {**value, 'failure': category})))
                self.w.poll()
                self.assertIn(message, self.w.status.get())
                self.assertIn('resum', self.w.status.get().lower())

    def test_recommendation_updates_to_strong_and_preserves_manual_choice(self):
        row = self.w.plan['rows'][0]
        review = row['candidates'][0]
        review.update(rating='Review', verified=True, view_count=1_000_000)
        self.assertEqual(gui.proposal(row)['video_id'], review['video_id'])
        strong = {**review, 'video_id': 'candidate02', 'title': 'Confirmed Extended Mix',
                  'rating': 'Strong', 'view_count': 100}
        row['candidates'].append(strong)
        self.w.render()
        self.assertEqual(self.w.table.insert.call_args.kwargs['values'][-1], 'Strong')
        self.assertIn(strong['title'], self.w.choice.get())
        row['decision'] = review['video_id']
        self.w.render()
        self.assertEqual(self.w.table.insert.call_args.kwargs['values'][-1], 'Review')

    def test_review_shows_artists_confidence_and_durations(self):
        row = self.w.plan['rows'][0]
        row['identity'] = {'artist': 'Original Artist', 'title': 'Original'}
        row['candidates'][0].update(score=90, artist_credit='Proposed Artist')
        self.w.render()
        values = self.w.table.insert.call_args.kwargs['values']
        self.assertEqual(values, ('Original Artist', 'Original', '3:00',
                                  'Proposed Artist', 'Extended', '5:00', 'Strong'))
        self.assertNotIn('tags', self.w.table.insert.call_args.kwargs)
        self.w.table.tk.call.assert_called_with(self.w.table._w, 'tag', 'cell', 'add',
                                               'Strong', (('0', 'rating'),))
        self.w.confidence_status.configure.assert_called_with(text='')

    def test_review_hides_equal_length_candidates_from_saved_scans(self):
        row = self.w.plan['rows'][0]
        row['candidates'][0]['seconds'] = row['seconds']
        row['decision'] = row['candidates'][0]['video_id']
        self.w.render()
        self.assertEqual(self.w.candidates, [])
        self.assertEqual(self.w.table.insert.call_args.kwargs['values'][4], 'None (keep original)')

    def test_loaded_review_candidates_sort_by_views_and_recommend_the_most_viewed(self):
        row = self.w.plan['rows'][0]
        missing = row['candidates'][0]
        missing.update(rating='Review', score=88)
        less_viewed = {**missing, 'video_id': 'candidate02', 'title': 'Fewer views', 'view_count': 200,
                       'verified': True}
        more_viewed = {**missing, 'video_id': 'candidate03', 'title': 'Most views', 'view_count': '1000',
                       'verified': False, 'score': 45}
        row['candidates'].extend([less_viewed, more_viewed])
        self.w.render()
        self.assertEqual(self.w.candidates, [more_viewed, less_viewed, missing])
        self.assertEqual(gui.proposal(row), more_viewed)
        self.assertIn(more_viewed['title'], self.w.choice.get())

    def test_confidence_tags_use_dark_theme_foreground_only(self):
        self.w.style.lookup.return_value = '#202020'
        self.w.top.winfo_rgb.return_value = (8224, 8224, 8224)
        self.w.configure_confidence_colors()
        for rating, color in [('Strong', '#78d99b'), ('Review', '#f5c451'), ('Rejected', '#ff9191')]:
            with self.subTest(rating=rating):
                self.w.table.tag_configure.assert_any_call(rating, foreground=color)

    def test_unrelated_search_hits_are_hidden_from_review(self):
        candidate = self.w.plan['rows'][0]['candidates'][0]
        row = self.w.plan['rows'][0]
        row['candidates'].insert(0, {**candidate, 'video_id': 'different01', 'title_match': False,
                                    'rating': 'Rejected', 'eligible': False})
        self.w.render()
        self.assertEqual(self.w.candidates, [candidate])
        self.assertEqual(gui.proposal(row), candidate)

    def test_already_extended_rows_are_hidden_without_reindexing_the_review(self):
        row = self.w.plan['rows'][0]
        self.w.plan['rows'] = [{**row, 'state': 'ALREADY_EXTENDED'}, {**row, 'index': 1}]
        self.w.table.selection.return_value = ()
        self.w.render()
        self.w.table.insert.assert_called_once()
        self.assertEqual(self.w.table.insert.call_args.kwargs['iid'], '1')
        self.w.table.selection_set.assert_called_once_with('1')

    def test_resume_requires_loaded_plan(self):
        self.w.plan = None
        with self.assertRaises(ValueError):
            self.w.scan(resume=True)

    def test_load_uses_workflow_validation_only(self):
        self.w.filedialog.askopenfilename.return_value = "/tmp/loaded.json"
        self.w._start = Mock()
        self.w.load()
        self.w._start.call_args.args[1](threading.Event(), Mock())
        self.w.workflow.load_plan.assert_called_once_with("/tmp/loaded.json")
        self.w.api_module.create_api.assert_not_called()

    def test_set_plan_restores_limit_and_no_autoapproval(self):
        self.w.render = Mock()
        loaded = plan()
        loaded["limit"] = 4
        loaded["min_duration_increase"] = 22
        self.w._set_plan(loaded)
        self.assertEqual(self.w.limit.get(), "4")
        self.assertEqual(self.w.min_duration_increase.get(), "22")
        self.w.workflow.set_decision.assert_not_called()
        self.assertIsNone(loaded["rows"][0]["decision"])

    def test_load_partial_snapshot_without_source_title(self):
        self.w.render = Mock()
        loaded = plan()
        loaded['source'] = {'id': 'PLabcdefghijk', 'title': None}
        loaded['rows'] = []
        loaded['snapshot_complete'] = False
        self.w._set_plan(loaded)
        self.w.render.assert_called_once()


    def test_open_candidate_ignores_arbitrary_plan_url(self):
        self.w.candidates[0]["url"] = "javascript:alert(1)"
        with patch.object(gui.webbrowser, "open") as browser:
            self.w.open_video(True)
        browser.assert_called_once_with("https://www.youtube.com/watch?v=candidate01")


    def test_busy_controls_and_approval_are_blocked(self):
        self.w.runner.thread = Mock()
        self.w.controls = [(Mock(), "normal"), (self.w.candidate_box, "readonly")]
        self.w._enabled(False)
        for control, _ in self.w.controls:
            control.state.assert_called_with(("disabled",))
        self.w.approve()
        self.w.keep()
        self.w.workflow.set_decision.assert_not_called()
        self.w.messagebox.askyesno.assert_not_called()

    def test_close_cancels_without_destroying_until_finished(self):
        self.w.runner.thread = Mock()
        self.w.close()
        self.assertTrue(self.w.runner.cancel.is_set())
        self.assertTrue(self.w.closing)
        self.w.top.destroy.assert_not_called()
        self.w.runner.thread = None
        self.w.close()
        self.w.top.destroy.assert_called_once()
        self.assertFalse(self.w.active)

    def test_destroyed_window_does_not_poll_tk(self):
        self.w._destroyed(type("Event", (), {"widget": self.w.top})())
        self.w.poll()
        self.w.top.after.assert_not_called()
        self.assertTrue(self.w.runner.cancel.is_set())

    def test_shutdown_cancels_and_joins_without_tk(self):
        self.w.runner.thread = Mock()
        self.w.runner.thread.is_alive.return_value = True
        self.assertFalse(self.w.shutdown(timeout=0.01))
        self.w.runner.thread.join.assert_called_once_with(0.01)
        self.assertTrue(self.w.runner.cancel.is_set())
        self.w.top.assert_not_called()
        self.w.top.destroy.assert_not_called()
        self.w.log.configure.assert_not_called()


    def test_real_local_decision_persists_without_network(self):
        import youtube_extended
        with tempfile.TemporaryDirectory() as directory:
            self.w.plan["path"] = str(Path(directory) / "plan.json")
            self.w.workflow = youtube_extended
            self.w.approve()
            loaded = youtube_extended.load_plan(self.w.plan["path"])
            self.assertEqual(loaded["rows"][0]["decision"], "candidate01")
            self.assertEqual(loaded["source"], plan()["source"])
            self.w.candidate_box.current.return_value = len(self.w.candidates)
            self.w.approve()
            loaded = youtube_extended.load_plan(self.w.plan['path'])
            self.assertIsNone(loaded['rows'][0]['decision'])
            self.assertTrue(loaded['rows'][0]['keep_original'])
            self.assertEqual(self.w.choice.get(), gui._KEEP_ORIGINAL)
            self.assertEqual(gui.proposal(loaded['rows'][0]), {})

    def test_create_copy_is_explicit_and_uses_recommendations(self):
        self.w._start = Mock(return_value=True)
        self.w.workflow.load_plan.return_value = self.w.plan
        self.w.create_copy()
        self.w.api_module.create_api.assert_not_called()
        cancel, progress = threading.Event(), Mock()
        self.w._start.call_args.args[1](cancel, progress)
        self.w.api_module.create_api.assert_called_once_with(self.w.data_dir, cancel=cancel)
        self.w.workflow.create_copy.assert_called_once_with(
            self.w.api_module.create_api.return_value, self.w.plan, cancel=cancel, progress=progress,
            retry_uncertain=False, use_recommendations=True)
        self.assertEqual(self.w.plan['copy_title'], 'Source - Extended')

    def test_google_connect_runs_only_when_requested(self):
        self.w.filedialog.askopenfilename.return_value = '/tmp/client.json'
        self.w.api_module.load_settings.return_value = {'api_key': ''}
        self.w._start = Mock()
        self.w.connect()
        self.w.api_module.authorize.assert_not_called()
        cancel = threading.Event()
        self.w._start.call_args.args[1](cancel, Mock())
        self.w.api_module.authorize.assert_called_once_with(self.w.data_dir, '/tmp/client.json', cancel=cancel)


class ConstructionTests(unittest.TestCase):
    def test_mock_construction_credential_free_and_no_network(self):
        tk, ttk = Mock(), Mock()
        tk.Toplevel.return_value.winfo_screenheight.return_value = 1080
        tk.StringVar.side_effect = lambda parent, value="": Var(value)
        tk.BooleanVar.side_effect = lambda parent, value=False: Var(value)
        engine = Mock(DATA=Path("/tmp/fake-data"))
        engine.config_load.return_value = {'playlists': [
            {'name': 'Saved set', 'url': 'https://www.youtube.com/playlist?list=PLdestination123'},
            {'name': 'SoundCloud set', 'url': 'https://soundcloud.com/a/sets/b'},
        ]}
        dialogs = (Mock(), Mock())
        with patch("youtube_api.load_settings", side_effect=AssertionError("Credential access")), patch("youtube_api.load_credentials", side_effect=AssertionError("Credential access")), patch("youtube_api.create_api") as create_api, patch("youtube_api.authorize") as authorize:
            w = gui.open_window(Mock(), tk, ttk, dialogs, engine, Mock(), {"url": "https://www.youtube.com/playlist?list=PLabcdefghijk"})
        self.assertIs(w.window, w.top)
        w.top.grab_set.assert_called_once()
        self.assertEqual(w.data_dir, Path("/tmp/fake-data/YouTube Updater"))
        self.assertEqual(w.saved_targets, {'Saved set': 'PLdestination123'})
        labels = [call.kwargs.get('text', '') for call in ttk.Button.call_args_list]
        self.assertIn('Connect Google', labels)
        self.assertIn('Create Private Copy', labels)
        self.assertIn('Open Copy', labels)
        self.assertIn('Open Original', labels)
        self.assertIn('Open Candidate', labels)
        self.assertEqual(ttk.Treeview.call_args.kwargs['height'], 20)
        self.assertEqual(w.source.get(), "https://www.youtube.com/playlist?list=PLabcdefghijk")
        create_api.assert_not_called()
        authorize.assert_not_called()
        dialogs[1].assert_not_called()

    def test_mock_construction_accepts_initial_soundcloud(self):
        tk, ttk = Mock(), Mock()
        tk.Toplevel.return_value.winfo_screenheight.return_value = 1080
        tk.StringVar.side_effect = lambda parent, value="": Var(value)
        tk.BooleanVar.side_effect = lambda parent, value=False: Var(value)
        with patch("youtube_api.load_settings", return_value={}), patch("youtube_api.load_credentials", return_value=None):
            w = gui.open_window(Mock(), tk, ttk, (Mock(), Mock()), Mock(DATA="/tmp/fake"), Mock(), "https://soundcloud.com/a/sets/b")
        self.assertEqual(w.source.get(), 'https://soundcloud.com/a/sets/b')


if __name__ == "__main__":
    unittest.main()
