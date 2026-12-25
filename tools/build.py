# /// script
# requires-python = ">=3.10"
# dependencies = ["fonttools==4.60.1", "brotli==1.1.0"]
# ///
"""Compile <font folder>/src/*.txt to <font folder>/download/ (TTF, WOFF2, BDF, license).

Usage, from tools/: npm run build    (or: uv run --locked build.py ../codex-vi)

hashfont draws the outlines; this script then fills in metadata that hashfont
does not write: the monospace flags and the full license text and URL.
"""
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from fontTools.ttLib import TTFont

TOOLS = Path(__file__).resolve().parent
HASHFONT = TOOLS / "node_modules" / ".bin" / "hashfont"  # the version pinned in package-lock.json

LICENSE_TEXT = (
    "This Font Software is licensed under the SIL Open Font License, Version 1.1. "
    "This license is available with a FAQ at: https://openfontlicense.org"
)
LICENSE_URL = "https://openfontlicense.org"

# Fixed timestamp (2026-01-01 UTC, in seconds since the font epoch of 1904-01-01), so that
# rebuilding an unchanged source gives byte-identical files and no spurious git diffs.
TIMESTAMP = 1767225600 + 2082844800


def patch_ttf(font: TTFont, copyright_line: str) -> int:
    """Set monospace flags and license metadata. Returns the advance width in font units."""
    hmtx = font["hmtx"]
    widths = {hmtx[g][0] for g in font.getGlyphOrder() if g != ".notdef"}
    if len(widths) != 1:
        sys.exit(f"Not monospaced: glyphs have advance widths {sorted(widths)}")
    advance = widths.pop()

    # hashfont's "missing glyph" box is always 4 px wide. Give it the common advance, and
    # move it right by one pixel so it sits nearer the middle of the cell.
    pixel = font["head"].unitsPerEm // font["head"].lowestRecPPEM  # font units per pixel
    box = font["glyf"][".notdef"]
    box.coordinates.translate((pixel, 0))
    box.recalcBounds(font["glyf"])
    hmtx[".notdef"] = (advance, box.xMin)

    # Different programs look at different flags, so set both.
    font["post"].isFixedPitch = 1
    font["OS/2"].panose.bFamilyType = 2  # Latin text; bProportion only has meaning with this set
    font["OS/2"].panose.bProportion = 9  # monospaced
    font["OS/2"].xAvgCharWidth = advance

    for name_id, text in ((0, copyright_line), (13, LICENSE_TEXT), (14, LICENSE_URL)):
        font["name"].setName(text, name_id, 3, 1, 0x409)  # Windows, Unicode, US English

    font["head"].created = font["head"].modified = TIMESTAMP
    return advance // pixel


def patch_bdf(text: str, advance_px: int, copyright_line: str) -> str:
    """Mark the BDF as character-cell ("C") spaced, with its average width in tenths of a pixel."""
    text, n = re.subn(r"^(FONT .*)-P-\d+-", rf"\g<1>-C-{advance_px * 10}-", text, flags=re.M)
    if n != 1:
        sys.exit("Unexpected FONT line in the BDF: has hashfont's output changed?")
    return re.sub(r'^COPYRIGHT ".*"$', f'COPYRIGHT "{copyright_line}"', text, flags=re.M)


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    if not HASHFONT.exists():
        sys.exit("hashfont is not installed: run `npm ci` in tools/ first")
    folder = Path(sys.argv[1]).resolve()
    copyright_line = (folder / "OFL.txt").read_text().splitlines()[0]  # single source of truth
    download = folder / "download"
    download.mkdir(exist_ok=True)
    # The OFL must accompany every copy, so the download folder is complete on its own.
    shutil.copyfile(folder / "OFL.txt", download / "OFL.txt")

    for source in sorted((folder / "src").glob("*.txt")):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run([HASHFONT, "build", source, "-o", tmp], check=True, stdout=subprocess.DEVNULL)
            raw = Path(tmp) / source.stem
            font = TTFont(raw.with_suffix(".ttf"), recalcTimestamp=False)
            advance_px = patch_ttf(font, copyright_line)
            font.save(download / f"{source.stem}.ttf")
            font.flavor = "woff2"
            font.save(download / f"{source.stem}.woff2")
            bdf = patch_bdf(raw.with_suffix(".bdf").read_text(), advance_px, copyright_line)
            (download / f"{source.stem}.bdf").write_text(bdf)
        print(f"{source.stem}: every glyph advances {advance_px} px; wrote TTF, WOFF2 and BDF to {download}")


if __name__ == "__main__":
    main()
