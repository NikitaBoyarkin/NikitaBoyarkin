"""Tests for scripts/svg_text.py — card text is drawn, not typed.

The artifact this protects is a card served as an ``<img>``: it cannot load a
font, so any ``<text>`` left in it renders in whatever the reader has installed.
Every test here answers one question about that guarantee.
"""

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import svg_text  # noqa: E402


def _card(text: str = "Contributions", **attrs: str) -> str:
    rendered = " ".join(f"{key.replace('_', '-')}='{value}'" for key, value in attrs.items())
    return (
        "<svg xmlns='http://www.w3.org/2000/svg' width='400' height='120'>"
        f"<text x='200' y='40' {rendered}>{text}</text></svg>"
    )


def test_outline_removes_every_text_element():
    out = svg_text.outline(_card(font_size="13px", fill="#1400c3", text_anchor="middle"))
    assert "<text" not in out
    assert out.count("<path") == 1
    # The document must still parse: a card that is not XML is a broken image.
    assert ET.fromstring(out).tag == "{http://www.w3.org/2000/svg}svg"


def test_outline_keeps_paint_and_position():
    out = svg_text.outline(
        _card(font_size="30px", font_weight="700", fill="#fe4e02", fill_opacity="0.62")
    )
    group = re.search(r"<g transform='translate\(([-\d.]+) ([-\d.]+)\)'([^>]*)>", out)
    assert group is not None
    assert float(group.group(2)) == 40  # baseline y is preserved
    assert "fill='#fe4e02'" in group.group(3)
    assert "fill-opacity='0.62'" in group.group(3)


def test_outline_is_idempotent_and_deterministic():
    svg = _card(font_size="14px", text_anchor="middle")
    once = svg_text.outline(svg)
    assert svg_text.outline(once) == once, "a second build must not double-apply or lose metadata"
    assert svg_text.outline(svg) == once, "the same input must render the same bytes"


def test_outline_records_the_original_strings_for_machine_readers():
    svg = (
        "<svg xmlns='http://www.w3.org/2000/svg' width='400' height='120'>"
        "<text x='10' y='20' font-size='12px'>Contributions</text>"
        "<text x='10' y='40' font-size='30px'>2083</text></svg>"
    )
    out = svg_text.outline(svg)
    metadata = re.search(r"<metadata id='card-text'>(.*?)</metadata>", out, re.DOTALL)
    assert metadata is not None
    assert metadata.group(1).split() == ["Contributions", "2083"]


def test_measure_matches_the_drawn_path_extent():
    """The guard test trusts `measure`; prove it equals what is actually drawn."""
    svg = _card("Contributions", font_size="30px", font_weight="700")
    out = svg_text.outline(svg)
    path = re.search(r"<path d='([^']+)'", out).group(1)
    numbers = [float(value) for value in re.findall(r"-?\d+(?:\.\d+)?", path)]
    drawn = max(numbers[0::2]) - min(numbers[0::2])
    measured = svg_text.measure("Contributions", 700, 30)
    # The path covers ink, not advance: it is narrower by the side bearings.
    assert 0 < drawn <= measured
    assert drawn > measured * 0.7


def test_centred_text_is_shifted_so_it_stays_centred():
    left = svg_text.outline(_card("Contributions", font_size="13px"))
    centred = svg_text.outline(_card("Contributions", font_size="13px", text_anchor="middle"))
    x_left = float(re.search(r"translate\(([-\d.]+)", left).group(1))
    x_centred = float(re.search(r"translate\(([-\d.]+)", centred).group(1))
    width = svg_text.measure("Contributions", 400, 13)
    assert x_centred == pytest.approx(200 - width / 2, abs=0.2)
    assert x_left == pytest.approx(200)


def test_letter_spacing_widens_the_measure():
    plain = svg_text.measure("NIKITA", 800, 34)
    spaced = svg_text.measure("NIKITA", 800, 34, 1.5)
    assert spaced > plain


def test_unknown_weight_falls_back_to_the_nearest_bundled_file():
    bold = svg_text.outline(_card(font_size="20px", font_weight="700"))
    heavier = svg_text.outline(_card(font_size="20px", font_weight="950"))
    assert "<path" in bold and "<path" in heavier
    assert bold != heavier, "950 must resolve to ExtraBold, not silently to Bold"


def test_entities_are_decoded_before_shaping():
    svg = (
        "<svg xmlns='http://www.w3.org/2000/svg' width='400' height='120'>"
        "<text x='10' y='20' font_size='12px'>R&amp;D &apos;26</text></svg>"
    )
    out = svg_text.outline(svg)
    assert "R&amp;D" in out  # metadata is escaped again for XML
    assert "<path" in out


def test_empty_run_is_dropped_without_leaving_a_group():
    svg = (
        "<svg xmlns='http://www.w3.org/2000/svg' width='400' height='120'>"
        "<text x='10' y='20' font-size='12px'> </text></svg>"
    )
    out = svg_text.outline(svg)
    assert "<g transform" not in out
    assert "<text" not in out
