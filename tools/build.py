# /// script
# requires-python = ">=3.11"
# dependencies = ["fonttools==4.60.1", "brotli==1.1.0"]
# ///
"""Compile <font folder>/src/*.txt to <font folder>/download/ (TTF, WOFF2, BDF, license),
and draw <font folder>/preview.svg for the README.

Usage, from tools/:
    npm run build                           every font in the repo
    uv run --locked build.py ../codex-vi    only the fonts named

A font folder needs src/*.txt and OFL.txt, whose first line is the copyright notice.
An optional config.toml overrides the DEFAULTS below.

hashfont draws the outlines; this script then fills in metadata that hashfont
does not write: the full license text and URL, and the monospace flags for fonts
whose source sets `fixed-width`.
"""
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unicodedata
from pathlib import Path
from xml.sax.saxutils import escape

from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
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

# Settings that a font's config.toml can override, under the same names.
DEFAULTS = {
    "preview": {
        "background": "#ffffff",
        "text": "#000000",  # the character table
        "accent": "#000000",  # the font's name
        # Texts are one string, or a list with one string per line; [] leaves them out. Their colors
        # are one color for all lines, or a list with one per line. Lines are not wrapped, and long
        # ones widen the image: the character table is as wide as 37 characters at size 1, or 18 at size 2.
        "subheading": [],
        "subheading_color": "#000000",
        "subheading_size": 2,  # whole multiples keep the pixels square; the name is size 3
        "sample": "Sphinx of black quartz, judge my vow.",  # contains every letter of the alphabet
        "sample_color": "#000000",
    }
}
PREVIEW_COLUMNS = 26  # characters per row, so the plain alphabet fills one row exactly


def load_config(folder: Path) -> dict:
    """DEFAULTS, overridden by the font's config.toml. Stops on typos instead of ignoring them."""
    path = folder / "config.toml"
    given = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for section, values in given.items():
        if section not in DEFAULTS or not isinstance(values, dict):
            sys.exit(f"{path}: unknown section or setting {section!r}; sections are {list(DEFAULTS)}")
        for key, value in values.items():
            if key not in DEFAULTS[section]:
                sys.exit(f"{path}: unknown setting {key!r} in [{section}]; choose from {list(DEFAULTS[section])}")
            if key == "subheading_size":
                if type(value) is not int or not 1 <= value <= 3:
                    sys.exit(f"{path}: {key} must be 1, 2 or 3, not {value!r}")
                continue
            can_list = key.removesuffix("_color") in ("subheading", "sample")
            for item in value if can_list and isinstance(value, list) else [value]:
                if not isinstance(item, str):
                    sys.exit(f"{path}: {key} must be text in quotes" + (", or a list of them" if can_list else ""))
                if key not in ("subheading", "sample") and not re.fullmatch(r"#[0-9a-fA-F]{6}", item):
                    sys.exit(f'{path}: {key} must be a color like "#821550", not {item!r}')
    config = {section: values | given.get(section, {}) for section, values in DEFAULTS.items()}

    # From here on, each text and its colors are lists of equal length.
    preview = config["preview"]
    for key in ("subheading", "sample"):
        if isinstance(preview[key], str):
            preview[key] = [preview[key]]
        lines, colors = preview[key], preview[f"{key}_color"]
        if isinstance(colors, str):
            preview[f"{key}_color"] = [colors] * len(lines)
        elif len(colors) != len(lines):
            sys.exit(f"{path}: {key}_color has {len(colors)} color(s) for {len(lines)} {key} line(s); use one color, or one per line")
    return config


def is_monospaced(source: Path) -> bool:
    """A font is meant to be monospaced when its source sets `fixed-width`."""
    return re.search(r"^fixed-width\s+[1-9]", source.read_text(encoding="utf-8"), flags=re.M) is not None


def pixel_size(font: TTFont) -> int:
    """Font units per drawn pixel."""
    return font["head"].unitsPerEm // font["head"].lowestRecPPEM


