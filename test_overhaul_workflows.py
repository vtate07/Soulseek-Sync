"""Regressions for selective marker cleanup and measured overnight triage."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mutagen.id3 import APIC, GEOB, ID3, TIT2, TXXX, CHAP
from download_metadata import strip_imported_cues
from overnight_quality import assessment
import soulseek_dj_sync as sync


class OverhaulTests(unittest.TestCase):
    def test_named_flip_survives_search_and_rejects_a_different_recording(self):
        item = {'artist': 'Original Artist', 'title': 'Example Song (Bright Flip)', 'seconds': 200}
        self.assertTrue(any('bright' in query and 'flip' in query for query in sync.soulseek_search_plan(item).core))
        for suffix, accepted in (('(Bright Flip)', True), ('Bright Flip', True),
                                 ('(Dark Flip)', False), ('(Original Mix)', False)):
            with self.subTest(suffix=suffix):
                filename = f'Original Artist - Example Song {suffix}.mp3'
                candidate = sync.Candidate(200, f'Peer/{filename}', filename, '.mp3', 'query')
                reason, _ = sync.assess(item, candidate, require_extended=False)
                self.assertEqual(not reason, accepted, reason)

    def test_requested_radio_edit_does_not_accept_an_explicit_extended_mix(self):
        item = {'artist': 'Original Artist', 'title': 'Example Song (Radio Edit)', 'seconds': 200}
        filename = 'Original Artist - Example Song (Extended Mix).mp3'
        offer = sync.Candidate(200, f'Peer/{filename}', filename, '.mp3', 'query')
        reason, _ = sync.assess(item, offer, require_extended=False)
        self.assertIn('requested mix or edit', reason)

    def test_new_download_marker_cleanup_keeps_track_artwork_and_comments(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'fixture.mp3'
            path.write_bytes(b'dummy audio packets')
            tags = ID3()
            for frame in (TIT2(encoding=3, text=['Artist Song (Remixer Remix)']),
                          TXXX(encoding=3, desc='Hot Cue 2', text=['500']),
                          TXXX(encoding=3, desc='Notes', text=['Do keep']),
                          GEOB(encoding=3, desc='Serato Markers2', data=b'cue data'),
                          CHAP(element_id='cue-1', start_time=500, end_time=1000),
                          APIC(encoding=3, mime='image/png', type=3, desc='cover', data=b'art')):
                tags.add(frame)
            tags.save(path)
            strip_imported_cues(path)
            cleaned = ID3(path)
            self.assertTrue(cleaned.getall('TIT2'))
            self.assertTrue(cleaned.getall('APIC'))
            self.assertEqual([t.desc for t in cleaned.getall('TXXX')], ['Notes'])
            self.assertFalse(cleaned.getall('GEOB'))
            self.assertFalse(cleaned.getall('CHAP'))
            self.assertTrue(path.read_bytes().endswith(b'dummy audio packets'))

    def test_quality_hierarchy_distinguishes_nominal_from_spectral_evidence(self):
        hard = {'edge_hz': 16100, 'classification': 'Hard spectral cutoff'}
        shelf = {'edge_hz': 16100, 'classification': 'Partial spectral shelving'}
        cases = [(320, 'mp3', hard, 3), (1411, 'pcm_s16le', hard, 3), (320, 'mp3', shelf, 1),
                 (108, 'aac', {}, 3), (224, 'mp3', {}, 2), (228, 'mp3', {}, 0),
                 (244, 'mp3', {}, 0), (320, 'mp3', {}, 0), (1000, 'flac', {}, 0)]
        for bitrate, codec, spectrum, rank in cases:
            with self.subTest(bitrate=bitrate, codec=codec, spectrum=spectrum):
                evidence = {'metadata': {'kbps': bitrate, 'codec': codec}, 'spectrum': spectrum,
                            'status': 'Decoded successfully'}
                self.assertEqual(assessment(evidence, None, 224)[0], rank)
