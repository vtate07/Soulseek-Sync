"""Duplicate review safeguards and backward-compatible download history."""

import csv
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import soulseek_dj_sync as sync


class LibraryReviewTests(unittest.TestCase):
    def test_duplicate_evidence_and_trash_only_explicit_unchanged_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            files = [root / name for name in ('Song.mp3', 'Song (2).mp3', 'Song (Radio Edit).mp3')]
            for i, file in enumerate(files):
                file.write_bytes(b'same audio' if i < 2 else b'other edit')
            groups = [[('Artist', file.stem, file) for file in files]]

            def metadata(file):
                return {'duration': 100 if file == files[2] else 150, 'kbps': 320}

            with (patch.object(sync, 'DATABASE', root / 'missing.sqlite3'),
                  patch.object(sync, 'probe', side_effect=metadata)):
                details = sync.duplicate_review_details(groups)
            self.assertEqual(details[files[0]]['reason'], 'Identical file contents')
            self.assertEqual(details[files[2]]['reason'], 'Possible different version or edit')
            self.assertEqual(details[files[0]]['metadata']['kbps'], 320)
            self.assertFalse((root / 'missing.sqlite3').exists())

            with patch.object(sync.runtime, 'move_to_trash') as trash:
                self.assertEqual(set(sync.trash_duplicate_files(groups, details, set(files))), set(files))
                trash.assert_not_called()
                files[1].write_bytes(b'changed')
                failures = sync.trash_duplicate_files(groups, details, set(files[:2]))
                self.assertEqual(set(failures), {files[1]})
                trash.assert_called_once_with(files[0])
                trash.reset_mock()
                failures = sync.trash_duplicate_files(groups, details, set(files), allow_all=True)
                self.assertEqual(set(failures), {files[1]})
                self.assertEqual({call.args[0] for call in trash.call_args_list}, {files[0], files[2]})

    def test_remove_all_override_applies_only_to_fully_selected_groups(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            first, second, third, fourth = [root / f'Track {i}.flac' for i in range(4)]
            for path in (first, second, third, fourth):
                path.write_bytes(b'fixture')
            groups = [[('Artist', 'First', first), ('Artist', 'First', second)],
                      [('Artist', 'Second', third), ('Artist', 'Second', fourth)]]
            details = {path: {'identity': sync.quality_identity(path)} for path in (first, second, third, fourth)}
            fourth.write_bytes(b'edited fixture')
            with patch.object(sync.runtime, 'move_to_trash') as trash:
                failures = sync.trash_duplicate_files(groups, details, {first, second, third}, allow_all=True)
                self.assertEqual({call.args[0] for call in trash.call_args_list}, {first, second})
            self.assertEqual(set(failures), {third})


class DownloadHistoryTests(unittest.TestCase):
    def test_ytdlp_progress_reports_transfer_separately_from_extraction(self):
        log = ('DJ_SYNC_TRANSFER\tdownloading\t1.2\t100\n'
               'DJ_SYNC_TRANSFER\tfinished\t3.5\t700\n'
               '[ExtractAudio] Destination: song.mp3\n')
        self.assertEqual(sync.source_transfer_timing(log),
                         {'transfer_seconds': 3.5, 'avg_transfer_bytes_per_second': 200})
        self.assertEqual(sync.source_transfer_timing('DJ_SYNC_TRANSFER\tfinished\tNA\tNA'), {})

    def test_csv_retains_recorded_timing_and_leaves_historical_rows_blank(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            with patch.multiple(sync, DATA=root, DATABASE=root / 'events.sqlite3', REPORT_DIR=root):
                sync.record(status='PASS_BASIC_SCREEN', output_file='/music/Older.mp3')
                measured = {
                    'audio_source': 'soulseek_native',
                    'download_started_at': '2026-11-24T12:00:00-06:00',
                    'download_completed_at': '2026-11-24T12:00:06-06:00',
                    'download_elapsed_seconds': 6,
                    'queue_seconds': 2,
                    'transfer_seconds': 4,
                    'avg_transfer_bytes_per_second': 262144,
                }
                sync.record(status='PASS_BASIC_SCREEN', output_file='/music/New.mp3', **measured)
                with sync.export_report().open(encoding='utf-8-sig', newline='') as report:
                    new, old = list(csv.DictReader(report))
                with sync.db() as db:
                    events = sync.event_report({'name': 'Test'}, db.execute('SELECT * FROM events'))
                self.assertEqual(new['download_started_at'], measured['download_started_at'])
                self.assertEqual(float(new['avg_transfer_bytes_per_second']), 262144)
                self.assertEqual(old['download_elapsed_seconds'], '')
                self.assertIsNone(events[0]['download_started_at'])
                self.assertEqual(events[1]['queue_seconds'], 2)
