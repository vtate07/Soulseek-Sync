"""Backward-compatible download history."""

import csv
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import soulseek_dj_sync as sync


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
