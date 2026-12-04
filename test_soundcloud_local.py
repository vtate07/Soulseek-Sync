"""Real yt-dlp/FFmpeg fallback conversion with local media and blocked network."""
import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import soulseek_dj_sync as sync


REAL_RUN = subprocess.run


@unittest.skipUnless(shutil.which('yt-dlp') and shutil.which('ffmpeg') and shutil.which('ffprobe'), 'Media tools unavailable')
class SoundCloudLocalConversionTests(unittest.TestCase):
    def test_best_original_conversion_and_native_mp3_passthrough(self):
        executable = Path(shutil.which('yt-dlp'))
        first = executable.open('rb')
        try:
            shebang = first.readline().decode('utf-8', errors='ignore').strip()
        finally:
            first.close()
        interpreter = shebang[2:] if shebang.startswith('#!') else sys.executable
        if not Path(interpreter).is_file():
            interpreter = sys.executable
        if REAL_RUN([interpreter, '-c', 'import yt_dlp'], capture_output=True).returncode:
            self.skipTest('yt-dlp Python module unavailable')
        guard = ("import runpy,socket,sys\n"
                 "def denied(*a,**k): raise AssertionError('Network forbidden')\n"
                 "socket.create_connection=socket.getaddrinfo=denied\n"
                 "socket.socket.connect=socket.socket.connect_ex=denied\n"
                 "sys.argv=['yt-dlp']+sys.argv[1:]\n"
                 "runpy.run_module('yt_dlp',run_name='__main__')\n")
        with tempfile.TemporaryDirectory(prefix='dj-sc-local-') as work, contextlib.ExitStack() as stack:
            root = Path(work).resolve()
            cfg = {'output_dir': str(root / 'music'), 'playlists': []}
            for name, value in {'DATA': root / 'data', 'DATABASE': root / 'data' / 'quality.sqlite3',
                                'REPORT_DIR': root / 'reports', 'REVIEW_DIR': root / 'review'}.items():
                stack.enter_context(patch.object(sync, name, value))
            stack.enter_context(patch.object(sync, 'config_load', return_value=cfg))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            for number, extension in enumerate(('flac', 'mp3'), 1):
                with self.subTest(original=extension):
                    source = root / ('original.' + extension)
                    command = ['ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error', '-y',
                               '-f', 'lavfi', '-i', 'anoisesrc=r=48000:d=4:seed=42:amplitude=0.4', '-ac', '2']
                    if extension == 'mp3':
                        command += ['-c:a', 'libmp3lame', '-q:a', '0']
                    REAL_RUN(command + [str(source)], check=True, capture_output=True, timeout=30)
                    metadata = {'id': str(number), 'title': 'Offline audio', 'extractor': 'soundcloud',
                                'extractor_key': 'Soundcloud', 'webpage_url': 'https://soundcloud.com/offline/track',
                                'formats': [{'format_id': 'download', 'url': source.as_uri(), 'ext': extension,
                                             'acodec': extension, 'vcodec': 'none', 'quality': 10}]}
                    if extension == 'flac':
                        metadata['formats'].append({'format_id': 'lower-stream', 'url': (root / 'unselected.opus').as_uri(),
                                                    'ext': 'opus', 'acodec': 'opus', 'vcodec': 'none', 'quality': 0})
                    info = root / 'info.json'
                    info.write_text(json.dumps(metadata), encoding='utf-8')
                    retained = []
                    def local_runner(cmd, **kwargs):
                        self.assertEqual(cmd[cmd.index('-f') + 1], sync.SOUNDCLOUD_AUDIO_FORMAT)
                        args = cmd[1:-1] + ['--no-cache-dir', '--enable-file-urls', '--load-info-json', str(info)]
                        result = REAL_RUN([interpreter, '-B', '-c', guard] + args,
                                          capture_output=True, text=True, timeout=60)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        stage = Path(cmd[cmd.index('-o') + 1]).parent
                        retained.extend(p.suffix for p in stage.iterdir())
                        return result
                    item = {'id': 'soundcloud:' + str(number), 'provider': 'soundcloud',
                            'uri': 'https://soundcloud.com/offline/track', 'artist': 'Offline',
                            'title': 'Audio', 'seconds': 4}
                    destination = root / 'music' / (extension + '.mp3')
                    path, status, png = sync.download_playlist_track({'name': 'Local test', 'url': item['uri']},
                        item, item['uri'], destination, provider='soundcloud', runner=local_runner)
                    self.assertEqual(status, 'PASS_BASIC_SCREEN')
                    self.assertEqual(png, '')
                    self.assertEqual(sync.probe(path)['codec'], 'mp3')
                    self.assertEqual(list(sync.DATA.glob('playlist-track-*')), [])
                    if extension == 'flac':
                        self.assertIn('.flac', retained)  # Original outranked the Opus stream.
                    else:
                        self.assertEqual(path.read_bytes(), source.read_bytes())  # No lossy re-encode.


if __name__ == '__main__':
    unittest.main()
