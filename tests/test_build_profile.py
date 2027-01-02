"""Tests for scripts/build_profile.py — pure functions only (no network).

Run: python3 -m pytest tests/test_build_profile.py -v
"""

import json
import math
import re
import sys
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

import pytest

# scripts/ is not a package — import via sys.path, mirroring the vault pattern.
SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import build_profile as bp  # noqa: E402
import svg_text  # noqa: E402


# ---------- compute_streaks ----------


def _days(counts):
    return [{"date": f"2026-01-{i + 1:02d}", "contributionCount": c} for i, c in enumerate(counts)]


def test_streaks_empty():
    assert bp.compute_streaks([]) == (0, 0, 0)


def test_streaks_all_zero():
    assert bp.compute_streaks(_days([0, 0, 0, 0])) == (0, 0, 0)


def test_streaks_full_run():
    # 4 consecutive nonzero days from the start → current=4 (all), longest=4
    assert bp.compute_streaks(_days([1, 1, 1, 1])) == (4, 4, 4)


def test_streaks_current_from_end():
    # last 4 nonzero before a trailing... actually [0,3,5,0,2,2,2,1] → current=4, longest=4
    assert bp.compute_streaks(_days([0, 3, 5, 0, 2, 2, 2, 1])) == (15, 4, 4)


def test_streaks_current_broken_today():
    # today (last) is 0 → current=0 even though yesterday was active
    assert bp.compute_streaks(_days([1, 1, 1, 0])) == (3, 0, 3)


def test_streaks_longest_in_middle():
    assert bp.compute_streaks(_days([1, 1, 0, 1, 1, 1, 0, 1])) == (6, 1, 3)


# ---------- build_top_languages_svg (donut math) ----------


def test_top_languages_svg_renders():
    langs = [
        ("Python", 120000, "#3776AB"),
        ("SQL", 60000, "#003B57"),
        ("TypeScript", 30000, "#3178C6"),
    ]
    svg = bp.build_top_languages_svg(langs)
    assert svg.startswith("<svg")
    assert "Top Languages" in svg
    assert "Python" in svg
    assert "57.1%" in svg  # 120000 / 210000
    # "Python" appears in the slice <title>, the center label and the legend.
    assert svg.count("Python") >= 3, "legend row missing"


def test_top_languages_donut_dasharray_sums_to_circumference():
    """Each donut slice is a circle with stroke-dasharray='dash (C-dash)' → pair sums to C."""
    langs = [
        ("Python", 120000, "#3776AB"),
        ("SQL", 60000, "#003B57"),
        ("TypeScript", 30000, "#3178C6"),
    ]
    svg = bp.build_top_languages_svg(langs)
    R = 60
    C = 2 * math.pi * R
    dasharrays = re.findall(r"stroke-dasharray='([\d.]+) ([\d.]+)'", svg)
    assert dasharrays, "no dasharray found"
    for dash_str, rest_str in dasharrays:
        dash, rest = float(dash_str), float(rest_str)
        assert abs((dash + rest) - C) < 0.2, f"dash+rest={dash + rest} != C={C}"


def test_top_languages_empty_does_not_crash():
    # total=0 → guarded by `or 1`; should render without exception
    svg = bp.build_top_languages_svg([])
    assert svg.startswith("<svg")


def test_top_languages_folds_long_tail_into_other():
    langs = [(f"Lang{i}", 100 - i, "#123456") for i in range(12)]
    svg = bp.build_top_languages_svg(langs)
    assert "Other" in svg  # tail folded
    assert "Lang7" in svg  # top 8 kept
    assert "Lang8" not in svg


def test_fetch_languages_orders_equal_sizes_by_name(monkeypatch):
    # Repo order from the API is UPDATED_AT DESC, so it changes between runs. Without
    # a name tie-break equal byte counts reshuffle the donut and produce a diff on a
    # day when nothing changed.
    repos = [
        {
            "languages": {
                "edges": [
                    {"size": 10, "node": {"name": "B", "color": "#111111"}},
                    {"size": 10, "node": {"name": "A", "color": "#222222"}},
                    {"size": 30, "node": {"name": "C", "color": "#333333"}},
                ]
            }
        }
    ]
    monkeypatch.setattr(
        bp, "graphql", lambda *args, **kwargs: {"user": {"repositories": {"nodes": repos}}}
    )
    assert bp.fetch_languages() == [
        ("C", 30, "#333333"),
        ("A", 10, "#222222"),
        ("B", 10, "#111111"),
    ]


# ---------- build_stats_svg / build_activity_svg ----------


def _user_data():
    return {
        "user": {
            "createdAt": "2020-03-15T10:00:00Z",
            "repositories": {"totalCount": 42},
            "followers": {"totalCount": 17},
        }
    }


def test_build_stats_svg():
    svg = bp.build_stats_svg(_user_data(), total=100, current=5, longest=12)
    assert svg.startswith("<svg")
    assert "42" in svg  # public repos
    assert "17" in svg  # followers
    assert "2020" in svg  # active since
    assert "Current Streak" in svg and "Longest Streak" in svg  # single source for streaks


def test_build_activity_svg():
    svg = bp.build_activity_svg(_days([0, 1, 2, 3, 4, 5, 6, 7, 8, 9]))
    assert svg.startswith("<svg")
    assert "Activity" in svg
    assert "2026-01-01" in svg and "2026-01-10" in svg  # date labels


def test_build_activity_svg_all_zero():
    svg = bp.build_activity_svg(_days([0] * 10))
    assert svg.startswith("<svg")  # max_val guarded to 1


# ---------- contribution types / monthly activity ----------


def _contrib_user_data():
    return {
        "user": {
            "contributionsCollection": {
                "totalCommitContributions": 500,
                "totalPullRequestContributions": 40,
                "totalIssueContributions": 10,
                "totalPullRequestReviewContributions": 5,
            }
        }
    }


def test_extract_contribution_types():
    types = bp.extract_contribution_types(_contrib_user_data())
    assert types == [
        ("Commits", 500),
        ("Pull Requests", 40),
        ("Issues", 10),
        ("Code Reviews", 5),
    ]


def test_build_contribution_types_svg():
    svg = bp.build_contribution_types_svg(bp.extract_contribution_types(_contrib_user_data()))
    assert svg.startswith("<svg")
    assert "Commits" in svg and "500" in svg and "Code Reviews" in svg


def test_contribution_types_zero_does_not_crash():
    svg = bp.build_contribution_types_svg([("Commits", 0), ("Issues", 0)])
    assert svg.startswith("<svg")  # max guarded to 1


def test_build_monthly_activity_svg():
    svg = bp.build_monthly_activity_svg(_days([1, 2, 3, 4, 5, 6, 7]))
    assert svg.startswith("<svg")
    assert "Monthly Contributions" in svg
    assert "Jan" in svg  # 2026-01 from _days()


def test_monthly_activity_splits_months():
    days = [
        {"date": "2026-01-15", "contributionCount": 3},
        {"date": "2026-02-10", "contributionCount": 7},
    ]
    svg = bp.build_monthly_activity_svg(days)
    assert "Jan" in svg and "Feb" in svg
    assert "<title>2026-02: 7 contributions</title>" in svg


# ---------- update_readme_refresh_block ----------


