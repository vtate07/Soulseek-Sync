"""Native macOS image clipboard and Tk file-drop adapters."""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from artwork_tags import MAX_IMAGE, clipboard_image, image_preview


# AppKit is available through the macOS JavaScript bridge. Use files to carry
# binary data so large clipboard images never go through Tcl or argv.
PASTEBOARD = r"""
ObjC.import('AppKit');
function run(argv) {
    const [operation, file, name, limit] = argv;
    const board = name ? $.NSPasteboard.pasteboardWithName($(name)) : $.NSPasteboard.generalPasteboard;
    if (operation === 'read') {
        for (const type of ['public.png', 'public.tiff', 'public.jpeg']) {
            const value = board.dataForType($(type));
            if (value.isNil()) continue;
            if (value.length > Number(limit)) continue;
            if (!value.writeToFileAtomically($(file), true)) throw Error('Could not read clipboard image');
            return;
        }
        throw Error('Copy a JPEG, PNG, or TIFF image up to 10 MiB first');
    }
    const png = $.NSData.dataWithContentsOfFile($(file));
    const image = $.NSImage.alloc.initWithData(png);
    if (png.isNil() || image.isNil()) throw Error('Could not open artwork for copying');
    const tiff = image.TIFFRepresentation;
    board.clearContents;
    if (!board.setDataForType(png, $('public.png'))) throw Error('Could not copy PNG image');
    if (!tiff.isNil()) board.setDataForType(tiff, $('public.tiff'));
}
"""


def _pasteboard(operation, file, *, name=''):
    if sys.platform != 'darwin':
        raise ValueError('Image clipboard integration is available on macOS.')
    result = subprocess.run(['/usr/bin/osascript', '-l', 'JavaScript', '-e', PASTEBOARD,
                             '--', operation, str(file), name, str(MAX_IMAGE)],
                            capture_output=True, text=True, timeout=15)
    if result.returncode:
        detail = result.stderr.strip().partition('Error: ')[2].partition(' (-')[0]
        raise ValueError(detail or 'Could not access the macOS image clipboard.')


def paste_image(*, name=''):
    with TemporaryDirectory(prefix='dj-paste-') as folder:
        file = Path(folder) / 'clipboard-image'
        _pasteboard('read', file, name=name)
        with file.open('rb') as stream:
            return clipboard_image(stream.read(MAX_IMAGE + 1))


def copy_image(data, *, name=''):
    png = image_preview(data, fit=False)
    if not png:
        raise ValueError('There is no image to copy.')
    with TemporaryDirectory(prefix='dj-copy-') as folder:
        file = Path(folder) / 'artwork.png'
        file.write_bytes(png)
        _pasteboard('write', file, name=name)


def enable_drop(widget, callback):
    from tkinterdnd2 import COPY, DND_FILES, REFUSE_DROP
    from tkinterdnd2 import TkinterDnD

    TkinterDnD.require(widget)

    def drop(event):
        paths = widget.tk.splitlist(event.data)
        return COPY if paths and callback(paths) else REFUSE_DROP

    widget.drop_target_register(DND_FILES)
    widget.dnd_bind('<<Drop>>', drop)
