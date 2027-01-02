"""Outline SVG text so a card is drawn, not typed.

A card is served as an ``<img>``: the SVG cannot load a font, and GitHub's image
proxy does not ship one either. Every label was therefore rendered in whatever
"Segoe UI, Ubuntu, sans-serif" the reader happened to have — Windows, macOS and
Linux each measured the same string differently, and a title that fits on one
machine is clipped on another (measured: ``monthly-activity-mobile.svg`` title is
349 px in Helvetica and 391 px in DejaVu Sans, in a 360 px card).

This module converts each ``<text>`` run into a ``<path>`` drawn from the bundled
OFL font, so the geometry is fixed at build time and identical everywhere. The
original string is kept in a ``<metadata>`` twin, because an outlined number is no
longer readable by the audit gate that compares the cards against the README prose.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from xml.sax.saxutils import escape as _xml_escape
from xml.sax.saxutils import unescape as _xml_unescape

FONT_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"
# The four weights the cards actually use. Geist is SIL OFL, so the file can ship.
FONT_FILES: dict[int, str] = {
    400: "Geist-Regular.ttf",
    600: "Geist-SemiBold.ttf",
    700: "Geist-Bold.ttf",
    800: "Geist-ExtraBold.ttf",
}
METADATA_ID = "card-text"
_PATH_DECIMALS = 1  # 0.1 px: below any browser's raster precision, above rounding noise

_TEXT_RE = re.compile(r"<text\b([^>]*)>(.*?)</text>", re.DOTALL)
_ATTR_RE = re.compile(r"([a-zA-Z-]+)='([^']*)'")
_WEIGHT_ALIASES = {"normal": "400", "bold": "700"}
_PAINT_ATTRS = ("fill", "fill-opacity", "opacity")


@dataclass(frozen=True)
class TextRun:
    """One ``<text>`` element, parsed. Shared by the converter and the width guard."""

    attrs: str
    text: str
    x: float
    y: float
    size: float
    weight: int
    anchor: str
    letter_spacing: float

    @property
    def paint(self) -> str:
        """Paint attributes that belong on the outlining group, in source order."""
        return " ".join(f"{k}='{v}'" for k, v in _attrs(self.attrs).items() if k in _PAINT_ATTRS)


def _attrs(raw: str) -> dict[str, str]:
    return {key: value for key, value in _ATTR_RE.findall(raw)}


def _number(raw: str | None, default: float = 0.0) -> float:
    """Parse an SVG length; the cards write ``34px`` and plain numbers alike."""
    if raw is None:
        return default
    match = re.match(r"\s*(-?\d+(?:\.\d+)?)", raw)
    return float(match.group(1)) if match else default


def _weight(raw: str | None) -> int:
    if raw is None:
        return 400
    raw = _WEIGHT_ALIASES.get(raw.strip().lower(), raw.strip())
    try:
        return int(float(raw))
    except ValueError:
        return 400


def _font_path(weight: int) -> Path:
    """Nearest bundled weight, so an unknown value still renders instead of crashing."""
    nearest = min(FONT_FILES, key=lambda candidate: abs(candidate - weight))
    return FONT_DIR / FONT_FILES[nearest]


def iter_text_runs(svg: str) -> list[TextRun]:
    """Every text run in document order, with the attributes the cards use."""
    runs: list[TextRun] = []
    for raw_attrs, raw_text in _TEXT_RE.findall(svg):
        attrs = _attrs(raw_attrs)
        runs.append(
            TextRun(
                attrs=raw_attrs,
                text=_xml_unescape(raw_text, {"&apos;": "'", "&quot;": '"'}),
                x=_number(attrs.get("x")),
                y=_number(attrs.get("y")),
                size=_number(attrs.get("font-size"), 12.0),
                weight=_weight(attrs.get("font-weight")),
                anchor=attrs.get("text-anchor", "start"),
                letter_spacing=_number(attrs.get("letter-spacing")),
            )
        )
    return runs


@lru_cache(maxsize=None)
def _face(path: Path):
    import uharfbuzz as hb

    with open(path, "rb") as handle:
        return hb.Face(handle.read())


@lru_cache(maxsize=None)
def _hb_font(path: Path):
    import uharfbuzz as hb

    font = hb.Font(_face(path))
    font.scale = (font.face.upem, font.face.upem)  # positions in font units
    return font


@lru_cache(maxsize=None)
def _glyph_set(path: Path):
    from fontTools.ttLib import TTFont

    return TTFont(str(path), lazy=True).getGlyphSet()


def _shape(text: str, weight: int):
    """(glyph name, x advance) pairs in font units, plus the unit advance per space."""
    import uharfbuzz as hb

    path = _font_path(weight)
    font = _hb_font(path)
    buf = hb.Buffer()
    buf.add_str(text)
    buf.guess_segment_properties()
    hb.shape(font, buf, {"kern": True, "liga": True})
    glyphs = [
        (font.glyph_to_string(info.codepoint), pos.x_advance)
        for info, pos in zip(buf.glyph_infos, buf.glyph_positions, strict=True)
    ]
    return path, glyphs


@lru_cache(maxsize=4096)
def measure(text: str, weight: int, size: float, letter_spacing: float = 0.0) -> float:
    """Advance width of ``text`` in user units, shaped exactly as it is drawn.

    CSS adds letter-spacing after every character, including the last, so the
    total carries one extra step — the anchoring below and the guard test agree.
    """
    if not text:
        return 0.0
    _, glyphs = _shape(text, weight)
    upem = _face(_font_path(weight)).upem
    spacing = letter_spacing * upem / size if size else 0.0
    return (sum(advance + spacing for _, advance in glyphs)) * size / upem


def _run_to_path(run: TextRun) -> str:
    """One text run as a single ``<g><path/></g>``, anchored like the original."""
    if not run.text.strip():
        return ""
    from fontTools.pens.svgPathPen import SVGPathPen
    from fontTools.pens.transformPen import TransformPen

    path, glyphs = _shape(run.text, run.weight)
    upem = _face(path).upem
    scale = run.size / upem
    spacing = run.letter_spacing * upem / run.size if run.size else 0.0
    width = sum(advance + spacing for _, advance in glyphs) * scale
    dx = {"middle": -width / 2, "end": -width}.get(run.anchor, 0.0)

    glyf_set = _glyph_set(path)
    pen = SVGPathPen(glyf_set, precision=_PATH_DECIMALS)
    cursor = 0.0
    for name, advance in glyphs:
        try:
            glyph = glyf_set[name]
        except KeyError:  # a shaped id without an outline (space, .notdef) has none
            cursor += advance + spacing
            continue
        glyph.draw(TransformPen(pen, (scale, 0, 0, -scale, cursor * scale, 0)))
        cursor += advance + spacing
    d = pen.getCommands()
    if not d:
        return ""
    paints = f" {run.paint}" if run.paint else ""
    return f"<g transform='translate({run.x + dx:g} {run.y:g})'{paints}><path d='{d}'/></g>"


def _with_metadata(svg: str, runs: list[TextRun]) -> str:
    """Attach every original string, in document order, for machine readers."""
    block = "\n".join(run.text for run in runs)
    metadata = f"<metadata id='{METADATA_ID}'>\n{_xml_escape(block)}\n</metadata>"
    return svg.replace("</svg>", metadata + "\n</svg>", 1)


def outline(svg: str) -> str:
    """Replace every ``<text>`` with paths drawn from the bundled font.

    Idempotent: an already-outlined document has no ``<text>`` and comes back
    unchanged, so a second build cannot double-apply or drop the metadata.
    """
    runs = [run for run in iter_text_runs(svg)]
    if not runs:
        return svg

    replacements = iter(_run_to_path(run) for run in runs)

    def swap(match: re.Match[str]) -> str:
        return next(replacements)

    outlined = _TEXT_RE.sub(swap, svg)
    return _with_metadata(outlined, runs)