def patch_ttf(font: TTFont, copyright_line: str) -> None:
    """Set the license metadata and the fixed timestamp."""
    for name_id, text in ((0, copyright_line), (13, LICENSE_TEXT), (14, LICENSE_URL)):
        font["name"].setName(text, name_id, 3, 1, 0x409)  # Windows, Unicode, US English
    font["head"].created = font["head"].modified = TIMESTAMP


def mark_monospaced(font: TTFont) -> int:
    """Set the monospace flags. Returns the advance width in pixels."""
    hmtx = font["hmtx"]
    widths = {hmtx[g][0] for g in font.getGlyphOrder() if g != ".notdef"}
    if len(widths) != 1:
        sys.exit(f"Not monospaced: glyphs have advance widths {sorted(widths)}")
    advance = widths.pop()

    # hashfont's "missing glyph" box is always 4 px wide. Give it the common advance, and
    # move it right by one pixel so it sits nearer the middle of the cell.
    pixel = pixel_size(font)
    box = font["glyf"][".notdef"]
    box.coordinates.translate((pixel, 0))
    box.recalcBounds(font["glyf"])
    hmtx[".notdef"] = (advance, box.xMin)

    # Different programs look at different flags, so set both.
    font["post"].isFixedPitch = 1
    font["OS/2"].panose.bFamilyType = 2  # Latin text; bProportion only has meaning with this set
    font["OS/2"].panose.bProportion = 9  # monospaced
    font["OS/2"].xAvgCharWidth = advance

    return advance // pixel


def patch_bdf(text: str, advance_px: int | None, copyright_line: str) -> str:
    """Set the copyright and, for a monospaced font, the character-cell ("C") spacing.

    advance_px is None for a proportional font. The BDF gives widths in tenths of a pixel.
    """
    text = re.sub(r'^COPYRIGHT ".*"$', lambda _: f'COPYRIGHT "{copyright_line}"', text, flags=re.M)
    if advance_px is None:
        return text
    text, n = re.subn(r"^(FONT .*)-P-\d+-", rf"\g<1>-C-{advance_px * 10}-", text, flags=re.M)
    if n != 1:
        sys.exit("Unexpected FONT line in the BDF: has hashfont's output changed?")
    return text


def preview_rows(font: TTFont) -> list[str]:
    """Every visible character in the font, grouped by kind and wrapped to PREVIEW_COLUMNS."""
    groups: dict[int, list[str]] = {i: [] for i in range(5)}
    for char in map(chr, sorted(font.getBestCmap())):
        kind = unicodedata.category(char)
        if kind == "Zs":  # spaces have nothing to show
            continue
        if kind[0] == "L":
            # 0 plain capitals, 1 plain lowercase, 3 other capitals, 4 other lowercase
            groups[(0 if char.isascii() else 3) + (0 if kind == "Lu" else 1)].append(char)
        else:
            groups[2].append(char)  # digits, punctuation and symbols
    return [
        "".join(group[i : i + PREVIEW_COLUMNS])
        for group in groups.values()
        for i in range(0, len(group), PREVIEW_COLUMNS)
    ]


