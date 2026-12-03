"""MkDocs hook that sizes the images of each panel row by their pixel widths."""

import posixpath
import re
import struct
from pathlib import Path

from mkdocs.config.defaults import MkDocsConfig
from mkdocs.structure.files import Files
from mkdocs.structure.pages import Page

_ROW = re.compile(r'(<div class="narwhal-panel-row([^"]*)">)(.*?)(</div>)', re.S)
_ITEM = re.compile(r'<p>(?=(?:(?!</p>).)*?<img[^>]*\bsrc="([^"#]+\.png)(?:#[^"]*)?")', re.S)


def _png_width(path: Path) -> int:
    """Pixel width of a PNG, read from its header."""
    with path.open("rb") as image:
        header = image.read(24)
    # The IHDR chunk of a PNG stores the width in bytes 16 to 19.
    return int(struct.unpack(">I", header[16:20])[0])


def on_page_content(html: str, page: Page, config: MkDocsConfig, files: Files) -> str:
    """Size the images of each panel row in proportion to their pixel widths."""
    base = page.url

    def width(source: str) -> int:
        return _png_width(Path(config.docs_dir) / posixpath.normpath(posixpath.join(base, source)))

    rows = list(_ROW.finditer(html))
    widest = max(
        (
            sum(width(item.group(1)) for item in _ITEM.finditer(match.group(3)))
            for match in rows
            if "stats" in match.group(2).split()
        ),
        default=0,
    )

    def row(match: re.Match[str]) -> str:
        stats = "stats" in match.group(2).split()

        def size(item: re.Match[str]) -> str:
            pixels = width(item.group(1))
            if stats and widest:
                return f'<p style="flex: 0 1 {100 * pixels / widest:.3f}%; max-width: {pixels}px">'
            return f'<p style="flex-grow: {pixels}; max-width: {pixels}px">'

        return match.group(1) + _ITEM.sub(size, match.group(3)) + match.group(4)

    return _ROW.sub(row, html)
