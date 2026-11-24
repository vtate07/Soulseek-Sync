"""Mode and destination controls without a display, subprocess, or network."""
import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import soulseek_dj_gui as gui
from soulseek_dj_sync import writable_playlist_folder


class Variable:
    def __init__(self, value=''):
        self.value = value
        self.callbacks = []

    def get(self):
        return self.value

    def set(self, value):
        self.value = value
        for callback in self.callbacks:
            callback('', '', '')

    def trace_add(self, mode, callback):
        self.callbacks.append(callback)


class ModeControlsTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix='dj-modes-')
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.library = self.root / 'Music'
        self.cfg = {'output_dir': str(self.library), 'playlists': [
            {'name': 'bassline', 'url': 'https://www.youtube.com/playlist?list=bassline'},
            {'name': 'house', 'url': 'https://www.youtube.com/playlist?list=house'}]}
        self.engine = SimpleNamespace(config_load=lambda: copy.deepcopy(self.cfg), config_save=Mock(),
                                      slug=lambda name: name, __file__='engine',
                                      writable_playlist_folder=writable_playlist_folder)
        self.tk = SimpleNamespace(StringVar=Variable, BooleanVar=Variable, Menu=Mock(),
                                  Text=Mock(side_effect=lambda *a, **k: Mock()))
        self.ttk = SimpleNamespace(**{name: Mock(side_effect=lambda *a, **k: Mock()) for name in
            ('Frame', 'Label', 'Combobox', 'Entry', 'Button', 'Treeview', 'Scrollbar', 'Checkbutton', 'Menubutton')})
        self.ttk.Treeview.side_effect = lambda *args, **kwargs: Mock(selection=Mock(return_value=()))

        def radio(*args, **kwargs):
            widget = Mock()
            def invoke():
                kwargs['variable'].set(kwargs['value'])
                kwargs['command']()
            widget.invoke.side_effect = invoke
            return widget
        self.ttk.Radiobutton = Mock(side_effect=radio)
        self.dialog = Mock()
        self.app = gui.Application(Mock(), self.tk, self.ttk, (self.dialog, Mock()), self.engine, Mock())
        self.app.tree.get_children.return_value = ()
        self.app.check_tools = Mock(return_value=True)

    def single(self):
        self.app.mode_buttons[1].invoke()

    def test_mode_and_destination_buttons(self):
        self.assertEqual([call.kwargs['value'] for call in self.ttk.Radiobutton.call_args_list],
                         ['Saved Playlist', 'Single Song', 'Playlist URL', 'default', 'custom'])
        self.assertEqual(self.ttk.Combobox.call_count, 3)
        self.assertEqual(self.ttk.Combobox.call_args.kwargs['values'], ('First', 'Last'))

    def url_mode(self):
        self.app.mode_buttons[2].invoke()
        self.app.worker = Mock(busy=False)

    def test_url_browse_remembers_exact_folder_and_default_switch_preserves_library(self):
        custom = self.root / 'New DJ set – export'
        custom.mkdir()
        self.url_mode()
        self.app.folder_entry.configure.assert_called_with(state='readonly')
        self.app.url_destination.set('custom')
        self.app._url_destination_selected()
        self.dialog.askdirectory.return_value = str(custom)
        self.app.browse()
        self.assertEqual(self.app.folder.get(), str(custom))
        settings = self.engine.config_save.call_args.args[0]
        self.assertEqual(settings, {**self.cfg, gui.PLAYLIST_FOLDER_SETTING: str(custom)})
        self.app.url_destination.set('default')
        self.app._url_destination_selected()
        self.assertEqual(self.app.folder.get(), str(self.library))
        self.app.url_destination.set('custom')
        self.app._url_destination_selected()
        self.assertEqual(self.app.folder.get(), str(custom))
        self.app.mode_buttons[0].invoke()
        self.assertEqual(self.app.folder.get(), str(self.library))

    def test_url_mode_starts_unsaved_playlist_with_selected_destination(self):
        self.cfg['playlists'] = []
        self.cfg['spotify_client_id'] = 'a' * 32
        custom = self.root / 'Export'
        custom.mkdir()
        self.url_mode()
        for url in ('https://www.youtube.com/playlist?list=PLabcdefghijk',
                    'https://soundcloud.com/artist/sets/set/s-Share?secret_token=token',
                    'https://open.spotify.com/playlist/' + 'a' * 22):
            with self.subTest(url=url):
                self.app.playlist_url.set(url)
                self.app.url_destination.set('custom')
                self.app._url_destination_selected()
                self.app.folder.set(str(custom))
                self.app._start()
                call = self.app.worker.start.call_args
                command = gui.build_command(*call.args[:4], 'events', 'cancel', **call.kwargs)
                self.assertEqual(command[-5:], ['playlist', url, '--output-dir', str(custom), '--custom-destination'])
        self.app.url_destination.set('default')
        self.app._url_destination_selected()
        self.app._start()
        self.assertIsNone(self.app.worker.start.call_args.kwargs['playlist_output_dir'])
        self.assertEqual(self.app.worker.start.call_args.args[3], str(self.library))
        self.assertEqual(self.cfg['playlists'], [])

    def test_url_mode_rejects_missing_folder_before_start_or_spotify_setup(self):
        self.url_mode()
        self.app.playlist_url.set('spotify:playlist:' + 'a' * 22)
        self.app.url_destination.set('custom')
        self.app._url_destination_selected()
        self.app.folder.set(str(self.root / 'Missing'))
        with patch('youtube_extended_gui.edit_spotify_client_id') as prompt:
            with self.assertRaisesRegex(ValueError, 'does not exist'):
                self.app._start()
        self.app.worker.start.assert_not_called()
        self.engine.config_save.assert_not_called()
        prompt.assert_not_called()

    def test_youtube_replacement_uses_the_selected_review_without_resetting_the_list(self):
        self.app.worker = Mock(busy=False)
        model = self.app.model
        replacement = {'path': str(self.library / 'Song.mp3'), 'fingerprint': 'reviewed file'}
        model.apply({'event': 'track', 'index': 0, 'state': 'REVIEW', 'replacement': replacement})
        model.apply({'event': 'track', 'index': 1, 'state': 'COMPLETED'})
        self.app.tree.selection.return_value = ('1',)
        self.app._update_replace_button()
        self.app.replace_button.configure.assert_called_with(state='disabled')
        self.app.replace_review()
        self.app.worker.start.assert_not_called()

        self.app.tree.selection.return_value = ('0',)
        self.app._update_replace_button()
        self.app.replace_button.configure.assert_called_with(state='normal')
        self.app.replace_review()
        engine, mode, source, folder = self.app.worker.start.call_args.args
        command = gui.build_command(engine, mode, source, folder, 'events', 'cancel')
        self.assertEqual(command[-3:-1], ['_replace-review', '--track'])
        self.assertEqual(json.loads(command[-1]), replacement)
        self.assertIs(self.app.model, model)
        self.app.tree.delete.assert_not_called()

    def test_folder_label_distinguishes_a_library_root_from_an_exact_append_folder(self):
        self.app.folder_label.configure.assert_called_with(text='Library root')
        self.app.saved_target.set('Playlist: house')
        self.app._saved_target_selected()
        self.app.folder_label.configure.assert_called_with(text='Destination folder')
        self.single()
        self.app.folder_label.configure.assert_called_with(text='Destination folder')
        self.app.mode_buttons[0].invoke()
        self.app.saved_target.set('Own playlist folder')
        self.app._saved_target_selected()
        self.app.folder_label.configure.assert_called_with(text='Library root')

    def test_song_row_is_hidden_in_playlist_mode_and_shown_only_in_single_mode(self):
        for widget in (self.app.source_label, self.app.source_entry):
            widget.grid_remove.assert_called()
            widget.reset_mock()
        self.single()
        for widget in (self.app.source_label, self.app.source_entry):
            widget.grid.assert_called_once_with()
            widget.grid_remove.assert_not_called()
        self.app.mode_buttons[0].invoke()
        for widget in (self.app.source_label, self.app.source_entry):
            widget.grid_remove.assert_called_once_with()

    def test_playlist_selector_is_enabled_in_single_song_mode(self):
        self.single()
        self.app.playlist_box.configure.assert_called_with(state='readonly')
        self.app.playlist_label.configure.assert_called_with(text='Save to Playlist')
        self.assertIn('Playlist: house', self.app.single_names)

    def test_single_playlist_selection_points_to_actual_local_playlist_folder(self):
        self.single()
        self.app.single_playlist.set('Playlist: house')
        self.app._playlist_selected()
        self.assertEqual(Path(self.app.folder.get()), self.library / 'house')
        self.assertEqual(self.app.playlist.get(), 'bassline')
        self.engine.config_save.assert_not_called()

    def test_start_single_keeps_song_source_and_does_not_sync_selected_playlist(self):
        self.single()
        self.app.single_playlist.set('Playlist: house')
        self.app._playlist_selected()
        source = 'https://youtu.be/abcdefghijk'
        self.app.source.set(source)
        self.app.worker = Mock(busy=False)
        self.app._start()
        args = self.app.worker.start.call_args.args
        self.assertEqual(args[1:4], ('Single Song', source, str(self.library / 'house')))
        self.assertEqual(self.app.single_playlist.get(), 'Playlist: house')
        self.engine.config_save.assert_not_called()

    def test_browse_and_manual_entry_switch_single_destination_to_custom(self):
        self.single()
        custom = self.root / 'Custom'
        self.dialog.askdirectory.return_value = str(custom)
        self.app.browse()
        self.assertEqual(self.app.single_playlist.get(), 'Custom folder')
        self.assertEqual(Path(self.app.folder.get()), custom)
        self.app.folder.set(str(self.root / 'Typed'))
        self.assertEqual(self.app.single_playlist.get(), 'Custom folder')

    def test_mode_switches_remember_independent_folders_and_song_input(self):
        self.single()
        self.app.folder.set(str(self.root / 'Custom'))
        self.app.source.set('Artist - Song')
        self.app.mode_buttons[0].invoke()
        self.assertEqual(Path(self.app.folder.get()), self.library)
        self.app.mode_buttons[1].invoke()
        self.assertEqual(Path(self.app.folder.get()), self.root / 'Custom')
        self.assertEqual(self.app.source.get(), 'Artist - Song')

    def test_playlist_shortcuts_follow_selected_library_root_without_saving_it(self):
        new_root = self.root / 'New Library'
        self.app.folder.set(str(new_root))
        self.single()
        self.app.single_playlist.set('Playlist: house')
        self.app._playlist_selected()
        self.assertEqual(Path(self.app.folder.get()), new_root / 'house')
        self.assertEqual(self.cfg['output_dir'], str(self.library))
        self.engine.config_save.assert_not_called()

    def test_removed_destination_is_retained_as_custom_not_silently_rerouted(self):
        self.single()
        self.app.single_playlist.set('Playlist: house')
        self.app._playlist_selected()
        self.cfg['playlists'].pop()
        self.app._refresh_playlists()
        self.assertEqual(self.app.single_playlist.get(), 'Custom folder')
        self.assertEqual(Path(self.app.folder.get()), self.library / 'house')

    def test_no_saved_playlists_still_allows_custom_single_download(self):
        self.cfg['playlists'] = []
        self.app._refresh_playlists()
        self.single()
        self.assertEqual(self.app.single_playlist.get(), 'Custom folder')
        self.app.folder.set(str(self.root / 'Standalone'))
        self.app.source.set('Artist - Song')
        self.app.worker = Mock(busy=False)
        self.app._start()
        self.assertEqual(self.app.worker.start.call_args.args[3], str(self.root / 'Standalone'))

    def test_mode_buttons_and_destination_are_locked_during_downloads(self):
        self.app.worker = Mock(busy=True)
        self.app._states()
        for widget in self.app.mode_buttons + [self.app.playlist_box]:
            widget.configure.assert_called_with(state='disabled')

    def test_blank_library_root_does_not_silently_save_inside_current_directory(self):
        self.app.folder.set('')
        self.single()
        self.assertEqual(self.app.folder.get(), '')
        self.app.source.set('Artist - Song')
        self.app.worker = Mock(busy=False)
        with self.assertRaisesRegex(ValueError, 'destination folder'):
            self.app._start()
        self.app.worker.start.assert_not_called()

    def test_playlist_named_custom_folder_is_not_confused_with_custom_destination(self):
        self.cfg['playlists'].append({'name': 'Custom folder', 'url': 'playlist:custom'})
        self.app._refresh_playlists()
        self.single()
        self.app.single_playlist.set('Playlist: Custom folder')
        self.app._playlist_selected()
        self.assertEqual(Path(self.app.folder.get()), self.library / 'Custom folder')

    def saved_target(self, choice):
        self.app.saved_target.set(choice)
        self.app._saved_target_selected()

    def test_saved_target_row_reuses_song_row_without_adding_a_mode(self):
        self.app.target_box.grid.assert_called_with()
        self.app.playlist_label.configure.assert_called_with(text='Source Playlist')
        self.single()
        self.app.target_box.grid_remove.assert_called_with()
        self.app.target_label.grid_remove.assert_called_with()

    def test_youtube_and_soundcloud_sources_append_to_exact_local_target(self):
        for url in ('https://www.youtube.com/playlist?list=bassline',
                    'https://soundcloud.com/artist/sets/new-set'):
            with self.subTest(url=url):
                self.cfg['playlists'][0]['url'] = url
                before = copy.deepcopy(self.cfg)
                self.saved_target('Playlist: house')
                self.app.worker = Mock(busy=False)
                self.app._start()
                call = self.app.worker.start.call_args
                self.assertEqual(call.args[2:4], (url, str(self.library / 'house')))
                self.assertEqual(call.kwargs, {'playlist_output_dir': str(self.library / 'house')})
                self.assertEqual(self.app.playlist.get(), 'bassline')
                self.assertEqual(self.cfg, before)
                self.engine.config_save.assert_not_called()

    def test_own_root_and_actual_destination_are_distinct(self):
        self.cfg['credentials'] = {'external': 'untouched'}
        self.cfg['future'] = {'x': 1}
        self.app.worker = Mock(busy=False)
        self.app._start()
        call = self.app.worker.start.call_args
        self.assertEqual(call.args[3], str(self.library))
        self.assertEqual(call.kwargs['playlist_output_dir'], str(self.library / 'bassline'))
        saved = self.engine.config_save.call_args.args[0]
        self.assertEqual(saved, self.cfg)
        self.assertEqual(self.app.library_root, str(self.library))

    def test_append_target_never_becomes_single_shortcut_root(self):
        self.saved_target('Playlist: house')
        self.single()
        self.app.single_playlist.set('Playlist: bassline')
        self.app._playlist_selected()
        self.assertEqual(Path(self.app.folder.get()), self.library / 'bassline')
        self.app.mode_buttons[0].invoke()
        self.assertEqual(Path(self.app.folder.get()), self.library / 'house')
        self.assertEqual(self.app.saved_target.get(), 'Playlist: house')
        self.assertEqual(self.app.library_root, str(self.library))

    def test_custom_saved_destination_is_exact_and_not_persisted_globally(self):
        self.saved_target('Custom folder')
        custom = self.root / 'Custom Saved'
        self.app.folder.set(str(custom))
        self.app.worker = Mock(busy=False)
        self.app._start()
        self.assertEqual(self.app.worker.start.call_args.kwargs['playlist_output_dir'], str(custom))
        self.assertEqual(self.app.library_root, str(self.library))
        self.engine.config_save.assert_not_called()

    def test_manual_or_browsed_append_target_becomes_custom_not_new_root(self):
        self.saved_target('Playlist: house')
        self.assertEqual(self.app.saved_target.get(), 'Playlist: house')
        self.app.folder.set(str(self.root / 'Typed'))
        self.assertEqual(self.app.saved_target.get(), 'Custom folder')
        self.saved_target('Playlist: house')
        self.dialog.askdirectory.return_value = str(self.root / 'Browsed')
        self.app.browse()
        self.assertEqual(self.app.saved_target.get(), 'Custom folder')
        self.assertEqual(self.app.library_root, str(self.library))

    def test_own_manual_root_changes_future_shortcuts_without_saving_until_start(self):
        new_root = self.root / 'New Library'
        self.app.folder.set(str(new_root))
        self.assertEqual(self.app.saved_target.get(), 'Own playlist folder')
        self.assertEqual(self.app.library_root, str(new_root))
        self.saved_target('Playlist: house')
        self.assertEqual(Path(self.app.folder.get()), new_root / 'house')
        self.saved_target('Own playlist folder')
        self.assertEqual(Path(self.app.folder.get()), new_root)
        self.engine.config_save.assert_not_called()

    def test_removed_saved_target_retains_exact_folder_in_both_modes(self):
        for active_single in (False, True):
            with self.subTest(single=active_single):
                self.cfg['playlists'] = copy.deepcopy(self.cfg['playlists'][:1]) + [
                    {'name': 'house', 'url': 'https://soundcloud.com/artist/sets/house'}]
                self.app._refresh_playlists()
                self.saved_target('Playlist: house')
                if active_single:
                    self.single()
                self.cfg['playlists'].pop()
                self.app._refresh_playlists()
                self.assertEqual(self.app.saved_target.get(), 'Custom folder')
                if active_single:
                    self.app.mode_buttons[0].invoke()
                self.assertEqual(Path(self.app.folder.get()), self.library / 'house')

    def test_casefold_duplicate_source_is_rejected_before_any_write(self):
        self.cfg['playlists'].append({'name': 'BASSLINE', 'url': 'different-url'})
        self.app.worker = Mock(busy=False)
        with self.assertRaisesRegex(ValueError, 'uniquely named'):
            self.app._start()
        self.app.worker.start.assert_not_called()
        self.engine.config_save.assert_not_called()

    def test_saved_target_is_disabled_with_other_controls_while_busy(self):
        self.app.worker = Mock(busy=True)
        self.app._states()
        self.app.target_box.configure.assert_called_with(state='disabled')


    def test_manage_add_uses_supported_playlist_validator_for_both_providers(self):
        for index, url in enumerate(('https://youtube.com/playlist?list=123',
                                     'https://soundcloud.com/artist/sets/set')):
            with self.subTest(url=url):
                name = 'Provider ' + str(index)
                self.tk.Toplevel = Mock(return_value=Mock())
                self.tk.Listbox = Mock(return_value=Mock())
                self.tk.StringVar = Mock(side_effect=[Variable(name), Variable(url)])
                self.engine.is_supported_playlist = Mock(return_value=True)
                self.engine.is_youtube_playlist = Mock(side_effect=AssertionError('legacy validator used'))
                self.ttk.Button.reset_mock()
                self.app.manage()
                add = next(call.kwargs['command'] for call in self.ttk.Button.call_args_list
                           if call.kwargs.get('text') == 'Add')
                add()
                self.engine.is_supported_playlist.assert_called_once_with(url)
                self.engine.is_youtube_playlist.assert_not_called()
                saved = self.engine.config_save.call_args.args[0]
                self.assertEqual(saved['playlists'][-1], {'name': name, 'url': url})


if __name__ == '__main__':
    unittest.main()