def draw_preview(font: TTFont, style: dict) -> str:
    """An SVG with the font's name, sub-heading, sample lines and every character.

    Coordinates are in font pixels. The letters are outlines, so viewers need no font installed.
    """
    glyphs, cmap, pixel = font.getGlyphSet(), font.getBestCmap(), pixel_size(font)
    ascent, line = font["hhea"].ascent // pixel, font["head"].lowestRecPPEM
    margin, gap = 10, 4  # around the image, and between rows of the character table
    cell = max(font["hmtx"][g][0] for g in cmap.values()) // pixel + 3  # looser than running text
    shapes = []
    right = 0  # right edge of the widest line drawn so far

    def put(text: str, y: int, scale: int, color: str, step: int | None = None) -> None:
        """Draw one line: `step` pixels per character, or each character's own width if None."""
        nonlocal right
        pen, x = SVGPathPen(glyphs), margin
        for char in text:
            glyph = glyphs[cmap[ord(char)]]
            # SVG y points down and font y points up, hence the negative vertical scale
            glyph.draw(TransformPen(pen, (scale / pixel, 0, 0, -scale / pixel, x, y + ascent * scale)))
            right = max(right, x + glyph.width // pixel * scale)
            x += (step or glyph.width // pixel) * scale
        shapes.append(f'<path fill="{color}" d="{pen.getCommands()}"/>')

    def drawable(text: str) -> bool:
        return all(ord(char) in cmap for char in text)

    name = font["name"].getDebugName(1)
    headings = [(name, 3, style["accent"])]
    for key, scale in (("subheading", style["subheading_size"]), ("sample", 1)):
        headings += [(text, scale, color) for text, color in zip(style[key], style[f"{key}_color"], strict=True)]
    y = margin
    # A font may lack some of these letters (capitals only, for example): try capitals, then skip.
    for wanted, scale, color in headings:
        text = next((t for t in (wanted, wanted.upper()) if drawable(t)), None)
        if text is None:
            print(f"  note: {name} lacks some letters of {wanted!r}; left out of the preview")
            continue
        put(text, y, scale, color)
        y += scale * line + gap
    y += gap  # extra space before the character table
    for row in preview_rows(font):
        put(row, y, 1, style["text"], cell)
        y += line + gap
    width, height = right - 1 + margin, y - gap + margin  # -1: the empty column after the last letter
    zoom = 3  # screen pixels per font pixel at natural size
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width * zoom}" height="{height * zoom}" '
        f'viewBox="0 0 {width} {height}" shape-rendering="crispEdges" role="img">\n'
        f"<title>{escape(name)}: every character in the font</title>\n"
        f'<rect width="{width}" height="{height}" fill="{style["background"]}"/>\n'
        + "\n".join(shapes) + "\n</svg>\n"
    )


def build(folder: Path) -> None:
    """Build every source in one font folder."""
    sources = sorted((folder / "src").glob("*.txt"))
    license_file = folder / "OFL.txt"
    if not sources or not license_file.exists():
        sys.exit(f"{folder}: a font folder needs src/*.txt and OFL.txt")
    config = load_config(folder)
    copyright_line = license_file.read_text(encoding="utf-8").splitlines()[0]  # single source of truth
    download = folder / "download"
    download.mkdir(exist_ok=True)
    # The OFL must accompany every copy, so the download folder is complete on its own.
    shutil.copyfile(license_file, download / "OFL.txt")

    for source in sources:
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run([HASHFONT, "build", source, "-o", tmp], check=True, stdout=subprocess.DEVNULL)
            raw = Path(tmp) / source.stem
            font = TTFont(raw.with_suffix(".ttf"), recalcTimestamp=False)
            patch_ttf(font, copyright_line)
            advance_px = mark_monospaced(font) if is_monospaced(source) else None
            font.save(download / f"{source.stem}.ttf")
            # A folder with several styles (regular, bold...) gets one preview for each.
            preview = "preview.svg" if len(sources) == 1 else f"preview-{source.stem}.svg"
            (folder / preview).write_text(draw_preview(font, config["preview"]), encoding="utf-8")
            font.flavor = "woff2"
            font.save(download / f"{source.stem}.woff2")
            bdf = patch_bdf(raw.with_suffix(".bdf").read_text(encoding="utf-8"), advance_px, copyright_line)
            (download / f"{source.stem}.bdf").write_text(bdf, encoding="utf-8")
        spacing = f"monospaced, {advance_px} px per character" if advance_px else "proportional"
        print(f"{source.stem}: {spacing}; wrote TTF, WOFF2, BDF and {preview} in {folder}")


def main() -> None:
    if not HASHFONT.exists():
        sys.exit("hashfont is not installed: run `npm ci` in tools/ first")
    folders = [Path(arg).resolve() for arg in sys.argv[1:]]
    # No arguments: every folder beside tools/ that has a src/ with font sources
    folders = folders or sorted({source.parent.parent for source in TOOLS.parent.glob("*/src/*.txt")})
    for folder in folders:
        build(folder)


if __name__ == "__main__":
    main()