def test_refresh_block_updates_existing_marker(tmp_path, monkeypatch):
    readme = tmp_path / "README.md"
    readme.write_text(
        "### ⚡ Activity\n\n"
        "<!-- LAST-REFRESHED:START -->\n"
        "_Last refreshed: OLD · 0 contributions in the last 7 days_\n"
        "<!-- LAST-REFRESHED:END -->\n\n"
        "rest of file\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(bp, "REPO_ROOT", tmp_path)
    assert bp.update_readme_refresh_block(_days([1, 1, 1, 1, 1, 1, 1])) is True
    content = readme.read_text(encoding="utf-8")
    assert "OLD" not in content
    assert "Last refreshed:" in content
    assert "7 contributions in the last 7 days" in content
    assert "rest of file" in content  # rest preserved


def test_refresh_block_inserts_when_marker_missing(tmp_path, monkeypatch):
    readme = tmp_path / "README.md"
    readme.write_text("### ⚡ Activity\n\nbody\n", encoding="utf-8")
    monkeypatch.setattr(bp, "REPO_ROOT", tmp_path)
    assert bp.update_readme_refresh_block(_days([0] * 7)) is True
    content = readme.read_text(encoding="utf-8")
    assert "LAST-REFRESHED:START" in content
    assert "0 contributions in the last 7 days" in content


# ---------- extract_contributions ----------


def test_default_user_is_profile_login_not_os_user():
    # Regression: the login must never be derived from the shell `$USER`.
    assert bp.DEFAULT_USER == "NikitaBoyarkin"


def test_extract_contributions_flattens_and_drops_future():
    data = {
        "user": {
            "contributionsCollection": {
                "contributionCalendar": {
                    "weeks": [
                        {
                            "contributionDays": [
                                {"date": "2000-01-01", "contributionCount": 1},
                                {"date": "2999-01-01", "contributionCount": 1},
                            ]
                        },
                    ],
                }
            }
        }
    }
    days = bp.extract_contributions(data)
    assert days == [{"date": "2000-01-01", "contributionCount": 1}]


# ---------- build_metrics_svg (slim card, REQ-018 budget) ----------


def test_metrics_svg_is_self_contained_and_within_budget():
    # A full year of days → worst-case payload. Must stay well under the
    # 80 KB REQ-018 budget and never reference an external host.
    days = _days((i % 7) for i in range(371))
    svg = bp.build_metrics_svg(days)
    assert svg.startswith("<svg")
    assert "Contribution Map" in svg
    # Streak/total numbers live in stats.svg only — not repeated here.
    assert "Current streak" not in svg and "Longest" not in svg
    # Zero external requests: no remote images / hrefs, only the SVG namespace.
    assert "<image" not in svg
    assert "url(http" not in svg
    assert 'href="http' not in svg
    assert svg.count("http") == 1  # the xmlns declaration only
    assert len(svg.encode("utf-8")) < 80_000


def test_metrics_svg_title_marks_every_day():
    days = _days([0, 1, 2, 3, 4, 5, 6])
    svg = bp.build_metrics_svg(days)
    # Each day is a rect with an accessible <title>.
    assert svg.count("<rect") >= len(days)
    assert svg.count("<title>") == len(days)


# ---------- F2: empty contribution history ----------


def test_build_activity_svg_empty_days_does_not_crash():
    # Regression: an empty calendar reached `tail[0]` / `tail[-1]` and raised
    # IndexError; both endpoints are now guarded with `if tail else ""`.
    svg = bp.build_activity_svg([])
    assert "<svg" in svg
    ET.fromstring(svg)  # still well-formed XML
    assert not re.search(r"\d{4}-\d{2}-\d{2}", svg)  # no date labels
    assert "<circle" not in svg  # no data points


# ---------- F3: top-languages failure is no longer swallowed ----------


def _full_user_data():
    # build_stats_svg and extract_contribution_types both run inside main(),
    # so the stub payload needs the fields each of them reads.
    return {
        "user": {
            "createdAt": "2020-03-15T10:00:00Z",
            "repositories": {"totalCount": 42},
            "followers": {"totalCount": 17},
            "contributionsCollection": {
                "totalCommitContributions": 500,
                "totalPullRequestContributions": 40,
                "totalIssueContributions": 10,
                "totalPullRequestReviewContributions": 5,
            },
        }
    }


def _raising(exc):
    def _raise():
        raise exc

    return _raise


def _stub_main(monkeypatch, languages_exc):
    """Stub every IO/network dependency of main(); return the logging recorder."""
    logged: list = []
    monkeypatch.setattr(sys, "argv", ["build_profile.py"])
    monkeypatch.setattr(bp, "fetch_user_data", _full_user_data)
    monkeypatch.setattr(bp, "extract_contributions", lambda data: [])
    monkeypatch.setattr(bp, "compute_streaks", lambda days: (0, 0, 0))
    monkeypatch.setattr(bp, "write_asset", lambda path, content: None)
    monkeypatch.setattr(bp, "update_readme_refresh_block", lambda *a, **k: False)
    monkeypatch.setattr(bp, "fetch_languages", _raising(languages_exc))
    monkeypatch.setattr(bp, "fetch_repo_stars", lambda: {})
    monkeypatch.setattr(bp.logging, "exception", lambda *a, **k: logged.append(a))
    return logged


def test_no_card_renders_a_timestamp_the_regex_cannot_strip():
    # Regression: the analytics-evidence footer rendered "last updated:"
    # (lowercase) while _TIMESTAMP_RE matches "Last updated:", so that card was
    # rewritten on every run regardless of whether its data changed.
    with open(bp.__file__, encoding="utf-8") as fh:
        source = fh.read()
    assert "last updated:" not in source


def test_main_reraises_language_failure_but_not_non_network_errors(monkeypatch):
    # Regression: `except Exception` + `print("... skipped ...")` turned a dead
    # top-languages card into a green CI run.
    logged = _stub_main(monkeypatch, RuntimeError("boom"))
    with pytest.raises(RuntimeError, match="boom"):
        bp.main()
    assert logged, "logging.exception must run before the re-raise"

    # Narrowing proof: a non-network error never enters the handler at all, so
    # it escapes unlogged. `except Exception: raise` would have logged it.
    logged.clear()
    monkeypatch.setattr(bp, "fetch_languages", _raising(ValueError("not a network error")))
    with pytest.raises(ValueError, match="not a network error"):
        bp.main()
    assert logged == [], "ValueError must escape the narrowed except clause unlogged"


# ---------- F4: untrusted values are XML-escaped ----------


def test_untrusted_values_are_xml_escaped(monkeypatch):
    # Language names and linguist colors come from the GitHub API; a raw quote
    # in a color used to escape its SVG attribute and break well-formedness.
    svg = bp.build_top_languages_svg([("<&>", 10, "#fe4e02'><script>")])
    ET.fromstring(svg)
    assert "<script>" not in svg
    assert "&lt;" in svg

    monkeypatch.setattr(bp, "USER", "a<b&c")
    stats = bp.build_stats_svg(_full_user_data(), total=1, current=1, longest=1)
    ET.fromstring(stats)
    assert "a<b&c" not in stats
    assert "&lt;" in stats

    types = bp.build_contribution_types_svg([("x<y", 3)])
    ET.fromstring(types)
    assert "x<y" not in types
    assert "&lt;" in types


def test_monthly_activity_escapes_untrusted_date(monkeypatch):
    # A day whose date carries markup must not reach the SVG as raw text.
    monkeypatch.setattr(bp, "USER", "a<b")
    svg = bp.build_monthly_activity_svg([{"date": "2026-01-<script>", "contributionCount": 3}])
    ET.fromstring(svg)
    assert "<script>" not in svg
    assert "&lt;" in svg  # from the escaped login in the card title


# ---------- F5: month labels are locale-independent ----------


def test_monthly_activity_month_label_is_locale_independent():
    # Regression: strftime("%b") under LC_TIME=ru_RU rendered "янв" into an
    # otherwise English card. No locale is set here — the code must not need one.
    svg = bp.build_monthly_activity_svg([{"date": "2026-01-15", "contributionCount": 1}])
    assert ">Jan<" in svg  # label is rendered as `>{label}</text>`
    assert "янв" not in svg


# ---------- build_hero_svg ----------


def test_hero_svg_is_well_formed_and_accessible():
    svg = bp.build_hero_svg()
    root = ET.fromstring(svg)
    assert root.get("role") == "img"
    assert root.get("aria-label"), "hero needs an aria-label"
    titles = list(root.iter("{http://www.w3.org/2000/svg}title"))
    assert titles and bp.HERO_NAME in titles[0].text
    assert bp.HERO_NAME in svg and bp.HERO_ROLE in svg


def test_hero_svg_is_vector_only_and_within_budget():
    """Self-hosted and raster-free — the reference header is ~200 KB of base64 GIF."""
    svg = bp.build_hero_svg()
    assert "base64" not in svg
    assert "<image" not in svg
    assert len(svg.encode()) < 6000, f"hero is {len(svg.encode())} B"


def test_hero_svg_uses_only_brand_tokens():
    svg = bp.build_hero_svg()
    allowed = {bp.BG, bp.ACCENT, bp.TEXT_MAIN}
    assert set(re.findall(r"#[0-9a-fA-F]{6}", svg)) <= allowed


def test_hero_terminal_glyphs_cover_every_character_on_a_3x5_grid():
    for line in bp.HERO_TERMINAL_LINES:
        missing = set(line) - set(bp.PIXEL_GLYPHS)
        assert not missing, f"no glyph for {missing}"
        assert bp._pixel_text(line), f"{line!r} rendered no pixels"
    for char, rows in bp.PIXEL_GLYPHS.items():
        assert len(rows) == 5, char
        assert all(0 <= bits <= 7 for bits in rows), char


# ---------- Recent Notes table ----------


def _notes_block(items):
    return (
        "### Recent Notes\n\n"
        "<!-- RECENT-POSTS-LIST:START -->\n"
        f"{items}\n"
        "<!-- RECENT-POSTS-LIST:END -->\n"
    )


def _notes_body(content):
    return content.split("<!-- RECENT-POSTS-LIST:START -->")[1].split(
        "<!-- RECENT-POSTS-LIST:END -->"
    )[0]


def _feed(*items):
    entries = "".join(
        f"<item><title>{t}</title><link>{u}</link><pubDate>{d}</pubDate>"
        f"<category>{c}</category><category>extra</category></item>"
        for t, u, d, c in items
    )
    return f"<?xml version='1.0'?><rss version='2.0'><channel>{entries}</channel></rss>"


AUG = "Thu, 27 Aug 2026 00:00:00 GMT"
SEP = "Sun, 27 Sep 2026 00:00:00 GMT"


def test_notes_table_renders_a_header_and_one_row_per_note():
    notes = bp.parse_notes(
        _feed(("B", "https://b", AUG, "note"), ("A", "https://a", SEP, "decision-log"))
    )
    lines = _notes_body(bp.render_notes_table(_notes_block("- [old](https://old)"), notes))
    lines = lines.strip().splitlines()
    assert lines[0] == "| Заметка | Тема |"
    assert lines[1] == "| --- | --- |"
    assert lines[2].startswith("| [A](https://a?utm_source=")
    assert "![decision-log](https://img.shields.io/badge/decision--log-fe4e02" in lines[2]
    assert "![note](" in lines[3]


def test_notes_badge_doubles_the_dash_shields_requires():
    assert "decision--log" in bp._topic_badge("decision-log")


def test_notes_badge_falls_back_to_the_default_colour():
    assert bp._topic_badge("unmapped").endswith(f"-{bp.NOTES_TOPIC_COLOR}?style=flat-square")


def test_notes_table_is_idempotent():
    notes = bp.parse_notes(_feed(("A", "https://a", AUG, "guide")))
    once = bp.render_notes_table(_notes_block(""), notes)
    assert bp.render_notes_table(once, notes) == once


def test_notes_table_without_marker_is_untouched():
    content = "### Recent Notes\n\n- [A](https://a)\n"
    notes = bp.parse_notes(_feed(("A", "https://a", AUG, "guide")))
    assert bp.render_notes_table(content, notes) == content


def test_notes_table_leaves_the_block_alone_when_the_feed_is_unavailable():
    content = _notes_block("- [A](https://a)")
    assert bp.render_notes_table(content, []) == content
    assert bp.render_notes_table(content, None) == content


def test_notes_table_escapes_a_pipe_in_the_title():
    notes = bp.parse_notes(_feed(("A | B", "https://a", AUG, "note")))
    assert r"[A \| B]" in bp.render_notes_table(_notes_block(""), notes)


def test_notes_table_caps_the_section_at_five_rows():
    notes = bp.parse_notes(_feed(*[(f"P{i}", f"https://{i}", AUG, "note") for i in range(7)]))
    body = _notes_body(bp.render_notes_table(_notes_block(""), notes))
    assert len([line for line in body.splitlines() if line.startswith("| [")]) == 5


def test_parse_notes_sorts_newest_first_and_skips_incomplete_items():
    notes = bp.parse_notes(
        _feed(("Old", "https://old", AUG, "note"), ("New", "https://new", SEP, "guide"))
    )
    assert [(title, topic) for title, _, _, topic in notes] == [
        ("New", "guide"),
        ("Old", "note"),
    ]
    assert bp.parse_notes(_feed(("NoDate", "https://x", "", "note"))) == []


def test_refresh_block_writes_the_notes_table(tmp_path, monkeypatch):
    readme = tmp_path / "README.md"
    readme.write_text(
        "### ⚡ Activity\n\n"
        "<!-- LAST-REFRESHED:START -->\n_old_\n<!-- LAST-REFRESHED:END -->\n\n"
        + _notes_block("- [A](https://a)")
    )
    monkeypatch.setattr(bp, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        bp,
        "fetch_notes",
        lambda *args, **kwargs: [
            ("A", "https://a", datetime(2026, 9, 27, tzinfo=timezone.utc), "guide")
        ],
    )
    assert bp.update_readme_refresh_block(_days([1] * 7)) is True
    written = readme.read_text()
    assert "| Заметка | Тема |" in written
    assert (
        "| [A](https://a?utm_source=github&utm_medium=profile_readme&utm_campaign=notes)" in written
    )


def _repo_readme() -> str:
    return (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")


def test_readme_stats_card_height_matches_the_svg():
    """The card is rendered by an explicit height= in the README."""
    match = re.search(r'height="(\d+)"\s+src="[^"]*stats\.svg"', _repo_readme())
    assert match, "stats card tag not found in README"
    svg = bp.build_stats_svg(_full_user_data(), total=1, current=1, longest=1)
    assert float(match.group(1)) == float(re.search(r"height='(\d+)px'", svg).group(1))


# ---------- readability floor for every card ----------

MIN_CARD_FONT_PX = 11


def _all_cards() -> dict:
    days = _days((i % 7) for i in range(371))
    return {
        "hero": bp.build_hero_svg(),
        "stats": bp.build_stats_svg(_full_user_data(), total=100, current=5, longest=12),
        "activity": bp.build_activity_svg(days),
        "metrics": bp.build_metrics_svg(days),
        "contribution-types": bp.build_contribution_types_svg([("Commits", 500), ("Issues", 3)]),
        "monthly-activity": bp.build_monthly_activity_svg(days),
        "top-languages": bp.build_top_languages_svg([("Python", 120000, "#3776AB")]),
    }


def test_no_card_renders_text_below_the_readability_floor():
    """Cards are <img>s rendered at ~1:1, so one SVG px is one screen px.

    The original cards went down to 9px footers and 10px body text. The floor is
    bound here so a later edit cannot quietly shrink the cards back.
    """
    for name, svg in _all_cards().items():
        sizes = [float(s) for s in re.findall(r"font-size='([\d.]+)px'", svg)]
        assert sizes, f"{name} renders no sized text"
        assert min(sizes) >= MIN_CARD_FONT_PX, f"{name} renders {min(sizes)}px text"


# ---------- card variants: {light,dark} x {desktop,mobile} ----------

# The phone column GitHub gives a README is ~350 px. A desktop card scaled into it
# hits ~0.44x, which is how 13px type became 5.7px. Anything wider than this on the
# mobile variant means the card will be scaled down again and the fix is undone.
MOBILE_MAX_WIDTH = 380


def _variant_builders() -> dict:
    days = _days((i % 7) for i in range(371))
    return {
        "hero": bp.build_hero_svg,
        "stats": lambda layout: bp.build_stats_svg(
            _full_user_data(), total=100, current=5, longest=12, layout=layout
        ),
        "activity": lambda layout: bp.build_activity_svg(days, layout),
        "metrics": lambda layout: bp.build_metrics_svg(days, layout),
        "contribution-types": lambda layout: bp.build_contribution_types_svg(
            [("Commits", 500), ("Issues", 3)], layout
        ),
        "monthly-activity": lambda layout: bp.build_monthly_activity_svg(days, layout),
        "top-languages": lambda layout: bp.build_top_languages_svg(
            [("Python", 120000, "#3776AB"), ("SQL", 4000, "#e38c00")], layout
        ),
        "projects": lambda layout: bp.build_projects_svg(
            _registry(projects=[_project("Demo", "analytics")]), None, layout
        ),
    }


def _all_variants() -> dict:
    """{(stem, suffix): svg} for all 32 published files."""
    out = {}
    for stem, build in _variant_builders().items():
        for suffix, palette, layout in bp.CARD_VARIANTS:
            with bp.use_palette(palette):
                out[(stem, suffix)] = build(layout)
    return out


def _svg_geometry(svg: str) -> tuple[float, float]:
    width = float(re.search(r"width='([\d.]+)", svg).group(1))
    height = float(re.search(r"height='([\d.]+)", svg).group(1))
    return width, height


def test_every_card_ships_four_distinct_variants():
    variants = _all_variants()
    assert len(variants) == len(bp.CARD_STEMS) * len(bp.CARD_VARIANTS) == 32
    for stem in bp.CARD_STEMS:
        svgs = {suffix: variants[(stem, suffix)] for suffix, _, _ in bp.CARD_VARIANTS}
        assert len(set(svgs.values())) == 4, f"{stem} variants are not distinct"


def test_mobile_variants_are_narrow_enough_and_still_legible():
    """The whole point of the variant matrix, asserted as numbers.

    A mobile file that is still 800 px wide gets scaled to ~0.44x by the phone
    column and lands back at 5-6px text, which is the defect being fixed.
    """
    variants = _all_variants()
    for stem in bp.CARD_STEMS:
        desktop_w, _ = _svg_geometry(variants[(stem, "")])
        mobile_w, _ = _svg_geometry(variants[(stem, "-mobile")])
        assert mobile_w <= MOBILE_MAX_WIDTH, f"{stem}-mobile is {mobile_w}px wide"
        assert mobile_w < desktop_w, f"{stem}-mobile is not narrower than desktop"
        sizes = [
            float(s) for s in re.findall(r"font-size='([\d.]+)px'", variants[(stem, "-mobile")])
        ]
        assert min(sizes) >= MIN_CARD_FONT_PX, f"{stem}-mobile renders {min(sizes)}px text"


MIN_TEXT_MARGIN_PX = 6
"""Cards are outlined with a bundled font, so a text run's width is knowable here.

Six pixels of air on each side is the floor: the mobile monthly title shipped at
349-391 px depending on the reader's font, in a 360 px box, and looked clipped
before the outliner existed.
"""


def test_no_variant_puts_text_outside_its_own_box():
    """Every run, whatever its anchor, must fit its card with room to breathe.

    The previous version skipped `middle` and `end` anchored text — which is most
    of the cards — so an overlong centred title could overflow a re-narrowed card
    while the suite stayed green. Widths are measured with the same shaping the
    outliner uses, so the test cannot disagree with the artifact.
    """
    import svg_text  # local import kept: the test reads builders, not the module API

    for (stem, suffix), svg in _all_variants().items():
        width, height = _svg_geometry(svg)
        for run in svg_text.iter_text_runs(svg):
            if not run.text.strip():
                continue
            text_w = svg_text.measure(run.text, run.weight, run.size, run.letter_spacing)
            left = {"middle": run.x - text_w / 2, "end": run.x - text_w}.get(run.anchor, run.x)
            right = left + text_w
            where = f"{stem}{suffix}: {run.text!r} spans {left:.1f}..{right:.1f}"
            assert left >= MIN_TEXT_MARGIN_PX, f"{where} in a {width:g}px box (left edge)"
            assert right <= width - MIN_TEXT_MARGIN_PX, f"{where} in a {width:g}px box (right edge)"
            assert run.y <= height - 2, f"{stem}{suffix}: baseline at y={run.y} exceeds {height}"


def test_dark_variants_use_the_dark_palette_and_light_uses_light():
    variants = _all_variants()
    light_ink = bp.PALETTES["light"]["text"]
    for stem in bp.CARD_STEMS:
        light_hex = set(re.findall(r"#[0-9a-f]{6}", variants[(stem, "")]))
        dark_hex = set(re.findall(r"#[0-9a-f]{6}", variants[(stem, "-dark")]))
        # Surfaces and ink trade places between themes — cream is the light
        # background *and* the dark text, which is the whole point of a 3-token
        # palette — so the discriminator is the blue ink, not the cream.
        assert bp.PALETTES["light"]["bg"] in light_hex, stem
        assert bp.PALETTES["dark"]["bg"] in dark_hex, stem
        assert bp.PALETTES["dark"]["bg"] not in light_hex, stem
        assert light_ink not in dark_hex, stem
        if stem == "top-languages":
            # This card paints language bytes in linguist's own brand colours, kept
            # on purpose in both themes, so its palette is data, not tokens.
            continue
        allowed_dark = {
            bp.PALETTES["dark"]["bg"],
            bp.PALETTES["dark"]["text"],
            bp.PALETTES["dark"]["accent"],
        }
        # A card that draws no data marks (stats) legitimately uses two of the
        # three; what must never appear is a colour outside the palette.
        assert dark_hex <= allowed_dark, f"{stem}-dark leaks {sorted(dark_hex - allowed_dark)}"


def test_palettes_hold_three_colour_tokens_each():
    """The brand rule: every tone is an opacity on one of three hex values."""
    for name, spec in bp.PALETTES.items():
        hexes = {spec["bg"], spec["surface"], spec["accent"], spec["text"]}
        assert len(hexes) == 3, f"{name} palette uses {len(hexes)} colours: {sorted(hexes)}"


def test_use_palette_restores_the_tokens_even_when_a_build_raises():
    before = (bp.BG, bp.SURFACE, bp.ACCENT, bp.TEXT_MAIN, bp.MUTED_OP, bp.FAINT_OP, bp.GHOST_OP)
    with pytest.raises(RuntimeError):
        with bp.use_palette("dark"):
            raise RuntimeError("a builder failed mid-card")
    after = (bp.BG, bp.SURFACE, bp.ACCENT, bp.TEXT_MAIN, bp.MUTED_OP, bp.FAINT_OP, bp.GHOST_OP)
    assert after == before, "a failed dark build leaked its palette into the next card"


def test_use_palette_rejects_an_unknown_name():
    with pytest.raises(ValueError, match="unknown palette"):
        bp.use_palette("sepia")


# ---------- <picture> markup ----------


def test_card_picture_declares_sources_in_the_order_a_browser_needs():
    html = bp.card_picture_html("stats", "alt text", height=195)
    medias = re.findall(r'media="([^"]+)"', html)
    # First match wins, so the most specific query has to come first.
    assert medias == [
        "(max-width: 600px) and (prefers-color-scheme: dark)",
        "(max-width: 600px)",
        "(prefers-color-scheme: dark)",
    ]
    for suffix, _palette, _layout in bp.CARD_VARIANTS:
        assert f"stats{suffix}.svg" in html
    assert html.count("<img") == 1, "exactly one fallback image"
    assert 'height="195"' in html and 'alt="alt text"' in html


def test_card_picture_escapes_quotes_in_alt_text():
    """A registry title carrying a quote must not close the attribute."""
    html = bp.card_picture_html("hero", 'He said "hi" <b>loudly</b>')
    assert 'alt="He said &quot;hi&quot; &lt;b&gt;loudly&lt;/b&gt;"' in html
    assert "<b>" not in html


def test_activity_cards_block_offers_every_variant_of_every_card():
    block = bp.build_activity_cards_block()
    for stem, _alt, _attrs in bp.ACTIVITY_CARDS:
        for suffix, _palette, _layout in bp.CARD_VARIANTS:
            assert f"{stem}{suffix}.svg" in block, f"{stem}{suffix} missing from the README block"


def test_text_version_block_restates_the_numbers_the_cards_draw():
    days = _days([3, 5, 0, 2, 9, 1, 4, 0, 7, 6])
    block = bp.build_text_version_block(days)
    total, current, longest = bp.compute_streaks(days)
    assert f"{total} contributions in the last year" in block
    assert f"Current streak {current} days" in block
    assert f"longest {longest} days" in block


# ---------- all-projects registry ----------

# Frozen registry shape: a "projects" list (each project carries its "track")
# plus a "volta_cases" list. Fixtures carry exactly that key set; each project
# carries track/title/description/result/tools/href/github/private.

_START = "<!-- ALL-PROJECTS:START -->"
_END = "<!-- ALL-PROJECTS:END -->"

# A card is one table cell. The block's only other cell is the empty padding cell
# that keeps an odd catalogue square, so "the cards" == "the non-empty cells".
_CARD_CELL_OPEN = bp.CARD_CELL_OPEN


def _project(
    title,
    track,
    *,
    description="desc",
    result=None,
    tools=(),
    href="https://example.test/case",
    github=None,
    private=False,
    slug=None,
    demo=None,
):
    return {
        "track": track,
        "title": title,
        "description": description,
        "result": result,
        "tools": list(tools),
        "href": href,
        "github": github,
        "private": private,
        "slug": slug,
        "demo": demo,
    }


def _case(title, *, description="desc", result=None, github=None, href=None, slug=None):
    return {
        "title": title,
        "description": description,
        "result": result,
        "github": github,
        "href": href,
        "slug": slug,
    }


def _registry(*, projects=(), volta_cases=()):
    return {"projects": list(projects), "volta_cases": list(volta_cases)}


def _cells(text):
    """Project cards in one grid, in render order; the padding cell is skipped."""
    cards = []
    for chunk in text.split(_CARD_CELL_OPEN)[1:]:
        cell = chunk.split("</td>", 1)[0]
        # The padding cell keeps the grid square and holds no project.
        if cell.strip():
            cards.append((_CARD_CELL_OPEN + cell + "</td>").strip())
    return cards


def _cards(block):
    """The featured cards, i.e. the visible grid before the first `<details>`."""
    return _cells(block.partition("<details>")[0])


def _tail_cards(block):
    """Cards of the collapsed tail, across every per-track grid."""
    _, _, rest = block.partition("<details>")
    return _cells(rest.partition("</details>")[0])


def _card_for(block, title):
    return next(card for card in _cards(block) if title in card)


def _appendix(block):
    """The Volta text index: everything after its <summary>."""
    return block.partition("🏦 Volta Neobank")[2]


def _appendix_line(block, needle):
    return next(line for line in _appendix(block).splitlines() if needle in line)


def test_build_projects_block_lists_every_project_in_track_order():
    # 2 experiments + 1 analytics + 1 engineering; product intentionally empty.
    block = bp.build_projects_block(
        _registry(
            projects=[
                _project("Exp A", "experiments"),
                _project("Exp B", "experiments"),
                _project("Ana A", "analytics"),
                _project("Eng A", "engineering"),
            ]
        )
    )
    assert block.startswith("### 🗂️ All Projects")
    titles = ["Exp A", "Exp B", "Ana A", "Eng A"]
    cards = _cards(block)
    assert len(cards) == len(titles)
    assert [next(t for t in titles if t in card) for card in cards] == titles
    # Order is the registry's track order, and a card is a grid cell — not a
    # numbered heading, so nothing in the section restarts the count.
    assert "#### " not in block


def test_build_projects_block_orders_projects_by_stars_descending():
    """The catalogue is a leaderboard: most-starred repo first.

    Ties keep the registry's track order, and a repo with no stars (private, or
    renamed so the payload has no entry) closes the list instead of headlining it.
    """
    reg = _registry(
        projects=[
            _project("Exp", "experiments", github="https://github.com/o/exp"),
            _project("Ana", "analytics", github="https://github.com/o/ana"),
            _project("Eng", "engineering", github="https://github.com/o/eng"),
            _project("Hidden", "product", github="https://github.com/o/hidden", private=True),
        ]
    )
    stars = {"exp": 1, "ana": 13, "eng": 6}
    cards = _cards(bp.build_projects_block(reg, stars))
    titles = ["Ana", "Eng", "Exp", "Hidden"]
    assert [next(t for t in titles if t in card) for card in cards] == titles


def test_build_projects_block_without_stars_keeps_track_order():
    """No token / offline: the section still renders, in registry track order."""
    reg = _registry(
        projects=[
            _project("Ana", "analytics", github="https://github.com/o/ana"),
            _project("Exp", "experiments", github="https://github.com/o/exp"),
        ]
    )
    cards = _cards(bp.build_projects_block(reg))
    titles = ["Ana", "Exp"]
    assert [next(t for t in titles if t in card) for card in cards] == ["Exp", "Ana"]


def test_extract_repo_stars_keys_names_lowercased_and_tolerates_missing_nodes():
    data = {
        "user": {
            "repositories": {
                "nodes": [
                    {"name": "AB_Test", "stargazerCount": 4},
                    {"name": "no-stars"},
                    {"stargazerCount": 9},  # nameless node: skip, never KeyError
                ]
            }
        }
    }
    assert bp.extract_repo_stars(data) == {"ab_test": 4, "no-stars": 0}
    # The stats payload is a different shape and must not raise here either.
    assert bp.extract_repo_stars({"user": {"repositories": {"totalCount": 42}}}) == {}


def test_fetch_repo_stars_includes_forks_in_one_call(monkeypatch):
    """A fork keeps its own stars, so the payload must not filter forks out.

    The stats card's ``totalCount`` does filter them (a different question), which
    is why stars get their own query instead of riding on ``fetch_user_data``.
    """
    captured: dict = {}

    def fake_graphql(query, variables, retries=6):
        captured["query"] = query
        return {"user": {"repositories": {"nodes": [{"name": "Sales-Calls", "stargazerCount": 3}]}}}

    monkeypatch.setattr(bp, "graphql", fake_graphql)
    assert bp.fetch_repo_stars() == {"sales-calls": 3}
    assert "isFork" not in captured["query"]


def test_build_projects_block_repo_and_case_links():
    github = "https://github.com/NikitaBoyarkin/demo"
    href = "https://nikitaboyarkin.github.io/demo/case.html"
    block = bp.build_projects_block(
        _registry(projects=[_project("Demo", "analytics", github=github, href=href)])
    )
    card = _card_for(block, "Demo")
    # Raw anchors and raw <img>: GitHub does not run the markdown parser inside a
    # table cell, so a `[![Repo](…)](…)` here would print as literal brackets.
    assert f'href="{github}"' in card
    assert "img.shields.io/badge/Repo-demo-0f2a2b" in card
    # The case-study link is tagged (docs/development.md §UTM scheme) and escaped;
    # the repo link is another host and stays untagged.
    assert f'href="{bp._esc(bp._utm(href, "featured"))}"' in card
    assert "[![Repo]" not in block and "[![Case study]" not in block


def test_utm_tags_site_links_only():
    site = "https://nikitaboyarkin.github.io/projects/ab/"
    assert bp._utm(site, "featured") == (
        f"{site}?utm_source=github&utm_medium=profile_readme&utm_campaign=featured"
    )
    # Another host, no host, empty value: untouched — a utm_* there is noise.
    for url in (
        "https://github.com/NikitaBoyarkin/ab_test",
        "/relative/path",
        "",
    ):
        assert bp._utm(url, "featured") == url


def test_utm_keeps_fragment_last_and_is_not_applied_twice():
    tagged = bp._utm("https://nikitaboyarkin.github.io/x/?a=1#section", "notes", "AB Card")
    assert tagged == (
        "https://nikitaboyarkin.github.io/x/?a=1"
        "&utm_source=github&utm_medium=profile_readme&utm_campaign=notes"
        "&utm_content=ab_card#section"
    )
    assert bp._utm(tagged, "connect") == tagged


def test_project_card_tags_case_study_in_both_places():
    href = "https://nikitaboyarkin.github.io/projects/ab/"
    block = bp.build_projects_block(
        _registry(projects=[_project("A/B", "experiments", href=href, slug="ab")])
    )
    card = _cards(block)[0]
    expected = bp._utm(href, "featured", "ab")
    assert "utm_content=ab" in expected
    # Cover anchor and the link line both carry the tag, escaped for HTML, so a
    # click from either place lands in the same campaign.
    assert card.count(f'href="{bp._esc(expected)}"') == 2


def test_volta_appendix_tags_site_links_with_its_own_campaign():
    href = "https://nikitaboyarkin.github.io/projects/volta/funnel/"
    block = bp.build_projects_block(
        _registry(volta_cases=[_case("Funnel", href=href, slug="funnel")])
    )
    tagged = bp._utm(href, "volta", "funnel")
    # The appendix is markdown now, so the URL keeps its raw ampersands inside a
    # link destination; the campaign bucket is what this test guards.
    assert tagged in block
    assert "utm_campaign=volta" in tagged
    assert "utm_campaign=featured" not in block


def test_build_projects_block_prefers_en_text():
    project = _project("RU Title", "analytics", description="RU desc")
    project["title_en"] = "EN Title"
    project["description_en"] = "EN desc"
    block = bp.build_projects_block(_registry(projects=[project]))
    assert "EN Title" in block
    assert "RU Title" not in block
    # A card is a directory entry and carries no prose: neither description lands.
    assert "EN desc" not in block and "RU desc" not in block


def test_build_projects_block_falls_back_to_ru_text():
    # An older RU-only registry (no *_en keys) must still render its cards.
    project = _project("RU Title", "analytics", description="RU desc")
    block = bp.build_projects_block(_registry(projects=[project]))
    assert "RU Title" in block
    assert "RU desc" not in block


def test_build_projects_block_volta_prefers_en_text():
    case = _case("Volta RU", description="RU desc")
    case["title_en"] = "Volta EN"
    case["description_en"] = "EN desc"
    block = bp.build_projects_block(_registry(volta_cases=[case]))
    assert "Volta EN" in block
    assert "Volta RU" not in block
    # Appendix rows are card + tools + links — no blurb anywhere in the section.
    assert "EN desc" not in block and "RU desc" not in block


def test_build_projects_block_private_without_repo():
    block = bp.build_projects_block(
        _registry(projects=[_project("Closed", "engineering", github=None, private=True)])
    )
    card = _card_for(block, "Closed")
    assert "Repo-" not in card
    assert "img.shields.io/github/stars" not in card
    assert "img.shields.io/badge/Case_study" in card
    assert "img.shields.io/badge/repo-private" in card


def test_build_projects_block_private_with_repo_omits_dead_repo_link():
    github = "https://github.com/NikitaBoyarkin/secret"
    block = bp.build_projects_block(
        _registry(projects=[_project("Closed", "analytics", github=github, private=True)])
    )
    assert f'href="{github}"' not in block
    assert "Repo-secret" not in block
    assert "img.shields.io/github/stars" not in block
    assert "img.shields.io/badge/Case_study" in block
    assert "img.shields.io/badge/repo-private" in block


def test_clamp_note_stops_at_a_clause_and_never_mid_word():
    """A truncated quotation must not end "…by simulati…"."""
    text = (
        "CUPED cuts variance 17.7% and the delta method finds a lift at p < 0.0001; "
        "all 18 modules calibrated by simulation"
    )
    clamped = bp._clamp_note(text, 80)
    assert clamped.endswith(";")
    assert "simulati" not in clamped
    # Short text is returned untouched: the helper never adds an ellipsis to fit.
    assert bp._clamp_note("short result", 80) == "short result"


def test_build_projects_block_volta_index_links_code_and_case_study():
    github = "https://github.com/NikitaBoyarkin/volta"
    block = bp.build_projects_block(
        _registry(
            volta_cases=[
                _case("Volta One", github=github, href="https://example.test/v1"),
                _case("Volta Two", github=None, href="https://example.test/v2"),
            ]
        )
    )
    assert "<details>" in block
    assert "2 case studies" in block
    one = _appendix_line(block, "**Volta One**")
    two = _appendix_line(block, "**Volta Two**")
    assert f"[Code]({github})" in one
    assert "[Case study](https://example.test/v1" in one
    assert "[Code]" not in two  # null github → no dead link
    assert "[Case study](https://example.test/v2" in two


def test_build_projects_block_no_volta_omits_details():
    block = bp.build_projects_block(_registry(projects=[_project("X", "experiments")]))
    assert "<details>" not in block


def test_sync_projects_block_replaces_existing():
    doc = f"pre\n{_START}\nOLD\n{_END}\npost\n"
    block = "### 🗂️ All Projects\n\n- **New**"
    out = bp.sync_projects_block(doc, block)
    assert out.count(_START) == 1
    assert out.count(_END) == 1
    assert "OLD" not in out
    assert block in out
    assert "pre" in out and "post" in out


def test_sync_projects_block_inserts_before_activity():
    """Without markers, the block lands where the shipped README keeps it."""
    activity = "### ⚡ Activity"
    out = bp.sync_projects_block(f"body\n\n{activity}\nmore\n", "BLOCK")
    assert out.index(_START) < out.index(activity)


def test_sync_projects_block_appends_when_no_anchor():
    out = bp.sync_projects_block("just some body text\n", "BLOCK")
    assert "just some body text" in out
    assert out.rstrip().endswith(_END)


def test_sync_projects_block_is_idempotent():
    doc = "body\n\n### ⚡ Activity\n"
    once = bp.sync_projects_block(doc, "BLOCK")
    assert bp.sync_projects_block(once, "BLOCK") == once


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_fetch_projects_registry_parses_json(monkeypatch):
    # Narrowest patchable symbol: build_profile does a module-scope
    # `import urllib.request` (line 31) and calls urlopen on it, so the call site
    # is bp.urllib.request.urlopen — not a wrapper helper.
    import json

    payload = {"experiments": [{"title": "X"}], "volta_cases": []}
    monkeypatch.setattr(
        bp.urllib.request,
        "urlopen",
        lambda *a, **k: _FakeResponse(json.dumps(payload).encode()),
    )
    assert bp.fetch_projects_registry("https://example.test/projects.json") == payload


def test_fetch_projects_registry_raises_on_error(monkeypatch):
    import urllib.error

    def _fail(*a, **k):
        raise urllib.error.URLError("network down")

    monkeypatch.setattr(bp.urllib.request, "urlopen", _fail)
    with pytest.raises(RuntimeError):
        bp.fetch_projects_registry("https://example.test/projects.json")


# ---------- all-projects visualization + automation ----------


def test_projects_svg_constants():
    assert bp.PROJECTS_SVG_NAME == "projects.svg"
    assert bp.PROJECTS_SVG_URL == (
        "https://raw.githubusercontent.com/NikitaBoyarkin/NikitaBoyarkin/main/projects.svg"
    )


def test_projects_registry_url_uses_default_branch():
    # Regression: the default branch of the site repo is `master`, not `main`.
    assert "/master/" in bp.PROJECTS_REGISTRY_URL


def test_track_counts_counts_projects_per_track():
    counts = bp._track_counts(
        _registry(
            projects=[
                _project("Exp A", "experiments"),
                _project("Exp B", "experiments"),
                _project("Ana A", "analytics"),
            ]
        )
    )
    assert set(counts) <= set(bp.TRACK_ORDER)
    assert counts["experiments"] == 2
    assert counts["analytics"] == 1
    assert sum(counts.values()) == 3


def test_projects_svg_is_self_contained_and_accessible():
    svg = bp.build_projects_svg(_registry(projects=[_project("Demo", "analytics")]))
    assert svg.startswith("<svg")
    assert 'role="img"' in svg
    assert "aria-label" in svg
    assert "<title>" in svg
    assert svg.strip().endswith("</svg>")
    assert "<script" not in svg
    # Self-contained: no remote resource is referenced. "http" appears exactly once
    # — the xmlns declaration, without which the card is not an SVG document at all.
    assert "<image" not in svg
    assert "url(http" not in svg
    assert 'href="http' not in svg
    assert svg.count("http") == 1
    ET.fromstring(svg)


def test_projects_svg_root_is_a_namespaced_svg_with_intrinsic_size():
    # Regression: the root was emitted as `<svg viewBox=... width='100%'>` — no
    # xmlns, no height. Served as image/svg+xml that is not an SVG document, so
    # Chrome paints an unstyled XML tree, the <img> breaks and its alt text leaks
    # onto the profile. ElementTree parsed it fine, so the write gate waved it
    # through. Keep both: the namespace, and the size the <img> scales from.
    svg = bp.build_projects_svg(_registry(projects=[_project("Demo", "analytics")]))
    root = ET.fromstring(svg)
    assert root.tag == "{http://www.w3.org/2000/svg}svg"
    assert root.get("width") and root.get("height")


def test_write_asset_rejects_svg_that_is_not_an_svg_document(tmp_path):
    # The gate that should have stopped the namespace-less card: a root element in
    # no namespace is well-formed XML but renders as a broken image.
    target = tmp_path / "card.svg"
    with pytest.raises(ValueError):
        bp.write_asset(target, "<svg viewBox='0 0 10 10'/>")
    assert not target.exists()


def test_projects_svg_empty_registry_is_valid():
    svg = bp.build_projects_svg({})
    assert svg.startswith("<svg")
    assert svg.strip().endswith("</svg>")
    assert "<script" not in svg
    ET.fromstring(svg)


def test_projects_svg_is_deterministic():
    reg = _registry(
        projects=[_project("A", "experiments"), _project("B", "analytics")],
        volta_cases=[_case("V")],
    )
    assert bp.build_projects_svg(reg) == bp.build_projects_svg(reg)


def test_projects_svg_escapes_untrusted_text():
    svg = bp.build_projects_svg(
        _registry(
            projects=[_project("A<script>&", "analytics", description="<b>&")],
        )
    )
    ET.fromstring(svg)
    assert "<script>" not in svg
    assert "&lt;" in svg


def test_projects_links_collects_github_and_href_distinct_in_order():
    a = "https://github.com/NikitaBoyarkin/a"
    b = "https://example.test/case-b"
    reg = _registry(
        projects=[
            _project("P1", "analytics", github=a, href=b),
            _project("P2", "analytics", github=a, href=None),
            _project("P3", "engineering", github=None, href=None),
        ]
    )
    assert bp.projects_links(reg) == [a, b]


def test_projects_links_skips_private_repo_but_keeps_case_study():
    secret = "https://github.com/NikitaBoyarkin/secret"
    case = "https://example.test/private-case"
    reg = _registry(
        projects=[_project("Closed", "analytics", github=secret, href=case, private=True)]
    )
    links = bp.projects_links(reg)
    assert secret not in links
    assert case in links


def test_projects_links_covers_track_lists_and_volta():
    p = "https://github.com/NikitaBoyarkin/p"
    t = "https://github.com/NikitaBoyarkin/t"
    v = "https://github.com/NikitaBoyarkin/v"
    reg = {
        "projects": [_project("P", "analytics", github=p)],
        "experiments": [_project("T", "experiments", github=t)],
        "volta_cases": [_case("V", github=v), _case("NoRepo", github=None)],
    }
    links = bp.projects_links(reg)
    assert {p, t, v} <= set(links)
    assert "" not in links
    assert len(links) == len(set(links))


def test_projects_links_include_the_cover_and_the_demo():
    """A renamed cover is a dead card on a live README, so CI checks it too."""
    href = "https://nikitaboyarkin.github.io/projects/ab/"
    reg = _registry(
        projects=[_project("AB", "experiments", href=href, slug="ab", demo="demos/ab/index.html")]
    )
    links = bp.projects_links(reg)
    assert "https://nikitaboyarkin.github.io/images/ab.svg" in links
    assert "https://nikitaboyarkin.github.io/demos/ab/index.html" in links


def test_projects_links_keep_a_private_projects_cover_and_demo():
    reg = _registry(
        projects=[
            _project(
                "P",
                "analytics",
                github="https://github.com/NikitaBoyarkin/hidden",
                private=True,
                slug="ab",
                demo="demos/ab/index.html",
            )
        ]
    )
    links = bp.projects_links(reg)
    assert "https://github.com/NikitaBoyarkin/hidden" not in links
    assert "https://nikitaboyarkin.github.io/images/ab.svg" in links
    assert "https://nikitaboyarkin.github.io/demos/ab/index.html" in links


def test_build_projects_block_embeds_svg_above_cards_without_rollup():
    reg = _registry(
        projects=[_project("Exp", "experiments"), _project("Ana", "analytics")],
        volta_cases=[_case("V")],
    )
    block = bp.build_projects_block(reg)
    assert block.startswith("### 🗂️ All Projects")
    assert "<img" in block
    assert bp.PROJECTS_SVG_URL in block
    assert "**2 projects**" not in block
    assert "Selected work" not in block
    heading = block.index("### 🗂️ All Projects")
    assert heading < block.index(bp.PROJECTS_SVG_URL) < block.index(_cards(block)[0])


def test_build_projects_block_card_carries_eyebrow_title_badges_and_stack():
    github = "https://github.com/NikitaBoyarkin/demo"
    href = "https://example.test/case"
    block = bp.build_projects_block(
        _registry(
            projects=[
                _project(
                    "Demo",
                    "analytics",
                    github=github,
                    href=href,
                    demo="demos/ab/index.html",
                    slug="ab",
                    tools=["Python", "SQL", "pytest", "uv", "dbt"],
                )
            ]
        )
    )
    card = _card_for(block, "Demo")
    assert "<sub>Analytics</sub>" in card  # track eyebrow
    assert "<h3>Demo</h3>" in card  # title is text, not a wordmark image
    assert f'href="{github}"' in card
    assert "<p>desc</p>" not in card, "a card is a directory entry, not a blurb"
    # Action row: repo badge, live star count, demo, case study.
    assert "img.shields.io/badge/Repo-demo-0f2a2b" in card
    assert "img.shields.io/github/stars/NikitaBoyarkin/demo?style=flat-square" in card
    assert "img.shields.io/badge/Demo-0f2a2b" in card
    assert "img.shields.io/badge/Case_study-fe4e02" in card
    assert "img.shields.io/badge/Python-3776AB" in card
    assert "<sub>Python · SQL · pytest · uv</sub>" not in card, "stack is badges now"
    assert "dbt" not in card, "tools are capped so the stack row stays one line"


def test_build_projects_block_card_links_its_cover_to_the_case_study():
    href = "https://nikitaboyarkin.github.io/projects/ab/"
    block = bp.build_projects_block(
        _registry(projects=[_project("A/B", "experiments", href=href, slug="ab")])
    )
    card = _card_for(block, "A/B")
    assert '<img src="https://nikitaboyarkin.github.io/images/ab.svg" width="100%"' in card
    assert f'<a href="{bp._esc(bp._utm(href, "featured", "ab"))}"><img' in card
    assert 'alt="A/B"' in card, "a cover-only link needs an accessible name"


def test_build_projects_block_card_shows_live_star_count():
    """Public repos get a linked stars badge; a private one must not.

    The count is shields' live endpoint, not a snapshot, so the assertion pins the
    owner/repo path — a registry rename has to move the badge with it.
    """
    github = "https://github.com/NikitaBoyarkin/demo"
    block = bp.build_projects_block(
        _registry(
            projects=[
                _project("Public", "analytics", github=github),
                _project(
                    "Secret",
                    "analytics",
                    github="https://github.com/NikitaBoyarkin/hidden",
                    private=True,
                ),
            ]
        )
    )
    card = _card_for(block, "Public")
    assert "img.shields.io/github/stars/NikitaBoyarkin/demo" in card
    assert f'<a href="{github}"><img src="https://img.shields.io/github/stars/' in card
    secret = _card_for(block, "Secret")
    assert "github/stars" not in secret, "a private repo's star badge is a dead link"


class _TableAudit(HTMLParser):
    """Collects tag-balance errors and the `<td>` count of each `<tr>`."""

    VOID = frozenset({"br", "img", "hr", "meta", "link", "input", "source"})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.errors: list[tuple[str, list[str]]] = []
        self.rows: list[int] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.VOID:
            return
        self.stack.append(tag)
        if tag == "tr":
            self.rows.append(0)
        elif tag == "td" and self.rows:
            self.rows[-1] += 1

    def handle_startendtag(self, tag, attrs):
        # `<img />` is self-closing markup, not an open/close pair.
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.errors.append((tag, list(self.stack)))
            return
        self.stack.pop()


def test_build_projects_block_emits_balanced_card_html():
    """Card HTML is string-concatenated: a stray tag would break the live grid."""
    block = bp.build_projects_block(
        _registry(
            projects=[
                _project("A", "experiments", slug="ab"),
                _project("B", "analytics"),
                _project("C", "product"),
            ],
            volta_cases=[_case("V")],
        )
    )
    audit = _TableAudit()
    audit.feed(block)
    assert audit.errors == []
    assert audit.stack == [], "every opened element must be closed"
    # Three featured cards in two rows, the second padded to stay a grid. The
    # Volta appendix is a text list now, so it contributes no rows.
    assert audit.rows == [2, 2]
    assert len(_cards(block)) == 3
    assert "1 case studies" in _appendix(block)


def test_build_projects_block_omits_rollup_count_and_selected_heading():
    """Both tiers still render all projects, but without a hand-written roll-up."""
    reg = _registry(projects=[_project(f"P{i}", "analytics") for i in range(9)])
    block = bp.build_projects_block(reg)
    assert len(_cards(block)) == bp.FEATURED_LIMIT
    assert len(_tail_cards(block)) == 3
    assert "**9 projects**" not in block
    assert "Selected work" not in block
    assert sum(bp._track_counts(reg).values()) == len(_cards(block)) + len(_tail_cards(block))


def test_tail_projects_render_one_card_grid_per_track():
    """Every category is its own card table, shaped exactly like Selected work."""
    block = bp.build_projects_block(
        _registry(
            projects=[
                _project(f"E{i}", "experiments", result=f"experiment {i}", tools=["Python"])
                for i in range(7)
            ]
            + [
                _project("A0", "analytics", result="analytics result", tools=["SQL"]),
                _project("A1", "analytics", result="analytics result 2", tools=["SQL"]),
            ]
        )
    )
    tail = block.partition("<details>")[2].partition("</details>")[0]
    assert "**Experiments (1 more)**" in tail
    assert "**Analytics (2 more)**" in tail
    assert tail.count("<table>") == 2, "one grid per category"
    assert len(_cells(tail)) == 3
    assert "<h3>E6</h3>" in tail
    assert "experiment 6" not in tail
    assert "img.shields.io/badge/Python-3776AB" in tail
    assert "<h3>E0</h3>" not in tail, "a featured project must not repeat"


def test_every_project_appears_exactly_once_in_the_section():
    """Tiering moves projects between surfaces; it must never drop one."""
    reg = _registry(projects=[_project(f"P{i}", "analytics") for i in range(9)])
    block = bp.build_projects_block(reg)
    for i in range(9):
        seen = block.count(f"<h3>P{i}</h3>")
        assert seen == 1, f"P{i} appears {seen} times"


def test_build_projects_block_without_projects_renders_no_table():
    """A zero-project registry must not emit an empty <table>."""
    block = bp.build_projects_block({"projects": [], "volta_cases": []})
    assert "<table>" not in block
    assert "**0 projects**" not in block


def test_build_projects_block_escapes_the_card_tools_line():
    project = _project("Demo", "analytics", tools=['SQL" onload="x', "pandas <b>"])
    block = bp.build_projects_block(_registry(projects=[project]))
    assert 'onload="x' not in block
    # The label travels url-encoded in the badge URL and escaped in its alt text.
    assert "SQL%22" in block
    assert "pandas &lt;b&gt;" in block


def test_build_projects_block_known_project_gets_a_cover():
    project = _project("Volta Neobank", "experiments", href="https://example.test/volta")
    project["slug"] = "volta"
    card = _card_for(bp.build_projects_block(_registry(projects=[project])), "Volta Neobank")
    assert 'src="https://nikitaboyarkin.github.io/images/volta.svg"' in card
    assert 'alt="Volta Neobank"' in card


def test_build_projects_block_unmapped_slug_renders_without_a_cover():
    """A project with no registered cover must not point at an image that 404s."""
    project = _project("Plain", "analytics", href="https://example.test/plain")
    project["slug"] = "plain"
    card = _card_for(bp.build_projects_block(_registry(projects=[project])), "Plain")
    assert 'width="100%"' not in card, "no cover image should be emitted"
    assert bp.COVER_BASE not in card
    assert "<h3>Plain</h3>" in card


def test_build_projects_block_pads_an_odd_catalogue_with_an_empty_cell():
    """31 projects would leave the last row at full width; the pad keeps the grid."""
    block = bp.build_projects_block(
        _registry(projects=[_project(name, "analytics") for name in ("A", "B", "C")])
    )
    assert len(_cards(block)) == 3
    assert block.count(bp.CARD_CELL_EMPTY) == 1
    assert block.count("<tr>") == 2
    assert block.count("</tr>") == 2


def test_build_projects_block_numbers_nothing():
    """Cards are a grid, not a list: neither surface carries a row number."""
    block = bp.build_projects_block(
        _registry(
            projects=[_project("A", "experiments"), _project("B", "analytics")],
            volta_cases=[_case("V1"), _case("V2")],
        )
    )
    assert len(_cards(block)) == 2
    assert "🏦 Volta Neobank — 2 case studies" in block
    assert not any(re.match(r"^\d+\. ", line) for line in block.splitlines())


def test_build_projects_block_card_escapes_untrusted_text():
    # Titles carry "&" (Retention & Cohorts) and descriptions carry "p < 0.0001";
    # a raw one opens a tag or breaks the attribute.
    project = _project("A & B <script>", "analytics", description="p < 0.05 & n > 3")
    block = bp.build_projects_block(_registry(projects=[project]))
    assert "<script>" not in block
    assert "A &amp; B &lt;script&gt;" in block
    # The description is not rendered at all, so it cannot leak either.
    assert "p &lt; 0.05" not in block


def test_cover_map_names_a_file_after_its_slug():
    """Every cover is `<slug>.<ext>`, so the map can be checked against the site."""
    for slug, name in bp.COVER_BY_SLUG.items():
        assert name.startswith(f"{slug}."), f"{slug}: {name} is not named after its slug"
        assert name.endswith((".svg", ".png"))
    assert set(bp.COVER_BY_SLUG) >= {"ab", "volta", "crm-experiment-lab"}


def test_cover_rasters_are_the_documented_exceptions():
    """The vector default is the rule; a raster has to be declared as one."""
    rasters = {name for name in bp.COVER_BY_SLUG.values() if not name.endswith(".svg")}
    assert rasters == bp.COVER_RASTERS


def test_demo_url_makes_a_site_demo_absolute():
    site = "https://nikitaboyarkin.github.io"
    assert bp._demo_url({"demo": "demos/ab/index.html"}) == f"{site}/demos/ab/index.html"
    assert bp._demo_url({"demo": "/games/"}) == f"{site}/games/"
    assert bp._demo_url({"demo": "https://example.test/x"}) == "https://example.test/x"
    assert bp._demo_url({}) == ""


def test_featured_card_omits_result_and_blurb():
    """Cards stay directory entries: no result prose and no description line."""
    block = bp.build_projects_block(
        _registry(
            projects=[
                _project(
                    "Demo",
                    "analytics",
                    description="16,891 synthetic sales calls.",
                    result="Funnel drop is 41.2% at the offer step.",
                )
            ]
        )
    )
    card = _card_for(block, "Demo")
    assert "41.2%" not in card
    assert "16,891 synthetic sales calls" not in card
    assert "<h3>Demo</h3>" in card


def test_build_projects_block_volta_index_carries_the_result_not_the_blurb():
    """The appendix keeps the evidence: one result line per sub-case, not a blurb."""
    case = _case(
        "V",
        description="Travelers lose €0.45 per €100 of FX volume.",
        result="Travelers need 0.55% to break even.",
        github="https://github.com/NikitaBoyarkin/case-v",
        href="https://example.test/volta/v/",
    )
    block = bp.build_projects_block(_registry(volta_cases=[case]))
    line = _appendix_line(block, "**V**")
    assert "Travelers need 0.55% to break even" in line
    assert "Travelers lose" not in block
    assert f"[Code]({case['github']})" in line
    assert "[Case study](https://example.test/volta/v/" in line


def test_build_projects_block_volta_index_groups_by_layer():
    """The 23 sub-cases are depth-ordered, so the index keeps the layer headings."""
    core = _case("Volta — Funnel Analysis", href="https://example.test/volta/funnel/")
    core["layer"] = "core"
    causal = _case("Volta — Causal KYC", href="https://example.test/volta/causal/")
    causal["layer"] = "causal"
    block = bp.build_projects_block(_registry(volta_cases=[core, causal]))
    assert "**Core (1)**" in block
    assert "**Causal (1)**" in block
    # No cover: the neobank has no per-case art, so the appendix must not fake one.
    assert "<img" not in _appendix(block)


def test_build_projects_block_volta_index_escapes_its_title():
    # Titles carry "&" (Retention & Cohorts) and "<" in results; raw markdown
    # control characters would collapse the bold run.
    case = _case("Volta — Retention & Cohorts", href="https://example.test/r/")
    case["layer"] = "core"
    block = bp.build_projects_block(_registry(volta_cases=[case]))
    assert "**Volta — Retention & Cohorts**" in block


def test_build_projects_block_renders_one_card_table_and_collapsed_indexes():
    """The featured grid is the only <table>; everything else is a details list."""
    block = bp.build_projects_block(
        _registry(
            projects=[_project("A", "experiments"), _project("B", "analytics")],
            volta_cases=[_case("V"), _case("W")],
        )
    )
    assert block.count("<table>") == 1 and block.count("</table>") == 1
    assert block.count("<tr>") == 1
    assert block.count(bp.CARD_CELL_OPEN) == 2
    assert block.count("<details>") == 1  # Volta only: two projects fit the tier
    # A pipe row would mean a half-migrated section that renders as text.
    assert not any(line.startswith("|") for line in block.splitlines())


# ---------- graphql retry / build resilience ----------


def _http_error(code):
    return urllib.error.HTTPError("https://api.github.com/graphql", code, "err", {}, None)


def test_graphql_retries_transient_5xx_then_raises_unavailable(monkeypatch):
    # A scheduled build died on a burst of 504/502s that outlasted 3 quick tries.
    monkeypatch.setattr(bp, "TOKEN", "x")
    monkeypatch.setattr(bp.time, "sleep", lambda *a, **k: None)
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise _http_error(502)

    monkeypatch.setattr(bp.urllib.request, "urlopen", boom)
    with pytest.raises(bp.GitHubUnavailable):
        bp.graphql("q", {}, retries=4)
    assert len(calls) == 4, "every attempt must retry a transient status"


def test_graphql_fails_fast_on_permanent_4xx(monkeypatch):
    # A bad token (401) will not heal: no retries, the error surfaces immediately.
    monkeypatch.setattr(bp, "TOKEN", "x")
    monkeypatch.setattr(bp.time, "sleep", lambda *a, **k: None)
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise _http_error(401)

    monkeypatch.setattr(bp.urllib.request, "urlopen", boom)
    with pytest.raises(urllib.error.HTTPError):
        bp.graphql("q", {}, retries=4)
    assert len(calls) == 1, "a permanent 4xx must not be retried"


def test_graphql_recovers_after_a_transient_failure(monkeypatch):
    monkeypatch.setattr(bp, "TOKEN", "x")
    monkeypatch.setattr(bp.time, "sleep", lambda *a, **k: None)
    state = {"n": 0}

    def flaky(*a, **k):
        state["n"] += 1
        if state["n"] == 1:
            raise _http_error(503)
        return _FakeResponse(b'{"data": {"ok": true}}')

    monkeypatch.setattr(bp.urllib.request, "urlopen", flaky)
    assert bp.graphql("q", {}) == {"ok": True}
    assert state["n"] == 2


def test_main_is_soft_when_github_api_is_unavailable(monkeypatch, capsys):
    # Transient-only: the scheduled refresh must exit 0 and touch nothing, but
    # warn loudly. (A permanent error still propagates — see the language test.)
    monkeypatch.setattr(sys, "argv", ["build_profile.py"])
    monkeypatch.setattr(bp, "fetch_user_data", _raising(bp.GitHubUnavailable("502")))
    touched = []
    monkeypatch.setattr(bp, "write_asset", lambda path, content: touched.append(path))
    monkeypatch.setattr(bp, "update_readme_refresh_block", lambda *a, **k: touched.append("readme"))
    bp.main()
    assert touched == [], "no files may be written when the API is down"
    assert "::warning::" in capsys.readouterr().out


# ---------- GEO surface: llms.txt + profile.json ----------


def test_llms_txt_counts_and_entries_match_the_registry():
    registry = _registry(
        projects=[
            _project("A/B Toolkit", "experiments", result="lift +1 pp"),
            _project("Cohorts", "analytics"),
        ],
        volta_cases=[_case("V1", href="https://example.test/v1")],
    )
    text = bp.build_llms_txt(registry, "2026-01-01")
    assert "## Selected work (2 projects across 2 tracks)" in text
    assert "Last updated: 2026-01-01" in text
    assert "- **A/B Toolkit** — lift +1 pp (https://example.test/case)" in text
    assert "- **V1** — desc (https://example.test/v1)" in text
    assert "## Volta Neobank — 1 linked case studies" in text


def test_llms_txt_prefers_the_english_fields():
    # title_en only exists in the site registry; without the preference the
    # machine layer would publish a different language than the README.
    record = {
        "track": "experiments",
        "title": "Русский",
        "title_en": "English",
        "description": "д",
        "description_en": "d",
        "result": "р",
        "result_en": "EN result",
        "href": "https://example.test/x",
    }
    text = bp.build_llms_txt(_registry(projects=[record]), "2026-01-01")
    assert "- **English** — EN result (https://example.test/x)" in text
    assert "Русский" not in text


def test_llms_txt_falls_back_to_the_description_when_no_result():
    text = bp.build_llms_txt(_registry(projects=[_project("P", "product")]), "2026-01-01")
    assert "- **P** — desc (https://example.test/case)" in text


def test_profile_json_is_a_person_with_the_work_attached():
    registry = _registry(
        projects=[_project("P1", "analytics")],
        volta_cases=[_case("V", href="https://example.test/v")],
    )
    document = json.loads(bp.build_profile_json(registry))
    assert document["@context"] == "https://schema.org"
    person = document["@graph"][0]
    assert person["@type"] == "Person"
    assert "https://github.com/NikitaBoyarkin" in person["sameAs"]
    assert len(person["sameAs"]) >= 3
    lists = {node["name"]: node for node in document["@graph"] if node["@type"] == "ItemList"}
    assert lists["Portfolio case studies"]["numberOfItems"] == 1
    assert lists["Volta Neobank case studies"]["numberOfItems"] == 1


def test_profile_json_carries_no_timestamp():
    registry = _registry(projects=[_project("P1", "analytics")])
    assert bp.build_profile_json(registry) == bp.build_profile_json(registry)


# ---------- audit gate ----------


def _full_asset_tree(projects=2):
    """Every generated card as a stub SVG, plus a README that offers all of them.

    The audit now enforces "four variants or none", so a fixture tree has to carry
    the whole published surface: 8 cards x 4 variants, each referenced from a
    <picture> block, plus the text version that restates stats.svg — built from the
    same `days`, so the cross-check that is under test is actually satisfied.
    """
    svgs = {}
    for stem in bp.CARD_STEMS:
        for suffix, _palette, _layout in bp.CARD_VARIANTS:
            # Committed cards are outlined, so the audit demands a metadata twin and
            # no <text>; the stub carries both without paying for 32 real renders.
            svgs[f"{stem}{suffix}.svg"] = (
                f"<svg xmlns='{bp.SVG_NS}'><metadata id='card-text'>stub</metadata></svg>"
            )

    days = _days([1] * 7 + [0] * 24)
    total, current, longest = bp.compute_streaks(days)
    week = sum(d["contributionCount"] for d in days[-7:])
    svgs["stats.svg"] = svg_text.outline(
        bp.build_stats_svg(_full_user_data(), total=total, current=current, longest=longest)
    )

    pictures = []
    for stem, alt, attrs in bp.ACTIVITY_CARDS:
        pictures.append('<p align="center">')
        pictures.append(bp.card_picture_html(stem, alt, **attrs))
        pictures.append("</p>")
    for stem in ("hero", "projects"):
        pictures.append('<p align="center">')
        pictures.append(bp.card_picture_html(stem, stem, width="100%"))
        pictures.append("</p>")

    readme = "\n".join(
        [
            f"_Last refreshed: 2026-01-01 00:00 UTC · {week} contributions in the last 7 days_",
            "",
            bp.ALL_PROJECTS_START,
            f"**{projects} projects**",
            bp.ALL_PROJECTS_END,
            "",
            *pictures,
            "",
            bp.TEXT_VERSION_START,
            bp.build_text_version_block(days),
            bp.TEXT_VERSION_END,
            "",
        ]
    )
    return readme, svgs


def _consistent_repo(tmp_path, *, projects=2, readme=None, llms=None, profile=None, svgs=None):
    """A tree the audit passes on; each test overrides exactly one artifact."""
    default_readme, default_svgs = _full_asset_tree(projects)
    readme = readme if readme is not None else default_readme
    llms = (
        llms
        if llms is not None
        else f"# N\n\n> s\n\n## Selected work ({projects} projects across 1 track)\n"
    )
    profile = (
        profile
        if profile is not None
        else json.dumps(
            {
                "@context": "https://schema.org",
                "@graph": [
                    {"@type": "Person", "name": "N", "sameAs": ["a", "b", "c"]},
                    {
                        "@type": "ItemList",
                        "name": "Portfolio case studies",
                        "numberOfItems": projects,
                    },
                ],
            }
        )
    )
    for name, content in (svgs if svgs is not None else default_svgs).items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    (tmp_path / "README.md").write_text(readme, encoding="utf-8")
    (tmp_path / "llms.txt").write_text(llms, encoding="utf-8")
    (tmp_path / "profile.json").write_text(profile, encoding="utf-8")
    return tmp_path


def test_audit_passes_on_a_consistent_repo(tmp_path):
    assert bp.audit_repo(_consistent_repo(tmp_path)) == []


def test_audit_flags_a_claim_that_outran_the_work(tmp_path):
    default_readme, svgs = _full_asset_tree(projects=2)
    readme = default_readme.replace("**2 projects**", "**30 projects**")
    root = _consistent_repo(tmp_path, readme=readme, svgs=svgs)
    assert any("claims 30 projects" in problem for problem in bp.audit_repo(root))


def test_audit_flags_a_project_count_written_outside_a_generated_block(tmp_path):
    default_readme, svgs = _full_asset_tree(projects=2)
    readme = default_readme + "\nShips in one of the 31 projects.\n"
    root = _consistent_repo(tmp_path, readme=readme, svgs=svgs)
    problems = bp.audit_repo(root)
    assert any("'31 projects' by hand" in problem for problem in problems)


def test_audit_flags_a_referenced_asset_that_is_gone(tmp_path):
    root = _consistent_repo(
        tmp_path, readme=f'**2 projects**\n\n<img src="{bp.RAW_ASSET_PREFIX}gone.svg">\n'
    )
    assert any("gone.svg" in problem for problem in bp.audit_repo(root))


def test_audit_flags_an_orphan_svg(tmp_path):
    root = _consistent_repo(tmp_path, svgs={"hero.svg": "<svg/>", "stale.svg": "<svg/>"})
    assert any("stale.svg" in problem for problem in bp.audit_repo(root))


def test_audit_flags_an_asset_over_budget(tmp_path, monkeypatch):
    monkeypatch.setitem(bp.ASSET_BUDGET_BYTES, "metrics.svg", 10)
    root = _consistent_repo(
        tmp_path,
        svgs={"hero.svg": "<svg/>", "metrics.svg": "<svg>" + " " * 100 + "</svg>"},
    )
    assert any("over the 10 B budget" in problem for problem in bp.audit_repo(root))


def test_audit_flags_profile_json_count_drift(tmp_path):
    root = _consistent_repo(
        tmp_path,
        profile=json.dumps(
            {
                "@context": "https://schema.org",
                "@graph": [
                    {"@type": "Person", "name": "N", "sameAs": ["a", "b", "c"]},
                    {
                        "@type": "ItemList",
                        "name": "Portfolio case studies",
                        "numberOfItems": 7,
                    },
                ],
            }
        ),
    )
    assert any("lists 7 projects" in problem for problem in bp.audit_repo(root))


def test_audit_flags_a_missing_geo_file(tmp_path):
    (tmp_path / "README.md").write_text("**2 projects**\n", encoding="utf-8")
    problems = bp.audit_repo(tmp_path)
    assert any("llms.txt is missing" in problem for problem in problems)
    assert any("profile.json is missing" in problem for problem in problems)


def test_audit_flags_a_card_file_that_is_not_an_svg_document(tmp_path):
    """A damaged or half-merged variant must not reach a reader as a broken image."""
    readme, svgs = _full_asset_tree()
    svgs["hero-mobile.svg"] = "<html><body>404</body></html>"
    root = _consistent_repo(tmp_path, readme=readme, svgs=svgs)
    assert any("hero-mobile.svg is not a namespaced SVG" in p for p in bp.audit_repo(root))


def test_audit_flags_a_truncated_card_file(tmp_path):
    readme, svgs = _full_asset_tree()
    svgs["activity-dark.svg"] = "<svg xmlns='http://www.w3.org/2000/svg'>"  # no close
    root = _consistent_repo(tmp_path, readme=readme, svgs=svgs)
    assert any("activity-dark.svg is not well-formed XML" in p for p in bp.audit_repo(root))


def test_audit_flags_a_missing_card_variant(tmp_path):
    """Four variants or none: deleting one from disk must go red."""
    readme, svgs = _full_asset_tree()
    del svgs["stats-mobile-dark.svg"]
    root = _consistent_repo(tmp_path, readme=readme, svgs=svgs)
    assert any("stats-mobile-dark.svg is missing" in p for p in bp.audit_repo(root))


def test_audit_flags_a_variant_the_readme_never_offers(tmp_path):
    """A committed dark file that no <source> points at is dead weight, not a fix."""
    readme, svgs = _full_asset_tree()
    without_source = readme.replace(
        'srcset="' + bp.RAW_ASSET_PREFIX + 'stats-dark.svg"', 'srcset=""'
    )
    root = _consistent_repo(tmp_path, readme=without_source, svgs=svgs)
    assert any("never offers stats-dark.svg" in p for p in bp.audit_repo(root))


def test_audit_flags_a_text_version_that_disagrees_with_the_card(tmp_path):
    """Mutation control for the cross-check: break the prose, watch it fail."""
    readme, svgs = _full_asset_tree()
    stale = re.sub(
        r"Current streak \d+ days",
        "Current streak 999 days",
        readme,
    )
    assert stale != readme
    root = _consistent_repo(tmp_path, readme=stale, svgs=svgs)
    problems = bp.audit_repo(root)
    assert any("text version says current streak 999" in p for p in problems), problems


def test_audit_flags_a_missing_text_version(tmp_path):
    readme, svgs = _full_asset_tree()
    stripped = readme.replace(bp.TEXT_VERSION_START, "").replace(bp.TEXT_VERSION_END, "")
    root = _consistent_repo(tmp_path, readme=stripped, svgs=svgs)
    assert any("no TEXT-VERSION block" in p for p in bp.audit_repo(root))


def test_audit_passes_on_the_shipped_repo():
    """The committed artifacts and this gate agree — the real end-to-end check."""
    assert bp.audit_repo() == []
