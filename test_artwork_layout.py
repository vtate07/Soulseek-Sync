"""Browser shortcut and native Tk Artwork Review regression tests."""

from contextlib import ExitStack
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch

import artwork_discovery as discovery
import artwork_tags as tags
from artwork_review_gui import ArtworkReview, Review, google_images_url, VIDEO_ROW_HEIGHT


def track(artist, title, path=Path('untitled.mp3')):
    return tags.Track(path, '', artist, title, '', '', '', False)


class GoogleImagesTests(unittest.TestCase):
    def test_normalizes_clutter_and_preserves_remixer(self):
        url = urlsplit(google_images_url(track('Cloonee', "01. Sippin' Yak (DENNETT Remix) (128 BPM) [Dirty] [Free DL].mp3")))
        self.assertEqual((url.scheme, url.hostname, url.path), ('https', 'www.google.com', '/search'))
        self.assertEqual(parse_qs(url.query), {'tbm': ['isch'], 'q': ["Cloonee Sippin' Yak DENNETT Remix"]})

    def test_uses_current_track_when_no_youtube_results(self):
        window = ArtworkReview.__new__(ArtworkReview)
        window.current = Review(track('DJ & Guest', 'A Song (Club Mix)'))
        with patch('artwork_review_gui.webbrowser.open') as browser:
            window.open_google_images()
            window.current = Review(track('Other', 'New Title'))
            window.open_google_images()
            self.assertEqual([parse_qs(urlsplit(call.args[0]).query)['q'][0] for call in browser.call_args_list],
                             ['DJ & Guest A Song Club Mix', 'Other New Title'])
        self.assertFalse(google_images_url(None))
        self.assertFalse(google_images_url(track('Unknown artist', 'Unknown title')))


@unittest.skipUnless(os.environ.get('SOULSEEK_TK_TEST') == '1', 'requires a desktop Tk session')
class NativeArtworkTests(unittest.TestCase):
    def test_compact_gallery_scrolls_over_children_and_keeps_selection_geometry(self):
        import tkinter as tk
        from tkinter import ttk
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.withdraw()
        with TemporaryDirectory() as directory:
            app = SimpleNamespace(root=root, tk=tk, ttk=ttk, engine=SimpleNamespace(DATA=Path(directory)),
                                  messagebox=Mock())
            review = ArtworkReview(app)
            sample = Review(track('DJ', 'Night (Extended Mix)'))
            sample.videos = [
                discovery.Video(f'{n:011d}', 'DJ – Night ' + 'a long title ' * 8, 'Channel', '', duration='3:20')
                for n in range(18)
            ]
            # Feed deterministic previews through the gallery without a network worker.
            review.thumbnails.update(((video.id, video.thumbnail), b'') for video in sample.videos)
            review.rows = [sample]
            review.set_current(sample)
            for size in ('920x570', '1430x880'):
                review.window.geometry(size)
                root.update()
                review.canvas.yview_moveto(0)
                root.update()
                first_card, title = review.video_cards[sample.videos[0].id]
                image_cell = first_card.winfo_children()[0]
                image = image_cell.winfo_children()[0]
                self.assertGreater(review.canvas.winfo_height(), VIDEO_ROW_HEIGHT * 2)
                self.assertTrue(review.use_button.winfo_ismapped())
                self.assertTrue(review.google_images_button.winfo_ismapped())
                self.assertGreater(review.use_button.winfo_width(), 1)
                title.event_generate('<MouseWheel>', delta=-2)
                root.update()
                self.assertGreater(review.canvas.yview()[0], 0)
                current = review.canvas.yview()[0]
                image.event_generate('<MouseWheel>', delta=-120)
                root.update()
                self.assertGreater(review.canvas.yview()[0], current)
                cards = [card for card, _ in review.video_cards.values()]
                geometry = [(card.winfo_y(), card.winfo_height(), card.winfo_children()[0].winfo_width())
                            for card in cards]
                review.canvas.yview_moveto(.45)
                root.update()
                before = review.canvas.yview()
                with patch.object(review, 'work'):
                    review.choose_reference(sample.videos[8])
                root.update()
                self.assertEqual(before, review.canvas.yview())
                self.assertEqual(geometry, [(card.winfo_y(), card.winfo_height(),
                                             card.winfo_children()[0].winfo_width()) for card in cards])
                self.assertTrue(all(height == VIDEO_ROW_HEIGHT for _, height, _ in geometry))
                review.canvas.yview_moveto(1)
                root.update()
                self.assertEqual(review.canvas.yview()[1], 1)
                self.assertLessEqual(cards[-1].winfo_y() - review.canvas.canvasy(0), review.canvas.winfo_height())


    def test_selected_thumbnail_embeds_in_temporary_mp3_and_preserves_audio(self):
        import tkinter as tk
        from tkinter import ttk
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.withdraw()
        with TemporaryDirectory() as directory:
            folder = Path(directory).resolve()
            path = folder / 'DJ - Track.mp3'
            audio = subprocess.check_output([
                'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=d=0.2', '-id3v2_version', '0',
                '-write_xing', '0', '-f', 'mp3', 'pipe:1',
            ])
            def cover(color):
                return subprocess.check_output([
                    'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', f'color=c={color}:s=64x64',
                    '-frames:v', '1', '-c:v', 'png', '-f', 'image2pipe', 'pipe:1',
                ])

            image = cover('red')
            path.write_bytes(audio)
            tags.replace_cover(tags.inspect_track(path), cover('blue'), backup_dir=folder / 'setup')
            app = SimpleNamespace(root=root, tk=tk, ttk=ttk, engine=SimpleNamespace(DATA=folder),
                                  messagebox=Mock(askyesno=Mock(return_value=True)), worker=SimpleNamespace(busy=False),
                                  overnight_window=None, youtube_window=None)
            review = ArtworkReview(app)
            row = Review(tags.inspect_track(path))
            pick = discovery.Video('BBBBBBBBBBB', 'DJ – Track', 'Channel',
                                   'https://i.ytimg.com/vi/BBBBBBBBBBB/hqdefault.jpg')
            row.videos = [pick]
            review.thumbnails[(pick.id, pick.thumbnail)] = b''
            review.rows = [row]

            def synchronous(job, done, failed=None, **kwargs):
                done(job())

            with ExitStack() as mocks:
                mocks.enter_context(patch.object(review, 'work', side_effect=synchronous))
                mocks.enter_context(patch.object(review.search, 'lookup_video', return_value=None))
                mocks.enter_context(patch.object(discovery, '_public_read', return_value=image))
                review.set_current(row)
                review.choose_reference(pick)
                # Both the selected-thumbnail and the reviewed-cover action use the same tag writer.
                if hasattr(review, 'video_cover_button'):
                    review.video_cover_button.invoke()
                else:
                    review.use_button.invoke()
            self.assertEqual(row.outcome, 'Approved', (review.status.get(), review.cover_status.get(),
                                                       app.messagebox.showerror.call_args))
            self.assertEqual(tags.existing_image(tags.inspect_track(path)), image)
            self.assertTrue(path.read_bytes().endswith(audio))
